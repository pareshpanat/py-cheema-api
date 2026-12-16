import asyncio
import contextlib
import sys
import types

import pytest

from cheema import (
    AsyncTestClient,
    Cheema,
    HTTPError,
    RedirectResponse,
    Request,
    SessionMiddleware,
    WebSocket,
    login_required,
    mount_streamlit,
)
from cheema.testing import TestClient


def echo_app(log=None):
    """A tiny ASGI app that reports what it was sent."""

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                msg = await receive()
                if msg["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                else:
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] == "websocket":
            await receive()
            await send({"type": "websocket.accept"})
            user = scope.get("cheema.mount_auth")
            await send({"type": "websocket.send", "text": f"hi {user}"})
            await send({"type": "websocket.close", "code": 1000})
            return
        if log is not None:
            log.append(scope)
        body = f'{{"path":"{scope["path"]}","root":"{scope.get("root_path", "")}","user":"{scope.get("cheema.mount_auth")}"}}'.encode()
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": body})

    return app


def test_mount_auth_allows_refuses_and_redirects():
    app = Cheema()

    async def gate(req: Request):
        token = req.headers.get("x-token")
        if token == "ok":
            return "ann"
        if token == "forbidden":
            raise HTTPError(403, "Nope")
        if token == "login":
            return RedirectResponse("/login", status=303)
        return False

    app.mount("/sub", echo_app(), auth=gate)
    app.mount("/open", echo_app())
    client = TestClient(app)

    ok = client.get("/sub/page", headers={"x-token": "ok"})
    assert ok.status_code == 200
    assert ok.json() == {"path": "/page", "root": "/sub", "user": "ann"}

    refused = client.get("/sub/page")
    assert refused.status_code == 401
    assert refused.json()["error"] == "Unauthorized"
    assert client.get("/sub/page", headers={"x-token": "forbidden"}).status_code == 403
    redirect = client.get("/sub/page", headers={"x-token": "login"})
    assert redirect.status_code == 303
    assert redirect.headers["location"] == "/login"

    assert client.get("/open/x").json()["user"] == "None"


def test_mount_auth_sync_gate_and_host_mount():
    app = Cheema()
    app.mount_host("admin.example.com", echo_app(), auth=lambda req: req.headers.get("x-token") == "ok" or False)
    client = TestClient(app)
    assert client.get("/", headers={"host": "admin.example.com"}).status_code == 401
    assert client.get("/", headers={"host": "admin.example.com", "x-token": "ok"}).json()["user"] == "True"


def test_mount_auth_gates_websockets():
    async def scenario():
        app = Cheema()
        app.mount("/sub", echo_app(), auth=lambda req: req.query_params.get("t") == "ok" or False)
        async with AsyncTestClient(app) as client:
            ws = await client.websocket_connect("/sub/ws", params={"t": "ok"})
            assert await ws.receive_text() == "hi True"
            await ws.close()
            with pytest.raises(RuntimeError):
                await client.websocket_connect("/sub/ws")

    asyncio.run(scenario())


def _session_app(**gate_kwargs):
    app = Cheema()
    app.use_asgi(SessionMiddleware(secret_key="dev-secret", cookie_name="sid"))

    @app.post("/login")
    async def login(req: Request):
        req.set_session_value("user", {"name": "ann", "role": req.query_params.get("role", "viewer")})
        return {"ok": True}

    @app.websocket("/ws")
    async def ws_me(ws: WebSocket):
        await ws.accept()
        await ws.send_json({"user": ws.session.get("user")})
        await ws.close()

    app.mount("/dash", echo_app(), auth=login_required(**gate_kwargs))
    return app


def test_login_required_redirects_pages_and_refuses_the_rest():
    async def scenario():
        app = _session_app(login_url="/login")
        async with AsyncTestClient(app) as client:
            page = await client.get("/dash/report", params={"q": "a b&c"})
            assert page.status_code == 303
            assert page.headers["location"] == "/login?next=/dash/report%3Fq%3Da%2Bb%2526c"
            assert (await client.post("/dash/report")).status_code == 401
            with pytest.raises(RuntimeError):
                await client.websocket_connect("/dash/_stcore/stream")

            assert (await client.post("/login")).status_code == 200
            ok = await client.get("/dash/report")
            assert ok.status_code == 200
            assert "ann" in ok.json()["user"]
            ws = await client.websocket_connect("/dash/_stcore/stream")
            assert "ann" in await ws.receive_text()
            await ws.close()
            # A WebSocket handler of the main app can read the session too.
            me = await client.websocket_connect("/ws")
            assert (await me.receive_json())["user"]["name"] == "ann"
            await me.close()

    asyncio.run(scenario())


