"""Things that used to go wrong without an error."""

import json

import pytest

from cheema import (
    BackgroundTasks,
    Cheema,
    EventSourceResponse,
    Model,
    SSEEvent,
)
from cheema.testing import TestClient


class Item(Model):
    id: int


def test_routes_win_over_the_spa_fallback(tmp_path):
    (tmp_path / "index.html").write_text("<p>app</p>")
    (tmp_path / "app.js").write_text("js")
    for fallback in (True, False):
        app = Cheema()
        app.get("/api/items")(lambda: [1])
        app.mount_static("/", str(tmp_path), spa_fallback=fallback)
        client = TestClient(app)
        assert client.get("/api/items").json() == [1]
        assert client.get("/api/items/").status_code == 307
        assert client.get("/app.js").text == "js"
        missing = client.get("/settings")
        assert (missing.status_code, missing.text == "<p>app</p>") == ((200, True) if fallback else (404, False))


def test_sse_values_cannot_add_fields():
    app = Cheema()
    events = [SSEEvent(data="a\u2028b", id="1\ndata: evil", event="x\r\ny"), {"data": "one\ntwo\n"}]
    app.get("/e")(lambda: EventSourceResponse(events))
    text = TestClient(app).get("/e").content.decode("utf-8")
    assert text == "id: 1 data: evil\nevent: x y\ndata: a\u2028b\n\ndata: one\ndata: two\ndata: \n\n"


def test_204_has_no_body_and_bytes_are_sent_as_bytes():
    app = Cheema()
    app.delete("/x", status_code=204)(lambda: None)
    app.get("/b")(lambda: b"\x00raw")
    client = TestClient(app)
    deleted = client.delete("/x")
    assert (deleted.status_code, deleted.content) == (204, b"")
    reply = client.get("/b")
    assert reply.content == b"\x00raw"
    assert reply.headers["content-type"] == "application/octet-stream"


def test_generators_are_streamed_and_described():
    from typing import Iterator

    app = Cheema()

    @app.get("/sync")
    def sync_items() -> Iterator[Item]:
        yield {"id": 1}
        yield {"id": 2}

    @app.get("/filtered", response_model=Item)
    async def filtered():
        yield {"id": 1, "password": "x"}

    client = TestClient(app)
    assert client.get("/sync").content == b'{"id":1}\n{"id":2}\n'
    reply = client.get("/filtered")
    assert reply.content == b'{"id":1}\n'
    assert reply.headers["content-type"].startswith("application/x-ndjson")
    paths = app.openapi()["paths"]
    for path in ("/sync", "/filtered"):
        content = paths[path]["get"]["responses"]["200"]["content"]
        assert content == {"application/x-ndjson": {"schema": {"$ref": "#/components/schemas/Item"}}}


def test_unknown_results_are_refused_only_when_asked():
    class Thing:
        pass

    for strict, status in ((False, 200), (True, 500)):
        app = Cheema(reject_unknown_results=strict)
        app.get("/x")(lambda: {"a": [Thing()]})
        assert TestClient(app).get("/x").status_code == status


def test_upload_limit_per_route():
    app = Cheema(max_body_bytes=100)

    @app.post("/small")
    async def small(payload: dict):
        return {}

    @app.post("/big", max_body_bytes=10_000)
    async def big(payload: dict):
        return {"n": len(payload["a"])}

    client = TestClient(app)
    assert client.post("/small", json={"a": "x" * 500}).status_code == 413
    assert client.post("/big", json={"a": "x" * 500}).json() == {"n": 500}


def test_docs_page_escapes_values_and_follows_root_path():
    app = Cheema(title='A<script>"', openapi_url='/openapi.json')
    client = TestClient(app)
    html = client.get("/docs").text
    assert "<script>\"" not in html and "A&lt;script&gt;" in html
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    import asyncio

    scope = {"type": "http", "method": "GET", "path": "/redoc", "query_string": b"", "headers": [], "root_path": "/behind"}
    asyncio.run(app(scope, receive, send))
    assert b'spec-url="/behind/openapi.json"' in sent[1]["body"]


def test_bad_json_says_where_and_deep_json_is_not_a_500():
    app = Cheema()

    @app.post("/x")
    def x(payload: dict):
        return {}

    client = TestClient(app)
    bad = client.request("POST", "/x", content=b'{\n "a": }', headers={"content-type": "application/json"})
    assert bad.status_code == 422 and bad.json()["detail"]["line"] == 2
    deep = b'{"a":' * 100_000 + b"1" + b"}" * 100_000
    # Python 3.14+ can parse this depth, so it may be accepted; older versions refuse it.
    assert client.request("POST", "/x", content=deep).status_code in (200, 413, 422)


def test_strict_json():
    for strict in (False, True):
        app = Cheema(strict_json=strict)

        @app.post("/x")
        def x(payload: dict):
            return payload

        app.get("/nan")(lambda: {"v": float("nan")})
        client = TestClient(app)
        sent = client.request("POST", "/x", content=b'{"v": NaN}')
        assert sent.status_code == (422 if strict else 200)
        if strict:
            assert json.loads(client.get("/nan").content) == {"v": None}


def test_nan_parameter_error_is_valid_json():
    from cheema import Query

    app = Cheema()

    @app.get("/x")
    def x(n: float = Query(ge=0)):
        return {}

    reply = client_get = TestClient(app).get("/x", params={"n": "nan"})
    assert reply.status_code == 422
    json.loads(client_get.content, parse_constant=lambda c: pytest.fail(c))


def test_background_tasks_run_after_the_reply():
    done = []
    app = Cheema()

    @app.get("/x")
    def x(tasks: BackgroundTasks):
        tasks.add_task(done.append, 1)
        assert not done
        return {}

    assert TestClient(app).get("/x").status_code == 200
    assert done == [1]
