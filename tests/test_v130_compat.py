"""Behaviour found by comparing 1.3.0 with 1.2.2 and by running it on a real server."""

import asyncio
from typing import Annotated, Optional

from cheema import (
    Body,
    Cheema,
    Depends,
    EventSourceResponse,
    HTTPError,
    Model,
    Query,
    SSEEvent,
    StructuredLoggingMiddleware,
    TestClient,
    WebSocket,
)

JSON = {"content-type": "application/json"}


class Item(Model):
    name: str


def test_optional_embedded_value_that_is_not_sent_is_its_default():
    app = Cheema()

    @app.post("/x")
    def x(a: int = Body(embed=True), b: str = Body(default="z")):
        return [a, b]

    assert TestClient(app).request("POST", "/x", content=b'{"a":1}', headers=JSON).json() == [1, "z"]


def test_routes_that_registered_before_still_register():
    app = Cheema()

    @app.get("/{id}/{id}")
    def twice(id: str):
        return [id]

    @app.get("/lit/a{b}{c}")
    def literal():
        return ["literal"]

    @app.get("/two/{a}{b}")
    def joined(request_id: str = ""):
        return ["joined"]

    client = TestClient(app)
    assert client.get("/x/y").json() == ["y"]
    assert client.get("/lit/a{b}{c}").json() == ["literal"]
    assert client.get("/two/anything").json() == ["joined"]


def test_query_string_value_still_reaches_a_dict_and_other_body_params_stay_unwrapped():
    app = Cheema()

    @app.post("/x")
    def x(item: Item, extra: dict):
        return [item.name, extra]

    @app.post("/dep")
    def dep(value=Depends(_dict_dependency)):
        return [value]

    client = TestClient(app)
    assert client.request("POST", "/x?extra=abc", content=b'{"name":"n"}', headers=JSON).json() == ["n", "abc"]
    assert client.request("POST", "/x", content=b'{"item":{"name":"n"},"extra":{"a":1}}', headers=JSON).json() == ["n", {"a": 1}]
    assert client.request("POST", "/dep?extra=abc").json() == ["abc"]
    assert client.request("POST", "/dep", content=b'{"a":1}', headers=JSON).json() == [{"a": 1}]


def _dict_dependency(extra: dict):
    return extra


def test_a_model_without_a_marker_is_not_read_from_query_fields():
    app = Cheema()

    @app.get("/x")
    def x(f: Optional[Item] = None):
        return [repr(f)]

    @app.get("/q")
    def q(f: Annotated[Item, Query()]):
        return [f.name]

    client = TestClient(app)
    assert client.get("/x?f=1").json() == ["'1'"]
    assert client.get("/x?name=n").json() == ["None"]
    assert client.get("/q?name=n").json() == ["n"]


