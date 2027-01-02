"""A cancelled database call (a request that timed out, a client that left) must not harm the next one."""
import asyncio
import gc
import os
import random
import socket
import sqlite3
import threading
import time

import pytest

from cheema import (
    Cheema,
    DBAPIDatabase,
    DuckDBDatabase,
    HTTPException,
    MySQLDatabase,
    PostgresDatabase,
    SQLiteDatabase,
    TestClient,
    use_database,
)
from cheema.databases import check_database

MYSQL = {"host": "127.0.0.1", "port": 33061, "user": "root", "password": "test", "database": "test"}
POSTGRES = "postgresql://test:test@127.0.0.1:5432/test"
TABLE = f"cheema_cancel_{os.getpid()}"


def run(coro):
    return asyncio.run(coro)


def reachable(port):
    try:
        socket.create_connection(("127.0.0.1", port), 0.3).close()
        return True
    except OSError:
        return False


def server(kind, **kw):
    if kind == "mysql":
        pytest.importorskip("pymysql")
        if not reachable(33061):
            pytest.skip("no MySQL server")
        return MySQLDatabase(**MYSQL, **kw)
    pytest.importorskip("asyncpg")
    if not reachable(5432):
        pytest.skip("no PostgreSQL server")
    return PostgresDatabase(POSTGRES, max_size=kw.pop("pool_size", 5), **kw)


async def until(check, limit=3.0):
    end = time.monotonic() + limit
    while not check() and time.monotonic() < end:
        await asyncio.sleep(0.01)
    assert check()


# --- SQLite ----------------------------------------------------------------------------------


def test_timed_out_bulk_insert_writes_nothing(tmp_path):
    db = SQLiteDatabase(str(tmp_path / "a.db"), pool_size=1)
    app = Cheema(request_timeout=0.1)
    app.add_database(db)

    @app.on_event("startup")
    async def schema():
        async with db.acquire() as conn:
            await conn.execute("CREATE TABLE t (n INTEGER)")

    @app.post("/bulk")
    async def bulk(conn=use_database(transaction=True)):
        await conn.executemany("INSERT INTO t VALUES (?)", ((i,) for i in range(2_000_000)))

    @app.get("/count")
    async def count(conn=use_database()):
        return await conn.fetch_val("SELECT count(*) FROM t")

    with TestClient(app) as client:
        assert client.post("/bulk").status_code == 408
        assert client.get("/count").json() == 0
        time.sleep(0.1)
        assert client.get("/count").json() == 0
        assert db.info()["in_use"] == 0 and db.info()["idle"] == 1


def test_rows_written_after_a_timeout_are_not_kept(tmp_path):
    db = SQLiteDatabase(str(tmp_path / "a.db"), pool_size=1)
    app = Cheema(request_timeout=0.05)
    app.add_database(db)

    def slowly(n):
        time.sleep(0.0005)
        return n

    @app.on_event("startup")
    async def schema():
        async with db.acquire() as conn:
            await conn.execute("CREATE TABLE t (n INTEGER)")
            conn.raw.create_function("slowly", 1, slowly)

    @app.post("/bulk")
    async def bulk(conn=use_database(transaction=True)):
        await conn.executemany("INSERT INTO t VALUES (slowly(?))", [(i,) for i in range(400)])

    @app.get("/count")
    async def count(conn=use_database()):
        return await conn.fetch_val("SELECT count(*) FROM t")

    with TestClient(app) as client:
        assert client.post("/bulk").status_code == 408
        time.sleep(0.3)  # as long as the rest would have taken
        assert client.get("/count").json() == 0


def test_begin_that_was_still_waiting_for_the_lock_is_undone(tmp_path):
    path = str(tmp_path / "a.db")

    async def main():
        db = SQLiteDatabase(path, pool_size=1, begin="BEGIN IMMEDIATE")
        await db.connect()
        async with db.acquire() as conn:
            await conn.execute("CREATE TABLE t (n INTEGER)")
        other = sqlite3.connect(path, isolation_level=None, timeout=0.2)
        other.execute("BEGIN IMMEDIATE")

        async def write():
            async with db.acquire() as conn:
                async with conn.transaction():
                    await conn.execute("INSERT INTO t VALUES (1)")

        started = time.monotonic()
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await write()
        assert time.monotonic() - started < 2  # not the 5 seconds SQLite waits for the lock
        other.execute("COMMIT")
        async with db.acquire() as conn:  # comes free once the thread is out of it
            assert not conn.in_transaction
            assert await conn.execute("INSERT INTO t VALUES (2)") == 1
        other.execute("BEGIN IMMEDIATE")  # the pool keeps no lock
        other.execute("COMMIT")
        assert other.execute("SELECT n FROM t").fetchall() == [(2,)]
        other.close()
        await db.close()

    run(main())


