import asyncio

import pytest

from cheema import (
    APIRouter,
    CacheBackend,
    Cheema,
    Depends,
    HTTPException,
    MemoryCache,
    Request,
    Response,
    RouteCache,
    TestClient,
    cached,
    make_etag,
)
from cheema.cache import default_cache, etag_matches


def make_app(**route_kwargs):
    calls = {"n": 0}
    app = Cheema(cache=MemoryCache())

    @app.get("/items", **route_kwargs)
    async def items(request: Request):
        calls["n"] += 1
        return {"n": calls["n"], "q": dict(request.query_params)}

    return app, calls


# --- MemoryCache tags -------------------------------------------------------


def test_memory_cache_tags_and_invalidate():
    async def run():
        cache = MemoryCache()
        await cache.set("a", 1, tags=["products", "p1"])
        await cache.set("b", 2, tags=["products"])
        await cache.set("user:1", 3)
        await cache.set("user:2", 4)
        assert cache.stats()["tags"] == 2
        assert await cache.invalidate(tag="p1") == 1
        assert await cache.get("a") is None and await cache.get("b") == 2
        assert await cache.invalidate(tags=["products", "missing"]) == 1
        assert await cache.invalidate(prefix="user:") == 2
        assert cache.stats()["tags"] == 0 and cache.stats()["size"] == 0
        assert await cache.invalidate() == 0

    asyncio.run(run())


def test_memory_cache_tag_index_follows_eviction_and_overwrite():
    async def run():
        cache = MemoryCache(max_entries=1)
        await cache.set("a", 1, tags=["t"])
        await cache.set("b", 2, tags=["u"])  # evicts "a"
        assert await cache.get("a") is None
        assert await cache.invalidate(tag="t") == 0
        await cache.set("b", 3)  # overwrite without tags drops old tags
        assert await cache.invalidate(tag="u") == 0 and await cache.get("b") == 3
        await cache.set("b", 4, tags=["v"])
        await cache.delete("b")
        assert cache.stats()["tags"] == 0
        await cache.set("c", 5, tags=["w"])
        await cache.clear()
        assert cache.stats()["tags"] == 0

        clock = {"t": 0.0}
        timed = MemoryCache(clock=lambda: clock["t"])
        await timed.set("x", 1, ttl=1, tags=["gone"])
        clock["t"] = 5.0
        assert await timed.get("x") is None
        assert timed.stats()["tags"] == 0

    asyncio.run(run())


def test_memory_cache_get_or_set_with_tags():
    async def run():
        cache = MemoryCache()

        async def make():
            return "v"

        assert await cache.get_or_set("k", make, ttl=30, tags=["grp"]) == "v"
        assert await cache.invalidate(tag="grp") == 1

    asyncio.run(run())


# --- route cache ------------------------------------------------------------


def test_route_cache_serves_repeat_requests_without_running_handler():
    app, calls = make_app(cache=30)
    client = TestClient(app)
    first = client.get("/items?b=2&a=1")
    second = client.get("/items?a=1&b=2")  # same query, other order
    assert first.json() == second.json() == {"n": 1, "q": {"a": "1", "b": "2"}}
    assert calls["n"] == 1
    assert first.headers["etag"] == second.headers["etag"]
    assert "cache-control" not in first.headers
    client.get("/items?a=2")
    assert calls["n"] == 2


def test_route_cache_etag_and_304():
    app, calls = make_app(cache=True)
    client = TestClient(app)
    res = client.get("/items")
    etag = res.headers["etag"]
    assert etag == make_etag(res.content)
    not_modified = client.get("/items", headers={"if-none-match": etag})
    assert not_modified.status_code == 304 and not_modified.content == b""
    assert not_modified.headers["etag"] == etag
    assert client.get("/items", headers={"if-none-match": '"other", W/' + etag}).status_code == 304
    assert client.get("/items", headers={"if-none-match": '"other"'}).status_code == 200
    assert calls["n"] == 1


def test_etag_helpers():
    assert make_etag(b"abc") == make_etag("abc")
    assert make_etag(b"abc", weak=True).startswith('W/"')
    tag = make_etag(b"abc")
    assert etag_matches(tag, tag)
    assert etag_matches("*", tag)
    assert etag_matches("W/" + tag, tag)
    assert etag_matches('"x", ' + tag, tag)
    assert not etag_matches(None, tag)
    assert not etag_matches('"x"', tag)


