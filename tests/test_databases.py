import asyncio
import logging
import sys
import types
from typing import Annotated

import pytest

from cheema import (
    Cheema,
    Database,
    HTTPException,
    MongoDatabase,
    PostgresDatabase,
    RedisDatabase,
    SQLiteConnection,
    SQLiteDatabase,
    TestClient,
    use_database,
)
from cheema.databases import check_database
from cheema.integrations.sqlalchemy import is_async_url, register_sqlalchemy

SCHEMA = "CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL UNIQUE);"


def run(coro):
    return asyncio.run(coro)


def notes_app(db=None, **kwargs):
    app = Cheema()
    db = db or SQLiteDatabase()
    app.add_database(db, **kwargs)
    Conn = Annotated[SQLiteConnection, use_database()]
    Tx = Annotated[SQLiteConnection, use_database(transaction=True)]

    @app.on_event("startup")
    async def schema():
        async with db.acquire() as conn:
            await conn.executescript(SCHEMA)

    @app.get("/notes")
    async def list_notes(conn: Conn):
        return await conn.fetch_all("SELECT id, body FROM notes ORDER BY id")

    @app.post("/notes")
    async def add_note(conn: Tx, body: str, fail: int = 0):
        await conn.execute("INSERT INTO notes (body) VALUES (?)", (body,))
        if fail:
            raise HTTPException(409, "rolled back")
        return {"count": await conn.fetch_val("SELECT count(*) FROM notes")}

    @app.post("/notes/plain")
    async def add_plain(conn: Conn, body: str, fail: int = 0):
        await conn.execute("INSERT INTO notes (body) VALUES (?)", (body,))
        if fail:
            raise HTTPException(409, "kept")
        return {"ok": True}

    return app, db


# --- SQLite ---------------------------------------------------------------------------------


def test_sqlite_lifecycle_and_per_request_connections():
    app, db = notes_app()
    assert isinstance(db, Database)
    assert not db.connected
    with TestClient(app) as client:
        assert db.connected
        assert client.post("/notes?body=first").json() == {"count": 1}
        assert client.post("/notes?body=second").json() == {"count": 2}
        assert client.get("/notes").json() == [{"id": 1, "body": "first"}, {"id": 2, "body": "second"}]
        assert app.databases == {"main": db}
        assert db.stats.in_use == 0 and db.stats.acquired >= 4
    assert not db.connected


def test_transaction_dependency_commits_or_rolls_back():
    app, db = notes_app()
    with TestClient(app) as client:
        assert client.post("/notes?body=a&fail=1").status_code == 409
        assert client.get("/notes").json() == []  # rolled back
        assert client.post("/notes?body=a").status_code == 200
        # A database error inside the handler also rolls back.
        assert client.post("/notes?body=a").status_code == 500
        assert len(client.get("/notes").json()) == 1
        # Without transaction=True each statement commits on its own.
        assert client.post("/notes/plain?body=b&fail=1").status_code == 409
        assert [n["body"] for n in client.get("/notes").json()] == ["a", "b"]


def test_connection_helpers():
    async def main():
        db = SQLiteDatabase()
        await db.connect()
        try:
            async with db.acquire() as conn:
                await conn.executescript(SCHEMA)
                new_id = await conn.execute_returning_id("INSERT INTO notes (body) VALUES (:body)", {"body": "x"})
                assert new_id == 1
                assert await conn.executemany("INSERT INTO notes (body) VALUES (?)", [("y",), ("z",)]) == 2
                assert await conn.execute("UPDATE notes SET body = body || '!'") == 3
                assert await conn.fetch_one("SELECT body FROM notes WHERE id = ?", (1,)) == {"body": "x!"}
                assert await conn.fetch_one("SELECT body FROM notes WHERE id = ?", (99,)) is None
                assert await conn.fetch_val("SELECT body FROM notes WHERE id = 99", default="none") == "none"
                rows = [row async for row in conn.iterate("SELECT id FROM notes ORDER BY id", batch_size=2)]
                assert rows == [{"id": 1}, {"id": 2}, {"id": 3}]
                assert db.stats.queries >= 7 and db.stats.errors == 0
                with pytest.raises(Exception):
                    await conn.fetch_all("SELECT * FROM missing")
                assert db.stats.errors == 1
        finally:
            await db.close()
        info = db.info()
        assert info["backend"] == "sqlite" and info["connected"] is False and info["avg_ms"] >= 0

    run(main())


