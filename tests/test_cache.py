import asyncio
import json

from cheema import Cheema, MemoryCache, ResponseCacheMiddleware


async def run_http(app, method="GET", path="/", query="", headers=None, body=b""):
    sent = []
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": query.encode("utf-8"),
        "headers": headers or [],
    }
    events = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        if events:
            return events.pop(0)
        return {"type": "http.disconnect"}

    async def send(msg):
        sent.append(msg)

    await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    body_out = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start, body_out


def test_memory_cache_get_set_default():
    async def scenario():
        cache = MemoryCache()
        assert await cache.get("missing") is None
        assert await cache.get("missing", "fallback") == "fallback"
        await cache.set("a", 1)
        assert await cache.get("a") == 1

    asyncio.run(scenario())


def test_memory_cache_ttl_expiry():
    async def scenario():
        cache = MemoryCache()
        await cache.set("k", "v", ttl=0.01)
        assert await cache.get("k") == "v"
        await asyncio.sleep(0.05)
        assert await cache.get("k") is None

    asyncio.run(scenario())


def test_memory_cache_delete_and_clear():
    async def scenario():
        cache = MemoryCache()
        await cache.set("a", 1)
        await cache.set("b", 2)
        await cache.delete("a")
        assert await cache.get("a") is None
        assert await cache.get("b") == 2
        await cache.clear()
        assert await cache.get("b") is None

    asyncio.run(scenario())


def test_memory_cache_get_or_set_sync_and_async_factory():
    async def scenario():
        cache = MemoryCache()
        calls = []

        def factory():
            calls.append(1)
            return 42

        assert await cache.get_or_set("k", factory) == 42
        assert await cache.get_or_set("k", factory) == 42
        assert len(calls) == 1

        async def afactory():
            return 99

        assert await cache.get_or_set("k2", afactory) == 99

    asyncio.run(scenario())


def test_memory_cache_eviction_prefers_soonest_expiry():
    async def scenario():
        cache = MemoryCache(max_entries=2)
        await cache.set("soon", 1, ttl=1)
        await cache.set("later", 2, ttl=1000)
        await cache.set("newest", 3, ttl=1000)
        assert len(cache._store) == 2
        assert await cache.get("soon") is None
        assert await cache.get("later") == 2
        assert await cache.get("newest") == 3

    asyncio.run(scenario())


def test_response_cache_middleware_default_backend_caches():
    app = Cheema()
    app.use_asgi(ResponseCacheMiddleware(ttl_seconds=30))
    calls = {"n": 0}

    @app.get("/cached")
    async def cached():
        calls["n"] += 1
        return {"value": calls["n"]}

    s1, b1 = asyncio.run(run_http(app, path="/cached"))
    s2, b2 = asyncio.run(run_http(app, path="/cached"))
    assert s1["status"] == 200 and s2["status"] == 200
    assert json.loads(b1.decode("utf-8"))["value"] == 1
    assert json.loads(b2.decode("utf-8"))["value"] == 1
    assert calls["n"] == 1


def test_response_cache_middleware_shared_cache_visible_to_app_code():
    shared = MemoryCache()
    app = Cheema()
    app.use_asgi(ResponseCacheMiddleware(ttl_seconds=30, cache=shared))

    @app.get("/cached")
    async def cached():
        return {"value": 1}

    asyncio.run(run_http(app, path="/cached"))
    assert len(shared._store) == 1

    async def read_shared():
        key = next(iter(shared._store))
        return await shared.get(key)

    status, headers, body = asyncio.run(read_shared())
    assert status == 200
    assert json.loads(body.decode("utf-8")) == {"value": 1}


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_memory_cache_evicts_least_recently_used():
    async def scenario():
        cache = MemoryCache(max_entries=2)
        await cache.set("a", 1)
        await cache.set("b", 2)
        assert await cache.get("a") == 1  # "a" is now the most recently used
        await cache.set("c", 3)
        assert await cache.get("b") is None
        assert await cache.get("a") == 1
        assert await cache.get("c") == 3
        assert cache.stats()["evictions"] == 1

    asyncio.run(scenario())