def test_route_cache_control_header():
    app, _ = make_app(cache=RouteCache(ttl=120, cache_control=True))
    assert TestClient(app).get("/items").headers["cache-control"] == "max-age=120"
    app, _ = make_app(cache=RouteCache(ttl=120, cache_control="public, max-age=60", etag=False))
    res = TestClient(app).get("/items")
    assert res.headers["cache-control"] == "public, max-age=60" and "etag" not in res.headers


def test_route_cache_declared_vary():
    app, calls = make_app(cache=RouteCache(ttl=30, vary=("accept-language",)))
    client = TestClient(app)
    client.get("/items", headers={"accept-language": "en"})
    client.get("/items", headers={"accept-language": "en"})
    client.get("/items", headers={"accept-language": "fr"})
    assert calls["n"] == 2
    assert "accept-language" in client.get("/items", headers={"accept-language": "fr"}).headers["vary"].lower()
    assert calls["n"] == 2


def test_route_cache_follows_vary_set_by_handler():
    calls = {"n": 0}
    app = Cheema(cache=MemoryCache())

    @app.get("/greet", cache=30)
    async def greet(request: Request):
        calls["n"] += 1
        lang = request.headers.get("accept-language", "en")
        return Response(200, headers=[(b"vary", b"Accept-Language")], body=f"hi {lang}".encode())

    client = TestClient(app)
    assert client.get("/greet", headers={"accept-language": "en"}).text == "hi en"
    assert client.get("/greet", headers={"accept-language": "fr"}).text == "hi fr"
    assert client.get("/greet", headers={"accept-language": "en"}).text == "hi en"
    assert client.get("/greet", headers={"accept-language": "fr"}).text == "hi fr"
    assert calls["n"] == 2


@pytest.mark.parametrize(
    "headers",
    [[(b"vary", b"*")], [(b"set-cookie", b"a=1")], [(b"cache-control", b"no-store")], [(b"Cache-Control", b"private, max-age=5")]],
)
def test_route_cache_skips_uncacheable_responses(headers):
    calls = {"n": 0}
    app = Cheema(cache=MemoryCache())

    @app.get("/x", cache=30)
    async def x():
        calls["n"] += 1
        return Response(200, headers=headers, body=b"ok")

    client = TestClient(app)
    client.get("/x")
    client.get("/x")
    assert calls["n"] == 2


def test_route_cache_skips_errors_and_authorized_requests():
    calls = {"n": 0}
    app = Cheema(cache=MemoryCache())

    @app.get("/maybe", cache=30)
    async def maybe(fail: int = 0):
        calls["n"] += 1
        if fail:
            raise HTTPException(404, "nope")
        return {"ok": True}

    client = TestClient(app)
    client.get("/maybe?fail=1")
    client.get("/maybe?fail=1")
    assert calls["n"] == 2
    client.get("/maybe", headers={"authorization": "Bearer t"})
    client.get("/maybe", headers={"authorization": "Bearer t"})
    assert calls["n"] == 4

    app2, calls2 = make_app(cache=RouteCache(ttl=30, skip_authorized=False, vary=("authorization",)))
    c2 = TestClient(app2)
    c2.get("/items", headers={"authorization": "Bearer a"})
    c2.get("/items", headers={"authorization": "Bearer a"})
    c2.get("/items", headers={"authorization": "Bearer b"})
    assert calls2["n"] == 2


def test_route_cache_still_runs_dependencies_on_a_hit():
    checks = {"n": 0}

    async def require_key(request: Request):
        checks["n"] += 1
        if request.headers.get("x-key") != "ok":
            raise HTTPException(401, "missing key")
        return True

    app = Cheema(cache=MemoryCache())
    calls = {"n": 0}

    @app.get("/secret", cache=30, dependencies=[Depends(require_key)])
    async def secret():
        calls["n"] += 1
        return {"secret": 1}

    client = TestClient(app)
    assert client.get("/secret", headers={"x-key": "ok"}).status_code == 200
    assert client.get("/secret", headers={"x-key": "ok"}).status_code == 200
    assert client.get("/secret").status_code == 401
    assert calls["n"] == 1 and checks["n"] == 3


