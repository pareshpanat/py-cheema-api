"""DB-API backends (MySQL, SQL Server, Oracle, DuckDB, Databricks SQL, Snowflake, BigQuery) and the
cloud NoSQL backends (DynamoDB, Cosmos DB, Firestore).

``DBAPIDatabase`` is tested for real against the standard library's ``sqlite3``, which is a DB-API
driver. The named backends are tested with stand-in driver modules that hand out ``sqlite3``
connections, so the pool, commit and transaction rules run for real.
"""
import asyncio
import sqlite3
import sys
import types
from typing import Annotated

import pytest

from cheema import (
    BigQueryDatabase,
    Cheema,
    CosmosDatabase,
    Database,
    DatabricksSQLDatabase,
    DBAPIDatabase,
    DuckDBDatabase,
    DynamoDBDatabase,
    FirestoreDatabase,
    HTTPException,
    MySQLDatabase,
    OracleDatabase,
    SnowflakeDatabase,
    SQLServerDatabase,
    TestClient,
    use_database,
)
from cheema.databases import DBAPIConnection


def run(coro):
    return asyncio.run(coro)


class RecordingConnection:
    """A DB-API connection that wraps ``sqlite3`` and records commit, rollback and close calls."""

    def __init__(self, raw, log):
        self.raw = raw
        self.log = log

    def cursor(self):
        return self.raw.cursor()

    def commit(self):
        self.log.append("commit")
        self.raw.commit()

    def rollback(self):
        self.log.append("rollback")
        self.raw.rollback()

    def close(self):
        self.log.append("close")
        self.raw.close()


def sqlite_factory(path, log=None, *, autocommit=False, setup=None):
    log = log if log is not None else []

    def connect(*args, **kwargs):
        raw = sqlite3.connect(path, check_same_thread=False, isolation_level=None if autocommit else "")
        if setup:
            raw.executescript(setup)
        log.append(("connect", args, kwargs))
        return RecordingConnection(raw, log)

    return connect, log


# --- DBAPIDatabase on sqlite3 ----------------------------------------------------------------


def notes_app(db):
    app = Cheema()
    app.add_database(db)
    Conn = Annotated[DBAPIConnection, use_database()]
    Tx = Annotated[DBAPIConnection, use_database(transaction=True)]

    @app.on_event("startup")
    async def schema():
        async with db.acquire() as conn:
            await conn.execute("CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL UNIQUE)")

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
    async def add_plain(conn: Conn, body: str):
        new_id = await conn.execute_returning_id("INSERT INTO notes (body) VALUES (?)", (body,))
        return {"id": new_id}

    return app


def test_dbapi_database_commits_and_rolls_back_with_the_handler(tmp_path):
    connect, log = sqlite_factory(str(tmp_path / "app.db"))
    db = DBAPIDatabase(connect, pool_size=3)
    assert isinstance(db, Database)
    app = notes_app(db)
    with TestClient(app) as client:
        assert client.post("/notes?body=first").json() == {"count": 1}
        assert client.post("/notes?body=second&fail=1").status_code == 409
        assert client.post("/notes/plain?body=third").json() == {"id": 2}
        assert client.get("/notes").json() == [{"id": 1, "body": "first"}, {"id": 2, "body": "third"}]
        info = db.info()
        assert info["backend"] == "dbapi" and info["pool_size"] == 3 and info["open"] >= 1
        assert client.get("/notes").status_code == 200
    # Another connection sees the committed rows: nothing was left in an open transaction.
    other = sqlite3.connect(str(tmp_path / "app.db"))
    assert [r[0] for r in other.execute("SELECT body FROM notes ORDER BY id")] == ["first", "third"]
    other.close()
    assert "rollback" in log
    assert log.count("close") == sum(1 for entry in log if isinstance(entry, tuple))  # every connection closed
    assert not db.connected


