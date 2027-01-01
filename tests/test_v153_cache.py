"""Route caching and ``@cached``: whose reply goes to whom, and what clears it."""

import asyncio
import functools
import gc

import pytest

from cheema import (
    BackgroundTasks,
    Cheema,
    CSRFMiddleware,
    Depends,
    JSONResponse,
    Request,
    RouteCache,
    SessionMiddleware,
    cached,
)
from cheema.cache import MemoryCache, default_cache

SECRET = "0123456789abcdefghijklmnopqrstuvwxyzABCDEF"


def ask(app, path="/", *, headers=(), query=b"", method="GET"):
    """A request with its headers exactly as given, repeated ones too: ``(status, headers, body)``."""
    scope = {
        "type": "http", "method": method, "path": path, "query_string": query,
        "headers": [(b"host", b"e.com"), *headers] if not any(k == b"host" for k, _ in headers) else list(headers),
    }
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    return sent[0]["status"], dict(sent[0]["headers"]), b"".join(m.get("body", b"") for m in sent[1:])


# --- keys


def test_every_copy_of_a_vary_header_counts():
    app = Cheema(cache=MemoryCache())

    @app.get("/", cache=RouteCache(vary=["x-tenant"]))
    def tenant(req: Request):
        return {"tenant": req.headers.get("x-tenant")}

    acme, evil = (b"x-tenant", b"acme"), (b"x-tenant", b"evil")
    assert b"acme" in ask(app, headers=[acme])[2]
    assert b"evil" in ask(app, headers=[acme, evil])[2]
    assert b"acme" in ask(app, headers=[evil, acme])[2]
    assert b"evil" in ask(app, headers=[evil])[2]
    # No value can pass for two headers, or for another set of names.
    assert b"acme&x-tenant=evil" in ask(app, headers=[(b"x-tenant", b"acme&x-tenant=evil")])[2]
    assert b"null" in ask(app)[2]
    assert b'""' in ask(app, headers=[(b"x-tenant", b"")])[2]


def test_host_and_path_can_not_be_mixed_up():
    app = Cheema(cache=MemoryCache())
    app.get("/{slug}", cache=60)(lambda slug: {"page": slug})
    app.get("/products/{slug}", cache=60)(lambda slug: {"product": slug})
    ask(app, "/shoes", headers=[(b"host", b"e.com/products")])
    assert ask(app, "/products/shoes")[2] == b'{"product":"shoes"}'


def test_the_order_of_a_repeated_query_value_counts():
    calls = []
    app = Cheema(cache=MemoryCache())

    @app.get("/", cache=60)
    def page(req: Request):
        calls.append(1)
        return req.query_params_multi

    assert ask(app, query=b"sort=b&sort=a")[2] == b'{"sort":["b","a"]}'
    assert ask(app, query=b"sort=a&sort=b")[2] == b'{"sort":["a","b"]}'
    ask(app, query=b"x=1&y=2")
    ask(app, query=b"y=2&x=1")
    assert len(calls) == 3


def test_entries_can_still_be_cleared_by_prefix():
    app = Cheema(cache=MemoryCache())
    app.get("/a/{x}", cache=RouteCache(vary=["accept-language"]))(lambda x: x)
    app.get("/b", cache=60)(lambda: "b")
    ask(app, "/a/1", headers=[(b"accept-language", b"en-US,en;q=0.9")])
    ask(app, "/b")
    assert asyncio.run(app.cache.invalidate(prefix="cheema:route:GET:e.com/a/")) == 1
    assert asyncio.run(app.cache.invalidate(prefix="cheema:route:GET:e.com/")) == 1


# --- what is not stored


def test_a_reply_that_changes_the_session_is_not_stored():
    app = Cheema(cache=MemoryCache())
    app.use_asgi(SessionMiddleware(secret_key=SECRET))
    seen = []

    @app.get("/set", cache=60)
    def starts(req: Request):
        seen.append(1)
        req.set_session_value("n", len(seen))
        return len(seen)

    @app.get("/clear", cache=60)
    def clears(req: Request):
        seen.append(1)
        req.clear_session()
        return len(seen)

    @app.get("/read", cache=60)
    def reads(req: Request):
        seen.append(1)
        return [len(seen), req.session.get("n")]

    for path in ("/set", "/clear"):
        first, second = ask(app, path), ask(app, path)
        assert first[2] != second[2]
        assert b"set-cookie" in second[1]
    assert ask(app, "/read")[2] == ask(app, "/read")[2]


def test_a_session_changed_before_the_handler_does_not_hide_its_own_change():
    app = Cheema(cache=MemoryCache())
    app.use_asgi(SessionMiddleware(secret_key=SECRET))
    seen = []

    def visit(req: Request):
        req.set_session_value("visited", True)

    @app.get("/", cache=60, dependencies=[Depends(visit)])
    def page(req: Request):
        seen.append(1)
        req.set_session_value("n", len(seen))
        return len(seen)

    assert ask(app)[2] != ask(app)[2]


