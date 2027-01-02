"""Connections per request: streams, background tasks, transactions, sharing, iterate() and settings."""
import asyncio
import logging
import os
import sqlite3
import sys
import types
from typing import Annotated, Any

import pytest
from test_v153_database_cancel import run, server

from cheema import (
    AsyncTestClient,
    BackgroundTasks,
    Cheema,
    CosmosDatabase,
    DatabricksSQLDatabase,
    DBAPIDatabase,
    Depends,
    DuckDBDatabase,
    HTTPException,
    MongoDatabase,
    MySQLDatabase,
    RedisDatabase,
    Request,
    SnowflakeDatabase,
    SQLiteDatabase,
    StreamingResponse,
    TestClient,
    WebSocket,
    use_database,
)

TABLE = f"cheema_conn_{os.getpid()}"
KINDS = ["sqlite", "memory", "duckdb", "mysql", "postgres"]


def make(kind, tmp_path, **kw):
    if kind == "sqlite":
        return SQLiteDatabase(str(tmp_path / "a.db"), **kw)
    if kind == "memory":
        return SQLiteDatabase()
    if kind == "duckdb":
        pytest.importorskip("duckdb")
        return DuckDBDatabase()
    return server(kind, **kw)


def app_with(db, **kw):
    """An app with a table of 1200 rows, 0 to 1199."""
    app = Cheema(**kw)
    app.add_database(db)

    @app.on_event("startup")
    async def schema():
        mark = {"mysql": "%s", "postgres": "$1"}.get(db.kind, "?")
        async with db.acquire() as conn:
            await conn.execute(f"DROP TABLE IF EXISTS {TABLE}")
            await conn.execute(f"CREATE TABLE {TABLE} (n INTEGER)")
            async with conn.transaction():
                await conn.executemany(f"INSERT INTO {TABLE} VALUES ({mark})", [(i,) for i in range(1200)])

    @app.get("/count/{n}")
    async def count(n: str, conn=use_database()):
        return await conn.fetch_val(f"SELECT count(*) FROM {TABLE} WHERE n = {int(n)}")

    return app


# --- after the handler has returned ------------------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
def test_streams_and_background_tasks_keep_working(kind, tmp_path):
    db = make(kind, tmp_path)
    app = app_with(db)
    Conn = Annotated[object, use_database()]
    rows = f"SELECT n FROM {TABLE} WHERE n >= 0 ORDER BY n"

    @app.get("/inside")
    async def inside(conn: Conn):
        async def lines():
            async for row in conn.iterate(rows, batch_size=100):
                if row["n"] % 400 == 0:  # a query inside the loop shares its connection
                    yield f"{row['n'] + await conn.fetch_val('SELECT 1')} ".encode()

        return StreamingResponse(lines())

    @app.get("/begun")
    async def begun(conn: Conn):
        source = conn.iterate(rows, batch_size=100)
        first = await anext(source)

        async def lines():
            yield str(first["n"] + len([row async for row in source])).encode()

        return StreamingResponse(lines())

    @app.get("/returned")
    async def returned(conn: Conn):
        return conn.iterate(f"SELECT n FROM {TABLE} WHERE n IN (1, 2) ORDER BY n")

    @app.post("/later")
    async def later(conn: Conn, tasks: BackgroundTasks):
        async def work():
            await conn.execute(f"INSERT INTO {TABLE} VALUES (-1)")
            async with conn.transaction():
                await conn.execute(f"INSERT INTO {TABLE} VALUES (-1)")

        tasks.add_task(work)
        return {}

    with TestClient(app) as client:
        assert client.get("/inside").text == "1 401 801 "
        assert client.get("/begun").text == "1199"
        assert client.get("/returned").text == '{"n":1}\n{"n":2}\n'
        assert client.post("/later").status_code == 200
        assert client.get("/count/-1").json() == 2
        assert db.info()["in_use"] == 0