def test_nested_transactions_use_savepoints():
    async def main():
        db = SQLiteDatabase()
        await db.connect()
        async with db.acquire() as conn:
            await conn.executescript(SCHEMA)
            async with conn.transaction():
                await conn.execute("INSERT INTO notes (body) VALUES ('outer')")
                with pytest.raises(ValueError):
                    async with conn.transaction():
                        await conn.execute("INSERT INTO notes (body) VALUES ('inner')")
                        raise ValueError("undo inner")
                assert conn.in_transaction
            assert not conn.in_transaction
            assert [r["body"] for r in await conn.fetch_all("SELECT body FROM notes")] == ["outer"]
            # A transaction left open is rolled back when the connection goes back to the pool.
            await conn.execute("BEGIN")
            await conn.execute("INSERT INTO notes (body) VALUES ('dangling')")
        async with db.acquire() as conn:
            assert not conn.in_transaction
            assert await conn.fetch_val("SELECT count(*) FROM notes") == 1
        await db.close()

    run(main())


def test_file_database_pool_waits_and_times_out(tmp_path):
    async def main():
        db = SQLiteDatabase(str(tmp_path / "app.db"), pool_size=2, acquire_timeout=0.05, begin="begin immediate")
        await db.connect()
        assert db.info()["pool_size"] == 2 and db.info()["idle"] == 2
        async with db.acquire() as one:
            assert (await one.fetch_val("PRAGMA journal_mode")) == "wal"
            assert (await one.fetch_val("PRAGMA foreign_keys")) == 1
            async with db.acquire():
                with pytest.raises(TimeoutError):
                    async with db.acquire():
                        pass
        assert db.stats.waits == 1
        assert await db.ping() is True
        await db.close()
        assert await db.ping() is False

    run(main())


def test_sqlite_validation_and_errors():
    with pytest.raises(ValueError):
        SQLiteDatabase(pool_size=0)
    with pytest.raises(ValueError):
        SQLiteDatabase(begin="BEGIN; DROP TABLE x")
    assert SQLiteDatabase(":memory:", pool_size=8).pool_size == 1

    async def main():
        db = SQLiteDatabase(pragmas={"foreign_keys; DROP": 1})
        with pytest.raises(ValueError):
            await db.connect()
        with pytest.raises(RuntimeError):
            async with SQLiteDatabase().acquire():
                pass
        calls = []
        db2 = SQLiteDatabase(on_connect=lambda raw: calls.append(raw))
        await db2.connect()
        await db2.connect()  # second call is a no-op
        assert len(calls) == 1
        await db2.close()
        await db2.close()

    run(main())


def test_query_hooks_and_slow_query_log(caplog):
    async def main():
        db = SQLiteDatabase(slow_query_ms=0)
        seen = []

        @db.on_query
        def hook(name, statement, duration_ms, error):
            seen.append((name, statement, error is None))

        db.on_query(lambda *a: 1 / 0)  # a broken hook is logged, not raised
        await db.connect()
        async with db.acquire() as conn:
            await conn.fetch_val("SELECT 1")
        await db.close()
        return seen

    with caplog.at_level(logging.WARNING, logger="cheema.db"):
        seen = run(main())
    assert seen == [("main", "SELECT 1", True)]
    slow = [r for r in caplog.records if getattr(r, "event", None) == "db.slow_query"]
    assert slow and slow[0].statement == "SELECT 1"
    assert any("query hook failed" in r.getMessage() for r in caplog.records)


# --- app integration ------------------------------------------------------------------------


class FlakyDatabase:
    kind = "flaky"

    def __init__(self, name="cache", up=True, slow=False):
        self.name = name
        self.up = up
        self.slow = slow
        self.events = []

    async def connect(self):
        self.events.append("connect")

    async def close(self):
        self.events.append("close")

    def acquire(self):
        raise NotImplementedError

    async def ping(self):
        if self.slow:
            await asyncio.sleep(1)
        return self.up


