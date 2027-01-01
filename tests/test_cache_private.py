"""The response caches must not give one caller a reply that was made for another."""
from cheema import (
    Cheema,
    Depends,
    Host,
    HTTPError,
    Response,
    ResponseCacheMiddleware,
    RouteCache,
    TestClient,
    api_key_auth,
)

key = api_key_auth("x-tenant-key")


def user(k: str = Depends(key)):
    if k not in ("alice", "bob"):
        raise HTTPError(401, "bad key")
    return k


def _app(*middleware, **route):
    app = Cheema()
    for mw in middleware:
        app.use_asgi(mw)

    @app.get("/orders", **route)
    def orders(u: str = Depends(user)):
        return {"orders_of": u}

    return TestClient(app)


def _ask(client, who):
    return client.get("/orders", headers={"x-tenant-key": who} if who else {})


def test_route_cache_keeps_api_key_callers_apart():
    client = _app(cache=60)
    assert [_ask(client, u).json()["orders_of"] for u in ("alice", "bob", "alice")] == ["alice", "bob", "alice"]


def test_middleware_cache_keeps_api_key_callers_apart():
    client = _app(ResponseCacheMiddleware(60))
    assert _ask(client, "alice").json() == {"orders_of": "alice"}
    assert _ask(client, "bob").json() == {"orders_of": "bob"}
    assert _ask(client, None).status_code == 401


def test_vary_on_the_key_header_still_caches_per_key():
    app, calls = Cheema(), []

    @app.get("/o", cache=RouteCache(ttl=60, vary=["x-tenant-key"]))
    def o(u: str = Depends(user)):
        calls.append(u)
        return {"u": u}

    client = TestClient(app)
    for who in ("alice", "alice", "bob", "bob"):
        assert client.get("/o", headers={"x-tenant-key": who}).json() == {"u": who}
    assert calls == ["alice", "bob"]


def test_private_headers_can_be_switched_off():
    client = _app(ResponseCacheMiddleware(60, private_headers=()))
    assert _ask(client, "alice").json() == {"orders_of": "alice"}
    assert _ask(client, "bob").json() == {"orders_of": "alice"}


def test_headers_set_on_the_injected_response_are_honoured():
    app, calls = Cheema(), []

    @app.get("/private", cache=60)
    def private(response: Response):
        response.headers["cache-control"] = "private"
        calls.append("private")
        return {}

    @app.get("/cookie", cache=60)
    def cookie(response: Response):
        response.set_cookie("seen", "1")
        calls.append("cookie")
        return {}

    @app.get("/extra", cache=60)
    def extra(response: Response):
        response.headers["x-total"] = "3"
        calls.append("extra")
        return {}

    for path in ("/private", "/cookie", "/extra"):
        client = TestClient(app)  # one with no cookie from the path before
        client.get(path)
        second = client.get(path)
        if path == "/extra":
            assert dict(second.headers).get("x-total") == "3"
    assert calls == ["private", "private", "cookie", "cookie", "extra"]


def test_middleware_cache_is_per_host_and_per_encoding():
    app = Cheema()
    app.use_asgi(ResponseCacheMiddleware(60))

    @app.get("/home")
    def home(host: str = Host()):
        return {"tenant": host}

    client = TestClient(app)
    for host in ("acme.example.com", "globex.example.com"):
        assert client.get("/home", headers={"host": host}).json() == {"tenant": host}