def test_a_stream_never_sees_another_requests_transaction():
    db = SQLiteDatabase()

    async def main():
        await db.connect()
        async with db.acquire() as conn:
            await conn.execute("CREATE TABLE t (n INTEGER)")
        async with db.acquire() as busy:
            async with busy.transaction():
                await busy.execute("INSERT INTO t VALUES (1)")
                late = asyncio.create_task(conn.execute("INSERT INTO t VALUES (2)"))
                await asyncio.sleep(0.02)
                assert not late.done()  # waits for a connection of its own
                with pytest.raises(ValueError):
                    async with busy.transaction():
                        raise ValueError
        assert await late == 1
        assert await conn.fetch_val("SELECT count(*) FROM t") == 2
        await db.close()

    run(main())


def test_a_transaction_open_when_the_connection_goes_back_is_an_error_not_a_surprise():
    async def main():
        db = SQLiteDatabase()
        await db.connect()
        begun, go = asyncio.Event(), asyncio.Event()

        async def stray(conn):
            async with conn.transaction():
                await conn.execute("INSERT INTO t VALUES (1)")
                begun.set()
                await go.wait()
                await conn.execute("INSERT INTO t VALUES (2)")

        async with db.acquire() as conn:
            await conn.execute("CREATE TABLE t (n INTEGER)")
            task = asyncio.create_task(stray(conn))
            await begun.wait()
        go.set()
        with pytest.raises(RuntimeError, match="went back to the pool"):
            await task
        assert await conn.fetch_val("SELECT count(*) FROM t") == 0
        await db.close()

    run(main())


def test_reply_cancelled_before_it_starts_gives_the_connection_back():
    db = SQLiteDatabase()
    app = app_with(db)

    @app.get("/begun")
    async def begun(conn=use_database()):
        source = conn.iterate(f"SELECT n FROM {TABLE}", batch_size=10)
        await anext(source)
        return source

    async def hold(req, call_next):
        resp = await call_next()
        if req.path == "/begun":
            started.set()
            await asyncio.sleep(5)
        return resp

    app.use(hold)
    started = asyncio.Event()

    async def main():
        await app._run_startup()
        scope = {"type": "http", "method": "GET", "path": "/begun", "headers": [], "query_string": b""}

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            pass

        task = asyncio.create_task(app(scope, receive, send))
        await started.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        async with asyncio.timeout(1):
            async with db.acquire():
                pass
        await app._run_shutdown()

    run(main())


# --- one connection per request ----------------------------------------------------------------


def test_each_use_written_out_has_a_connection_and_a_transaction_of_its_own(tmp_path):
    app = app_with(SQLiteDatabase(str(tmp_path / "a.db")))
    Conn = Annotated[Any, use_database()]

    async def note(log: Any = use_database()):
        await log.execute(f"INSERT INTO {TABLE} VALUES (-5)")  # must outlive the handler's rollback

    async def user(conn: Conn):
        return conn

    @app.post("/work")
    async def work(conn: Conn, same=Depends(user), _noted=Depends(note)):
        assert same is conn  # one alias is one connection
        async with conn.transaction():
            await conn.execute(f"INSERT INTO {TABLE} VALUES (-4)")
            raise HTTPException(409, "no")

    with TestClient(app) as client:
        assert client.post("/work").status_code == 409
        assert (client.get("/count/-5").json(), client.get("/count/-4").json()) == (1, 0)


def test_overriding_one_use_leaves_the_others_alone():
    app = app_with(SQLiteDatabase())
    Mine = use_database()
    app.dependency_overrides[Mine.call] = lambda: "stand-in"

    @app.get("/mine")
    async def mine(conn=Mine):
        return conn

    with TestClient(app) as client:
        assert client.get("/mine").text == "stand-in"
        assert client.get("/count/1").json() == 1


def test_plain_and_transactional_uses_stay_apart(tmp_path):
    app = app_with(SQLiteDatabase(str(tmp_path / "a.db")))

    @app.post("/audit")
    async def audit(log=use_database(), conn=use_database(transaction=True)):
        assert log is not conn
        await log.execute(f"INSERT INTO {TABLE} VALUES (-6)")
        raise HTTPException(403, "no")

    with TestClient(app) as client:
        assert client.post("/audit").status_code == 403
        assert client.get("/count/-6").json() == 1