def test_readiness_route_and_status_route():
    app, db = notes_app()
    flaky = FlakyDatabase()
    app.add_database(flaky)
    hidden = FlakyDatabase(name="analytics", up=False)
    app.add_database(hidden, readiness=False)
    app.add_readiness_route(extra_checks={"disk": lambda: True})
    app.add_status_route()
    with TestClient(app) as client:
        res = client.get("/ready")
        body = res.json()
        assert res.status_code == 200 and body["status"] == "ok"
        assert set(body["databases"]) == {"main", "cache"}
        assert body["databases"]["main"]["ok"] is True
        assert res.headers["cache-control"] == "no-store"
        flaky.up = False
        res = client.get("/ready")
        assert res.status_code == 503 and res.json()["databases"]["cache"]["ok"] is False
        status = client.get("/admin/status").json()
        assert status["databases"]["main"]["backend"] == "sqlite"
        assert status["databases"]["cache"] == {"backend": "FlakyDatabase"}
    assert flaky.events == ["connect", "close"] and hidden.events == ["connect", "close"]


def test_readiness_extra_check_failures_and_timeouts():
    app = Cheema()
    app.add_database(FlakyDatabase(slow=True))

    async def broken():
        raise RuntimeError("down")

    app.add_readiness_route("/health/ready", timeout=0.05, extra_checks={"broken": broken, "off": lambda: False})
    with TestClient(app) as client:
        body = client.get("/health/ready").json()
    assert body["databases"]["cache"] == {"ok": False, "latency_ms": body["databases"]["cache"]["latency_ms"], "error": "timeout"}
    assert body["checks"] == {"broken": {"ok": False}, "off": {"ok": False}}


def test_add_database_validation_and_unknown_name():
    app = Cheema()
    with pytest.raises(TypeError):
        app.add_database(object())
    db = app.add_database(SQLiteDatabase(), name="primary")
    assert db.name == "primary" and list(app.databases) == ["primary"]

    @app.get("/x")
    async def x(conn=use_database("other")):
        return {}

    with TestClient(app) as client:
        assert client.get("/x").status_code == 500


def test_startup_failure_closes_opened_databases():
    app = Cheema()
    first = FlakyDatabase(name="first")
    app.add_database(first)

    class Broken(FlakyDatabase):
        async def connect(self):
            raise ConnectionError("refused")

    app.add_database(Broken(name="second"))
    with pytest.raises(RuntimeError, match="startup failed"):
        with TestClient(app):
            pass
    assert first.events == ["connect", "close"]


def test_check_database_helper():
    async def main():
        db = SQLiteDatabase()
        await db.connect()
        result = await check_database(db)
        await db.close()
        return result

    result = run(main())
    assert result["ok"] is True and result["latency_ms"] >= 0


# --- optional backends with fake drivers ----------------------------------------------------


class FakeRecord(dict):
    pass


class FakeTx:
    def __init__(self, log):
        self.log = log

    async def __aenter__(self):
        self.log.append("begin")

    async def __aexit__(self, exc_type, exc, tb):
        self.log.append("rollback" if exc_type else "commit")
        return False


class FakePgConnection:
    def __init__(self, log):
        self.log = log

    async def execute(self, sql, *args):
        self.log.append(("execute", sql, args))
        return "UPDATE 3"

    async def executemany(self, sql, rows):
        self.log.append(("executemany", sql, rows))

    async def fetch(self, sql, *args):
        return [FakeRecord(id=1), FakeRecord(id=2)]

    async def fetchrow(self, sql, *args):
        return FakeRecord(id=args[0]) if args and args[0] else None

    async def fetchval(self, sql, *args):
        return None if "none" in sql else 1

    def transaction(self):
        return FakeTx(self.log)

    def cursor(self, sql, *args, prefetch=None):
        async def gen():
            for i in range(3):
                yield FakeRecord(n=i)

        return gen()


class FakePool:
    def __init__(self, log):
        self.log = log
        self.conn = FakePgConnection(log)

    async def acquire(self):
        self.log.append("acquire")
        return self.conn

    async def release(self, conn):
        self.log.append("release")

    async def fetchval(self, sql):
        return 1

    async def close(self):
        self.log.append("pool.close")

    def get_size(self):
        return 2

    def get_idle_size(self):
        return 1


