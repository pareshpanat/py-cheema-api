"""Databases under load: requests that time out, transactions, streams and migrations on real servers."""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import os
import signal
import socket
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit

from tools.release_check.common import (
    MONGODB,
    MYSQL,
    POSTGRES,
    REDIS,
    ROOT,
    Skip,
    WebSocketClient,
    environment,
    need,
    need_server,
    start_server,
    wait_until,
)

sys.path.insert(0, str(ROOT))

from cheema import (  # noqa: E402
    DuckDBDatabase,
    Migrations,
    MySQLDatabase,
    PostgresDatabase,
    SQLiteDatabase,
)
from cheema.migrations import MigrationError  # noqa: E402

NO_WEBSOCKETS = "" if importlib.util.find_spec("websockets") or importlib.util.find_spec("wsproto") else "uvicorn needs the package websockets for WebSockets"
T = "cheema_check"  # what the names of our tables begin with


def mysql(**options: Any) -> MySQLDatabase:
    need("pymysql")
    need_server(MYSQL, "CHEEMA_TEST_MYSQL")
    return MySQLDatabase(MYSQL, **options)


def postgres(**options: Any) -> PostgresDatabase:
    need("asyncpg")
    need_server(POSTGRES, "CHEEMA_TEST_POSTGRES")
    return PostgresDatabase(POSTGRES, **options)


async def ask(db: Any, *statements: str) -> Any:
    """Run statements one by one on a database of their own; the rows of the last one."""
    await db.connect()
    try:
        async with db.acquire() as conn:
            for statement in statements[:-1]:
                await conn.execute(statement)
            return await conn.fetch_all(statements[-1])
    finally:
        await db.close()


@contextlib.contextmanager
def tables(make: Callable[..., Any], *names: str) -> Iterator[None]:
    """Nothing of an earlier run is there at the start, and nothing of ours at the end."""
    drop = [f"DROP TABLE IF EXISTS {name}" for name in names]
    asyncio.run(ask(make(), *drop, "SELECT 1"))
    try:
        yield
    finally:
        asyncio.run(ask(make(), *drop, "SELECT 1"))


APP = """
    import asyncio, os
    from typing import Annotated, Any
    from cheema import Cheema, Depends, HTTPError, MySQLDatabase, PostgresDatabase, Query, SQLiteDatabase, StreamingResponse, WebSocket, use_database

    KIND = os.environ["KIND"]
    MARK = {"sqlite": "?", "mysql": "%s", "postgres": "$1"}[KIND]

    def database(size=5, **options):
        if KIND == "sqlite":
            return SQLiteDatabase("a.db", pool_size=size, **options)
        if KIND == "mysql":
            return MySQLDatabase(os.environ["DB"], pool_size=size, **options)
        return PostgresDatabase(os.environ["DB"], max_size=size, **options)

    def setup(app, db, *statements):
        @app.on_event("startup")
        async def schema():
            async with db.acquire() as conn:
                for statement in statements:
                    await conn.execute(statement)
"""


def kinds() -> Iterator[tuple[str, Callable[..., Any], dict[str, str]]]:
    """SQLite, and the servers that answer. A check that found only SQLite says so."""
    yield "sqlite", SQLiteDatabase, {"KIND": "sqlite"}
    missing = []
    for kind, make, url in (("mysql", mysql, MYSQL), ("postgres", postgres, POSTGRES)):
        try:
            make()
        except Skip as exc:
            missing.append(str(exc))
        else:
            yield kind, make, {"KIND": kind, "DB": url}
    if missing:
        raise Skip("passed without some of the databases: " + "; ".join(missing))


