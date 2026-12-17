import asyncio
import base64
import csv
import hashlib
import hmac
import io
import json
import time

import pytest

from cheema import Cheema, Depends
from cheema.actuator import MASK, mask_value
from cheema.data import CSVResponse, table_response
from cheema.middleware import HTTPSRedirectMiddleware
from cheema.security import jwt_auth

SECRET = "test-secret-that-is-at-least-32-bytes-long"


def call(app, method, path, headers=None, scheme="http", query=b""):
    sent = []
    events = [{"type": "http.request", "body": b"", "more_body": False}]

    async def receive():
        return events.pop(0) if events else {"type": "http.disconnect"}

    async def send(msg):
        sent.append(msg)

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode("latin1"),
        "query_string": query,
        "headers": [(k.lower().encode("latin1"), v.encode("latin1")) for k, v in (headers or {}).items()],
        "client": ("203.0.113.9", 5000),
        "scheme": scheme,
    }
    asyncio.run(app(scope, receive, send))
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], {k.decode().lower(): v.decode("latin1") for k, v in start["headers"]}, body


async def _ok(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def test_https_redirect_only_goes_to_allowed_hosts():
    app = HTTPSRedirectMiddleware(allowed_hosts=["example.com", "*.example.com"])(_ok)
    status, headers, _ = call(app, "GET", "/a", {"host": "api.example.com:8080"}, query=b"x=1")
    assert status == 307 and headers["location"] == "https://api.example.com:8080/a?x=1"
    status, headers, _ = call(app, "GET", "/a", {"host": "evil.test"})
    assert status == 400 and "location" not in headers


def test_https_redirect_refuses_malformed_host_without_allow_list():
    app = HTTPSRedirectMiddleware()(_ok)
    assert call(app, "GET", "/a", {"host": "example.com"})[0] == 307
    assert call(app, "GET", "/a", {"host": "[::1]:8443"})[1]["location"] == "https://[::1]:8443/a"
    for host in ("evil.test/x", "user@evil.test", "evil.test\\x", "", "a b"):
        status, headers, _ = call(app, "GET", "/a", {"host": host})
        assert status == 400 and "location" not in headers, host
    assert call(app, "GET", "/a", {"host": "evil.test/x"}, scheme="https")[0] == 200


def _hs256(payload, secret=SECRET):
    def b64(data):
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()
    head = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = b64(json.dumps(payload).encode())
    sig = hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{b64(sig)}"


def _jwt_app(**kwargs):
    app = Cheema()
    auth = jwt_auth(SECRET, **kwargs)

    @app.get("/me")
    async def me(user=Depends(auth)):
        return {"sub": user["sub"]}

    return app


def test_jwt_without_exp_is_refused_by_default():
    app = _jwt_app()
    forever = _hs256({"sub": "alice"})
    status, _, body = call(app, "GET", "/me", {"authorization": f"Bearer {forever}"})
    assert status == 401 and b"exp" in body
    fresh = _hs256({"sub": "alice", "exp": int(time.time()) + 60})
    assert call(app, "GET", "/me", {"authorization": f"Bearer {fresh}"})[0] == 200


def test_jwt_without_exp_allowed_when_opted_out():
    app = _jwt_app(require_exp=False)
    forever = _hs256({"sub": "alice"})
    assert call(app, "GET", "/me", {"authorization": f"Bearer {forever}"})[0] == 200
    expired = _hs256({"sub": "alice", "exp": int(time.time()) - 60})
    assert call(app, "GET", "/me", {"authorization": f"Bearer {expired}"})[0] == 401


def test_jwt_without_exp_is_refused_on_pyjwt_path():
    pytest.importorskip("jwt")
    app = _jwt_app(algorithms=["HS256", "HS384"])
    forever = _hs256({"sub": "alice"})
    assert call(app, "GET", "/me", {"authorization": f"Bearer {forever}"})[0] == 401
    fresh = _hs256({"sub": "alice", "exp": int(time.time()) + 60})
    assert call(app, "GET", "/me", {"authorization": f"Bearer {fresh}"})[0] == 200
    lax = _jwt_app(algorithms=["HS256", "HS384"], require_exp=False)
    assert call(lax, "GET", "/me", {"authorization": f"Bearer {forever}"})[0] == 200


async def _body(resp):
    chunks = []

    async def send(msg):
        if msg["type"] == "http.response.body":
            chunks.append(msg.get("body", b""))

    await resp.send(send)
    return b"".join(chunks).decode("utf-8")


def test_csv_escapes_formulas_by_default_including_table_response():
    rows = [{"name": '=HYPERLINK("https://evil.test","x")', "n": -3}]

    def first_cell(resp):
        return list(csv.reader(io.StringIO(asyncio.run(_body(resp)))))[1][0]

    assert first_cell(CSVResponse(rows)) == "'" + rows[0]["name"]
    assert first_cell(table_response(None, rows, format="csv")) == "'" + rows[0]["name"]
    assert first_cell(table_response(None, rows, format="csv", escape_formulas=False)) == rows[0]["name"]


def test_actuator_env_masks_more_secret_names_and_token_values():
    for key in ("GITHUB_PAT", "STRIPE_SK", "STRIPE_RK", "SERVICE_JWT", "TLS_CERT_PEM", "SLACK_WEBHOOK_URL", "DB_CREDS", "GPG_PASSPHRASE"):
        assert mask_value(key, "value") == MASK, key
    tokens = (
        "ghp_" + "a" * 36,
        "github_pat_" + "b" * 40,
        "sk_live_" + "c" * 24,
        "xoxb-" + "1" * 20,
        "AKIAABCDEFGHIJKLMNOP",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhIn0.c2ln",
        "-----BEGIN RSA PRIVATE KEY-----\nabc",
    )
    for value in tokens:
        assert mask_value("SOME_SETTING", value) == MASK, value
    for key, value in (("PATH", "/usr/bin"), ("PYTHONPATH", "/app"), ("SKIP_MIGRATIONS", "1"), ("SPINNER", "dots"), ("HOME", "/root")):
        assert mask_value(key, value) == value, key


def test_docs_pages_pin_cdn_files_with_integrity():
    app = Cheema()
    _, _, docs = call(app, "GET", "/docs")
    _, _, redoc = call(app, "GET", "/redoc")
    for html in (docs.decode(), redoc.decode()):
        assert "@5/" not in html and "@2/" not in html
        for tag in [t for t in html.split("<") if t.startswith(("script src", "link rel=\"stylesheet\""))]:
            assert 'integrity="sha384-' in tag and 'crossorigin="anonymous"' in tag, tag
    assert "swagger-ui-dist@5.36.0/swagger-ui-bundle.js" in docs.decode()
    assert "redoc@2.5.4/bundles/redoc.standalone.js" in redoc.decode()


def test_docs_page_custom_url_gets_no_stale_hash():
    app = Cheema(swagger_js_url="/static/swagger-ui-bundle.js")
    html = call(app, "GET", "/docs")[2].decode()
    tag = next(t for t in html.split("<") if t.startswith("script src"))
    assert "integrity" not in tag