def test_a_shared_session_state_counts_too():
    app = Cheema(cache=MemoryCache())
    seen = []

    def shared(inner):
        async def run(scope, receive, send):
            await inner({**scope, "cheema.session_state": {"dirty": False, "clear": False, "rotate": False}}, receive, send)

        return run

    app.use_asgi(shared)

    @app.get("/", cache=60)
    def page(req: Request):
        seen.append(1)
        req.scope["cheema.session_state"]["dirty"] = True
        return len(seen)

    assert ask(app)[2] != ask(app)[2]


def test_a_page_with_a_csrf_token_is_not_stored_and_others_are():
    app = Cheema(cache=MemoryCache())
    app.use_asgi(SessionMiddleware(secret_key=SECRET))
    app.use_asgi(CSRFMiddleware())
    seen = []

    @app.get("/form", cache=60)
    def form(req: Request):
        return f"<input value='{req.csrf_token}'>"

    @app.get("/page", cache=60)
    def page():
        seen.append(1)
        return "page"

    assert ask(app, "/form")[2] != ask(app, "/form")[2]
    ask(app, "/page")
    ask(app, "/page")
    assert len(seen) == 1


def test_background_tasks_of_handlers_and_dependencies():
    app = Cheema(cache=MemoryCache())
    ran = []

    def audit(tasks: BackgroundTasks):
        tasks.add_task(ran.append, "audit")

    @app.get("/handler", cache=60)
    def handler(tasks: BackgroundTasks):
        ran.append("handler")
        tasks.add_task(ran.append, "task")
        return 1

    @app.get("/dependency", cache=60, dependencies=[Depends(audit)])
    def dependency():
        ran.append("handler")
        return 1

    @app.get("/none", cache=60)
    def none(tasks: BackgroundTasks):
        ran.append("handler")
        return 1

    def runs(path, **kwargs):
        ran.clear()
        for _ in range(3):
            ask(app, path, **kwargs)
        return ran.copy()

    assert runs("/handler") == ["handler", "task"] * 3
    assert runs("/dependency") == ["handler", "audit", "audit", "audit"]
    assert runs("/none") == ["handler"]
    etag = ask(app, "/dependency")[1][b"etag"]
    assert runs("/dependency", headers=[(b"if-none-match", etag)]) == ["audit"] * 3


def test_not_modified_is_for_successful_replies():
    app = Cheema(cache=MemoryCache())
    app.get("/", cache=RouteCache(statuses={200, 404}))(lambda: JSONResponse({"a": 1}, status=404))
    status, headers, _body = ask(app)
    again = ask(app, headers=[(b"if-none-match", headers[b"etag"])])
    assert (status, again[0], again[2]) == (404, 404, b'{"a":1}')
    fresh = Cheema(cache=MemoryCache())
    fresh.get("/", cache=RouteCache(statuses={404}))(lambda: JSONResponse({"a": 1}, status=404))
    assert ask(fresh, headers=[(b"if-none-match", headers[b"etag"])])[0] == 404


# --- clearing while a value is being worked out


@pytest.mark.parametrize("clear", [
    lambda cache: cache.invalidate(tag="prices"),
    lambda cache: cache.invalidate(prefix="cheema:"),
    lambda cache: cache.clear(),
])
def test_clearing_during_a_load_is_not_undone(clear):
    cache = MemoryCache()
    app = Cheema(cache=cache)
    price = {"value": 1}
    busy = []

    async def load():
        value = price["value"]
        busy.append(1)
        await asyncio.sleep(0.05)
        return value

    app.get("/", cache=RouteCache(tags=["prices"]))(load)
    helper = cached(tags=["prices"], cache=cache)(load)

    async def main():
        old = [asyncio.ensure_future(helper()), asyncio.ensure_future(call())]
        while len(busy) < 2:
            await asyncio.sleep(0)
        price["value"] = 2
        await clear(cache)
        # Whoever asks now gets the new value, without waiting for the old one.
        assert await helper() == 2
        await asyncio.gather(*old)
        assert [await helper(), await call()] == [2, b"2"]
        before = len(busy)
        assert [await helper(), await call()] == [2, b"2"]
        assert len(busy) == before

    async def call():
        sent = []

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(message):
            sent.append(message)

        await app({"type": "http", "method": "GET", "path": "/", "query_string": b"", "headers": []}, receive, send)
        return sent[1]["body"]

    asyncio.run(main())
    assert not cache._loads


def test_clearing_something_else_does_not_stop_a_load_from_being_stored():
    cache = MemoryCache()

    async def main():
        async def slow():
            await cache.invalidate(tag="other")
            await cache.invalidate(prefix="other")
            await cache.delete("other")
            return 1

        await cache.get_or_set("k", slow, tags=["mine"])
        assert await cache.get("k") == 1

        async def deleted():
            await cache.delete("d")
            return 1

        assert await cache.get_or_set("d", deleted) == 1
        assert await cache.get("d") is None

    asyncio.run(main())


# --- @cached keys


class Repo:
    def __init__(self, tenant):
        self.tenant = tenant
        self.calls = 0

    @cached()
    async def invoices(self, page=1):
        self.calls += 1
        return f"{self.tenant} {page}"


