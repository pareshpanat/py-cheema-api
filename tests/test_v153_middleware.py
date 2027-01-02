"""Middleware at the edges: odd hosts, proxies, paths and headers, and replies with work left to do."""
from __future__ import annotations

import asyncio
import gzip

import pytest

from cheema import (
    BackgroundTasks,
    Cheema,
    CSRFMiddleware,
    JSONResponse,
    MemoryCache,
    Request,
    SessionMiddleware,
)
from cheema.middleware import (
    CompressionMiddleware,
    CORSMiddleware,
    GZipMiddleware,
    HTTPSRedirectMiddleware,
    ProxyHeadersMiddleware,
    RateLimitMiddleware,
    ResponseCacheMiddleware,
    TrustedHostMiddleware,
)
from cheema.security import csrf_token
from cheema.testing import TestClient


def call(app, path="/", headers=(), **scope):
    """One GET with the headers exactly as given: ``(status, [(name, value)], body, messages)``."""
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    full = {
        "type": "http", "method": "GET", "scheme": "http", "path": path, "query_string": b"",
        "headers": [(k.encode("latin1"), v.encode("latin1")) for k, v in headers], "client": ("198.51.100.7", 5000), **scope,
    }
    asyncio.run(app(full, receive, send))
    start = sent[0]
    out = [(k.decode("latin1").lower(), v.decode("latin1")) for k, v in start["headers"]]
    return start["status"], out, b"".join(m.get("body", b"") for m in sent[1:]), sent


def values(headers, name):
    return [v for k, v in headers if k == name]


def app_with(mw):
    async def echo(scope, receive, send):
        await JSONResponse({"client": scope["client"][0], "path": scope["path"]}).send(send)

    return mw(echo)


# --- replies with background tasks ---


@pytest.mark.parametrize("mw", [GZipMiddleware, CompressionMiddleware, ResponseCacheMiddleware])
@pytest.mark.parametrize("fails", [False, True])
def test_the_reply_goes_out_before_background_tasks(mw, fails):
    app = Cheema()
    app.use_asgi(mw())
    log = []

    @app.post("/order")
    @app.get("/order")
    async def order(tasks: BackgroundTasks):
        async def work():
            log.append("task")
            if fails:
                raise RuntimeError("mail server down")

        tasks.add_task(work)
        return "x" * 2000

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        log.append((message["type"], message.get("status")))

    scope = {"type": "http", "method": "GET", "path": "/order", "query_string": b"", "headers": [(b"accept-encoding", b"gzip")]}
    try:
        asyncio.run(app(scope, receive, send))
    except RuntimeError:
        pass
    assert log == [("http.response.start", 200), ("http.response.body", None), "task"]


@pytest.mark.parametrize("mw", [GZipMiddleware, CompressionMiddleware, ResponseCacheMiddleware])
def test_an_app_that_sends_no_body_still_gets_its_start_out(mw):
    async def bare(scope, receive, send):
        await send({"type": "http.response.start", "status": 204, "headers": []})

    status, _, body, sent = call(mw()(bare), headers=[("accept-encoding", "gzip")])
    assert (status, body, len(sent)) == (204, b"", 2)


# --- encodings ---


@pytest.mark.parametrize("mw", [GZipMiddleware, lambda: CompressionMiddleware(prefer=["gzip", "deflate"])])
@pytest.mark.parametrize(
    ("accept", "encoding"),
    [
        ("gzip", "gzip"), ("br;q=1.0, gzip;q=0.5", "gzip"), ("GZIP", "gzip"), ("gzip;q=0.01", "gzip"), ("x;q=0, gzip", "gzip"),
        ("gzip;q=0", None), ("gzip ; q=0.000", None), ("gzip;q=0;x=1, br", None), ("identity", None),
    ],
)
def test_an_encoding_refused_with_q0_is_not_used(mw, accept, encoding):
    app = Cheema()
    app.use_asgi(mw())
    app.get("/")(lambda: "x" * 2000)
    _, headers, body, _ = call(app, headers=[("accept-encoding", accept)])
    assert values(headers, "content-encoding") == ([encoding] if encoding else [])
    assert (gzip.decompress(body) if encoding else body) == b"x" * 2000


# --- response cache ---