def test_a_failure_the_scope_tells_of_rolls_back():
    # A dependency that refuses the request: the app notes the error before it closes the others.
    app = app_with(SQLiteDatabase())

    async def writes(conn=use_database(transaction=True)):
        await conn.execute(f"INSERT INTO {TABLE} VALUES (-7)")

    async def refuses(req: Request):
        req.scope["cheema.handler_error"] = error = HTTPException(403, "no")
        raise error

    @app.post("/refused")
    async def refused(_w=Depends(writes), _r=Depends(refuses)):
        return {}

    with TestClient(app) as client:
        assert client.post("/refused").status_code == 403
        assert client.get("/count/-7").json() == 0


def test_websocket_routes_get_a_connection():
    app = app_with(SQLiteDatabase())

    @app.websocket("/ws")
    async def ws(socket: WebSocket, conn=use_database()):
        await socket.accept()
        await socket.send_text(str(await conn.fetch_val(f"SELECT count(*) FROM {TABLE}")))

    async def main():
        async with AsyncTestClient(app) as client:
            socket = await client.websocket_connect("/ws")
            assert await socket.receive_text() == "1200"

    run(main())


@pytest.mark.parametrize("kind", ["sqlite", "mysql", "postgres", "duckdb"])
def test_queries_at_once_on_one_connection(kind, tmp_path):
    db = make(kind, tmp_path)

    async def main():
        await db.connect()
        async with db.acquire() as conn:
            for _ in range(5):
                assert await asyncio.gather(*(conn.fetch_val(f"SELECT {i}") for i in range(5))) == list(range(5))
        await db.close()

    run(main())


# --- transactions ------------------------------------------------------------------------------


def test_failed_commit_ends_the_transaction():
    async def main():
        db = SQLiteDatabase()
        await db.connect()
        async with db.acquire() as conn:
            await conn.executescript("CREATE TABLE p (id INTEGER PRIMARY KEY); CREATE TABLE k (p REFERENCES p(id) DEFERRABLE INITIALLY DEFERRED); CREATE TABLE log (m)")
            with pytest.raises(sqlite3.IntegrityError):
                async with conn.transaction():
                    await conn.execute("INSERT INTO k VALUES (9)")
            assert not conn.in_transaction
            await conn.execute("INSERT INTO log VALUES ('failed')")
            async with conn.transaction():
                await conn.execute("INSERT INTO log VALUES ('again')")
        async with db.acquire() as conn:
            assert await conn.fetch_val("SELECT count(*) FROM log") == 2
        await db.close()

    run(main())


def test_failed_begin_and_rollback_by_sqlite_itself(tmp_path):
    async def main():
        db = SQLiteDatabase(str(tmp_path / "a.db"), pool_size=2, begin="BEGIN IMMEDIATE", timeout=0.05)
        await db.connect()
        statements = []
        async with db.acquire() as one, db.acquire() as two:
            await one.execute("CREATE TABLE t (n PRIMARY KEY)")
            async with one.transaction():
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    async with two.transaction():
                        pass
            db.on_query(lambda name, sql, ms, error: statements.append(sql))
            async with two.transaction():
                await two.execute("INSERT INTO t VALUES (1)")
            assert statements[0] == "BEGIN IMMEDIATE"
            with pytest.raises(sqlite3.IntegrityError):
                async with one.transaction():
                    await one.execute("INSERT OR ROLLBACK INTO t VALUES (1)")
        await db.close()

    run(main())