def check_requests_that_time_out() -> None:
    """Calls that are cut off by a timeout give no other request an error or somebody else's rows"""
    source = APP + """
    app = Cheema(request_timeout=0.03)
    db = app.add_database(database(2))

    @app.get("/slow/{n}")
    async def slow(n: int, conn=use_database()):
        wait = {"mysql": "SELECT SLEEP(0.05)", "postgres": "SELECT pg_sleep(0.05)", "sqlite": "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 300000) SELECT max(x) FROM c"}[KIND]
        await conn.fetch_val(wait)
        return await conn.fetch_val(f"SELECT 'theirs' || {n}" if KIND != "mysql" else f"SELECT concat('theirs', {n})")

    @app.get("/mine/{n}")
    async def mine(n: int):
        async with db.acquire() as conn:
            return [(await conn.fetch_all(f"SELECT {n} AS n"))[0]["n"] for _ in range(2)]
    """
    for kind, _, env in kinds():
        with start_server(source, env=env) as server, ThreadPoolExecutor(6) as pool:
            slow = [pool.submit(server.request, f"/slow/{n}") for n in range(60)]
            mine = {n: server.request(f"/mine/{n}") for n in range(100)}
            assert {r.result().status for r in slow} <= {200, 408}
            wrong = {n: r for n, r in mine.items() if r.status not in (200, 408) or (r.status == 200 and r.json() != [n, n])}
            assert not wrong, (kind, wrong)
            assert sum(r.status == 200 for r in mine.values()) > 20, kind
            assert server.request("/mine/7").json() == [7, 7], kind


def check_timed_out_bulk_insert() -> None:
    """A bulk insert that is cut off keeps no row, and the server lives on"""
    source = APP + """
    app = Cheema(request_timeout=0.3)
    db = app.add_database(SQLiteDatabase("a.db"))
    setup(app, db, "CREATE TABLE t (n INTEGER PRIMARY KEY)")

    @app.post("/bulk")
    async def bulk(conn=use_database(transaction=True)):
        await conn.executemany("INSERT INTO t VALUES (?)", ((i,) for i in range(1_500_000)))

    @app.get("/count")
    async def count(conn=use_database()):
        return await conn.fetch_val("SELECT count(*) FROM t")
    """
    with start_server(source, env={"KIND": "sqlite"}) as server:
        for _ in range(3):
            assert server.request("/bulk", "POST").status == 408
            assert server.request("/count").json() == 0
        time.sleep(1)
        assert server.request("/count").json() == 0


def check_refused_requests_roll_back() -> None:
    """What a dependency wrote is undone when the request is refused before its handler runs"""
    source = APP + f"""
    app = Cheema()
    db = app.add_database(database())
    setup(app, db, "DROP TABLE IF EXISTS {T}_refused", "CREATE TABLE {T}_refused (n INTEGER PRIMARY KEY)")

    async def writes(n: int, conn=use_database(transaction=True)):
        await conn.execute(f"INSERT INTO {T}_refused VALUES ({{MARK}})", (n,))

    async def refuses():
        raise HTTPError(403, "no")

    async def writes_and_fails(written=Depends(writes)):
        raise HTTPError(409, "no")

    app.post("/later/{{n}}", dependencies=[Depends(writes), Depends(refuses)])(lambda: 1)
    app.post("/itself/{{n}}", dependencies=[Depends(writes_and_fails)])(lambda: 1)
    app.post("/good/{{n}}", dependencies=[Depends(writes)])(lambda: 1)

    @app.post("/value/{{n}}")
    async def value(w=Depends(writes), q: int = Query()):
        return 1

    @app.get("/rows")
    async def rows(conn=use_database()):
        return [r["n"] for r in await conn.fetch_all("SELECT n FROM {T}_refused")]
    """
    for kind, make, env in kinds():
        with tables(make, f"{T}_refused"), start_server(source, env=env) as server:
            assert [server.request(p, "POST").status for p in ("/later/1", "/itself/2", "/value/3", "/good/4")] == [403, 409, 422, 200], kind
            assert server.request("/rows").json() == [4], kind