def test_a_key_func_that_fails_means_no_caching(monkeypatch):
    events = []
    monkeypatch.setattr("cheema.middleware.log_event", lambda event, **fields: events.append(event))
    app = Cheema()
    app.use_asgi(ResponseCacheMiddleware(key_func=lambda scope: dict(scope["headers"])[b"x-page"].decode()))
    count = iter(range(100))
    app.get("/a")(lambda: next(count))
    app.get("/b")(lambda: next(count))
    client = TestClient(app)
    assert [client.get(p).json() for p in ("/a", "/b", "/a")] == [0, 1, 2]
    assert events.count("response_cache.key_failed") == 1
    keyed = {"x-page": "one"}
    assert client.get("/a", headers=keyed).json() == client.get("/a", headers=keyed).json() == 3


def test_every_part_of_the_cache_key_stays_apart():
    mw = ResponseCacheMiddleware()

    def key(path="/", query=b"", root="", **headers):
        return mw._key({
            "method": "GET", "path": path, "query_string": query, "root_path": root,
            "headers": [(k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()],
        })

    assert key("/hello/bob?q=what") != key("/hello/bob", b"q=what?")
    assert key("/a", b"x|accept=b", accept="c") != key("/a", b"x", accept="b|accept=c")
    assert key("/a", b"x", host="h|accept-encoding=gzip") != key("/a", b"x", host="h", accept_encoding="gzip|accept-encoding=")
    assert key("/items", root="/blog") != key("/items", root="/billing") != key("/items")
    # an ordinary key reads as it always did, for apps that clear them with invalidate(prefix=)
    assert key("/items/3", b"page=2").startswith("GET:/items/3?page=2|")


def test_mounted_apps_can_share_one_cache():
    store = MemoryCache()

    def child(name):
        app = Cheema()
        app.use_asgi(ResponseCacheMiddleware(cache=store))
        app.get("/items")(lambda: name)
        return app

    app = Cheema()
    app.mount("/blog", child("blog"))
    app.mount("/billing", child("billing"))
    client = TestClient(app)
    assert [client.get(p).text for p in ("/blog/items", "/billing/items", "/blog/items")] == ["blog", "billing", "blog"]


def cached_pages():
    app = Cheema()
    app.use_asgi(SessionMiddleware("s" * 40))
    app.use_asgi(CSRFMiddleware())
    app.use_asgi(ResponseCacheMiddleware(60))
    count = iter(range(100))

    @app.get("/static")
    async def static():
        return next(count)

    @app.get("/session")
    async def session(req: Request):
        req.set_session_value("n", next(count))
        return req.session["n"]

    @app.get("/form")
    async def form(req: Request):
        return [next(count), req.csrf_token]

    @app.get("/form2")
    async def form2(req: Request):
        return [next(count), csrf_token(req)]

    return app


@pytest.mark.parametrize(("path", "kept"), [("/static", True), ("/session", False), ("/form", False), ("/form2", False)])
def test_a_reply_for_one_visitor_is_not_cached(path, kept):
    app = cached_pages()
    first, second = TestClient(app).get(path).json(), TestClient(app).get(path).json()
    assert (first == second) is kept


# --- rate limits ---


def test_spelling_a_path_with_more_slashes_gives_no_new_allowance():
    app = app_with(RateLimitMiddleware(2))
    statuses = [call(app, p)[0] for p in ("/otp/bob", "/otp//bob", "/otp/bob/", "//otp/bob", "/otp/eve", "/", "//")]
    assert statuses == [200, 200, 429, 429, 200, 200, 200]


def test_retry_after_is_long_enough(monkeypatch):
    now = [1000.25]
    monkeypatch.setattr("cheema.middleware.time.time", lambda: now[0])
    app = app_with(RateLimitMiddleware(1, 10))
    assert call(app)[0] == 200
    now[0] += 9.9
    status, headers, _, _ = call(app)
    assert (status, values(headers, "retry-after"), values(headers, "x-ratelimit-reset")) == (429, ["1"], ["1011"])
    now[0] += 1
    assert call(app)[0] == 200


# --- proxies ---


@pytest.mark.parametrize(
    ("lines", "client"),
    [
        (["203.0.113.9"], "203.0.113.9"),
        (["203.0.113.9:51234"], "203.0.113.9"),
        (["203.0.113.9:51234, 10.0.0.2:443"], "203.0.113.9"),
        (["[2001:DB8::1]:443"], "2001:db8::1"),
        (["[2001:db8::1]"], "2001:db8::1"),
        (["2001:db8::1"], "2001:db8::1"),
        (["::ffff:203.0.113.9"], "203.0.113.9"),
        (["203.0.113.9, ::ffff:10.0.0.2"], "203.0.113.9"),
        (["203.0.113.9", "10.0.0.2"], "203.0.113.9"),
        (["6.6.6.6", "203.0.113.9", "10.0.0.2"], "203.0.113.9"),
        (["6.6.6.6, 203.0.113.9"], "203.0.113.9"),
        (["unknown"], "unknown"),
        (["10.0.0.3, 10.0.0.2"], "10.0.0.3"),
    ],
)
@pytest.mark.parametrize("peer", ["10.0.0.1", "::ffff:10.0.0.1"])
def test_the_client_behind_proxies(lines, client, peer):
    app = app_with(ProxyHeadersMiddleware(trusted_cidrs=["10.0.0.0/8"]))
    _, _, body, _ = call(app, headers=[("x-forwarded-for", line) for line in lines], client=(peer, 1))
    assert f'"client":"{client}"'.encode() in body


def test_a_peer_that_is_not_trusted_keeps_its_own_address():
    app = app_with(ProxyHeadersMiddleware(trusted_hosts=["proxy.test", "2001:DB8::5"]))
    headers = [("x-forwarded-for", "203.0.113.9")]
    assert b'"client":"::ffff:198.51.100.7"' in call(app, headers=headers, client=("::ffff:198.51.100.7", 1))[2]
    for peer in ("proxy.test", "2001:DB8::5", "2001:db8::5", "127.0.0.1", "::ffff:127.0.0.1"):
        assert b'"client":"203.0.113.9"' in call(app, headers=headers, client=(peer, 1))[2], peer


# --- hosts ---


@pytest.mark.parametrize("allowed", [["example.com", "*.example.com", "my_api", "[::1]", "2001:db8::1"]])
@pytest.mark.parametrize(
    ("host", "ok"),
    [
        ("example.com", True), ("EXAMPLE.com:8000", True), ("example.com:", True), ("a.example.com:1", True), ("a_b.example.com", True),
        ("my_api:8000", True), ("[::1]", True), ("[::1]:8000", True), ("[2001:db8::1]:8000", True),
        ("example.com:x@evil.com", False), ("example.com:80@evil.com", False), ("example.com/x", False), ("example.com#.example.com", False),
        ("evil.com/.example.com", False), ("a b.example.com", False), ("example.com:80:80", False), ("[::2]", False), ("evil.com", False), ("", False),
    ],
)
def test_trusted_hosts(allowed, host, ok):
    status, _, body, _ = call(app_with(TrustedHostMiddleware(allowed)), headers=[("host", host)])
    assert status == (200 if ok else 400)
    assert b"evil" not in body


def test_every_host_passes_when_any_is_allowed():
    app = app_with(TrustedHostMiddleware(["*"]))
    assert call(app, headers=[("host", "x:y@z")])[0] == call(app)[0] == 200


# --- HTTPS redirects ---


@pytest.mark.parametrize(
    ("scope", "location"),
    [
        ({"path": "/日", "raw_path": b"/%E6%97%A5"}, "/%E6%97%A5"),
        ({"path": "/日"}, "/%E6%97%A5"),
        ({"path": "/a?b", "raw_path": b"/a%3Fb", "query_string": b"q=1"}, "/a%3Fb?q=1"),
        ({"path": "/a?b#c%", "query_string": b"q=1"}, "/a%3Fb%23c%25?q=1"),
        ({"path": "/a/b", "raw_path": b"/a%2Fb"}, "/a%2Fb"),
        ({"path": "/x\r\nY: 1", "raw_path": b"/x%0d%0aY:%201"}, "/x%0d%0aY:%201"),
        ({"path": "/x\r\nY: 1"}, "/x%0D%0AY:%201"),
        ({"path": "/@me/a;b=(c)'!$&+,~"}, "/@me/a;b=(c)'!$&+,~"),
        # root_path in front of path already (as uvicorn sends it), or not
        ({"path": "/api/items", "raw_path": b"/api/items", "root_path": "/api"}, "/api/items"),
        ({"path": "/api/items", "root_path": "/api"}, "/api/items"),
        ({"path": "/api", "root_path": "/api"}, "/api"),
        ({"path": "/items", "raw_path": b"/items", "root_path": "/api"}, "/api/items"),
        ({"path": "/items", "raw_path": b"/api/items", "root_path": "/api"}, "/api/items"),
        ({"path": "/apis", "raw_path": b"/apis", "root_path": "/api"}, "/api/apis"),
        # a path under the prefix that starts with the same name
        ({"path": "/api/x", "raw_path": b"/api/api/x", "root_path": "/api"}, "/api/api/x"),
        # path was rewritten on the way: raw_path is of another address
        ({"path": "/new", "raw_path": b"/old"}, "/new"),
    ],
)
def test_the_https_redirect_keeps_the_address(scope, location):
    status, headers, _, _ = call(app_with(HTTPSRedirectMiddleware()), headers=[("host", "e.com")], **scope)
    assert (status, values(headers, "location")) == (307, ["https://e.com" + location])


def test_the_https_redirect_allows_an_ipv6_host_with_or_without_brackets():
    for allowed in ("::1", "[::1]"):
        app = app_with(HTTPSRedirectMiddleware(allowed_hosts=[allowed]))
        assert call(app, headers=[("host", "[::1]:80")])[0] == 307
        assert call(app, headers=[("host", "[::2]")])[0] == 400


# --- CORS ---


def cors_app(headers=(), **options):
    app = Cheema()
    app.use_asgi(CORSMiddleware(**options))

    @app.get("/")
    async def home():
        return JSONResponse(1, headers=[(k.encode(), v.encode()) for k, v in headers])

    return app


def test_cors_sends_one_allow_origin():
    app = cors_app([("access-control-allow-origin", "https://b.com"), ("access-control-expose-headers", "X-Total")],
                   allow_origins=["https://a.com"], allow_credentials=True, expose_headers=["X-Id"])
    _, headers, _, _ = call(app, headers=[("origin", "https://a.com")])
    assert values(headers, "access-control-allow-origin") == ["https://a.com"]
    assert values(headers, "access-control-allow-credentials") == ["true"]
    assert sorted(values(headers, "access-control-expose-headers")) == ["X-Id", "X-Total"]
    # an origin that is not for this middleware to allow is left to the handler
    _, headers, _, _ = call(app, headers=[("origin", "https://b.com")])
    assert values(headers, "access-control-allow-origin") == ["https://b.com"]


def test_cors_for_any_origin_keeps_what_an_inner_app_says_for_this_one():
    app = cors_app(allow_origins=["https://a.com"], allow_credentials=True)
    outer = Cheema()
    outer.use_asgi(CORSMiddleware())
    outer.mount("/in", app)
    _, headers, _, _ = call(outer, "/in/", headers=[("origin", "https://a.com")])
    assert values(headers, "access-control-allow-origin") == ["https://a.com"]
    assert values(headers, "access-control-allow-credentials") == ["true"]


@pytest.mark.parametrize("origin", [None, "https://a.com", "https://evil.com"])
def test_a_reply_that_depends_on_the_origin_says_so(origin):
    request = [("origin", origin)] if origin else []
    for options in ({"allow_origins": ["https://a.com"]}, {"allow_origin_regex": r"https://a\.com"}):
        _, headers, _, _ = call(cors_app([("vary", "Accept")], **options), headers=request)
        assert values(headers, "vary") == ["Accept, Origin"]
        assert values(headers, "access-control-allow-origin") == (["https://a.com"] if origin == "https://a.com" else [])


def test_any_origin_is_the_same_reply_for_all():
    _, headers, _, _ = call(cors_app(expose_headers=["X-Id"]))
    assert values(headers, "access-control-allow-origin") == ["*"] and values(headers, "access-control-expose-headers") == ["X-Id"]
    assert values(headers, "vary") == []
    _, headers, _, _ = call(cors_app([("access-control-allow-origin", "https://b.com")]))
    assert values(headers, "access-control-allow-origin") == ["https://b.com"]


def test_a_cache_in_front_of_cors_keeps_a_copy_per_origin():
    app = Cheema()
    app.use_asgi(ResponseCacheMiddleware(60))
    app.use_asgi(CORSMiddleware(allow_origins=["https://a.com"]))
    app.get("/")(lambda: 1)
    call(app)
    assert values(call(app, headers=[("origin", "https://a.com")])[1], "access-control-allow-origin") == ["https://a.com"]