def test_open_transactions_are_rolled_back_before_reuse(tmp_path):
    path = str(tmp_path / "a.db")

    async def main():
        plain = DBAPIDatabase(lambda: sqlite3.connect(path, check_same_thread=False), pool_size=1)
        auto = DBAPIDatabase(lambda: sqlite3.connect(path, check_same_thread=False, isolation_level=None), pool_size=1, autocommits=True)
        await plain.connect()
        async with plain.acquire() as conn:
            await conn.execute("CREATE TABLE t (n)")
        async with plain.acquire() as conn:
            conn.raw.execute("INSERT INTO t VALUES (1)")  # and no commit
        async with plain.acquire() as conn:
            assert await conn.fetch_val("SELECT count(*) FROM t") == 0
        await plain.close()
        await auto.connect()
        async with auto.acquire() as conn:
            await conn.execute("BEGIN")
            await conn.execute("INSERT INTO t VALUES (1)")
        async with auto.acquire() as conn:
            assert not conn.raw.in_transaction
            assert await conn.fetch_val("SELECT count(*) FROM t") == 0
        await auto.close()

    run(main())


@pytest.mark.parametrize("source", ["mysql", "sqlite3"])
def test_transactions_work_on_a_driver_in_autocommit_mode(source, tmp_path):
    if source == "mysql":
        db = server("mysql", autocommit=True)
    elif sys.version_info < (3, 12):
        pytest.skip("sqlite3 has no autocommit setting yet")
    else:
        db = DBAPIDatabase(lambda: sqlite3.connect(str(tmp_path / "a.db"), check_same_thread=False, autocommit=True))

    async def main():
        await db.connect()
        async with db.acquire() as conn:
            await conn.execute(f"DROP TABLE IF EXISTS {TABLE}")
            await conn.execute(f"CREATE TABLE {TABLE} (n INTEGER)")
            with pytest.raises(KeyError):
                async with conn.transaction():
                    await conn.execute(f"INSERT INTO {TABLE} VALUES (1)")
                    raise KeyError
            async with conn.transaction():
                await conn.execute(f"INSERT INTO {TABLE} VALUES (2)")
            if source == "sqlite3":
                assert conn.raw.autocommit is True  # as it was opened
        async with db.acquire() as conn:
            assert await conn.fetch_all(f"SELECT n FROM {TABLE}") == [{"n": 2}]
            await conn.execute(f"DROP TABLE {TABLE}")
        await db.close()

    run(main())


def test_snowflake_without_autocommit_commits_as_mysql_does():
    assert SnowflakeDatabase(account="a").autocommits is True
    assert SnowflakeDatabase(account="a", autocommit=False).autocommits is False


def test_duckdb_transactions_temporary_tables_and_settings():
    pytest.importorskip("duckdb")

    async def main():
        db = DuckDBDatabase()
        await db.connect()
        async with db.acquire() as conn:
            await conn.execute("CREATE TABLE t (n INTEGER)")
            conn.raw.execute("CREATE TEMP TABLE mine AS SELECT 5 AS a")
        for _ in range(2):  # the next request may use the same name
            async with db.acquire() as conn:
                await conn.execute("CREATE TEMP TABLE work AS SELECT 1 AS a")
                assert await conn.fetch_val("SELECT a FROM work") == 1
                assert [row async for row in conn.iterate("SELECT a FROM work")] == [{"a": 1}]
        async with db.acquire() as conn:
            assert conn.raw.execute("SELECT a FROM mine").fetchall() == [(5,)]
            await conn.execute("SET VARIABLE x = 3")
            assert await conn.fetch_val("SELECT getvariable('x')") == 3
            async with conn.transaction():
                await conn.executemany("INSERT INTO t VALUES (?)", [(1,), (2,), (3,)])
                seen = 0
                async for row in conn.iterate("SELECT n FROM t ORDER BY n", batch_size=1):
                    seen += 1
                    await conn.execute("UPDATE t SET n = n + 10 WHERE n = ?", (row["n"],))
                assert seen == 3
            await conn.execute("BEGIN")
            await conn.execute("DELETE FROM t")
        async with db.acquire() as conn:
            assert await conn.fetch_val("SELECT sum(n) FROM t") == 36
        await db.close()

    run(main())