def test_a_caught_timeout_inside_a_transaction_never_leaves_half_of_it():
    async def main():
        db = SQLiteDatabase()
        await db.connect()
        slow = "INSERT INTO t WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 100000000) SELECT x FROM c"
        async with db.acquire() as conn:
            await conn.execute("CREATE TABLE t (n INTEGER)")
            with pytest.raises(RuntimeError, match="cancelled"):
                async with conn.transaction():
                    await conn.execute("INSERT INTO t VALUES (1)")
                    try:
                        await asyncio.wait_for(conn.execute(slow), 0.05)
                    except TimeoutError:
                        pass
                    await conn.execute("INSERT INTO t VALUES (2)")
            assert await conn.fetch_val("SELECT count(*) FROM t") == 0
            # Outside a transaction the connection simply goes on.
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(conn.execute(slow), 0.05)
            assert await conn.execute("INSERT INTO t VALUES (3)") == 1
        await db.close()

    run(main())


# --- any DB-API driver -----------------------------------------------------------------------


class BlockingDriver:
    """Opens connections whose "slow" statement blocks until ``go`` is set."""

    def __init__(self):
        self.go = threading.Event()
        self.connect_blocks = False
        self.opened = []

    def connect(self):
        conn = BlockingConnection(self)
        self.opened.append(conn)
        if self.connect_blocks:
            self.go.wait(5)
        return conn


class BlockingConnection:
    def __init__(self, driver):
        self.driver = driver
        self.busy = False
        self.log = []

    def use(self, what):
        self.log.append("OVERLAP" if self.busy else what)

    def cursor(self):
        return BlockingCursor(self)

    def commit(self):
        self.use("commit")

    def rollback(self):
        self.use("rollback")
        if self.busy:  # it would wait for the same socket
            self.driver.go.wait(5)

    def close(self):
        self.use("close")


class BlockingCursor:
    description = (("x",),)
    rowcount = 1

    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql, params=None):
        self.conn.use(sql)
        if sql == "slow":
            self.conn.busy = True
            self.conn.driver.go.wait(5)
            self.conn.busy = False

    def fetchone(self):
        return (1,)

    def close(self):
        pass


def test_connection_of_a_cancelled_call_is_closed_once_its_thread_has_ended():
    driver = BlockingDriver()

    async def main():
        db = DBAPIDatabase(driver.connect, pool_size=2)
        await db.connect()

        async def slow():
            async with db.acquire() as conn:
                async with conn.transaction():
                    await conn.execute("slow")

        started = time.monotonic()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(slow(), 0.05)
        assert time.monotonic() - started < 1  # the caller doesn't wait for the thread
        first = driver.opened[0]
        async with db.acquire() as conn:  # meanwhile others get another connection
            assert conn.raw is not first
            assert await conn.fetch_val("SELECT 1") == 1
        assert first.log == ["slow"]
        driver.go.set()
        await until(lambda: first.log[-1] == "close")
        assert first.log == ["slow", "close"]  # neither committed nor used by two threads at once
        async with asyncio.timeout(1):
            async with db.acquire(), db.acquire():  # both places in the pool are free again
                pass
        assert db.info()["in_use"] == 0 and db.info()["open"] == 2
        await db.close()

    run(main())


def test_cancelled_call_can_be_followed_by_another_on_the_same_connection():
    driver = BlockingDriver()

    async def main():
        db = DBAPIDatabase(driver.connect, pool_size=1)
        await db.connect()
        async with db.acquire() as conn:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(conn.execute("slow"), 0.05)
            asyncio.get_running_loop().call_later(0.05, driver.go.set)
            assert await conn.fetch_val("SELECT 2") == 1
        await db.close()

    run(main())
    assert driver.opened[0].log == ["slow", "rollback", "SELECT 2", "commit", "close"]


def test_a_cancelled_connect_gives_its_place_back():
    driver = BlockingDriver()

    async def main():
        db = DBAPIDatabase(driver.connect, pool_size=1, min_size=0, acquire_timeout=1)
        await db.connect()
        driver.connect_blocks = True
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                async with db.acquire():
                    pass
        driver.connect_blocks = False
        driver.go.set()
        async with db.acquire() as conn:
            assert await conn.fetch_val("SELECT 1") == 1
        await until(lambda: driver.opened[0].log == ["close"])
        assert db.info()["open"] == 1
        await db.close()

    run(main())


