"""The test clients send and keep what a server and a browser would."""

import asyncio

import pytest

from cheema import Cheema, Depends, File, Form, Request, Response, UploadFile, WebSocket
from cheema.mcp import Progress, mcp_progress
from cheema.middleware import TrustedHostMiddleware
from cheema.testing import AsyncTestClient, MCPTestClient, TestClient


def get(app, path, **kwargs):
    """The same request with both clients."""
    first = TestClient(app).request("GET", path, **kwargs)
    second = asyncio.run(AsyncTestClient(app).request("GET", path, **kwargs))
    assert (first.status_code, first.content) == (second.status_code, second.content)
    return first


def test_paths_are_decoded_as_a_server_decodes_them():
    app = Cheema()

    @app.get("/u/{name}")
    async def user(name: str, request: Request):
        return {"name": name, "raw": request.scope["raw_path"].decode()}

    for path, name, raw in (("/u/a%20b", "a b", "/u/a%20b"), ("/u/José", "José", "/u/Jos%C3%A9"), ("/u/100%", "100%", "/u/100%"), ("/u/a b", "a b", "/u/a%20b")):
        assert get(app, path).json() == {"name": name, "raw": raw}
    assert get(app, "/u/a%2Fb").status_code == 404  # as on a server


def site():
    app = Cheema()

    @app.get("/go")
    async def go(to: str):
        return Response(status=307, headers=[(b"location", to.encode())])

    @app.post("/form")
    async def form():
        return Response(status=303, headers=[(b"location", b"/page?x=1")])

    @app.get("/page")
    async def page(request: Request, x: str = ""):
        return {"page": x, "type": request.headers.get("content-type")}

    return app


def test_redirects_to_another_site_are_not_followed():
    app = site()
    for to in ("/page?x=a%20b", "http://testserver/page?x=a%20b", "http://localhost/page?x=a%20b"):
        assert get(app, "/go", params={"to": to}, follow_redirects=True).json()["page"] == "a b"
    left = get(app, "/go", params={"to": "https://login.example.com/page"}, follow_redirects=True)
    assert left.status_code == 307 and left.headers["location"] == "https://login.example.com/page"
    own = get(app, "/go", params={"to": "https://api.example.com/page"}, headers={"Host": "api.example.com"}, follow_redirects=True)
    assert own.status_code == 200


def test_async_client_sends_files_and_follows_redirects():
    app = site()

    @app.post("/upload")
    async def upload(photo: UploadFile = File(), title: str = Form(default="")):
        return {"name": photo.filename, "size": photo.size, "title": title}

    async def run():
        client = AsyncTestClient(app)
        sent = await client.post("/upload", files={"photo": ("a.png", b"1234", "image/png")}, data={"title": "t"})
        assert sent.json() == {"name": "a.png", "size": 4, "title": "t"}
        assert (await client.post("/form", json={"a": 1})).status_code == 303
        assert (await client.post("/form", json={"a": 1}, follow_redirects=True)).json() == {"page": "1", "type": None}
        with pytest.raises(TypeError, match="data= dict"):
            await client.post("/upload", files={}, json={})
        with pytest.raises(TypeError, match="unexpected keyword"):
            await client.post("/upload", nope=1)

    asyncio.run(run())


@pytest.mark.parametrize("header,kept", [
    ("sid=1; Path=/", "1"),
    ("sid=1; Max-Age=60", "1"),
    ("sid=1; Max-Age=0", None),
    ("sid=1; Max-Age=60; Expires=Thu, 01 Jan 1970 00:00:00 GMT", "1"),
    ("sid=1; Expires=Thu, 01 Jan 1970 00:00:00 GMT", None),
    ("sid=1; Expires=soon", "1"),
    ('sid=""', None),
    ("sid=", None),
    ("sid=a=b", "a=b"),
])
def test_cookies_end_when_the_server_ends_them(header, kept):
    app = Cheema()

    @app.get("/set")
    async def set_cookie():
        return Response(headers=[(b"set-cookie", header.encode())], body=b"")

    @app.get("/show")
    async def show(request: Request):
        return {"sid": request.cookies.get("sid")}

    client = TestClient(app)
    client._cookies["sid"] = "old"
    client.get("/set")
    assert client.get("/show").json() == {"sid": kept}

    async def run():
        client = AsyncTestClient(app)
        client._cookies["sid"] = "old"
        await client.get("/set")
        assert (await client.get("/show")).json() == {"sid": kept}

    asyncio.run(run())


def test_websocket_connections_are_sent_as_a_server_sends_them():
    app = Cheema()
    runs = []

    @app.websocket("/ws/{room}", subprotocols=["chat"])
    async def ws(websocket: WebSocket, room: str):
        runs.append(room)
        await websocket.accept(subprotocol=(websocket.scope["subprotocols"] or [None])[0])
        await websocket.send_json({"room": room, "query": websocket.query_params})

    async def run():
        client = AsyncTestClient(app)
        async with await client.websocket_connect("/ws/a%20b?token=t", params={"n": 1}, subprotocols=["chat"]) as session:
            assert session.subprotocol == "chat"
            assert await session.receive_json() == {"room": "a b", "query": {"token": "t", "n": "1"}}
        session = await client.websocket_connect("/ws/b")
        assert (await session.receive_json())["room"] == "b"
        await session.close()

    asyncio.run(run())
    assert runs == ["a b", "b"]


def test_the_host_header_goes_along_with_every_tool_call():
    app = Cheema()
    app.use_asgi(TrustedHostMiddleware(["api.example.com"]))
    mcp = app.add_mcp("/mcp")

    @mcp.tool()
    async def work(progress: Progress = Depends(mcp_progress)):
        """Work."""
        progress(1)
        return {"ok": True}

    agent = MCPTestClient(app, headers={"Host": "api.example.com"})
    seen = []
    assert agent.call_tool("work")["structuredContent"] == {"ok": True}
    assert agent.call_tool("work", progress=seen.append)["structuredContent"] == {"ok": True}
    assert len(seen) == 1