# --- iterate() ---------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
def test_writes_after_leaving_a_loop_early_are_kept(kind, tmp_path):
    db = make(kind, tmp_path)
    app = app_with(db)

    @app.post("/break")
    async def leave(conn=use_database()):
        async for _ in conn.iterate(f"SELECT n FROM {TABLE}", batch_size=10):
            break
        return await conn.execute(f"INSERT INTO {TABLE} VALUES (-8)")

    @app.post("/inside")
    async def inside(conn=use_database(transaction=True)):
        async for row in conn.iterate(f"SELECT n FROM {TABLE} WHERE n >= 0", batch_size=10):
            await conn.execute(f"INSERT INTO {TABLE} VALUES (-9)")
            if row["n"] == 3:
                break
        async with conn.transaction():
            await conn.execute(f"INSERT INTO {TABLE} VALUES (-9)")
        return {}

    @app.post("/raise")
    async def fails(conn=use_database()):
        async for _ in conn.iterate(f"SELECT n FROM {TABLE}", batch_size=10):
            await conn.execute(f"INSERT INTO {TABLE} VALUES (-10)")
            raise HTTPException(409, "no")

    with TestClient(app) as client:
        assert client.post("/break").status_code == 200
        assert client.get("/count/-8").json() == 1
        assert client.post("/inside").status_code == 200
        assert client.get("/count/-9").json() == 5
        assert client.post("/raise").status_code == 409
        assert client.get("/count/-10").json() == 1


def test_postgres_commit_that_fails_after_a_loop_is_raised():
    async def main():
        db = server("postgres")
        await db.connect()
        async with db.acquire() as conn:
            await conn.execute("DROP TABLE IF EXISTS cheema_unique")
            await conn.execute("CREATE TABLE cheema_unique (n INTEGER UNIQUE DEFERRABLE INITIALLY DEFERRED)")
            with pytest.raises(Exception, match="duplicate key"):
                async for _ in conn.iterate("SELECT generate_series(1, 2)"):
                    await conn.execute("INSERT INTO cheema_unique VALUES (1)")
            assert await conn.fetch_val("SELECT count(*) FROM cheema_unique") == 0
            await conn.execute("DROP TABLE cheema_unique")
        await db.close()

    run(main())


def test_iterate_is_counted_as_it_went():
    async def main():
        db = SQLiteDatabase(slow_query_ms=100)
        await db.connect()
        seen = []
        db.on_query(lambda name, sql, ms, error: seen.append((ms, error)))
        async with db.acquire() as conn:
            with pytest.raises(sqlite3.OperationalError):
                async for _ in conn.iterate("SELECT x FROM nowhere"):
                    pass
            assert db.stats.errors == 1 and isinstance(seen[-1][1], sqlite3.OperationalError)
            async for _ in conn.iterate("SELECT 1"):
                await asyncio.sleep(0.12)  # a slow reader is no slow query
            assert seen[-1][0] < 100
            rows = conn.iterate("SELECT 1 UNION SELECT 2")
            await anext(rows)
            await rows.aclose()
            assert db.stats.errors == 1 and len(seen) == 3
        await db.close()

    run(main())


def test_postgres_counts_waits_and_shuts_down_with_a_connection_in_use(monkeypatch, caplog):
    db = server("postgres", pool_size=1)
    monkeypatch.setattr("cheema.databases.extras.CLOSE_TIMEOUT", 0.1)

    async def main():
        await db.connect()

        async def use():
            async with db.acquire() as conn:
                await conn.fetch_val("SELECT pg_sleep(0.02)")

        await asyncio.gather(use(), use())
        assert db.info()["waits"] == 1

        async def listener():
            async with db.acquire():
                await asyncio.sleep(60)

        task = asyncio.create_task(listener())
        await asyncio.sleep(0.02)
        async with asyncio.timeout(3):
            await db.close()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    with caplog.at_level(logging.WARNING, logger="cheema.db"):
        run(main())
    assert any("still in use" in r.getMessage() for r in caplog.records)


# --- settings, warnings and errors -------------------------------------------------------------