def test_dbapi_helpers_transactions_and_savepoints(tmp_path):
    connect, log = sqlite_factory(str(tmp_path / "t.db"))
    db = DBAPIDatabase(connect, savepoints=True, min_size=0)

    async def main():
        await db.connect()
        assert db.info()["open"] == 0  # min_size=0 opens nothing at startup
        async with db.acquire() as conn:
            await conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
            assert await conn.executemany("INSERT INTO t (v) VALUES (?)", [("a",), ("b",), ("c",)]) == 3
            assert await conn.fetch_one("SELECT v FROM t WHERE id = ?", (2,)) == {"v": "b"}
            assert await conn.fetch_one("SELECT v FROM t WHERE id = ?", (99,)) is None
            assert await conn.fetch_val("SELECT v FROM t WHERE id = 99", default="none") == "none"
            rows = [row async for row in conn.iterate("SELECT id, v FROM t ORDER BY id", batch_size=2)]
            assert rows == [{"id": 1, "v": "a"}, {"id": 2, "v": "b"}, {"id": 3, "v": "c"}]

            async with conn.transaction():
                assert conn.in_transaction
                await conn.execute("INSERT INTO t (v) VALUES ('d')")
                with pytest.raises(ValueError):
                    async with conn.transaction():
                        await conn.execute("INSERT INTO t (v) VALUES ('nested')")
                        raise ValueError("undo the inner block only")
            assert not conn.in_transaction
            assert [r["v"] for r in await conn.fetch_all("SELECT v FROM t ORDER BY id")] == ["a", "b", "c", "d"]

            with pytest.raises(RuntimeError):
                async with conn.transaction():
                    await conn.execute("INSERT INTO t (v) VALUES ('e')")
                    raise RuntimeError("undo everything")
            assert await conn.fetch_val("SELECT count(*) FROM t") == 4
        assert await db.ping() is True
        await db.close()
        assert await db.ping() is False

    run(main())


def test_dbapi_pool_limits_failed_calls_and_broken_connections(tmp_path):
    connect, log = sqlite_factory(str(tmp_path / "p.db"))
    db = DBAPIDatabase(connect, pool_size=1, min_size=1, acquire_timeout=0.05)

    class OperationalError(Exception):
        pass

    async def main():
        await db.connect()
        async with db.acquire() as conn:
            with pytest.raises(TimeoutError):
                async with db.acquire():
                    pass
            assert db.stats.waits == 1
            with pytest.raises(sqlite3.OperationalError):
                await conn.execute("SELECT * FROM missing_table")
            assert conn._dirty and conn._broken  # sqlite3.OperationalError counts as a lost connection
        assert db.info()["open"] == 0  # the broken connection was closed, not pooled
        async with db.acquire() as conn:
            await conn.execute("CREATE TABLE x (v)")
            conn._failed(OperationalError())
        assert db.info()["open"] == 0
        async with db.acquire() as conn:
            with pytest.raises(sqlite3.IntegrityError):
                await conn.execute("CREATE TABLE y (v NOT NULL)")
                await conn.execute("INSERT INTO y VALUES (NULL)")
            assert conn._dirty and not conn._broken
        assert db.info()["open"] == 1 and log[-1] == "rollback"
        assert db.stats.errors == 2
        await db.close()

    run(main())


def test_dbapi_database_validates_its_settings():
    with pytest.raises(ValueError):
        DBAPIDatabase(lambda: None, pool_size=0)
    with pytest.raises(ValueError):
        DBAPIDatabase(lambda: None, pool_size=2, min_size=3)
    db = DBAPIDatabase()
    with pytest.raises(TypeError):
        run(db.connect())


# --- named SQL backends with stand-in drivers ------------------------------------------------


def install(monkeypatch, name, **attrs):
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    monkeypatch.setitem(sys.modules, name, module)
    return module