def test_cancelling_the_check_in_loses_no_connection(tmp_path):
    class SlowRollback(BlockingConnection):
        def rollback(self):
            time.sleep(0.05)
            self.use("rollback")

    async def cancel_after(seconds, work):
        task = asyncio.create_task(work())
        await asyncio.sleep(seconds)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def main():
        db = DBAPIDatabase(lambda: SlowRollback(BlockingDriver()), pool_size=1)
        await db.connect()

        async def work():
            async with db.acquire() as conn:
                conn._failed(ValueError())  # so it is rolled back on its way home

        for _ in range(3):
            await cancel_after(0.01, work)
            async with asyncio.timeout(1):
                async with db.acquire():
                    pass
        assert db.info()["in_use"] == 0 and db.info()["idle"] == db.info()["open"] == 1
        await db.close()

        db = SQLiteDatabase(str(tmp_path / "a.db"), pool_size=3)
        await db.connect()

        async def leaves_it_open():
            async with db.acquire() as conn:
                await conn.execute("BEGIN")
                await conn.execute("CREATE TABLE IF NOT EXISTS t (n)")

        for i in range(200):
            await cancel_after(i / 100_000, leaves_it_open)
        await until(lambda: db.info()["idle"] == 3)
        await db.close()

    run(main())


# --- threads ---------------------------------------------------------------------------------


def test_waiting_queries_take_no_thread_from_the_rest_of_the_app():
    driver = BlockingDriver()

    async def main():
        from concurrent.futures import ThreadPoolExecutor

        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
        slow, other = DBAPIDatabase(driver.connect, pool_size=3), SQLiteDatabase()
        await slow.connect()
        await other.connect()

        async def wait():
            async with slow.acquire() as conn:
                await conn.execute("slow")

        tasks = [asyncio.create_task(wait()) for _ in range(3)]
        await asyncio.sleep(0.05)
        async with asyncio.timeout(1):
            assert await asyncio.to_thread(lambda: 1) == 1  # a sync route
            async with other.acquire() as conn:
                assert await conn.fetch_val("SELECT 1") == 1
        driver.go.set()
        await asyncio.gather(*tasks)
        await slow.close()
        await other.close()

    run(main())


def test_threads_end_with_the_database():
    async def main():
        db = SQLiteDatabase(name="threads-end")
        await db.connect()
        mine = [t for t in threading.enumerate() if "threads-end" in t.name]
        assert mine and all(t.daemon for t in mine)
        await db.close()
        await until(lambda: not any(t.is_alive() for t in mine))

    run(main())


def test_silent_database_fails_its_ping_in_time():
    driver = BlockingDriver()

    async def main():
        db = DBAPIDatabase(driver.connect, pool_size=2, ping_sql="slow")
        await db.connect()
        for _ in range(3):
            started = time.monotonic()
            assert (await check_database(db, timeout=0.05))["ok"] is False
            assert time.monotonic() - started < 1
        driver.go.set()
        assert (await check_database(db, timeout=2))["ok"] is True
        await db.close()

    run(main())


def test_mysql_sign_in_has_a_limit_and_queries_have_none():
    pytest.importorskip("pymysql")
    from pymysql.err import OperationalError

    silent = socket.create_server(("127.0.0.1", 0))
    db = MySQLDatabase(host="127.0.0.1", port=silent.getsockname()[1], user="u", connect_timeout=0.1)
    started = time.monotonic()
    with pytest.raises(OperationalError):
        db._connect_raw()
    assert time.monotonic() - started < 2
    silent.close()
    if reachable(33061):
        raw = MySQLDatabase(**MYSQL, connect_timeout=1)._connect_raw()
        cur = raw.cursor()
        cur.execute("SELECT SLEEP(1.2)")
        assert cur.fetchone() == (0,)
        raw.close()