def check_many_transfers_at_once() -> None:
    """Forty transactions that wait for one row all finish, and other routes answer meanwhile"""
    source = APP + f"""
    from concurrent.futures import ThreadPoolExecutor

    app = Cheema(request_timeout=8)
    db = app.add_database(database(10, **({{"begin": "BEGIN IMMEDIATE"}} if KIND == "sqlite" else {{}})))
    setup(app, db, "DROP TABLE IF EXISTS {T}_accounts", "CREATE TABLE {T}_accounts (id INTEGER PRIMARY KEY, balance INTEGER)", "INSERT INTO {T}_accounts VALUES (1, 1000), (2, 0)")

    @app.on_event("startup")
    async def few_threads():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(8))  # as on a machine with 4 cores

    @app.post("/transfer")
    async def transfer(conn=use_database(transaction=True)):
        await conn.execute("UPDATE {T}_accounts SET balance = balance - 1 WHERE id = 1")
        await conn.execute("UPDATE {T}_accounts SET balance = balance + 1 WHERE id = 2")

    @app.get("/balances")
    async def balances(conn=use_database()):
        return [r["balance"] for r in await conn.fetch_all("SELECT balance FROM {T}_accounts ORDER BY id")]

    app.get("/plain")(lambda: 1)
    """
    for kind, make, env in kinds():
        with tables(make, f"{T}_accounts"), start_server(source, env=env) as server, ThreadPoolExecutor(40) as pool:
            running = [pool.submit(server.request, "/transfer", "POST") for _ in range(40)]
            started = time.monotonic()
            assert server.request("/plain").status == 200 and time.monotonic() - started < 2, kind
            assert [r.result().status for r in running] == [200] * 40, kind
            assert server.request("/balances").json() == [960, 40], kind