def test_sqlite_timeout_and_private_databases(tmp_path):
    async def busy(**kw):
        db = SQLiteDatabase(str(tmp_path / "a.db"), **kw)
        await db.connect()
        async with db.acquire() as conn:
            value = await conn.fetch_val("PRAGMA busy_timeout")
        await db.close()
        return value

    assert run(busy()) == 5000
    assert run(busy(timeout=30)) == 30000
    assert run(busy(timeout=30, pragmas={"busy_timeout": 7})) == 7
    for path in (":memory:", "file::memory:", "", "file:x?mode=memory"):
        assert SQLiteDatabase(path).pool_size == 1
    assert SQLiteDatabase("file::memory:?cache=shared").pool_size == 5  # one database for all


def test_a_used_up_pool_says_so_in_the_log(caplog):
    async def main():
        for db in (SQLiteDatabase(acquire_timeout=0.02), DBAPIDatabase(lambda: sqlite3.connect(":memory:", check_same_thread=False), pool_size=1, acquire_timeout=0.02)):
            await db.connect()
            async with db.acquire():
                with pytest.raises(TimeoutError, match="no free connection"):
                    async with db.acquire():
                        pass
            await db.close()

    with caplog.at_level(logging.WARNING, logger="cheema.db"):
        run(main())
    assert [getattr(r, "event", None) for r in caplog.records] == ["db.pool_exhausted"] * 2


def test_second_database_or_migrations_folder_is_warned_about(tmp_path, caplog):
    app = Cheema()
    with caplog.at_level(logging.WARNING, logger="cheema.events"):
        first = app.add_database(SQLiteDatabase())
        app.add_database(first)
        app.add_database(SQLiteDatabase(name="other"))
        app.add_migrations(str(tmp_path))
        assert caplog.records == []
        app.add_database(SQLiteDatabase())
        app.add_migrations(str(tmp_path))
    assert [r.event for r in caplog.records] == ["db.replaced", "migrations.replaced"]


@pytest.mark.parametrize("db", [RedisDatabase(), MongoDatabase(database="x")], ids=["redis", "mongodb"])
def test_transaction_on_a_client_without_them_is_a_clear_error(db, caplog):
    async def nothing():
        return None

    db._open = db._shutdown = nothing
    app = Cheema()
    app.add_database(db)

    @app.get("/")
    async def route(conn=use_database(db.name, transaction=True)):
        return {}

    with TestClient(app) as client, caplog.at_level(logging.ERROR):
        assert client.get("/").status_code == 500
    assert "leave transaction out" in caplog.text


def test_mysql_url_options(caplog):
    with caplog.at_level(logging.WARNING, logger="cheema.db"):
        db = MySQLDatabase("mysql://u:p@h/db?ssl_ca=/ca.pem&connect_timeout=3&ssl_verify_cert=true&charset=utf8mb4", connect_timeout=4)
        assert caplog.records == []
        assert db.connect_kwargs == {"charset": "utf8mb4", "host": "h", "user": "u", "password": "p", "database": "db", "ssl_ca": "/ca.pem", "connect_timeout": 4, "ssl_verify_cert": True}
        other = MySQLDatabase("mysql://h/db?sslmode=require&charset=latin1&read_timeout=soon")
    assert other.connect_kwargs == {"charset": "utf8mb4", "host": "h", "database": "db"}
    assert "sslmode, charset, read_timeout" in caplog.text


@pytest.mark.parametrize("error", ["subclass", "session"])
def test_databricks_session_that_ended_is_replaced(error, monkeypatch):
    class DatabaseError(Exception):
        pass

    class OperationalError(DatabaseError):
        pass

    class RequestError(OperationalError):
        pass

    gone = RequestError("closed") if error == "subclass" else DatabaseError("Invalid SessionHandle: SessionHandle [x]")
    opened = []

    class Connection:
        dead = False

        def cursor(self):
            return Cursor(self)

        def close(self):
            pass

    class Cursor:
        description = (("x",),)

        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, params=None):
            if self.conn.dead:
                raise gone

        def fetchone(self):
            return (1,)

        def close(self):
            pass

    sql = types.ModuleType("databricks.sql")
    sql.connect = lambda **kw: opened.append(Connection()) or opened[-1]
    package = types.ModuleType("databricks")
    package.__path__ = []
    package.sql = sql
    monkeypatch.setitem(sys.modules, "databricks", package)
    monkeypatch.setitem(sys.modules, "databricks.sql", sql)

    async def main():
        db = DatabricksSQLDatabase("h", "/p", "t")
        await db.connect()
        assert await db.ping()
        opened[0].dead = True
        assert not await db.ping()
        assert await db.ping()
        await db.close()

    run(main())