def test_mysql_parses_urls_and_uses_savepoints(monkeypatch, tmp_path):
    connect, log = sqlite_factory(str(tmp_path / "m.db"))
    install(monkeypatch, "pymysql", connect=connect)
    db = MySQLDatabase("mysql://app:p%40ss@db.internal:3307/shop", connect_timeout=5)
    assert db.kind == "mysql" and db.savepoints
    assert db.connect_kwargs == {"charset": "utf8mb4", "host": "db.internal", "port": 3307, "user": "app", "password": "p@ss", "database": "shop", "connect_timeout": 5}

    async def main():
        await db.connect()
        async with db.acquire() as conn:
            await conn.execute("CREATE TABLE t (v)")
            async with conn.transaction():
                await conn.execute("INSERT INTO t VALUES (1)")
                async with conn.transaction():
                    await conn.execute("INSERT INTO t VALUES (2)")
            assert await conn.fetch_val("SELECT count(*) FROM t") == 2
        await db.close()

    run(main())
    assert log[0] == ("connect", (), db.connect_kwargs)
    with pytest.raises(ValueError):
        MySQLDatabase("postgres://x@y/z")
    assert MySQLDatabase(host="h", user="u").connect_kwargs == {"charset": "utf8mb4", "host": "h", "user": "u"}


def test_sql_server_builds_a_connection_string(monkeypatch, tmp_path):
    connect, log = sqlite_factory(str(tmp_path / "s.db"))
    install(monkeypatch, "pyodbc", connect=connect)
    db = SQLServerDatabase(server="tcp:sql.example.net,1433", database="app", user="svc", password="se;cr}et", trust_server_certificate=True, timeout=10)
    assert db.connection_string == (
        "DRIVER={ODBC Driver 18 for SQL Server};SERVER=tcp:sql.example.net,1433;DATABASE=app;UID=svc;"
        "PWD={se;cr}}et};Encrypt=yes;TrustServerCertificate=yes"
    )
    assert SQLServerDatabase("DSN=prod").connection_string == "DSN=prod"
    with pytest.raises(ValueError):
        SQLServerDatabase()

    async def main():
        await db.connect()
        assert await db.ping()
        await db.close()

    run(main())
    assert log[0] == ("connect", (db.connection_string,), {"timeout": 10})


def test_oracle_pings_dual(monkeypatch, tmp_path):
    connect, log = sqlite_factory(str(tmp_path / "o.db"), setup="CREATE TABLE IF NOT EXISTS dual (dummy); DELETE FROM dual; INSERT INTO dual VALUES ('X');")
    install(monkeypatch, "oracledb", connect=connect)
    db = OracleDatabase("app", "secret", "db.example.com:1521/FREEPDB1")
    assert db.ping_sql == "SELECT 1 FROM DUAL"

    async def main():
        await db.connect()
        assert await db.ping()
        await db.close()

    run(main())
    assert log[0] == ("connect", (), {"user": "app", "password": "secret", "dsn": "db.example.com:1521/FREEPDB1"})


def test_duckdb_starts_transactions_itself(monkeypatch, tmp_path):
    connect, log = sqlite_factory(str(tmp_path / "d.db"), autocommit=True)
    install(monkeypatch, "duckdb", connect=connect)
    assert DuckDBDatabase().pool_size == 1
    db = DuckDBDatabase(str(tmp_path / "d.db"), read_only=False, config={"threads": 2})
    assert db.autocommits and db.begin_statement == "BEGIN TRANSACTION"

    async def main():
        await db.connect()
        async with db.acquire() as conn:
            await conn.execute("CREATE TABLE t (v)")
            await conn.execute("INSERT INTO t VALUES (1)")
            with pytest.raises(KeyError):
                async with conn.transaction():
                    await conn.execute("INSERT INTO t VALUES (2)")
                    raise KeyError("undo")
            assert await conn.fetch_val("SELECT count(*) FROM t") == 1
        await db.close()

    run(main())
    assert log[0] == ("connect", (), {"database": str(tmp_path / "d.db"), "read_only": False, "config": {"threads": 2}})
    assert log.count("commit") == 0  # statements outside transaction() commit on their own
    assert log.count("rollback") == 1