def test_memory_cache_full_cache_drops_expired_before_lru():
    async def scenario():
        clock = FakeClock()
        cache = MemoryCache(max_entries=2, clock=clock)
        await cache.set("keep", 1)
        await cache.set("short", 2, ttl=5)
        clock.now += 10
        await cache.set("new", 3)
        assert await cache.get("keep") == 1
        assert await cache.get("new") == 3
        stats = cache.stats()
        assert stats["evictions"] == 0 and stats["expirations"] == 1

    asyncio.run(scenario())


def test_memory_cache_sweep_and_sweep_interval():
    async def scenario():
        clock = FakeClock()
        cache = MemoryCache(clock=clock)
        for i in range(5):
            await cache.set(f"k{i}", i, ttl=1 + i)
        await cache.set("forever", "x")
        clock.now += 3.5
        assert await cache.sweep() == 3
        assert cache.stats()["size"] == 3

        auto = MemoryCache(clock=clock, sweep_interval=60)
        await auto.set("old", 1, ttl=1)
        clock.now += 61
        await auto.set("fresh", 2)
        assert len(auto._store) == 1

    asyncio.run(scenario())


def test_memory_cache_reset_ttl_and_delete_keep_heap_consistent():
    async def scenario():
        clock = FakeClock()
        cache = MemoryCache(clock=clock)
        await cache.set("k", 1, ttl=1)
        await cache.set("k", 2, ttl=100)
        clock.now += 5
        assert await cache.sweep() == 0
        assert await cache.get("k") == 2
        await cache.delete("k")
        clock.now += 200
        assert await cache.sweep() == 0
        for i in range(500):
            await cache.set("same", i, ttl=10)
        assert len(cache._expiry_heap) <= 2 * len(cache._store) + 64

    asyncio.run(scenario())


def test_memory_cache_stats_counts_hits_and_misses():
    async def scenario():
        cache = MemoryCache()
        await cache.get("a")
        await cache.set("a", 1)
        await cache.get("a")
        await cache.get_or_set("a", lambda: 2)
        await cache.get_or_set("b", lambda: 2)
        stats = cache.stats()
        assert stats["hits"] == 2 and stats["misses"] == 2 and stats["sets"] == 2 and stats["size"] == 2

    asyncio.run(scenario())


def test_memory_cache_get_or_set_runs_factory_once_for_concurrent_callers():
    async def scenario():
        cache = MemoryCache()
        calls = []

        async def factory():
            calls.append(1)
            await asyncio.sleep(0.01)
            return "value"

        results = await asyncio.gather(*(cache.get_or_set("k", factory) for _ in range(10)))
        assert results == ["value"] * 10
        assert calls == [1]

    asyncio.run(scenario())


def test_memory_cache_get_or_set_shares_errors_and_does_not_cache_them():
    async def scenario():
        cache = MemoryCache()
        calls = []

        async def failing():
            calls.append(1)
            await asyncio.sleep(0.01)
            raise ValueError("boom")

        results = await asyncio.gather(*(cache.get_or_set("k", failing) for _ in range(3)), return_exceptions=True)
        assert all(isinstance(r, ValueError) for r in results)
        assert calls == [1]
        assert await cache.get_or_set("k", lambda: "ok") == "ok"

    asyncio.run(scenario())


def test_memory_cache_get_or_set_recovers_when_first_caller_is_cancelled():
    async def scenario():
        cache = MemoryCache()
        started = asyncio.Event()

        async def slow():
            started.set()
            await asyncio.sleep(10)
            return "slow"

        first = asyncio.create_task(cache.get_or_set("k", slow))
        await started.wait()
        second = asyncio.create_task(cache.get_or_set("k", lambda: "fast"))
        await asyncio.sleep(0)
        first.cancel()
        assert await second == "fast"
        assert await cache.get("k") == "fast"

    asyncio.run(scenario())