def test_cosmos_client_is_set_up_on_first_use(monkeypatch):
    log = []

    class Client:
        up = False

        def __init__(self, *args, **kw):
            pass

        async def __aenter__(self):
            log.append("set up")
            if not Client.up:
                raise ConnectionError
            return self

        def get_database_client(self, name):
            return name

        async def close(self):
            log.append("close")

    module = types.ModuleType("azure.cosmos.aio")
    module.CosmosClient = Client
    for name in ("azure", "azure.cosmos"):
        package = types.ModuleType(name)
        package.__path__ = []
        monkeypatch.setitem(sys.modules, name, package)
    monkeypatch.setitem(sys.modules, "azure.cosmos.aio", module)

    async def main():
        db = CosmosDatabase("https://x", "key", "shop")
        await db.connect()
        assert log == []  # the app starts without the server
        async with db.acquire() as conn:
            assert conn == "shop"
        Client.up = True
        for _ in range(2):
            async with db.acquire():
                pass
        await db.close()

    run(main())
    assert log == ["set up", "set up", "close"]


@pytest.mark.parametrize("kind", ["sqlite", "duckdb"])
def test_requests_with_two_connections_do_not_wait_for_each_other(tmp_path, kind):
    """One alias that reads and one with ``transaction=True``, as in the docs, on a full pool."""
    if kind == "duckdb":
        pytest.importorskip("duckdb")
    make = SQLiteDatabase if kind == "sqlite" else DuckDBDatabase
    db = make(str(tmp_path / "a.db"), pool_size=2, acquire_timeout=2)
    app = Cheema()
    app.add_database(db)
    together = []

    async def user(conn=use_database()):
        together.append(1)
        while len(together) < 2:
            await asyncio.sleep(0)
        return await conn.fetch_val("SELECT 7")

    @app.get("/")
    async def handler(user=Depends(user), conn=use_database(transaction=True)):
        return user + await conn.fetch_val("SELECT 1")

    async def main():
        async with AsyncTestClient(app) as client:
            replies = await asyncio.gather(*(client.get("/") for _ in range(8)))
            return [r.json() for r in replies], db.info()

    replies, info = asyncio.run(main())
    assert replies == [8] * 8
    assert info["in_use"] == 0 and info["idle"] <= 2


def test_a_request_gives_up_when_all_wait_for_a_second_connection(caplog):
    """A server's pool has its size, so one of them has to, or nobody gets a connection until the timeout."""
    db = DBAPIDatabase(lambda: sqlite3.connect(":memory:", check_same_thread=False), pool_size=2)
    app = Cheema()
    app.add_database(db)
    together = []

    async def user(conn=use_database()):
        together.append(1)
        while len(together) < 2:
            await asyncio.sleep(0)
        return 7

    @app.get("/")
    async def handler(user=Depends(user), conn=use_database(transaction=True)):
        return user + await conn.fetch_val("SELECT 1")

    @app.get("/one")
    async def one(conn=use_database()):
        return await conn.fetch_val("SELECT 1")

    async def main():
        async with AsyncTestClient(app) as client:
            async with asyncio.timeout(3):
                first = await asyncio.gather(client.get("/"), client.get("/"))
                return sorted(r.status_code for r in first), (await client.get("/")).json(), (await client.get("/one")).json()

    assert asyncio.run(main()) == ([200, 408], 8, 1)
    assert "share one use_database() alias" in caplog.text
    assert db.info()["in_use"] == 0