def test_databricks_sql_warehouse_has_no_transactions(monkeypatch, tmp_path):
    connect, log = sqlite_factory(str(tmp_path / "w.db"), autocommit=True)
    pkg = install(monkeypatch, "databricks")
    pkg.__path__ = []
    sql = install(monkeypatch, "databricks.sql", connect=connect)
    pkg.sql = sql
    db = DatabricksSQLDatabase("adb-123.azuredatabricks.net", "/sql/1.0/warehouses/abc", "dapi-token", catalog="main", schema="sales")
    assert db.min_size == 0 and not db.transactions

    async def main():
        await db.connect()
        assert db.info()["open"] == 0  # a stopped warehouse isn't woken at startup
        async with db.acquire() as conn:
            await conn.execute("CREATE TABLE orders (region, amount)")
            await conn.executemany("INSERT INTO orders VALUES (:region, :amount)", [{"region": "west", "amount": 5}, {"region": "east", "amount": 7}])
            async with conn.transaction():
                total = await conn.fetch_val("SELECT sum(amount) FROM orders")
            assert total == 12
        await db.close()

    run(main())
    assert log[0] == ("connect", (), {"server_hostname": "adb-123.azuredatabricks.net", "http_path": "/sql/1.0/warehouses/abc", "access_token": "dapi-token", "catalog": "main", "schema": "sales"})
    assert "commit" not in log and "rollback" not in log


def test_snowflake_passes_its_settings_through(monkeypatch, tmp_path):
    connect, log = sqlite_factory(str(tmp_path / "sf.db"), autocommit=True)
    pkg = install(monkeypatch, "snowflake")
    pkg.__path__ = []
    install(monkeypatch, "snowflake.connector", connect=connect)
    with pytest.raises(ValueError):
        SnowflakeDatabase(user="x")
    db = SnowflakeDatabase(account="xy12345", user="svc", authenticator="SNOWFLAKE_JWT", warehouse="REPORTING", min_size=1)

    async def main():
        await db.connect()
        async with db.acquire() as conn:
            await conn.execute("CREATE TABLE t (v)")
            async with conn.transaction():
                await conn.execute("INSERT INTO t VALUES (1)")
            assert await conn.fetch_val("SELECT count(*) FROM t") == 1
        await db.close()

    run(main())
    assert log[0] == ("connect", (), {"account": "xy12345", "user": "svc", "authenticator": "SNOWFLAKE_JWT", "warehouse": "REPORTING"})
    assert log.count("commit") == 1


def test_bigquery_shares_one_client(monkeypatch, tmp_path):
    connect, log = sqlite_factory(str(tmp_path / "bq.db"), autocommit=True)
    clients = []

    class Client:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.closed = False
            clients.append(self)

        def close(self):
            self.closed = True

    for name in ("google", "google.cloud"):
        install(monkeypatch, name).__path__ = []
    install(monkeypatch, "google.cloud.bigquery", Client=Client).__path__ = []
    install(monkeypatch, "google.cloud.bigquery.dbapi", connect=lambda client: connect(client=client))
    db = BigQueryDatabase("my-project", location="EU")

    async def main():
        await db.connect()
        assert db.client is clients[0] and clients[0].kwargs == {"project": "my-project", "location": "EU"}
        async with db.acquire() as a:
            assert await a.fetch_val("SELECT 1") == 1
        await db.close()

    run(main())
    assert clients[0].closed and db.client is None
    assert log[0] == ("connect", (), {"client": clients[0]})


def test_missing_drivers_name_the_extra(monkeypatch):
    for module in ("pymysql", "pyodbc", "oracledb", "duckdb", "databricks", "databricks.sql", "snowflake", "snowflake.connector"):
        monkeypatch.setitem(sys.modules, module, None)
    for db, extra in (
        (MySQLDatabase(host="h"), "mysql"),
        (SQLServerDatabase(server="s"), "mssql"),
        (OracleDatabase(dsn="d"), "oracle"),
        (DuckDBDatabase(), "duckdb"),
        (DatabricksSQLDatabase("h", "/p", min_size=1), "databricks"),
        (SnowflakeDatabase(account="a", min_size=1), "snowflake"),
    ):
        with pytest.raises(RuntimeError, match=rf"py-cheema-api\[{extra}\]"):
            run(db.connect())
        assert not db.connected


# --- cloud NoSQL backends --------------------------------------------------------------------


