"""Streamed replies that read a database: slow clients, clients that leave, and what others get meanwhile."""
import asyncio
import contextlib
import gc

import pytest

from cheema import (
    AsyncTestClient,
    Cheema,
    CSVResponse,
    DBAPIDatabase,
    MySQLDatabase,
    NDJSONResponse,
    SQLiteConnection,
    SQLiteDatabase,
    TestClient,
    bulkhead,
    use_database,
)

NUMBERS = "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 20000) SELECT x FROM c"
ENDLESS = "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT x FROM c"


def _sqlite(tmp_path, place):
    return SQLiteDatabase(":memory:" if place == "memory" else str(tmp_path / "a.db"), pool_size=1, acquire_timeout=0.3)


def _duckdb(tmp_path, place):
    pytest.importorskip("duckdb")
    from cheema import DuckDBDatabase

    return DuckDBDatabase(":memory:" if place == "memory" else str(tmp_path / "a.duck"), pool_size=1, acquire_timeout=0.3)


def _wrapped(conn, sql):
    async def rows():
        async for row in conn.iterate(sql):
            yield row

    return NDJSONResponse(rows())


def _raw_in_generator(conn, sql):
    cur = conn.raw.execute(sql)

    def rows():
        while batch := cur.fetchmany(500):
            for row in batch:
                yield {"x": row[0]}

    return NDJSONResponse(rows())


REPLIES = {
    "the rows": lambda conn, sql: conn.iterate(sql),
    "ndjson": lambda conn, sql: NDJSONResponse(conn.iterate(sql)),
    "a generator": _wrapped,
    "a cursor": lambda conn, sql: CSVResponse(conn.raw.execute(sql)),
    "a cursor in a generator": _raw_in_generator,
}


class Client:
    """A client that takes the first part of a reply and then does nothing until it is told to."""

    def __init__(self, app, path="/rows"):
        self.app, self.path = app, path
        self.parts, self.started, self.go_on, self.gone = [], asyncio.Event(), asyncio.Event(), asyncio.Event()
        self.sent_request = False

    async def receive(self):
        if not self.sent_request:
            self.sent_request = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await self.gone.wait()
        return {"type": "http.disconnect"}

    async def send(self, message):
        if message["type"] == "http.response.body" and message.get("body"):
            self.parts.append(message["body"])
            self.started.set()
            await self.go_on.wait()

    async def __call__(self):
        scope = {"type": "http", "method": "GET", "path": self.path, "query_string": b"", "headers": [], "http_version": "1.1"}
        await self.app(scope, self.receive, self.send)


def _app(db, reply, sql):
    app = Cheema()
    app.add_database(db)

    @app.get("/rows")
    async def rows(conn=use_database()):
        return reply(conn, sql)

    return app


async def _value(db):
    async with db.acquire() as conn:
        async with conn.transaction():
            return await conn.fetch_val("SELECT 7")


@pytest.mark.parametrize("reply", REPLIES)
@pytest.mark.parametrize("place", ["file", "memory"])
@pytest.mark.parametrize("make", [_sqlite, _duckdb])
def test_a_slow_reader_keeps_nobody_from_the_database(tmp_path, make, place, reply):
    db = make(tmp_path, place)
    sql = NUMBERS if make is _sqlite else "SELECT range + 1 AS x FROM range(20000)"

    async def main():
        await db.connect()
        clients = [Client(_app(db, REPLIES[reply], sql)) for _ in range(3)]
        tasks = [asyncio.create_task(c()) for c in clients]
        async with asyncio.timeout(10):
            await asyncio.gather(*(c.started.wait() for c in clients))
            assert [await _value(db) for _ in range(3)] == [7, 7, 7]
            for c in clients:
                c.go_on.set()
            await asyncio.gather(*tasks)
        header = reply == "a cursor"
        assert [b"".join(c.parts).count(b"\n") - header for c in clients] == [20000] * 3
        assert [await _value(db) for _ in range(3)] == [7, 7, 7]
        assert db.info()["in_use"] == 0
        await db.close()

    asyncio.run(main())