def test_a_method_never_gives_another_objects_result():
    async def main():
        for n in range(200):  # memory addresses repeat
            assert await Repo(n).invoices() == f"{n} 1"
        one = Repo("one")
        assert [await one.invoices() for _ in range(3)] == ["one 1"] * 3
        assert one.calls == 1
        await one.invoices.invalidate(one)
        await one.invoices()
        assert one.calls == 2

    asyncio.run(main())


def test_results_of_objects_that_are_gone_do_not_pile_up():
    cache = MemoryCache()

    class Lookup:
        @cached(cache=cache, ttl=None)
        async def get(self, n):
            return n

    async def main():
        kept = Lookup()
        await kept.get(1)
        for _ in range(50):
            await Lookup().get(1)
        gc.collect()
        await kept.get(1)
        return cache.stats()

    stats = asyncio.run(main())
    assert stats["size"] <= 2
    assert stats["hits"] == 1


def test_objects_inside_arguments():
    class Db:
        pass

    class Slots:
        __slots__ = ()

    calls = []

    @cached()
    async def read(where, limit=1):
        calls.append(1)
        return where

    async def main():
        db, slots = Db(), Slots()
        for argument in ([db], (1, db), {"db": db}, slots, db.__init__, len, lambda: 1):
            calls.clear()
            await read(argument)
            await read(argument)
            assert len(calls) == 1, argument
        calls.clear()
        for _ in range(50):
            await read([Db()])
            await read(Slots())
        assert len(calls) == 100
        loop = []
        loop.append(loop)
        loop.append(db)
        assert await read(loop) is loop

    asyncio.run(main())


def lookup(tenant, source=None, **options):
    @cached(**options)
    async def plan(n=1):
        return tenant, source

    return plan


def test_functions_from_one_factory_are_kept_apart():
    async def main():
        default_cache._store.clear()
        assert await lookup("acme")() == ("acme", None)
        assert await lookup("evil")() == ("evil", None)
        # The same tenant shares, whichever time the function was made.
        again = lookup("acme")
        size = default_cache.stats()["size"]
        await again()
        assert default_cache.stats()["size"] == size
        # By object: the captured one counts, not its address.
        first, second = Repo("a"), Repo("b")
        assert (await lookup("x", first)())[1] is first
        assert (await lookup("x", second)())[1] is second
        # cache_clear() clears this function's results only.
        keep, drop = lookup("keep"), lookup("drop")
        await keep()
        await drop()
        assert await drop.cache_clear() == 1
        # One name on purpose: shared, as before.
        assert await lookup("one", namespace="same")() == await lookup("two", namespace="same")()

    asyncio.run(main())


def test_an_app_factory_keeps_plain_keys():
    def create_app(db):
        @cached()
        async def rate(currency):
            return db, rate.__name__

        return rate

    db = Repo("a")
    made = create_app(db)
    assert made.cache_key("EUR").endswith("create_app.<locals>.rate:'EUR'")
    assert create_app(db).cache_key("EUR") == made.cache_key("EUR")
    assert create_app(Repo("b")).cache_key("EUR") != made.cache_key("EUR")


def test_positional_and_keyword_calls_share_an_entry():
    calls = []

    @cached()
    async def rate(currency, day=0, *, source="ecb"):
        calls.append(currency)
        return len(calls)

    async def main():
        same = [rate("EUR"), rate(currency="EUR"), rate("EUR", 0), rate("EUR", day=0, source="ecb"), rate(day=0, currency="EUR")]
        assert {await call for call in same} == {1}
        assert await rate("EUR", 1) == 2
        assert await rate("EUR", source="fed") == 3
        await rate.invalidate("EUR")
        assert await rate(currency="EUR") == 4
        with pytest.raises(TypeError, match="argument"):
            await rate()
        with pytest.raises(TypeError, match="argument"):
            await rate("EUR", wrong=1)
        with pytest.raises(TypeError, match="argument"):
            await rate("EUR", currency="EUR")

    asyncio.run(main())
    assert rate.cache_key("EUR").endswith(":'EUR',0,'ecb'")


def test_signatures_with_any_arguments():
    @cached()
    async def anything(a, /, *rest, **options):
        return a, rest, options

    async def main():
        assert await anything(1, 2, x=1, y=2) == (1, (2,), {"x": 1, "y": 2})
        assert await anything(1, 2, y=2, x=1) == (1, (2,), {"x": 1, "y": 2})
        assert await anything(1, (2,)) == (1, ((2,),), {})
        assert await anything(1, a=2) == (1, (), {"a": 2})

    asyncio.run(main())


def test_a_wrapped_function_whose_signature_is_not_its_own():
    def with_db(fn):
        @functools.wraps(fn)
        async def inner(*args):
            return await fn("db", *args)

        return inner

    @cached()
    @with_db
    async def read(db, key):
        return db, key

    async def main():
        assert await read("a") == ("db", "a")
        assert await read("b") == ("db", "b")

    asyncio.run(main())
