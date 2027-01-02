import http.client
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from cheema import (
    APIRouter,
    AsyncTestClient,
    Cheema,
    HTTPSRedirectMiddleware,
    PrometheusMiddleware,
    Request,
    WebSocket,
)
from cheema.logs import LoggingMiddleware, access_logger
from cheema.testing import MCPTestClient, TestClient


def behind(app, root="/api", *, old_server=False, **extra):
    """Calls ``app`` as a server with ``--root-path`` does: the root path goes in front of ``path``."""

    async def server(scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            sent = scope["path"] if old_server else root + scope["path"]
            scope = {**scope, "root_path": root, "path": sent, "raw_path": sent.encode(), **extra}
        await app(scope, receive, send)

    return server


async def echo(scope, receive, send):
    body = f'{scope["path"]} {scope["raw_path"].decode()} {scope["root_path"]}'.encode()
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": body})


def where(**kwargs):
    app = Cheema(**kwargs)

    @app.get("/w")
    async def w(req: Request):
        return [req.path, req.scope["raw_path"].decode(), req.scope["root_path"], str(req.url_for("w"))]

    @app.get("/slash/")
    async def slash():
        return "slash"

    return app


def test_routes_docs_and_redirects_answer_behind_a_root_path():
    app = where()
    for old_server in (False, True):
        c = TestClient(behind(app, old_server=old_server))
        r = c.get("/w", headers={"host": "h"})
        assert r.json() == ["/w", "/w", "/api", "http://h/api/w"]
        assert c.get("/slash").headers["location"] == "/api/slash/"
        assert '"/api/openapi.json"' in c.get("/docs").text
        assert c.get("/openapi.json").status_code == 200
        assert c.get("/nope").status_code == 404


def test_root_path_may_end_with_a_slash():
    r = TestClient(behind(where(), "/api/")).get("/w", headers={"host": "h"})
    assert r.json() == ["/w", "/w", "/api", "http://h/api/w"]


def test_without_a_root_path_nothing_changes():
    c = TestClient(where())
    assert c.get("/w").status_code == 500  # no raw_path in the test client's scope
    assert c.get("/slash").headers["location"] == "/slash/"


def test_only_whole_segments_are_taken_off():
    app = Cheema()

    @app.get("/apiary")
    async def apiary():
        return 1

    assert TestClient(behind(app, old_server=True)).get("/apiary").status_code == 200


def test_a_route_that_spells_out_the_root_path_has_one_address():
    app = where()

    @app.get("/api/{kind}")
    async def x(req: Request):
        return req.path

    c = TestClient(behind(app))
    assert c.get("/x").text == "/api/x"
    for path in ("/api/x", "//api/x", "/api//x", "/api/x/"):
        assert c.get(path).status_code == 404


def test_an_app_that_spells_out_its_root_path_keeps_working(tmp_path):
    (tmp_path / "a.txt").write_text("file")
    router = APIRouter(prefix="/api")

    @router.get("/x")
    async def x(req: Request):
        return [req.path, req.scope["root_path"]]

    @router.get("/items/{n}")
    async def item(n: int):
        return n

    @router.get("/slash/")
    async def slash():
        return 1

    child = Cheema()

    @child.get("/x")
    async def child_x():
        return "child"

    app = Cheema(docs_url="/api/docs", openapi_url="/api/openapi.json")
    app.include_router(router)
    app.mount_static("/api/static", str(tmp_path))
    app.mount("/api/sub", child)
    app.use_asgi(PrometheusMiddleware(endpoint="/api/metrics"))
    c = TestClient(behind(app))
    assert c.get("/x").json() == ["/api/x", "/api"]
    assert c.get("/items/3").json() == 3
    assert c.get("/slash").headers["location"] == "/api/slash/"
    assert c.get("/static/a.txt").text == "file"
    assert c.get("/sub/x").text == "child"
    assert c.get("/metrics").status_code == 200
    assert '"/api/openapi.json"' in c.get("/docs").text
    assert c.get("/openapi.json").status_code == 200


def test_a_catch_all_route_gets_the_path_without_the_root_path():
    app = Cheema()

    @app.get("/{rest:path}")
    async def rest(rest: str):
        return rest

    assert TestClient(behind(app)).get("/a/b").text == "a/b"


def test_mounted_apps_get_the_paths_they_expect():
    child = where()

    @child.get("/sub/w", name="inner")
    async def inner():
        return "inner"

    app = Cheema()
    app.mount("/sub", child)
    app.mount("/full", echo, full_path=True)
    app.mount("/cut", echo)
    app.mount_host("host.test", echo)
    app.mount_host("child.test", child)
    c = TestClient(behind(app))
    assert c.get("/sub/w", headers={"host": "h"}).json() == ["/w", "/sub/w", "/api/sub", "http://h/api/sub/w"]
    assert c.get("/sub/sub/w").text == "inner"  # the prefix is taken off once
    assert c.get("/sub/slash").headers["location"] == "/api/sub/slash/"
    assert c.get("/full/a").text == "/api/full/a /api/full/a /api/full"
    assert c.get("/cut/a").text == "/a /cut/a /api/cut"
    # An app that answers for a whole host still gets exactly what the server sent.
    assert c.get("/a", headers={"host": "host.test"}).text == "/api/a /api/a /api"
    assert c.get("/w", headers={"host": "child.test"}).json()[0] == "/w"


def test_an_app_mounted_at_the_root_still_gets_what_the_server_sent():
    app = Cheema(docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/", echo)
    assert TestClient(behind(app)).get("/a").text == "/api/a /api/a /api"


def test_a_host_mounted_child_that_spells_out_the_root_path_affects_only_its_host():
    child, app = Cheema(), where()

    @child.get("/api/w")
    async def w():
        return "child"

    app.mount_host("child.test", child)
    c = TestClient(behind(app))
    assert c.get("/w", headers={"host": "child.test"}).text == "child"
    assert c.get("/w", headers={"host": "h"}).json()[0] == "/w"


def test_inside_a_starlette_app_and_back_again():
    pytest.importorskip("starlette")
    from starlette.applications import Starlette
    from starlette.routing import Mount

    inner = where()
    starlette = Starlette(routes=[Mount("/in", app=inner)])
    url = {"headers": {"host": "h"}}
    assert TestClient(behind(starlette, "")).get("/in/w", **url).json() == ["/w", "/w", "/in", "http://h/in/w"]
    outer = Cheema()
    outer.mount("/out", starlette)
    assert TestClient(behind(outer, "")).get("/out/in/w", **url).json() == ["/w", "/w", "/out/in", "http://h/out/in/w"]
    assert TestClient(behind(outer)).get("/out/in/w", **url).json() == ["/w", "/w", "/api/out/in", "http://h/api/out/in/w"]


async def _ws(app, path):
    async with AsyncTestClient(app) as c:
        ws = await c.websocket_connect(path)
        return await ws.receive_text()


def test_websockets_behind_a_root_path():
    import asyncio

    app, child = Cheema(), Cheema()

    @child.websocket("/ws")
    @app.websocket("/ws")
    async def ws(ws: WebSocket):
        await ws.accept()
        await ws.send_text(ws.path)

    app.mount("/sub", child)
    assert asyncio.run(_ws(behind(app), "/ws")) == "/ws"
    assert asyncio.run(_ws(behind(app), "/sub/ws")) == "/ws"


def test_middleware_sees_the_path_without_the_root_path():
    app = where()
    app.use_asgi(HTTPSRedirectMiddleware())
    r = TestClient(behind(app, scheme="http")).get("/w", headers={"host": "h"})
    assert r.headers["location"] == "https://h/api/w"


def test_access_log_has_the_prefix_once(caplog):
    app = where()
    app.use_asgi(LoggingMiddleware())
    child = where()
    app.mount("/sub", child)
    with caplog.at_level("INFO", logger=access_logger.name):
        c = TestClient(behind(app))
        c.get("/w")
        c.get("/sub/w")
    assert [(r.http["path"], r.http["route"]) for r in caplog.records if hasattr(r, "http")] == [("/api/w", "/w"), ("/api/sub/w", "/sub/w")]


def test_mcp_tools_work_behind_a_root_path():
    app = Cheema()

    @app.get("/api/thing", summary="A route under the same name as the root path")
    async def thing():
        return {"thing": 1}

    @app.get("/other", summary="Another")
    async def other():
        return {"other": 1}

    app.add_mcp(include=["thing", "other"])
    with MCPTestClient(behind(app)) as mcp:
        for name in ("thing", "other"):
            assert mcp.request("tools/call", {"name": name, "arguments": {}})["structuredContent"] == {name: 1}


def test_run_with_a_root_path(tmp_path):
    pytest.importorskip("uvicorn")
    (tmp_path / "rp_app.py").write_text("from cheema import Cheema\napp = Cheema()\n@app.get('/x')\nasync def x():\n    return 1\n")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent)}
    args = [sys.executable, "-m", "cheema", "run", "rp_app:app", "--host", "127.0.0.1", "--port", str(port), "--root-path", "/api"]
    server = subprocess.Popen(args, cwd=tmp_path, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(200):
            try:
                found = []
                for path in ("/x", "/docs", "/api/x"):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request("GET", path)
                    found.append(conn.getresponse().status)
                    conn.close()
                break
            except OSError:
                assert server.poll() is None
                time.sleep(0.05)
    finally:
        server.terminate()
        server.wait(10)
    assert found == [200, 200, 404]