def test_route_cache_custom_key_tags_and_invalidation():
    app = Cheema(cache=MemoryCache())
    calls = {"n": 0}

    def tags(request):
        return ["products", "product:" + request.path_params["pid"]]

    @app.get("/products/{pid}", cache=RouteCache(ttl=300, tags=tags))
    async def product(pid: str):
        calls["n"] += 1
        return {"pid": pid, "n": calls["n"]}

    @app.get("/report", cache=RouteCache(ttl=300, key=lambda request: "report", tags=("reports",)))
    async def report(page: int = 1):
        calls["n"] += 1
        return {"page": page}

    client = TestClient(app)
    client.get("/products/1")
    client.get("/products/2")
    client.get("/products/1")
    assert calls["n"] == 2
    assert asyncio.run(app.cache.invalidate(tag="product:1")) >= 1
    assert client.get("/products/1").json()["n"] == 3
    assert client.get("/products/2").json()["n"] == 2

    assert client.get("/report?page=1").json() == {"page": 1}
    assert client.get("/report?page=9").json() == {"page": 1}  # key ignores the query
    asyncio.run(app.cache.invalidate(tag="reports"))
    assert client.get("/report?page=9").json() == {"page": 9}


def test_route_cache_on_included_routers():
    router = APIRouter(prefix="/v1")
    calls = {"n": 0}

    @router.get("/ping", cache=30)
    async def ping():
        calls["n"] += 1
        return {"pong": True}

    app = Cheema(cache=MemoryCache())
    app.include_router(router)
    client = TestClient(app)
    client.get("/v1/ping")
    client.get("/v1/ping")
    assert calls["n"] == 1


def test_route_cache_rejects_unsafe_methods_and_bad_values():
    app = Cheema()
    with pytest.raises(ValueError):

        @app.post("/x", cache=30)
        async def x():
            return {}

    with pytest.raises(ValueError):
        RouteCache.coerce(0)
    with pytest.raises(TypeError):
        RouteCache.coerce("soon")
    assert RouteCache.coerce(None) is None and RouteCache.coerce(False) is None
    assert RouteCache.coerce(True).ttl == 60.0
    rc = RouteCache(ttl=5)
    assert RouteCache.coerce(rc) is rc


def test_app_cache_defaults_to_shared_cache():
    assert Cheema().cache is default_cache


# --- @cached ----------------------------------------------------------------


def test_cached_decorator_basics():
    cache = MemoryCache()
    calls = []

    @cached(ttl=60, cache=cache, tags=["prices"])
    async def price(sku, *, currency="USD"):
        calls.append((sku, currency))
        return f"{sku}-{currency}-{len(calls)}"

    async def run():
        assert await price("a") == "a-USD-1"
        assert await price("a") == "a-USD-1"
        assert await price("a", currency="EUR") == "a-EUR-2"
        assert await price("b") == "b-USD-3"
        await price.invalidate("a")
        assert await price("a") == "a-USD-4"
        assert price.cache_key("a").startswith("cheema:fn:")
        await cache.invalidate(tag="prices")
        assert await price("b") == "b-USD-5"
        await price.cache_clear()
        assert await price("a") == "a-USD-6"

    asyncio.run(run())


def test_cached_single_flight_and_errors_not_cached():
    cache = MemoryCache()
    calls = {"n": 0}

    @cached(ttl=60, cache=cache)
    async def slow(x):
        calls["n"] += 1
        await asyncio.sleep(0.01)
        return x * 2

    fails = {"n": 0}

    @cached(ttl=60, cache=cache)
    async def flaky():
        fails["n"] += 1
        raise RuntimeError("down")

    async def run():
        results = await asyncio.gather(*(slow(2) for _ in range(5)))
        assert results == [4] * 5 and calls["n"] == 1
        for _ in range(2):
            with pytest.raises(RuntimeError):
                await flaky()
        assert fails["n"] == 2

    asyncio.run(run())


