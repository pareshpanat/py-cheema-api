import asyncio
import time

import pytest

import cheema.security as security
from cheema import Cheema, Depends, Request
from cheema.middleware import (
    CORSMiddleware,
    CSRFMiddleware,
    ProxyHeadersMiddleware,
    RateLimitMiddleware,
    ResponseCacheMiddleware,
    SessionMiddleware,
)


def call(app, method, path, headers=None, client=("203.0.113.9", 5000), body=b""):
    sent = []
    events = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        return events.pop(0) if events else {"type": "http.disconnect"}

    async def send(msg):
        sent.append(msg)

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode("latin1"),
        "query_string": b"",
        "headers": [(k.lower().encode("latin1"), v.encode("latin1")) for k, v in (headers or {}).items()],
        "client": client,
        "scheme": "http",
    }
    asyncio.run(app(scope, receive, send))
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], {k.decode().lower(): v.decode("latin1") for k, v in start["headers"]}, body


def test_static_mount_refuses_sibling_with_same_name_prefix(tmp_path):
    root = tmp_path / "web"
    root.mkdir()
    (root / "index.html").write_text("ok")
    (tmp_path / "web.env").write_text("SECRET=1")
    (tmp_path / "web-private").mkdir()
    (tmp_path / "web-private" / "key.pem").write_text("KEY")
    app = Cheema()
    app.mount_static("/", str(root), spa_fallback=True)
    assert call(app, "GET", "/index.html")[0] == 200
    for path in ("/../web.env", "/../web-private/key.pem"):
        status, _, body = call(app, "GET", path)
        assert status == 403
        assert b"SECRET" not in body and b"KEY" not in body


def test_cors_refuses_credentials_with_any_origin():
    with pytest.raises(ValueError):
        CORSMiddleware(allow_credentials=True)
    with pytest.raises(ValueError):
        CORSMiddleware(allow_origins=["*"], allow_credentials=True)


def test_cors_regex_with_empty_list_only_allows_matches():
    app = Cheema()

    @app.get("/me")
    async def me():
        return {"ok": True}

    app.use_asgi(CORSMiddleware(allow_origins=[], allow_origin_regex=r"https://.*\.example\.com", allow_credentials=True))
    _, h, _ = call(app, "GET", "/me", headers={"origin": "https://evil.attacker"})
    assert "access-control-allow-origin" not in h
    _, h, _ = call(app, "GET", "/me", headers={"origin": "https://app.example.com"})
    assert h["access-control-allow-origin"] == "https://app.example.com"


def test_response_cache_does_not_share_cookie_requests():
    app = Cheema()

    @app.get("/account")
    async def account(req: Request):
        return {"user": req.cookies.get("session", "anonymous")}

    app.use_asgi(ResponseCacheMiddleware(ttl_seconds=60))
    assert call(app, "GET", "/account", headers={"cookie": "session=alice"})[2] == b'{"user":"alice"}'
    assert call(app, "GET", "/account", headers={"cookie": "session=bob"})[2] == b'{"user":"bob"}'
    assert call(app, "GET", "/account")[2] == b'{"user":"anonymous"}'


def _session_app(max_age):
    app = Cheema()

    @app.post("/login")
    async def login(req: Request):
        req.set_session_value("user", "alice")
        return {"ok": True}

    @app.get("/me")
    async def me(req: Request):
        return {"user": req.session.get("user")}

    app.use_asgi(SessionMiddleware("s3cret", max_age=max_age))
    return app


def test_session_cookie_stops_working_after_max_age(monkeypatch):
    app = _session_app(max_age=60)
    _, h, _ = call(app, "POST", "/login")
    cookie = h["set-cookie"].split(";")[0]
    assert call(app, "GET", "/me", headers={"cookie": cookie})[2] == b'{"user":"alice"}'
    real_time = time.time
    monkeypatch.setattr(time, "time", lambda: real_time() + 120)
    assert call(app, "GET", "/me", headers={"cookie": cookie})[2] == b'{"user":null}'


def test_session_rejects_tampered_and_non_ascii_cookies():
    app = _session_app(max_age=60)
    _, h, _ = call(app, "POST", "/login")
    value = h["set-cookie"].split(";")[0].split("=", 1)[1]
    payload, issued, sig = value.rsplit(".", 2)
    later = f"{payload}.{int(issued, 16) + 10_000:x}.{sig}"
    assert call(app, "GET", "/me", headers={"cookie": f"session={later}"})[2] == b'{"user":null}'
    assert call(app, "GET", "/me", headers={"cookie": "session=abc.1.\xe9"})[0] == 200


def test_csrf_non_ascii_header_is_refused_not_crashed():
    app = Cheema()

    @app.post("/x")
    async def x():
        return {"ok": True}

    app.use_asgi(CSRFMiddleware(use_session=False))
    assert call(app, "POST", "/x", headers={"cookie": "csrftoken=abc", "x-csrf-token": "\xe9"})[0] == 403


def test_proxy_headers_use_rightmost_untrusted_address():
    seen = []
    app = Cheema()

    @app.get("/ip")
    async def ip(req: Request):
        seen.append(req.scope["client"][0])
        return {}

    app.use_asgi(ProxyHeadersMiddleware(trusted_cidrs=["127.0.0.0/8", "10.1.0.0/16"]))
    proxy = ("127.0.0.1", 4000)
    call(app, "GET", "/ip", headers={"x-forwarded-for": "6.6.6.6, 198.51.100.7"}, client=proxy)
    call(app, "GET", "/ip", headers={"x-forwarded-for": "6.6.6.6, 198.51.100.7, 10.1.2.3"}, client=proxy)
    call(app, "GET", "/ip", headers={"x-forwarded-for": "198.51.100.7"}, client=proxy)
    assert seen == ["198.51.100.7", "198.51.100.7", "198.51.100.7"]


def test_rate_limit_table_is_bounded():
    rl = RateLimitMiddleware(max_requests=3, max_keys=100)
    app = Cheema()

    @app.get("/{p}")
    async def page(p: str):
        return {}

    app.use_asgi(rl)
    for i in range(1000):
        call(app, "GET", f"/x{i}")
    assert len(rl._counters) <= 100


def test_jwks_fetched_once_per_dependency(monkeypatch):
    pytest.importorskip("jwt")  # JWKS verification needs the optional PyJWT extra
    fetched = []

    def fake_fetch(self, url):
        fetched.append(url)
        return {"keys": []}

    monkeypatch.setattr(security.JWKSCache, "_fetch", fake_fetch)
    dep = security.jwt_auth(algorithms=["RS256"], jwks_url="https://idp.example/jwks.json")
    app = Cheema()

    @app.get("/x")
    async def x(user=Depends(dep)):
        return user

    token = "eyJhbGciOiJSUzI1NiIsImtpZCI6ImsxIn0.eyJzdWIiOiJ4In0.c2ln"
    for _ in range(5):
        assert call(app, "GET", "/x", headers={"authorization": "Bearer " + token})[0] == 401
    assert fetched == ["https://idp.example/jwks.json"]


def test_jwks_url_must_be_http():
    with pytest.raises(ValueError):
        security.JWKSCache()._fetch("file:///etc/passwd")