def test_login_required_check_and_options():
    async def scenario():
        app = _session_app(check=lambda user: user["role"] == "admin")
        async with AsyncTestClient(app) as client:
            assert (await client.get("/dash/")).status_code == 401
            await client.post("/login")
            assert (await client.get("/dash/")).status_code == 403
            await client.post("/login", params={"role": "admin"})
            assert (await client.get("/dash/")).status_code == 200

    asyncio.run(scenario())
    with pytest.raises(ValueError):
        login_required(login_url="https://evil.example.com/login")
    gate = login_required(login_url="/auth?from=dash", next_param="back")
    req = Request({"type": "http", "method": "GET", "path": "/x", "root_path": "", "query_string": b"", "headers": []})
    assert gate(req).headers[0] == (b"location", b"/auth?from=dash&back=/x")


# ---------------------------------------------------------------- mount_streamlit


class FakeStApp:
    """Stands in for streamlit's st.App: an ASGI app with a lifespan() factory."""

    def __init__(self, script, **kwargs):
        self.script = script
        self.kwargs = kwargs
        self.events = []
        self.inner = echo_app()

    def lifespan(self):
        self.events.append("lifespan()")

        @contextlib.asynccontextmanager
        async def run(_app):
            self.events.append("start")
            yield
            self.events.append("stop")

        return run

    async def __call__(self, scope, receive, send):
        assert scope["type"] != "lifespan", "mount_streamlit forwards no lifespan scope"
        await self.inner(scope, receive, send)


def test_mount_streamlit_with_app_object():
    app = Cheema()
    st_app = FakeStApp("dash.py")
    assert mount_streamlit(app, "/dash", st_app, name="dash", auth=lambda req: req.headers.get("x-token") == "ok" or False) is st_app
    assert st_app.events == ["lifespan()"]
    with TestClient(app) as client:
        assert st_app.events == ["lifespan()", "start"]
        resp = client.get("/dash/page", headers={"x-token": "ok"})
        assert resp.json() == {"path": "/dash/page", "root": "/dash", "user": "True"}
        assert client.get("/dash/page").status_code == 401
    assert st_app.events == ["lifespan()", "start", "stop"]
    assert app.url_path_for("dash", path="/") == "/dash/"
    assert app.url_path_for("dash") == "/dash/"
    assert app.url_path_for("dash", path="reports/q 1") == "/dash/reports/q%201"


def test_mount_streamlit_from_script_path(monkeypatch):
    made = []

    class App(FakeStApp):
        def __init__(self, script, **kwargs):
            super().__init__(script, **kwargs)
            made.append(self)

    pkg = types.ModuleType("streamlit")
    mod = types.ModuleType("streamlit.starlette")
    mod.App = App
    pkg.starlette = mod
    monkeypatch.setitem(sys.modules, "streamlit", pkg)
    monkeypatch.setitem(sys.modules, "streamlit.starlette", mod)

    app = Cheema()
    st_app = mount_streamlit(app, "/dash", "dash.py", secrets={"k": "v"})
    assert made == [st_app]
    assert st_app.script == "dash.py" and st_app.kwargs == {"secrets": {"k": "v"}}
    with pytest.raises(TypeError):
        mount_streamlit(Cheema(), "/d", FakeStApp("x"), secrets={})
    with pytest.raises(TypeError):
        mount_streamlit(Cheema(), "/d", object())


def test_mount_streamlit_without_streamlit(monkeypatch):
    monkeypatch.setitem(sys.modules, "streamlit", None)
    monkeypatch.setitem(sys.modules, "streamlit.starlette", None)
    with pytest.raises(RuntimeError, match=r"py-cheema-api\[streamlit\]"):
        mount_streamlit(Cheema(), "/dash", "dash.py")


def test_one_app_mounted_twice_keeps_each_mounts_gate():
    app = Cheema()
    docs = echo_app()
    app.mount("/public", docs)
    app.mount("/internal", docs, auth=lambda req: req.headers.get("x-token") == "ok" or False)
    client = TestClient(app)
    assert client.get("/public/x").status_code == 200
    assert client.get("/internal/x").status_code == 401
    assert client.get("/internal/x", headers={"x-token": "ok"}).status_code == 200

    other = Cheema()
    other.mount("/internal", docs, auth=lambda req: False)
    other.mount("/public", docs)
    client = TestClient(other)
    assert client.get("/public/x").status_code == 200
    assert client.get("/internal/x").status_code == 401