def test_postgres_backend_with_fake_asyncpg(monkeypatch):
    log = []
    fake = types.ModuleType("asyncpg")

    async def create_pool(url, **kwargs):
        log.append(("create_pool", url, kwargs))
        return FakePool(log)

    fake.create_pool = create_pool
    monkeypatch.setitem(sys.modules, "asyncpg", fake)

    async def main():
        db = PostgresDatabase("postgresql://localhost/app", max_size=4, command_timeout=5)
        await db.connect()
        assert log[0] == ("create_pool", "postgresql://localhost/app", {"min_size": 1, "max_size": 4, "command_timeout": 5})
        assert await db.ping() is True
        async with db.acquire() as conn:
            assert await conn.execute("UPDATE t SET x = $1", (1,)) == 3
            await conn.executemany("INSERT INTO t VALUES ($1)", [(1,), (2,)])
            assert await conn.fetch_all("SELECT id FROM t") == [{"id": 1}, {"id": 2}]
            assert await conn.fetch_one("SELECT id FROM t WHERE id = $1", (7,)) == {"id": 7}
            assert await conn.fetch_one("SELECT id FROM t WHERE id = $1", (0,)) is None
            assert await conn.fetch_val("SELECT none", default=5) == 5
            assert [r async for r in conn.iterate("SELECT n FROM t")] == [{"n": 0}, {"n": 1}, {"n": 2}]
            with pytest.raises(KeyError):
                async with conn.transaction():
                    raise KeyError("x")
        info = db.info()
        await db.close()
        return info

    info = run(main())
    assert info["pool_size"] == 2 and info["idle"] == 1 and info["queries"] == 7
    assert "acquire" in log and "release" in log and "pool.close" in log
    assert log.count("rollback") == 1 and log.count("commit") == 1  # iterate() runs in its own transaction


def test_postgres_transaction_dependency(monkeypatch):
    log = []
    fake = types.ModuleType("asyncpg")

    async def create_pool(url, **kwargs):
        return FakePool(log)

    fake.create_pool = create_pool
    monkeypatch.setitem(sys.modules, "asyncpg", fake)
    app = Cheema()
    app.add_database(PostgresDatabase("postgresql://db/app"))

    @app.post("/ok")
    async def ok(conn=use_database(transaction=True)):
        await conn.execute("INSERT")
        return {"ok": True}

    @app.post("/fail")
    async def fail(conn=use_database(transaction=True)):
        raise HTTPException(400, "no")

    with TestClient(app) as client:
        client.post("/ok")
        client.post("/fail")
    assert [x for x in log if x in ("begin", "commit", "rollback")] == ["begin", "commit", "begin", "rollback"]


def test_redis_and_mongo_backends_with_fake_drivers(monkeypatch):
    events = []

    class FakeRedis:
        async def ping(self):
            return True

        async def aclose(self):
            events.append("redis.close")

    redis_pkg = types.ModuleType("redis")
    redis_asyncio = types.ModuleType("redis.asyncio")
    redis_asyncio.from_url = lambda url, **kw: events.append(("from_url", url, kw)) or FakeRedis()
    redis_pkg.asyncio = redis_asyncio
    monkeypatch.setitem(sys.modules, "redis", redis_pkg)
    monkeypatch.setitem(sys.modules, "redis.asyncio", redis_asyncio)

    class FakeAdmin:
        async def command(self, name):
            return {"ok": 1.0}

    class FakeMongoClient:
        def __init__(self, url, **kw):
            events.append(("mongo", url, kw))
            self.admin = FakeAdmin()

        def __getitem__(self, name):
            return f"db:{name}"

        def get_default_database(self):
            return "db:default"

        async def close(self):
            events.append("mongo.close")

    pymongo = types.ModuleType("pymongo")
    pymongo.AsyncMongoClient = FakeMongoClient
    monkeypatch.setitem(sys.modules, "pymongo", pymongo)

    async def main():
        r = RedisDatabase("redis://cache:6379/1", max_connections=20)
        m = MongoDatabase("mongodb://mongo/app", database="shop", tls=True)
        m2 = MongoDatabase("mongodb://mongo/app")
        for db in (r, m, m2):
            await db.connect()
            assert await db.ping() is True
        async with r.acquire() as client:
            assert isinstance(client, FakeRedis)
        async with m.acquire() as database:
            assert database == "db:shop"
        async with m2.acquire() as database:
            assert database == "db:default"
        for db in (r, m, m2):
            await db.close()
        return r, m

    r, m = run(main())
    assert ("from_url", "redis://cache:6379/1", {"decode_responses": True, "max_connections": 20}) in events
    assert ("mongo", "mongodb://mongo/app", {"tls": True}) in events
    assert events.count("redis.close") == 1 and events.count("mongo.close") == 2
    assert r.name == "redis" and m.name == "mongodb" and r.stats.acquired == 1


