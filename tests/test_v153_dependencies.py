import asyncio
import contextlib
import gc
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from cheema import (
    APIRouter,
    AsyncTestClient,
    Cheema,
    Depends,
    HTTPError,
    Query,
    Request,
    Security,
    TestClient,
    WebSocket,
    use_database,
)
from cheema.databases import SQLiteDatabase


@pytest.fixture
def log():
    return []


@pytest.fixture
def parts(log):
    """Dependencies that note when they open and close."""
    def make(name, broken=False, sync=False):
        async def dep():
            log.append(f"+{name}")
            try:
                yield name
            finally:
                log.append(f"-{name}")
                if broken:
                    raise RuntimeError(f"{name} failed")

        def plain():
            log.append(f"+{name}")
            try:
                yield name
            finally:
                log.append(f"-{name}")
                if broken:
                    raise RuntimeError(f"{name} failed")

        return Depends(plain if sync else dep)

    return make


@pytest.mark.parametrize("sync", [False, True])
def test_every_dependency_is_closed_even_when_one_fails(log, parts, sync, caplog):
    def deny():
        raise HTTPError(401, "sign in")

    async def crash():
        raise HTTPError(409, "conflict")

    app = Cheema()
    chain = [parts("a", sync=sync), parts("b", True, sync=sync), parts("c", True, sync=sync)]
    app.get("/ok", dependencies=chain)(lambda: 1)
    app.get("/denied", dependencies=[*chain, Depends(deny)])(lambda: 1)
    app.get("/crash", dependencies=chain)(crash)
    client = TestClient(app)
    everything = ["+a", "+b", "+c", "-c", "-b", "-a"]
    with caplog.at_level(logging.ERROR, logger="cheema"):
        for path, status in (("/ok", 500), ("/denied", 401), ("/crash", 409)):
            log.clear()
            assert client.get(path).status_code == status, path
            assert log == everything, path
    assert sum("failed while closing" in r.message for r in caplog.records) >= 4


def test_every_dependency_of_a_websocket_is_closed(log, parts):
    app = Cheema()

    @app.websocket("/ws", dependencies=[parts("a"), parts("b", True)])
    async def ws(ws: WebSocket):
        await ws.accept()
        raise HTTPError(400, "no")

    @app.websocket("/refused", dependencies=[parts("a"), parts("b", True)])
    async def refused(ws: WebSocket, n: int = Query()):
        raise AssertionError("not reached")

    async def main():
        gc.disable()
        try:
            for path in ("/ws", "/refused"):
                log.clear()
                sent = []
                messages = [{"type": "websocket.connect"}]

                async def receive():
                    return messages.pop(0) if messages else {"type": "websocket.disconnect", "code": 1000}

                async def send(message):
                    sent.append(message)

                await app({"type": "websocket", "path": path, "headers": [], "query_string": b""}, receive, send)
                assert log == ["+a", "+b", "-b", "-a"], path
                assert sent[-1] == {**sent[-1], "type": "websocket.close", "code": 1008}
        finally:
            gc.enable()

    asyncio.run(main())


def test_a_refused_request_rolls_back(tmp_path):
    db = SQLiteDatabase(str(tmp_path / "x.db"))
    app = Cheema()
    app.add_database(db)
    Tx = use_database(transaction=True)

    async def reserve(conn=Tx):
        await conn.execute("insert into t values (1)")

    async def refuse(r=Depends(reserve)):
        raise HTTPError(402, "card refused")

    async def claims(r=Depends(reserve)):
        return {"scope": "read"}

    @app.post("/paid")
    async def paid(p=Depends(refuse)):
        return 1

    @app.post("/value")
    async def value(r=Depends(reserve), n: int = Query()):
        return 1

    @app.post("/scope")
    async def scope(c=Security(claims, scopes=["admin"])):
        return 1

    @app.post("/good")
    async def good(r=Depends(reserve)):
        return 1

    async def rows():
        async with db.acquire() as conn:
            return len(await conn.fetch_all("select * from t"))

    async def main():
        async with AsyncTestClient(app) as client:
            async with db.acquire() as conn:
                await conn.execute("create table t (x)")
            for path, status in (("/paid", 402), ("/value?n=x", 422), ("/value", 422), ("/scope", 403)):
                assert (await client.post(path)).status_code == status
                assert await rows() == 0, path
            assert (await client.post("/good")).status_code == 200
            assert await rows() == 1

    asyncio.run(main())


def test_a_closing_dependency_sees_why_the_request_was_refused():
    seen = []

    async def watch_closing(req: Request):
        try:
            yield
        finally:
            seen.append(getattr(req.scope.get("cheema.handler_error"), "status", None))

    def refuse():
        raise HTTPError(403, "no")

    app = Cheema()
    app.get("/", dependencies=[Depends(watch_closing), Depends(refuse)])(lambda: 1)
    app.get("/ok", dependencies=[Depends(watch_closing)])(lambda: 1)

    @app.websocket("/ws", dependencies=[Depends(watch_closing), Depends(refuse)])
    async def ws(ws: WebSocket):
        raise AssertionError("not reached")

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):
        pass

    client = TestClient(app)
    assert client.get("/").status_code == 403 and client.get("/ok").status_code == 200
    asyncio.run(app({"type": "websocket", "path": "/ws", "headers": [], "query_string": b""}, receive, send))
    assert seen == [403, None, 403]