def test_dynamodb_client_lifecycle(monkeypatch):
    calls = []

    class Client:
        async def list_tables(self, **kwargs):
            calls.append(("list_tables", kwargs))
            return {"TableNames": []}

    class Context:
        def __init__(self, kind, service, kwargs):
            calls.append((kind, service, kwargs))
            self.client = Client()
            if kind == "resource":
                self.client.meta = types.SimpleNamespace(client=Client())

        async def __aenter__(self):
            return self.client

        async def __aexit__(self, *exc):
            calls.append("exit")

    class Session:
        def __init__(self, **kwargs):
            calls.append(("session", kwargs))

        def client(self, service, **kwargs):
            return Context("client", service, kwargs)

        def resource(self, service, **kwargs):
            return Context("resource", service, kwargs)

    install(monkeypatch, "aioboto3", Session=Session)
    app = Cheema()
    db = DynamoDBDatabase("eu-west-1", endpoint_url="http://localhost:8000", session_kwargs={"profile_name": "dev"})
    app.add_database(db)

    @app.get("/tables")
    async def tables(client: Annotated[object, use_database("dynamodb")]):
        return await client.list_tables(Limit=10)

    with TestClient(app) as client:
        assert client.get("/tables").json() == {"TableNames": []}
        assert run_ping(db)
    assert calls[0] == ("session", {"profile_name": "dev"})
    assert calls[1] == ("client", "dynamodb", {"region_name": "eu-west-1", "endpoint_url": "http://localhost:8000"})
    assert calls[-1] == "exit" and not db.connected

    resource_db = DynamoDBDatabase(resource=True)

    async def main():
        await resource_db.connect()
        assert await resource_db.ping()
        await resource_db.close()

    run(main())


def run_ping(db):
    # TestClient runs the app on its own loop; the async client fakes don't care which loop pings.
    return asyncio.run(db._ping())


def test_cosmos_and_firestore_clients(monkeypatch):
    events = []

    class CosmosDB:
        async def read(self):
            events.append("cosmos.read")
            return {"id": "shop"}

    class CosmosClient:
        def __init__(self, url, credential, **kwargs):
            events.append(("cosmos", url, credential, kwargs))

        def get_database_client(self, name):
            events.append(("database", name))
            return CosmosDB()

        async def close(self):
            events.append("cosmos.close")

    for name in ("azure", "azure.cosmos"):
        install(monkeypatch, name).__path__ = []
    install(monkeypatch, "azure.cosmos.aio", CosmosClient=CosmosClient)

    class AsyncClient:
        def __init__(self, **kwargs):
            events.append(("firestore", kwargs))

        def collections(self):
            async def gen():
                events.append("firestore.collections")
                yield "orders"
                yield "users"

            return gen()

        def close(self):
            events.append("firestore.close")

    for name in ("google", "google.cloud"):
        install(monkeypatch, name).__path__ = []
    install(monkeypatch, "google.cloud.firestore", AsyncClient=AsyncClient)

    cosmos = CosmosDatabase("https://acct.documents.azure.com:443/", "key==", "shop", connection_timeout=5)
    firestore = FirestoreDatabase("my-project", database="orders-db")

    async def main():
        for db in (cosmos, firestore):
            await db.connect()
            assert await db.ping()
            async with db.acquire() as handle:
                assert handle is not None
            await db.close()

    run(main())
    assert events == [
        ("cosmos", "https://acct.documents.azure.com:443/", "key==", {"connection_timeout": 5}),
        ("database", "shop"),
        "cosmos.read",
        "cosmos.close",
        ("firestore", {"project": "my-project", "database": "orders-db"}),
        "firestore.collections",
        "firestore.close",
    ]


def test_cloud_backends_name_their_extras(monkeypatch):
    for module in ("aioboto3", "azure.cosmos.aio", "google.cloud.firestore"):
        monkeypatch.setitem(sys.modules, module, None)
    for db, extra in ((DynamoDBDatabase(), "dynamodb"), (CosmosDatabase("u", "k", "d"), "cosmos"), (FirestoreDatabase(), "firestore")):
        with pytest.raises(RuntimeError, match=rf"py-cheema-api\[{extra}\]"):
            run(db.connect())