def test_missing_drivers_say_which_extra(monkeypatch):
    for mod in ("asyncpg", "redis", "redis.asyncio", "pymongo"):
        monkeypatch.setitem(sys.modules, mod, None)

    async def main():
        for db, extra in ((PostgresDatabase("postgresql://x"), "postgres"), (RedisDatabase(), "redis"), (MongoDatabase(), "mongodb")):
            with pytest.raises(RuntimeError, match=rf"py-cheema-api\[{extra}\]"):
                await db.connect()

        old = types.ModuleType("pymongo")
        sys.modules["pymongo"] = old
        with pytest.raises(RuntimeError, match="4.13"):
            await MongoDatabase().connect()

    run(main())


def test_ping_failure_is_logged_not_raised(monkeypatch, caplog):
    class BadPool(FakePool):
        async def fetchval(self, sql):
            raise ConnectionError("gone")

    fake = types.ModuleType("asyncpg")

    async def create_pool(url, **kwargs):
        return BadPool([])

    fake.create_pool = create_pool
    monkeypatch.setitem(sys.modules, "asyncpg", fake)

    async def main():
        db = PostgresDatabase("postgresql://x")
        await db.connect()
        ok = await db.ping()
        await db.close()
        return ok

    with caplog.at_level(logging.WARNING, logger="cheema.db"):
        assert run(main()) is False
    assert any("ping failed" in r.getMessage() for r in caplog.records)


# --- async SQLAlchemy -----------------------------------------------------------------------


def test_is_async_url():
    assert is_async_url("postgresql+asyncpg://u@h/db")
    assert is_async_url("sqlite+aiosqlite:///x.db")
    assert is_async_url("mysql+asyncmy://h/db")
    assert not is_async_url("postgresql://h/db")
    assert not is_async_url("postgresql+psycopg://h/db")


def test_register_sqlalchemy_async_engine_is_awaited_on_dispose():
    events = []

    class FakeAsyncEngine:
        async def dispose(self):
            events.append("disposed")

    class FakeAsyncSession:
        async def commit(self):
            events.append("commit")

        async def rollback(self):
            events.append("rollback")

        async def close(self):
            events.append("close")

    def maker(bind, **kw):
        events.append(("maker", kw))
        return FakeAsyncSession

    from cheema.integrations.sqlalchemy import make_sqlalchemy_session_dependency

    app = Cheema()
    register_sqlalchemy(
        app,
        "postgresql+asyncpg://db/app",
        create_engine_fn=lambda url, **kw: FakeAsyncEngine(),
        sessionmaker_fn=maker,
        session_kwargs={"expire_on_commit": True},
    )
    Db = make_sqlalchemy_session_dependency(commit_on_exit=True)

    @app.get("/")
    async def index(db=Db):
        return {"type": type(db).__name__}

    with TestClient(app) as client:
        assert client.get("/").json() == {"type": "FakeAsyncSession"}
    assert events == [("maker", {"expire_on_commit": True}), "commit", "close", "disposed"]


def test_register_sqlalchemy_sync_passes_session_kwargs():
    seen = {}

    class Engine:
        def dispose(self):
            seen["disposed"] = True

    app = Cheema()
    register_sqlalchemy(
        app,
        "sqlite:///x.db",
        create_engine_fn=lambda url, **kw: Engine(),
        sessionmaker_fn=lambda bind, **kw: seen.setdefault("kw", kw) and object,
        session_kwargs={"autoflush": False},
    )
    with TestClient(app):
        pass
    assert seen == {"kw": {"autoflush": False}, "disposed": True}