@pytest.mark.parametrize("cleanup", [False, True])
def test_a_slow_sync_dependency_is_closed_after_a_timeout(log, cleanup):
    def slow():
        time.sleep(0.2)
        log.append("open")
        try:
            yield 1
        finally:
            log.append("closed")

    @contextlib.contextmanager
    def managed():
        yield from slow()

    async def first():
        yield

    app = Cheema(request_timeout=0.05, dependency_cleanup=cleanup)
    app.get("/gen", dependencies=[Depends(first), Depends(slow)])(lambda: 1)
    app.get("/ctx", dependencies=[Depends(first), Depends(managed)])(lambda: 1)

    async def main():
        gc.disable()
        try:
            async with AsyncTestClient(app) as client:
                for path in ("/gen", "/ctx") if cleanup else ("/gen",):
                    log.clear()
                    assert (await client.get(path)).status_code == 408
                    await asyncio.sleep(0.35)
                    assert log == ["open", "closed"], path
        finally:
            gc.enable()

    asyncio.run(main())


def test_a_generator_that_yields_nothing_is_still_an_error():
    def empty():
        if False:
            yield 1

    app = Cheema()
    app.get("/")(lambda x=Depends(empty): 1)
    assert TestClient(app).get("/").status_code == 500


def test_overrides_are_applied_once():
    def a():
        return "a"

    def b():
        return "b"

    def c():
        return "c"

    def needs_a(x=Depends(a)):
        return f"needs {x}"

    app = Cheema()
    app.get("/")(lambda x=Depends(a), y=Depends(b), z=Depends(needs_a): [x, y, z])
    client = TestClient(app)
    with app.override_dependencies({a: b, b: a}):
        assert client.get("/").json() == ["b", "a", "needs b"]
    with app.override_dependencies({a: b, b: c}):
        assert client.get("/").json() == ["b", "c", "needs b"]
    assert client.get("/").json() == ["a", "b", "needs a"]


def test_the_graph_shows_route_dependencies_and_shared_ones():
    def auth():
        pass

    def audit():
        pass

    def config():
        pass

    def db(c=Depends(config)):
        pass

    def one(d=Depends(db)):
        pass

    def two(d=Depends(db)):
        pass

    app = Cheema(dependencies=[Depends(auth)])
    router = APIRouter(dependencies=[Depends(audit)])

    @router.get("/x", dependencies=[Security(db, scopes=["read"])])
    def h(a=Depends(one), b=Depends(two)):
        pass

    app.include_router(router)
    graph = app.dependency_graph_for_route("GET", "/x")
    assert [d["name"] for d in graph["deps"]] == ["auth", "audit", "db", "one", "two"]
    assert graph["deps"][2]["scopes"] == ["read"]
    text = app.format_dependency_graph(h)
    assert "cycle" not in text
    assert text.count("config") == 1 and "db (shown above" in text
    assert [d["name"] for d in app.dependency_graph(h)["deps"]] == ["one", "two"]


def test_the_graph_marks_a_real_cycle():
    def first(x=None):
        pass

    def second(x=Depends(first)):
        pass

    first.__defaults__ = (Depends(second),)
    graph = Cheema().dependency_graph(first)
    assert graph["deps"][0]["deps"][0]["cycle"] is True


@pytest.mark.parametrize("cleanup", [False, True])
def test_a_dependency_is_closed_when_the_timeout_comes_before_a_thread_is_free(log, cleanup):
    def quick():
        log.append("open")
        try:
            yield 1
        finally:
            log.append("closed")

    app = Cheema(request_timeout=0.05, dependency_cleanup=cleanup)

    @app.get("/", dependencies=[Depends(quick)])
    async def h():
        asyncio.get_running_loop().run_in_executor(None, time.sleep, 0.2)  # takes the only thread
        return 1

    async def main():
        gc.disable()
        try:
            with ThreadPoolExecutor(1) as one:
                asyncio.get_running_loop().set_default_executor(one)
                async with AsyncTestClient(app) as client:
                    assert (await client.get("/")).status_code == 408
                    await asyncio.sleep(0.3)
                    assert log == ["open", "closed"]
        finally:
            gc.enable()

    asyncio.run(main())


def test_an_async_dependency_with_yield_needs_no_worker_thread():
    """Else routes that are async all through, such as those of a database, wait for slow plain handlers."""
    app = Cheema(request_timeout=2)
    release = threading.Event()

    async def connection():
        yield "open"

    @app.get("/slow")
    def slow():
        release.wait(5)
        return "ok"

    @app.get("/")
    async def handler(conn=Depends(connection)):
        return conn

    async def main():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
        async with AsyncTestClient(app) as client:
            busy = asyncio.create_task(client.get("/slow"))
            await asyncio.sleep(0.05)
            try:
                async with asyncio.timeout(1):
                    return await client.get("/")
            finally:
                release.set()
                await busy

    assert asyncio.run(main()).text == "open"
