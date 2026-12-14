"""``Cheema(lifespan=...)`` (1.0.5)."""
import asyncio
import contextlib

import pytest

from cheema import Cheema, Request, TestClient


async def run_lifespan(app, *messages):
    sent = []
    queue = [{"type": m} for m in messages]

    async def receive():
        return queue.pop(0)

    async def send(msg):
        sent.append(msg)

    await app({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send)
    return [m["type"] for m in sent]


def test_lifespan_async_context_manager_yields_state():
    events = []

    @contextlib.asynccontextmanager
    async def lifespan(app):
        events.append("start")
        yield {"db": "conn"}
        events.append("stop")

    app = Cheema(lifespan=lifespan)

    @app.get("/db")
    async def db(req: Request):
        return {"db": req.app.state.db}

    with TestClient(app) as c:
        assert events == ["start"]
        assert c.get("/db").json() == {"db": "conn"}
    assert events == ["start", "stop"]
    assert app.state.get("db") is None


def test_lifespan_runs_over_asgi_protocol():
    events = []

    @contextlib.asynccontextmanager
    async def lifespan(app):
        events.append("start")
        yield
        events.append("stop")

    app = Cheema(lifespan=lifespan)
    sent = asyncio.run(run_lifespan(app, "lifespan.startup", "lifespan.shutdown"))
    assert sent == ["lifespan.startup.complete", "lifespan.shutdown.complete"]
    assert events == ["start", "stop"]


def test_lifespan_order_with_state_resources_and_on_event():
    events = []

    @contextlib.asynccontextmanager
    async def lifespan(app):
        events.append(f"lifespan start sees {app.state.get('res')}")
        yield
        events.append("lifespan stop")

    app = Cheema(lifespan=lifespan)

    async def make_res(a):
        events.append("resource open")
        return "R"

    async def close_res(value, a):
        events.append("resource close")

    app.add_state_resource("res", make_res, cleanup=close_res)

    @app.on_event("startup")
    async def on_start():
        events.append("startup handler")

    @app.on_event("shutdown")
    async def on_stop():
        events.append("shutdown handler")

    with TestClient(app):
        pass
    assert events == [
        "resource open",
        "lifespan start sees R",
        "startup handler",
        "shutdown handler",
        "lifespan stop",
        "resource close",
    ]


def test_lifespan_generator_functions():
    events = []

    def sync_lifespan(app):
        events.append("sync start")
        yield {"a": 1}
        events.append("sync stop")

    async def async_lifespan(app):
        events.append("async start")
        yield {"b": 2}
        events.append("async stop")

    for fn in (sync_lifespan, async_lifespan):
        app = Cheema(lifespan=fn)
        with TestClient(app):
            assert app.state.get("a", app.state.get("b")) in (1, 2)
    assert events == ["sync start", "sync stop", "async start", "async stop"]


def test_lifespan_startup_failure_reports_and_rolls_back():
    events = []

    @contextlib.asynccontextmanager
    async def lifespan(app):
        events.append("start")
        yield
        events.append("stop")

    app = Cheema(lifespan=lifespan)

    @app.on_event("startup")
    async def boom():
        raise RuntimeError("no db")

    sent = asyncio.run(run_lifespan(app, "lifespan.startup"))
    assert sent == ["lifespan.startup.failed"]
    assert events == ["start", "stop"]


def test_lifespan_must_yield_mapping_or_nothing():
    @contextlib.asynccontextmanager
    async def lifespan(app):
        yield 42

    app = Cheema(lifespan=lifespan)
    sent = []

    async def receive():
        return {"type": "lifespan.startup"}

    async def send(msg):
        sent.append(msg)

    asyncio.run(app({"type": "lifespan"}, receive, send))
    assert sent[0]["type"] == "lifespan.startup.failed"
    assert "dict" in sent[0]["message"]
    with pytest.raises(RuntimeError):
        with TestClient(app):
            pass


def test_lifespan_task_survives_between_requests():
    @contextlib.asynccontextmanager
    async def lifespan(app):
        stop = asyncio.Event()
        ticks = []

        async def ticker():
            while not stop.is_set():
                ticks.append(1)
                await asyncio.sleep(0)

        task = asyncio.create_task(ticker())
        yield {"ticks": ticks}
        stop.set()
        await task

    app = Cheema(lifespan=lifespan)

    @app.get("/ticks")
    async def ticks(req: Request):
        await asyncio.sleep(0.01)
        return {"n": len(req.app.state.ticks)}

    with TestClient(app) as c:
        first = c.get("/ticks").json()["n"]
        second = c.get("/ticks").json()["n"]
    assert second > first > 0