def check_database_that_stops_answering() -> None:
    """A database that accepts connections and says nothing fails its readiness check in time, and only that"""
    mysql()
    frozen = threading.Event()
    target = urlsplit(MYSQL)
    listener = socket.create_server(("127.0.0.1", 0))

    def pump(source: socket.socket, to: socket.socket) -> None:
        with contextlib.suppress(OSError):
            while data := source.recv(65536):
                while frozen.is_set():
                    time.sleep(0.05)
                to.sendall(data)

    def accept() -> None:
        with contextlib.suppress(OSError):
            while True:
                near = listener.accept()[0]
                far = socket.create_connection((target.hostname, target.port))
                for pair in ((near, far), (far, near)):
                    threading.Thread(target=pump, args=pair, daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    source = APP + """
    from concurrent.futures import ThreadPoolExecutor

    app = Cheema(request_timeout=4)
    app.add_database(SQLiteDatabase("a.db"))
    app.add_database(database(), name="far")
    app.add_readiness_route("/ready", timeout=0.3)
    app.get("/plain")(lambda: 1)

    @app.on_event("startup")
    async def few_threads():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(8))

    @app.get("/near")
    async def near(conn=use_database()):
        return await conn.fetch_val("SELECT 1")
    """
    url = target._replace(netloc=target.netloc.rpartition("@")[0] + f"@127.0.0.1:{listener.getsockname()[1]}").geturl()
    with start_server(source, env={"KIND": "mysql", "DB": url}) as server:
        assert server.request("/ready").status == 200
        frozen.set()
        for _ in range(12):
            started = time.monotonic()
            assert server.request("/ready").status == 503 and time.monotonic() - started < 2
            assert (server.request("/plain").status, server.request("/near").status) == (200, 200)
        frozen.clear()
        listener.close()


def check_streams_and_sockets() -> None:
    """Streams, background tasks and WebSockets keep their connection, and one alias needs only one in a request"""
    source = APP + """
    from cheema import BackgroundTasks

    app = Cheema(request_timeout=3)
    db = app.add_database(database(1))

    Conn = Annotated[Any, use_database()]

    async def user(conn: Conn):
        return await conn.fetch_val("SELECT 7")

    @app.get("/stream")
    async def stream(conn: Conn, who=Depends(user)):
        async def rows():
            async for row in conn.iterate("WITH RECURSIVE s(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM s WHERE n < 900) SELECT n FROM s"):
                yield f"{row['n']} "
        return StreamingResponse(rows())

    done = []

    @app.post("/task")
    async def task(tasks: BackgroundTasks, conn=use_database()):
        async def later():
            done.append(await conn.fetch_val("SELECT 5"))
        tasks.add_task(later)

    app.get("/done")(lambda: done)

    @app.websocket("/ws")
    async def ws(socket: WebSocket, conn=use_database()):
        await socket.accept()
        await socket.send_text(str(await conn.fetch_val("SELECT 3")))
        await socket.close()
    """
    for kind, _, env in kinds():
        with start_server(source, env=env) as server:
            for _ in range(2):
                assert server.request("/stream").text.split() == [str(n) for n in range(1, 901)], kind
            assert server.request("/task", "POST").status == 200
            wait_until(lambda server=server: server.request("/done").json() == [5], 5, f"the background task on {kind}")
            if not NO_WEBSOCKETS:
                with WebSocketClient(server.url + "/ws") as ws:
                    assert ws.receive() == "3", kind
    if NO_WEBSOCKETS:
        raise Skip("the rest passed; " + NO_WEBSOCKETS)


def check_leaving_a_loop_early() -> None:
    """What a route writes after it left a query loop early is kept"""
    source = APP + f"""
    app = Cheema()
    db = app.add_database(database())
    setup(app, db, "DROP TABLE IF EXISTS {T}_loop", "CREATE TABLE {T}_loop (n INTEGER)", "INSERT INTO {T}_loop VALUES (1), (2), (3)")

    @app.post("/")
    async def first_only(conn=use_database()):
        async for row in conn.iterate("SELECT n FROM {T}_loop"):
            break
        return await conn.execute("INSERT INTO {T}_loop VALUES (9)")

    @app.get("/count")
    async def count(conn=use_database()):
        return await conn.fetch_val("SELECT count(*) FROM {T}_loop WHERE n = 9")
    """
    for kind, make, env in kinds():
        with tables(make, f"{T}_loop"), start_server(source, env=env) as server:
            assert (server.request("/", "POST").json(), server.request("/count").json()) == (1, 1), kind


async def check_mysql_transactions() -> None:
    """On MySQL an open transaction never reaches the next request, and autocommit doesn't switch transactions off"""
    name = f"{T}_open"
    other = mysql()
    await other.connect()
    try:
        async with other.acquire() as conn:
            await conn.execute(f"DROP TABLE IF EXISTS {name}")
            await conn.execute(f"CREATE TABLE {name} (n INT)")
        one = mysql(pool_size=1)
        await one.connect()
        async with one.acquire() as conn:
            await asyncio.to_thread(lambda: conn.raw.cursor().execute(f"INSERT INTO {name} VALUES (1)"))  # never committed
        async with one.acquire() as conn:
            assert await conn.fetch_val("SELECT 1") == 1
        await one.close()
        auto = mysql(pool_size=1, autocommit=True)
        await auto.connect()
        async with auto.acquire() as conn:
            with contextlib.suppress(KeyError):
                async with conn.transaction():
                    await conn.execute(f"INSERT INTO {name} VALUES (2)")
                    raise KeyError
            assert await conn.fetch_all(f"SELECT n FROM {name}") == []
        await auto.close()
    finally:
        async with other.acquire() as conn:
            await conn.execute(f"DROP TABLE IF EXISTS {name}")
        await other.close()


async def check_queries_at_once() -> None:
    """Queries started together on one connection each get their own answer"""
    for kind, make, _ in kinds():
        db = make()
        await db.connect()
        for _ in range(10):
            async with db.acquire() as conn:
                found = await asyncio.wait_for(asyncio.gather(*(conn.fetch_val(f"SELECT {n}") for n in range(5))), 5)
                assert found == [0, 1, 2, 3, 4], kind
        await db.close()


async def check_duckdb() -> None:
    """DuckDB rolls back a transaction, lives through failed queries, and its relations can be sent as they are"""
    duckdb = need("duckdb")
    with tempfile.TemporaryDirectory() as folder:
        for path in (":memory:", f"{folder}/a.duck"):
            db = DuckDBDatabase(path)
            await db.connect()
            async with db.acquire() as conn:
                await conn.execute("CREATE TABLE t (n INTEGER PRIMARY KEY)")
                await conn.execute("INSERT INTO t VALUES (1)")
                with contextlib.suppress(KeyError):
                    async with conn.transaction():
                        await conn.execute("INSERT INTO t VALUES (2)")
                        raise KeyError
            for _ in range(5):
                with contextlib.suppress(duckdb.Error):
                    async with db.acquire() as conn:
                        await conn.execute("INSERT INTO t VALUES (1)")
                async with db.acquire() as conn:
                    assert await conn.fetch_all("SELECT n FROM t") == [{"n": 1}], path
            await db.close()
    from cheema import Cheema
    from cheema.testing import AsyncTestClient

    app = Cheema()
    app.get("/")(lambda: duckdb.sql("SELECT 1 AS a, 'x' AS b"))
    async with AsyncTestClient(app) as client:
        assert (await client.get("/")).json() == [{"a": 1, "b": "x"}]


async def check_postgres_pool() -> None:
    """The PostgreSQL pool counts who waited, and a connection still in use doesn't hold up the end"""
    db = postgres(max_size=1)
    await db.connect()

    async def use() -> None:
        async with db.acquire() as conn:
            await conn.fetch_val("SELECT pg_sleep(0.05)")

    await asyncio.gather(use(), use(), use())
    assert db.info()["waits"] == 2, db.info()

    async def listener() -> None:
        async with db.acquire():
            await asyncio.sleep(60)

    task = asyncio.create_task(listener())
    await asyncio.sleep(0.05)
    await asyncio.wait_for(db.close(), 15)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def check_helpers() -> None:
    """The query helpers give the same answers on every database, apart from the documented default for NULL"""
    for kind, make, _ in kinds():
        db = make()
        await db.connect()
        async with db.acquire() as conn:
            assert await conn.fetch_val("SELECT NULL", default="d") == ("d" if kind == "postgres" else None)
            assert await conn.fetch_val("SELECT 1 WHERE 1 = 0" if kind != "mysql" else "SELECT 1 FROM dual WHERE 1 = 0", default="d") == "d"
            assert await conn.fetch_one("SELECT 1 AS a") == {"a": 1}
            assert await conn.fetch_all("SELECT 1 AS a UNION SELECT 2") in ([{"a": 1}, {"a": 2}], [{"a": 2}, {"a": 1}])
        await db.close()


def check_transaction_on_other_stores() -> None:
    """Asking Redis or MongoDB for a transaction is an error that says what to change"""
    need("redis", "pymongo")
    need_server(REDIS, "CHEEMA_TEST_REDIS")
    need_server(MONGODB, "CHEEMA_TEST_MONGODB")
    source = """
        import os
        from cheema import Cheema, MongoDatabase, RedisDatabase, use_database

        app = Cheema(log_format="json")
        app.add_database(RedisDatabase(os.environ["REDIS"]))
        app.add_database(MongoDatabase(os.environ["MONGODB"], database="cheema_check"))
        for name in ("redis", "mongodb"):
            app.get(f"/{name}", dependencies=[use_database(name)])(lambda: 1)
            app.get(f"/{name}/transaction", dependencies=[use_database(name, transaction=True)])(lambda: 1)
    """
    with start_server(source, env={"REDIS": REDIS, "MONGODB": MONGODB}) as server:
        for name in ("redis", "mongodb"):
            assert server.request(f"/{name}").status == 200, name
            assert server.request(f"/{name}/transaction").status == 500, name
        assert (server.output + server.errors).count("leave transaction out") >= 2


# -- migrations -----------------------------------------------------------------------------------

STATEMENTS = {
    "mysql": "\ufeff# don't worry; only a comment\nCREATE TABLE {t} (t VARCHAR(50));\nINSERT INTO {t} VALUES ('it\\'s; ok');\n/*!40000 INSERT INTO {t} VALUES ('b') */;",
    "postgres": "\ufeffCREATE TABLE {t} (t TEXT); INSERT INTO {t} VALUES (E'it\\'s; ok'); DO $body1$ BEGIN INSERT INTO {t} VALUES ('b'); PERFORM 1; END $body1$;",
    "sqlite": "\ufeffCREATE TABLE {t} (t TEXT); INSERT INTO {t} VALUES ('it''s; ok'); CREATE TRIGGER {t}_x AFTER INSERT ON {t} BEGIN DELETE FROM {t} WHERE t = 'c'; SELECT 1; END; INSERT INTO {t} VALUES ('b');",
}


def check_migration_files() -> None:
    """Versions made of a date, quotes, comments, blocks and a byte order mark in migration files work on each database"""
    name, log = f"{T}_files", f"{T}_files_log"
    for kind, make, _ in kinds():
        with tempfile.TemporaryDirectory() as folder:
            db = (lambda make=make: make()) if kind != "sqlite" else (lambda: SQLiteDatabase(f"{folder}/a.db"))  # noqa: B023
            Path(folder, "V20270101120000__a.sql").write_text(STATEMENTS[kind].format(t=name), encoding="utf-8")
            with tables(db, name, log):
                assert asyncio.run(Migrations(folder, database=db(), table=log).migrate()) == [20270101120000], kind
                assert asyncio.run(Migrations(folder, database=db(), table=log).migrate()) == [], kind
                assert sorted(r["t"] for r in asyncio.run(ask(db(), f"SELECT t FROM {name}"))) == ["b", "it's; ok"], kind


def check_migrations_of_two_processes() -> None:
    """Two processes that start together migrate once, also with an index built without a transaction and a short command timeout"""
    name, log = f"{T}_index", f"{T}_index_log"
    with tables(postgres, name, log), tempfile.TemporaryDirectory() as folder:
        Path(folder, "V1__a.sql").write_text(f"CREATE TABLE {name} (n INT)")
        Path(folder, "V2__b.py").write_text("import asyncio\n\nasync def up(conn):\n    await asyncio.sleep(1.2)\n")
        Path(folder, "V3__i.sql").write_text(f"-- cheema:no-transaction\nCREATE INDEX CONCURRENTLY {name}_i ON {name} (n);")
        Path(folder, "U3__i.sql").write_text(f"-- cheema:no-transaction\nDROP INDEX CONCURRENTLY {name}_i")
        code = (
            "import asyncio, sys\nfrom cheema import Migrations, PostgresDatabase\n"
            f"m = Migrations(sys.argv[1], database=PostgresDatabase(sys.argv[2], command_timeout=0.5), table={log!r})\n"
            "print(asyncio.run(m.migrate()))"
        )

        async def both() -> list[str]:
            running = [
                await asyncio.create_subprocess_exec(sys.executable, "-c", code, folder, POSTGRES, env=environment(), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
                for _ in range(2)
            ]
            try:
                return [out.decode().strip() for out, _ in await asyncio.wait_for(asyncio.gather(*(p.communicate() for p in running)), 15)]
            finally:
                for process in running:
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(process.pid, signal.SIGKILL)

        assert sorted(asyncio.run(both())) == ["[1, 2, 3]", "[]"]
        assert asyncio.run(Migrations(folder, database=postgres(), table=log).rollback()) == [3]


async def check_migration_lock() -> None:
    """A MySQL migration waits for the one that holds the lock, and never runs without it"""
    pymysql = need("pymysql")
    name = f"{T}_lock_log"
    drop = f"DROP TABLE IF EXISTS {name}"
    parts = urlsplit(MYSQL)
    await ask(mysql(), drop, "SELECT 1")
    holder = pymysql.connect(host=parts.hostname, port=parts.port, user=parts.username, password=parts.password or "", database=parts.path[1:])
    try:
        holder.cursor().execute("SELECT GET_LOCK('cheema_migrations', 5)")
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "V1__a.sql").write_text("SELECT 1")
            waiting = asyncio.create_task(Migrations(folder, database=mysql(), table=name).migrate())
            await asyncio.sleep(2.5)
            assert not waiting.done(), "the migration didn't wait"
            holder.close()
            assert await asyncio.wait_for(waiting, 10) == [1]
    except MigrationError as exc:
        raise AssertionError(f"the migration gave up: {exc}") from exc
    finally:
        with contextlib.suppress(Exception):
            holder.close()
        await ask(mysql(), drop, "SELECT 1")
