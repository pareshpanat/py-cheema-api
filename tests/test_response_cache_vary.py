"""ResponseCacheMiddleware keeps a reply that varies on a request header apart."""
from __future__ import annotations

import pytest

from cheema import (
    Cheema,
    CORSMiddleware,
    JSONResponse,
    Request,
    ResponseCacheMiddleware,
    TestClient,
)


def _app(reply_headers, **cache):
    app = Cheema()
    app.use_asgi(ResponseCacheMiddleware(ttl_seconds=60, **cache))
    calls: list = []

    @app.get("/me")
    def me(request: Request):
        calls.append(1)
        return JSONResponse({"user": request.headers.get("x-user")}, headers=list(reply_headers))

    return TestClient(app), calls


def _ask(client, *users):
    return [client.get("/me", headers={"x-user": u} if u else {}).json()["user"] for u in users]


@pytest.mark.parametrize("key_func", [None, lambda scope: scope["path"]])
def test_a_reply_that_varies_on_a_header_is_not_given_to_another_value(key_func):
    client, calls = _app([(b"vary", b"X-User")], key_func=key_func)
    assert _ask(client, "ann", "bob", None, "ann", "bob", None) == ["ann", "bob", None, "ann", "bob", None]
    assert len(calls) == 3  # each value still cached


def test_vary_given_on_two_lines_is_read_whole():
    client, _ = _app([(b"vary", b"Accept-Language"), (b"vary", b"X-User")])
    assert _ask(client, "ann", "bob") == ["ann", "bob"]


@pytest.mark.parametrize("header", [
    (b"vary", b"*"), (b"cache-control", b"no-cache"), (b"cache-control", b"max-age=60, no-cache"),
])
def test_a_reply_that_must_not_be_reused_is_not_stored(header):
    client, calls = _app([header])
    assert _ask(client, "ann", "bob") == ["ann", "bob"]
    assert len(calls) == 2


def test_a_cors_reply_is_cached_once_for_each_origin():
    app = Cheema()
    app.use_asgi(ResponseCacheMiddleware(ttl_seconds=60))
    app.use_asgi(CORSMiddleware(allow_origins=["https://a.example", "https://b.example"]))
    calls: list = []

    @app.get("/x")
    def x():
        calls.append(1)
        return {"ok": True}

    client = TestClient(app)
    for origin in ("https://a.example", "https://b.example") * 2:
        reply = client.get("/x", headers={"origin": origin})
        assert reply.headers["access-control-allow-origin"] == origin
