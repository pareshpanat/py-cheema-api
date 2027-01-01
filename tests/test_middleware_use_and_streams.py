"""``app.use`` with ASGI middleware, and what compression and caching do with streams and ranges."""
import asyncio

import pytest

from cheema import (
    Cheema,
    CompressionMiddleware,
    CORSMiddleware,
    GZipMiddleware,
    ResponseCacheMiddleware,
    StreamingResponse,
    TestClient,
    TrustedHostMiddleware,
)


@pytest.mark.parametrize("middleware", [
    TrustedHostMiddleware(["*"]),
    CORSMiddleware(allow_origins=["*"]),
    GZipMiddleware(minimum_size=1),
])
def test_use_takes_the_apps_own_asgi_middleware(middleware):
    app = Cheema()
    app.use(middleware)

    @app.get("/")
    def index():
        return {"ok": 1}

    assert TestClient(app).get("/").json() == {"ok": 1}


def test_use_still_takes_request_middleware():
    app, seen = Cheema(), []

    @app.use
    async def mark(req, call_next):
        seen.append(req.path)
        return await call_next()

    @app.get("/")
    def index():
        return {}

    assert TestClient(app).get("/").status_code == 200
    assert seen == ["/"]


def _call(app, path, headers):
    log = []

    async def receive():
        await asyncio.sleep(3600)

    async def send(message):
        log.append(("sent", message))

    scope = {"type": "http", "method": "GET", "path": path, "query_string": b"", "headers": headers}
    asyncio.run(app(scope, receive, send))
    return log


@pytest.mark.parametrize("middleware", [
    GZipMiddleware(minimum_size=1),
    CompressionMiddleware(minimum_size=1),
    ResponseCacheMiddleware(60),
])
def test_a_stream_goes_out_as_it_is_made(middleware):
    app, sent_when_second_was_made = Cheema(), []
    app.use_asgi(middleware)
    log: list = []

    @app.get("/s")
    async def stream():
        async def chunks():
            yield "a" * 100
            sent_when_second_was_made.append(len(log))
            yield "b" * 100

        return StreamingResponse(chunks())

    async def receive():
        await asyncio.sleep(3600)

    async def send(message):
        log.append(message)

    scope = {"type": "http", "method": "GET", "path": "/s", "query_string": b"",
             "headers": [(b"accept-encoding", b"gzip")]}
    asyncio.run(app(scope, receive, send))
    assert sent_when_second_was_made == [2]  # the start and the first chunk
    assert b"".join(m.get("body", b"") for m in log) == b"a" * 100 + b"b" * 100


@pytest.mark.parametrize("middleware", [GZipMiddleware(minimum_size=1), CompressionMiddleware(minimum_size=1)])
def test_a_range_reply_is_not_compressed(middleware, tmp_path):
    (tmp_path / "a.txt").write_text("0123456789" * 100)
    app = Cheema()
    app.use_asgi(middleware)
    app.mount_static("/static", str(tmp_path))
    log = _call(app, "/static/a.txt", [(b"accept-encoding", b"gzip"), (b"range", b"bytes=0-99")])
    start = log[0][1]
    assert start["status"] == 206
    assert b"content-encoding" not in dict(start["headers"])
    assert b"".join(m.get("body", b"") for _, m in log[1:]) == b"0123456789" * 10