# --- real servers ----------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["sqlite", "duckdb", "mysql", "postgres"])
def test_random_timeouts_never_reach_other_requests(kind, tmp_path):
    if kind == "sqlite":
        db = SQLiteDatabase(str(tmp_path / "a.db"), pool_size=3, begin="BEGIN IMMEDIATE")
    elif kind == "duckdb":
        pytest.importorskip("duckdb")
        db = DuckDBDatabase(str(tmp_path / "a.duck"), pool_size=3)
    else:
        db = server(kind, pool_size=3)
    one, two = {"mysql": ("%s", "%s"), "postgres": ("$1", "$2")}.get(kind, ("?", "?"))
    committed, problems = set(), []

    async def main():
        await db.connect()
        async with db.acquire() as conn:
            await conn.execute(f"DROP TABLE IF EXISTS {TABLE}")
            await conn.execute(f"CREATE TABLE {TABLE} (pair INTEGER, n INTEGER)")
        numbers = iter(range(1, 1_000_000))
        end = time.monotonic() + 1.0

        async def echo(i):
            async with db.acquire() as conn:
                text = "::text" if kind == "postgres" else ""
                row = await conn.fetch_one(f"SELECT {one}{text} AS a, {two}{text} AS b", (str(i), "x" * 100_000))
                if row != {"a": str(i), "b": "x" * 100_000}:
                    problems.append("another request's row")

        async def pair(i):
            async with db.acquire() as conn:
                async with conn.transaction():
                    await conn.execute(f"INSERT INTO {TABLE} VALUES ({one}, {two})", (i, 1))
                    await conn.execute(f"INSERT INTO {TABLE} VALUES ({one}, {two})", (i, 2))
            committed.add(i)

        async def first_row(i):
            async with db.acquire() as conn:
                async for _ in conn.iterate(f"SELECT n FROM {TABLE}", batch_size=5):
                    break

        async def client():
            while time.monotonic() < end:
                i, work = next(numbers), random.choice((echo, pair, first_row))
                hurried = random.random() < 0.5
                try:
                    async with asyncio.timeout(random.uniform(0, 0.01) if hurried else 10):
                        await work(i)
                except Exception as exc:
                    if not (hurried and isinstance(exc, TimeoutError)):
                        problems.append(f"{work.__name__}: {exc!r}")

        await asyncio.gather(*(client() for _ in range(8)))
        async with asyncio.timeout(5):  # every connection came back
            async with db.acquire() as conn, db.acquire(), db.acquire():
                rows = await conn.fetch_all(f"SELECT pair, count(*) AS n FROM {TABLE} GROUP BY pair")
        async with db.acquire() as conn:
            await conn.execute(f"DROP TABLE {TABLE}")
        assert db.info()["in_use"] == 0
        await db.close()
        return {row["pair"]: row["n"] for row in rows}

    written = run(main())
    assert problems == []
    assert set(written.values()) <= {2}  # a transaction is there whole or not at all
    assert committed <= set(written)


@pytest.mark.parametrize("kind", ["mysql", "postgres"])
def test_timed_out_query_costs_other_requests_nothing(kind):
    db = server(kind, pool_size=1)
    app = Cheema(request_timeout=0.1)
    app.add_database(db)
    sleep = {"mysql": "SELECT SLEEP(0.4)", "postgres": "SELECT pg_sleep(0.4)"}[kind]

    @app.get("/slow")
    async def slow(conn=use_database(transaction=True)):
        return await conn.fetch_all(sleep)

    @app.get("/fast/{n}")
    async def fast(n: int, conn=use_database()):
        return await conn.fetch_val(f"SELECT {n}")

    with TestClient(app) as client:
        for n in range(3):
            assert client.get("/slow").status_code == 408
            assert client.get(f"/fast/{n}").json() == n


def test_duckdb_in_memory_survives_cancelled_and_failed_queries():
    pytest.importorskip("duckdb")
    db = DuckDBDatabase()
    app = Cheema(request_timeout=0.2)
    app.add_database(db)

    @app.on_event("startup")
    async def schema():
        async with db.acquire() as conn:
            await conn.execute("CREATE TABLE t (n INTEGER PRIMARY KEY)")
            await conn.execute("INSERT INTO t VALUES (1)")

    @app.get("/rows")
    async def rows(q: str, conn=use_database()):
        return await conn.fetch_val(q)

    @app.post("/fails")
    async def fails(conn=use_database(transaction=True)):
        await conn.execute("INSERT INTO t VALUES (2)")
        raise HTTPException(409, "no")

    with TestClient(app) as client:
        good = "/rows?q=SELECT count(*) FROM t"
        assert client.get(good).json() == 1
        assert client.get("/rows?q=SELECT CAST('x' AS INTEGER)").status_code == 500
        assert client.get(good).json() == 1
        assert client.get("/rows?q=SELECT count(*) FROM range(100000000000)").status_code == 408
        assert client.get(good).json() == 1
        assert client.post("/fails").status_code == 409
        assert client.get(good).json() == 1


def test_threads_end_with_a_database_that_was_never_closed():
    async def main():
        db = SQLiteDatabase(name="never-closed")
        await db.connect()
        async with db.acquire() as conn:
            await conn.fetch_val("SELECT 1")
            raw = conn.raw
        raw.close()

    run(main())
    gc.collect()
    deadline = time.monotonic() + 2
    while any("never-closed" in t.name for t in threading.enumerate()) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not any("never-closed" in t.name for t in threading.enumerate())