@pytest.mark.parametrize("reply", ["the rows", "ndjson", "a cursor"])
def test_a_reply_of_rows_ends_when_its_client_leaves(tmp_path, reply):
    db = _sqlite(tmp_path, "file")

    async def main():
        await db.connect()
        client = Client(_app(db, REPLIES[reply], ENDLESS))
        task = asyncio.create_task(client())
        async with asyncio.timeout(5):
            await client.started.wait()
            client.gone.set()
            client.go_on.set()
            await task
        assert db.info()["in_use"] == 0 and await _value(db) == 7
        await db.close()

    asyncio.run(main())


def test_a_generator_of_the_apps_own_goes_on_when_its_client_leaves(tmp_path):
    db, ended = _sqlite(tmp_path, "file"), []

    def reply(conn, sql):
        async def rows():
            async for row in conn.iterate(sql):
                yield row
            ended.append(await conn.fetch_val("SELECT 1"))

        return NDJSONResponse(rows())

    async def main():
        await db.connect()
        client = Client(_app(db, reply, NUMBERS))
        task = asyncio.create_task(client())
        await client.started.wait()
        client.gone.set()
        client.go_on.set()
        await asyncio.wait_for(task, 5)
        await db.close()

    asyncio.run(main())
    assert ended == [1]


def test_a_bulkhead_slot_is_free_when_the_client_of_an_ndjson_reply_leaves():
    limit = bulkhead(1)
    app = Cheema()

    @app.get("/rows")
    async def rows():
        @limit
        async def numbers():
            n = 0
            while True:
                yield {"n": (n := n + 1)}
                await asyncio.sleep(0)

        return NDJSONResponse(numbers())

    async def main():
        client = Client(app)
        task = asyncio.create_task(client())
        await client.started.wait()
        assert limit.active == 1
        client.gone.set()
        client.go_on.set()
        await asyncio.wait_for(task, 5)
        assert limit.active == 0

    asyncio.run(main())


@pytest.mark.parametrize("place", ["file", "memory"])
def test_a_query_given_up_inside_a_loop_leaves_the_loop_alone(tmp_path, place):
    db = _sqlite(tmp_path, place)
    slow = NUMBERS.replace("SELECT x FROM c", "SELECT count(*) FROM c").replace("20000", "1500000")

    async def main():
        await db.connect()
        async with db.acquire() as conn:
            seen = 0
            async for _row in conn.iterate(NUMBERS, batch_size=5):
                seen += 1
                if seen == 3:
                    with pytest.raises(TimeoutError):
                        async with asyncio.timeout(0.02):
                            await conn.fetch_val(slow)
                    assert await conn.fetch_val("SELECT 1") == 1
            assert seen == 20000
        await db.close()

    asyncio.run(main())


def test_a_backend_of_the_apps_own_may_hand_out_connections_of_another(tmp_path):
    class PerTenant:
        name = "main"

        def __init__(self):
            self.inner = _sqlite(tmp_path, "file")
            self.connect, self.close, self.ping, self.acquire = self.inner.connect, self.inner.close, self.inner.ping, self.inner.acquire

    db = PerTenant()
    with TestClient(_app(db, REPLIES["ndjson"], "SELECT 1 AS x")) as client:
        assert [client.get("/rows").text for _ in range(3)] == ['{"x":1}\n'] * 3
        assert db.inner.info()["in_use"] == 0


@pytest.mark.parametrize("place", ["file", "memory"])
def test_a_table_read_through_the_raw_connection_can_be_returned(tmp_path, place):
    # ``pandas.read_sql(sql, conn.raw)``: like a DataFrame this has all its rows, and no hash.
    class Frame:
        columns = ["id", "name"]
        __hash__ = None

        def __init__(self, cur):
            self.rows = cur.fetchall()

        def itertuples(self, index=True, name="Pandas"):
            return iter([tuple(row) for row in self.rows])

    app = Cheema()
    app.add_database(_sqlite(tmp_path, place))

    @app.get("/frame")
    async def frame(conn=use_database()):
        return Frame(conn.raw.execute("SELECT 1, 'ann'"))

    @app.get("/csv")
    async def as_csv(conn=use_database()):
        return CSVResponse(Frame(conn.raw.execute("SELECT 1, 'ann'")))

    @app.get("/cursor")
    async def cursor(conn=use_database()):
        return conn.raw.execute("SELECT 1 AS id, 'ann' AS name")

    with TestClient(app) as client:
        for _ in range(2):
            assert client.get("/frame").json() == [{"id": 1, "name": "ann"}]
            assert client.get("/csv").text == "id,name\r\n1,ann\r\n"
            assert client.get("/cursor").json() == [{"id": 1, "name": "ann"}]


