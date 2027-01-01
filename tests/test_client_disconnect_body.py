"""A client that leaves while sending its body must not hang the server or pass on half of it."""
import asyncio

import pytest

from cheema import Cheema, File, UploadFile
from cheema.models import Model


class Item(Model):
    name: str


def _run(app, path, content_type, first_chunk):
    events = [{"type": "http.request", "body": first_chunk, "more_body": True}]
    sent, calls = [], 0

    async def receive():
        nonlocal calls
        calls += 1
        assert calls < 20, "kept reading after the client disconnected"
        return events.pop(0) if events else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": path, "query_string": b"",
             "headers": [(b"content-type", content_type.encode())], "client": ("127.0.0.1", 1)}
    asyncio.run(app(scope, receive, send))
    return sent[0]["status"]


@pytest.mark.parametrize("content_type", ["application/json", "application/x-www-form-urlencoded"])
def test_cut_off_body_is_refused(content_type):
    app, seen = Cheema(), []

    @app.post("/items")
    def items(item: Item):
        seen.append(item)
        return item

    assert _run(app, "/items", content_type, b'{"n') == 400
    assert not seen


def test_cut_off_upload_never_reaches_the_handler():
    app, seen = Cheema(), []

    @app.post("/up")
    def up(f: UploadFile = File()):
        seen.append(f.size)
        return {"size": f.size}

    head = b'--B\r\nContent-Disposition: form-data; name="f"; filename="a.csv"\r\n\r\n'
    assert _run(app, "/up", "multipart/form-data; boundary=B", head + b"row\n" * 50) == 400
    assert not seen