def test_cached_custom_key_namespace_and_long_args():
    cache = MemoryCache()

    @cached(ttl=60, cache=cache, key=lambda user_id, **_: f"user:{user_id}")
    async def profile(user_id, verbose=False):
        return {"id": user_id, "verbose": verbose}

    @cached(ttl=60, cache=cache, namespace="big")
    async def big(data):
        return len(data)

    async def run():
        assert await profile(1) == {"id": 1, "verbose": False}
        assert await profile(1, verbose=True) == {"id": 1, "verbose": False}  # same key
        assert profile.cache_key(1).endswith("user:1")
        assert await big("x" * 1000) == 1000
        assert len(big.cache_key("x" * 1000)) < 200
        assert big.cache_key("y").startswith("cheema:fn:big:")

    asyncio.run(run())


def test_cached_with_a_plain_backend():
    class DictBackend:
        def __init__(self):
            self.data = {}

        async def get(self, key, default=None):
            return self.data.get(key, default)

        async def set(self, key, value, *, ttl=None, tags=None):
            self.data[key] = value

        async def delete(self, key):
            self.data.pop(key, None)

        async def invalidate(self, *, tag=None, tags=None, prefix=None):
            keys = [k for k in self.data if prefix and k.startswith(prefix)]
            for k in keys:
                del self.data[k]
            return len(keys)

    backend = DictBackend()
    assert isinstance(backend, CacheBackend)
    calls = {"n": 0}

    @cached(ttl=10, cache=backend)
    async def value(x):
        calls["n"] += 1
        return x

    async def run():
        await value(1)
        await value(1)
        assert calls["n"] == 1 and len(backend.data) == 1
        await value.cache_clear()
        assert backend.data == {}

    asyncio.run(run())


def test_cached_rejects_sync_functions_and_bare_use():
    with pytest.raises(TypeError):

        @cached(ttl=5)
        def sync():
            return 1

    with pytest.raises(TypeError):

        @cached
        async def bare():
            return 1


# --- fixes found in the 1.1.0 release check ---------------------------------------------------


def test_route_cache_skips_requests_with_cookies():
    app, calls = make_app(cache=60)
    client = TestClient(app)
    client.get("/items", headers={"cookie": "session=alice"})
    client.get("/items", headers={"cookie": "session=bob"})
    assert calls["n"] == 2
    client.get("/items")
    client.get("/items")
    assert calls["n"] == 3


def test_route_cache_keys_include_the_host_and_method():
    app = Cheema(cache=MemoryCache())
    calls = {"get": 0, "head": 0}

    @app.get("/page", cache=60)
    async def page(request: Request):
        calls["get"] += 1
        return {"host": request.headers.get("host")}

    @app.head("/page", cache=60)
    async def page_head():
        calls["head"] += 1
        return Response(body=b"", status=200)

    client = TestClient(app)
    assert client.get("/page", headers={"host": "a.example.com"}).json() == {"host": "a.example.com"}
    assert client.get("/page", headers={"host": "b.example.com"}).json() == {"host": "b.example.com"}
    client.request("HEAD", "/page", headers={"host": "c.example.com"})
    assert client.get("/page", headers={"host": "c.example.com"}).json() == {"host": "c.example.com"}
    assert calls == {"get": 3, "head": 1}


def test_route_cache_hit_keeps_headers_set_by_dependencies():
    app = Cheema(cache=MemoryCache())
    calls = {"n": 0}

    async def stamp(response: Response):
        response.headers = [*list(response.headers or []), (b"x-checked", b"yes")]

    @app.get("/stamped", cache=60, dependencies=[Depends(stamp)])
    async def stamped():
        calls["n"] += 1
        return {"ok": True}

    client = TestClient(app)
    first = client.get("/stamped")
    second = client.get("/stamped")
    assert calls["n"] == 1
    assert first.headers.get("x-checked") == "yes" and second.headers.get("x-checked") == "yes"

    async def raw_get():
        sent = []
        scope = {"type": "http", "method": "GET", "path": "/stamped", "raw_path": b"/stamped", "query_string": b"", "headers": [], "root_path": "", "scheme": "http", "server": ("t", 80), "client": ("c", 1), "http_version": "1.1", "asgi": {"version": "3.0"}}

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            sent.append(message)

        await app(scope, receive, send)
        return sent[0]["headers"]

    raw = asyncio.run(raw_get())
    assert calls["n"] == 1 and [k for k, _ in raw if k.lower() == b"x-checked"] == [b"x-checked"]