class ClosingCursor:
    """A cursor that a rollback closes, as ODBC drivers do it."""

    description = [("x",)]

    def __init__(self, conn):
        self.conn, self.turn, self.left = conn, conn.turn, list(range(1, 1501))

    def execute(self, *args):
        return self

    def fetchmany(self, size):
        if self.turn != self.conn.turn:
            raise RuntimeError("Invalid cursor state")
        rows, self.left = self.left[:size], self.left[size:]
        return [(x,) for x in rows]

    def close(self):
        pass


class ClosingConnection:
    turn = 0

    def cursor(self):
        return ClosingCursor(self)

    def rollback(self):
        self.turn += 1

    def commit(self):
        pass

    close = commit


@pytest.mark.parametrize("reply", ["a cursor", "a cursor in a generator"])
def test_a_cursor_of_the_raw_connection_stays_open_for_the_reply(reply):
    db = DBAPIDatabase(ClosingConnection, pool_size=1, acquire_timeout=0.3)
    app = Cheema()
    app.add_database(db)

    @app.get("/rows")
    async def rows(conn=use_database()):
        cur = conn.raw.cursor()
        if reply == "a cursor":
            return CSVResponse(cur)

        def read():
            while batch := cur.fetchmany(500):
                yield from batch

        return CSVResponse(read(), columns=["x"])

    with TestClient(app) as client:
        for _ in range(2):
            assert len(client.get("/rows").text.splitlines()) == 1501
        assert len(db._idle) == 1


@pytest.mark.parametrize("reply", ["a cursor", "a cursor in a generator"])
def test_an_unbuffered_mysql_cursor_can_be_a_reply(reply):
    # PyMySQL's own cursor has all rows at once, but an SSCursor fetches them as it is read.
    class Result:
        unbuffered_active = True

    class Connection(ClosingConnection):
        def __init__(self):
            self._result = Result()

        def close(self):
            closed.append(self)

    closed = []
    db = MySQLDatabase(host="nowhere", pool_size=1, acquire_timeout=0.3)
    db._connect_raw = Connection
    app = Cheema()
    app.add_database(db)

    @app.get("/rows")
    async def rows(conn=use_database()):
        cur = conn.raw.cursor()
        return NDJSONResponse(cur if reply == "a cursor" else iter(lambda: cur.fetchmany(1) or None, None))

    with TestClient(app) as client:
        assert len(client.get("/rows").text.splitlines()) == 1500
        assert db.stats.in_use == 0
        assert len(closed) == 1  # it says that there are more rows, and reading them could take long


def test_nothing_of_a_streamed_reply_stays_with_a_task_that_answers_many(tmp_path):
    app = Cheema()
    app.add_database(_sqlite(tmp_path, "file"))

    @app.get("/rows")
    async def rows(conn=use_database()):
        return conn.iterate("SELECT 1 AS x")

    async def main():
        async with AsyncTestClient(app) as client:
            for _ in range(20):
                assert (await client.get("/rows")).status_code == 200
            gc.collect()
            return sum(type(thing) is SQLiteConnection for thing in gc.get_objects())

    assert asyncio.run(main()) < 10


@pytest.mark.parametrize("place", ["memory", "file"])
def test_a_cut_off_query_spares_what_follows_an_open_cursor_of_raw(tmp_path, place):
    """SQLite's interrupt lasts until every open statement has ended, a forgotten one too."""
    app = Cheema()
    app.add_database(_sqlite(tmp_path, place))
    kept = []

    @app.get("/left")
    def left(conn: SQLiteConnection = use_database()):
        cur = conn.raw.execute(NUMBERS)
        kept.append((cur, cur.fetchone()))  # as the traceback of a failed request does
        return "ok"

    @app.get("/cut")
    async def cut(conn: SQLiteConnection = use_database()):
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(0.01):
                await conn.fetch_val(f"SELECT count(*) FROM ({NUMBERS.replace('20000', '500000')})")
        return "ok"

    @app.get("/one")
    async def one(conn: SQLiteConnection = use_database()):
        return await conn.fetch_val("SELECT 1")

    with TestClient(app) as client:
        assert [client.get(path).status_code for path in ("/left", "/cut", "/one", "/one")] == [200] * 4
    kept.clear()
