"""Mounting other ASGI apps: lifespan forwarding and path conventions (1.0.5)."""
import asyncio

import pytest

from cheema import Cheema, Request, TestClient
from cheema.mounts import MountedLifespan, is_starlette_app


class RecordingASGI:
    """A plain ASGI app that answers lifespan and echoes the path it was given."""

    def __init__(self, *, fail_startup=False):
        self.events = []
        self.fail_startup = fail_startup

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                msg = await receive()
                if msg["type"] == "lifespan.startup":
                    self.events.append("startup")
                    scope["state"]["conn"] = "from-child"
                    if self.fail_startup:
                        await send({"type": "lifespan.startup.failed", "message": "child broke"})
                        return
                    await send({"type": "lifespan.startup.complete"})
                elif msg["type"] == "lifespan.shutdown":
                    self.events.append("shutdown")
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        body = f'{scope["path"]}|{scope.get("root_path", "")}|{scope.get("state", {}).get("conn")}'.encode()
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": body})


def test_mounted_cheema_app_runs_its_own_startup():
    child = Cheema()
    events = []

    @child.on_event("startup")
    async def up():
        events.append("child up")

    @child.on_event("shutdown")
    async def down():
        events.append("child down")

    @child.get("/hello")
    async def hello(req: Request):
        return {"path": req.path}

    app = Cheema()
    app.mount("/child", child)
    with TestClient(app) as c:
        assert events == ["child up"]
        assert c.get("/child/hello").json() == {"path": "/hello"}
    assert events == ["child up", "child down"]


def test_plain_asgi_app_gets_no_lifespan_unless_asked():
    plain = RecordingASGI()
    app = Cheema()
    app.mount("/p", plain)
    with TestClient(app) as c:
        assert c.get("/p/x").text == "/x|/p|None"
    assert plain.events == []


def test_lifespan_true_forwards_and_shares_state():
    child = RecordingASGI()
    app = Cheema()
    app.mount("/p", child, lifespan=True, full_path=True)
    with TestClient(app) as c:
        assert child.events == ["startup"]
        assert c.get("/p/a/b").text == "/p/a/b|/p|from-child"
    assert child.events == ["startup", "shutdown"]


def test_full_path_false_strips_prefix():
    child = RecordingASGI()
    app = Cheema()
    app.mount("/p", child, lifespan=True, full_path=False)
    with TestClient(app) as c:
        assert c.get("/p/a").text == "/a|/p|from-child"


def test_child_startup_failure_fails_parent_startup():
    child = RecordingASGI(fail_startup=True)
    app = Cheema()
    app.mount("/p", child, lifespan=True)
    sent = []
    queue = [{"type": "lifespan.startup"}]

    async def receive():
        return queue.pop(0)

    async def send(msg):
        sent.append(msg)

    asyncio.run(app({"type": "lifespan"}, receive, send))
    assert sent[0]["type"] == "lifespan.startup.failed"
    assert "child broke" in sent[0]["message"]


def test_child_without_lifespan_support_is_skipped():
    async def no_lifespan(scope, receive, send):
        assert scope["type"] == "http"
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    app = Cheema()
    app.mount("/n", no_lifespan, lifespan=True)
    with TestClient(app) as c:
        assert c.get("/n/").status_code == 204


def test_lifespan_false_opts_out():
    child = Cheema()
    events = []

    @child.on_event("startup")
    async def up():
        events.append("up")

    app = Cheema()
    app.mount("/c", child, lifespan=False)
    with TestClient(app):
        pass
    assert events == []


def test_mount_host_forwards_lifespan():
    child = Cheema()
    events = []

    @child.on_event("startup")
    async def up():
        events.append("up")

    app = Cheema()
    app.mount_host("api.example.com", child)
    with TestClient(app):
        pass
    assert events == ["up"]


def test_mounted_lifespan_handle_reports_unexpected_message():
    async def wrong(scope, receive, send):
        await receive()
        await send({"type": "http.response.start", "status": 200})

    handle = MountedLifespan(wrong)
    with pytest.raises(RuntimeError):
        asyncio.run(handle.startup())


def test_is_starlette_app_detects_by_class_module():
    Fake = type("Starlette", (), {"__module__": "starlette.applications"})
    Sub = type("FastAPI", (Fake,), {"__module__": "fastapi.applications"})
    assert is_starlette_app(Sub())
    assert not is_starlette_app(Cheema())


def test_real_starlette_app_lifespan_and_paths():
    starlette = pytest.importorskip("starlette")
    del starlette
    import contextlib

    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    events = []

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        events.append("up")
        yield {"db": "conn"}
        events.append("down")

    async def home(request):
        return JSONResponse({"path": request.url.path, "db": request.state.db, "url": request.url_for("home").path})

    child = Starlette(routes=[Route("/", home, name="home")], lifespan=lifespan)
    app = Cheema()
    app.mount("/ui", child)
    with TestClient(app) as c:
        assert c.get("/ui/").json() == {"path": "/ui/", "db": "conn", "url": "/ui/"}
    assert events == ["up", "down"]