def test_dict_body_is_documented_as_an_object():
    app = Cheema()

    @app.post("/x")
    def x(payload: dict):
        return {}

    schema = app.openapi()["paths"]["/x"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert schema == {"type": "object"}


def test_a_static_mount_still_covers_the_built_in_docs(tmp_path):
    (tmp_path / "index.html").write_text("spa")
    app = Cheema()
    app.mount_static("/", str(tmp_path), spa_fallback=True)

    @app.get("/api")
    def api():
        return {"a": 1}

    client = TestClient(app)
    for path in ("/docs", "/redoc", "/page"):
        assert client.get(path).text == "spa"
    assert client.get("/openapi.json").status_code == 404  # no such file, as in 1.2.2
    assert client.get("/api").json() == {"a": 1}


def test_204_and_304_never_send_a_body():
    app = Cheema()

    def replies():
        yield 1

    for name, value in (("dict", lambda: {"a": 1}), ("bytes", lambda: b"x"), ("gen", replies)):
        for status in (204, 304):
            app.get(f"/{name}{status}", status_code=status)(value if name == "gen" else _returning(value))
    client = TestClient(app)
    for name in ("dict", "bytes", "gen"):
        for status in (204, 304):
            for method in ("GET", "HEAD"):
                reply = client.request(method, f"/{name}{status}")
                assert (reply.status_code, reply.content) == (status, b"")
                assert "content-length" not in reply.headers


def _returning(value):
    def handler():
        return value()

    return handler


def test_generator_replies_send_each_item_as_it_is_made():
    app = Cheema()

    @app.get("/x")
    def x():
        yield 1
        yield 2

    bodies: list[bytes] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            bodies.append(message["body"])

    asyncio.run(app({"type": "http", "method": "GET", "path": "/x", "query_string": b"", "headers": []}, receive, send))
    assert bodies == [b"1\n", b"2\n"]


def test_server_sent_events_send_only_response_model_fields():
    class Out(Model):
        a: int

    app = Cheema()
    full = {"a": 1, "secret": "s"}

    @app.get("/yield", response_model=Out, response_class=EventSourceResponse)
    def yielding():
        yield full
        yield SSEEvent(data=full, event="e")

    @app.get("/returned", response_model=list[Out], response_class=EventSourceResponse)
    def returned():
        return (item for item in [full, "text"])

    client = TestClient(app)
    assert client.get("/yield").text == 'data: {"a":1}\n\nevent: e\ndata: {"a":1}\n\n'
    assert client.get("/returned").text == 'data: {"a":1}\n\ndata: text\n\n'


def _websocket(app, path, incoming):
    sent: list[dict] = []
    messages = [{"type": "websocket.connect"}, *incoming]

    async def receive():
        return messages.pop(0)

    async def send(message):
        sent.append(message)

    asyncio.run(app({"type": "websocket", "path": path, "query_string": b"", "headers": []}, receive, send))
    return sent


def test_refusing_websocket_dependency_closes_with_1008():
    app = Cheema()

    def refuse():
        raise HTTPError(401, "no")

    @app.websocket("/ws")
    async def ws(socket: WebSocket, user=Depends(refuse)):
        await socket.accept()

    assert [(m["type"], m.get("code")) for m in _websocket(app, "/ws", [])] == [("websocket.close", 1008)]


def test_a_client_closing_a_websocket_is_not_logged_as_an_error():
    app = Cheema()
    events: list = []
    app.use_asgi(StructuredLoggingMiddleware(events.append))

    @app.websocket("/ws")
    async def ws(socket: WebSocket):
        await socket.accept()
        while (await socket.receive()).get("type") != "websocket.disconnect":
            pass

    _websocket(app, "/ws", [{"type": "websocket.disconnect", "code": 1000}])
    assert [e.status_code for e in events] == [1000]


def test_require_content_type_accepts_what_the_route_reads():
    app = Cheema(require_content_type=True)

    @app.post("/form")
    def form(a: str = Body(embed=True, media_type="multipart/form-data"), b: str = Body(embed=True, media_type="multipart/form-data")):
        return [a, b]

    @app.post("/raw")
    async def raw(data: bytes = Body(default=b"", media_type="application/octet-stream")):
        return len(data)

    client = TestClient(app)
    body = b'--x\r\nContent-Disposition: form-data; name="a"\r\n\r\n1\r\n--x\r\nContent-Disposition: form-data; name="b"\r\n\r\n2\r\n--x--\r\n'
    assert client.request("POST", "/form", content=body, headers={"content-type": "multipart/form-data; boundary=x"}).json() == ["1", "2"]
    assert client.request("POST", "/raw", content=b"{}", headers=JSON).json() == 2
    assert client.request("POST", "/form", content=body, headers=JSON).status_code == 415


def test_a_single_arrow_record_batch_is_filtered_like_a_table():
    class Out(Model):
        a: int

    class Batch:  # what a pyarrow.RecordBatch offers, so pyarrow isn't needed here
        schema = None
        column_names = ["a", "secret"]
        num_columns = 2

        def to_pylist(self):
            return [{"a": 1, "secret": "s"}]

    app = Cheema()

    @app.get("/x", response_model=list[Out])
    def x():
        return Batch()

    assert TestClient(app).get("/x").json() == [{"a": 1}]


def test_upload_names_are_read_as_utf8_when_asked():
    from cheema import File, UploadFile

    for utf8, expected in ((False, "caf\u00c3\u00a9.txt"), (True, "caf\u00e9.txt")):
        app = Cheema(utf8_filenames=utf8)

        @app.post("/up")
        def up(f: UploadFile = File()):
            return f.filename

        client = TestClient(app)
        assert client.request("POST", "/up", files={"f": ("caf\u00e9.txt", b"x")}).text == expected
