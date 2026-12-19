import base64
import hashlib
import hmac
import json
import logging
import time

import pytest

from cheema import (
    Cheema,
    CORSMiddleware,
    Depends,
    Header,
    HTTPError,
    Model,
    jwt_auth,
    require_roles,
    require_scopes,
)
from cheema.mcp import fixed_token_auth
from cheema.middleware import RateLimitMiddleware
from cheema.testing import TestClient

SECRET = "s" * 32
RESOURCE = "https://api.example.com/mcp"


def make_token(secret=SECRET, **claims):
    def b64(data):
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

    claims.setdefault("sub", "ann")
    claims.setdefault("exp", int(time.time()) + 300)
    head = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = b64(json.dumps(claims).encode())
    sig = hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{b64(sig)}"


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def rpc(client, method, params=None, headers=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    return client.post("/mcp", json=body, headers=headers or {})


def call(client, name, arguments=None, headers=None):
    return rpc(client, "tools/call", {"name": name, "arguments": arguments or {}}, headers)


def protected_app(**kwargs):
    app = Cheema(title="orders", version="1.2.0")
    auth = jwt_auth(secret=SECRET)
    options = {"auth": auth, "resource_url": RESOURCE, "authorization_servers": ["https://login.example.com"], "scopes": ["orders:read"]}
    options.update(kwargs)
    mcp = app.add_mcp(**options)

    @mcp.expose()
    @app.get("/orders/{order_id:int}")
    async def get_order(order_id: int, user=Depends(require_scopes("orders:read", user=auth))):
        """One order."""
        return {"id": order_id}

    @mcp.expose()
    @app.get("/admin/stats")
    async def admin_stats(user=Depends(require_roles("admin", user=auth))):
        """Admin numbers."""
        return {"orders": 3}

    return app, mcp


# -- the endpoint's own gate -------------------------------------------------------------

def test_auth_needs_a_resource_url():
    with pytest.raises(ValueError, match="resource_url"):
        Cheema().add_mcp(auth=jwt_auth(secret=SECRET))
    with pytest.raises(ValueError, match="absolute"):
        Cheema().add_mcp(auth=jwt_auth(secret=SECRET), resource_url="api.example.com/mcp")


def test_missing_and_bad_tokens_get_a_401_challenge():
    app, _ = protected_app()
    client = TestClient(app)
    resp = rpc(client, "tools/list")
    assert resp.status_code == 401
    challenge = resp.headers["www-authenticate"]
    assert challenge.startswith("Bearer ")
    assert 'resource_metadata="https://api.example.com/.well-known/oauth-protected-resource/mcp"' in challenge
    assert 'scope="orders:read"' in challenge
    assert "error=" not in challenge

    resp = rpc(client, "tools/list", headers=bearer("not-a-jwt"))
    assert resp.status_code == 401
    assert 'error="invalid_token"' in resp.headers["www-authenticate"]

    resp = rpc(client, "tools/list", headers=bearer(make_token(secret="x" * 32, aud=RESOURCE)))
    assert resp.status_code == 401


def test_protected_resource_metadata_is_served():
    app, mcp = protected_app()
    client = TestClient(app)
    for path in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert resp.json() == {
            "resource": RESOURCE,
            "bearer_methods_supported": ["header"],
            "authorization_servers": ["https://login.example.com"],
            "scopes_supported": ["orders:read"],
            "resource_name": "orders",
        }
    assert "/.well-known/oauth-protected-resource" not in client.get("/openapi.json").json()["paths"]


def test_token_audience_must_be_this_endpoint():
    app, _ = protected_app()
    client = TestClient(app)
    ok = make_token(aud=RESOURCE, scope="orders:read")
    assert rpc(client, "tools/list", headers=bearer(ok)).status_code == 200
    as_list = make_token(aud=["https://other.example.com", RESOURCE + "/"], scope="orders:read")
    assert rpc(client, "tools/list", headers=bearer(as_list)).status_code == 200
    for wrong in (make_token(aud="https://other.example.com"), make_token()):
        resp = rpc(client, "tools/list", headers=bearer(wrong))
        assert resp.status_code == 401
        assert 'error="invalid_token"' in resp.headers["www-authenticate"]

    app2, _ = protected_app(audience=False)
    assert rpc(TestClient(app2), "tools/list", headers=bearer(make_token())).status_code == 200
    app3, _ = protected_app(audience="api://orders")
    assert rpc(TestClient(app3), "tools/list", headers=bearer(make_token(aud="api://orders"))).status_code == 200


def test_missing_scope_on_a_tool_gets_a_403_challenge():
    app, mcp = protected_app()
    client = TestClient(app)
    assert mcp.tools["get_order"].scopes == ("orders:read",)
    weak = make_token(aud=RESOURCE, scope="orders:list")
    resp = call(client, "get_order", {"order_id": 1}, bearer(weak))
    assert resp.status_code == 403
    challenge = resp.headers["www-authenticate"]
    assert 'error="insufficient_scope"' in challenge
    assert 'scope="orders:read"' in challenge
    assert "resource_metadata=" in challenge

    good = make_token(aud=RESOURCE, scope="orders:read")
    resp = call(client, "get_order", {"order_id": 1}, bearer(good))
    assert resp.status_code == 200
    assert resp.json()["result"]["structuredContent"] == {"id": 1}


def test_a_role_refusal_stays_a_tool_error():
    app, _ = protected_app()
    token = make_token(aud=RESOURCE, scope="orders:read", roles=["staff"])
    resp = call(TestClient(app), "admin_stats", {}, bearer(token))
    assert resp.status_code == 200
    assert resp.json()["result"]["isError"] is True
    assert "403" in resp.json()["result"]["content"][0]["text"]


def test_a_route_that_refuses_the_token_gets_a_401_challenge():
    app = Cheema()
    mcp = app.add_mcp(auth=fixed_token_auth("t" * 20), resource_url=RESOURCE)

    def other_check(x_api_key: str | None = Header(default=None)):
        raise HTTPError(401, "Unauthorized")

    @mcp.expose()
    @app.get("/locked")
    async def locked(user=Depends(other_check)):
        """Locked."""
        return {}

    resp = call(TestClient(app), "locked", {}, bearer("t" * 20))
    assert resp.status_code == 401
    assert 'error="invalid_token"' in resp.headers["www-authenticate"]


def test_fixed_token_auth(caplog):
    with pytest.raises(ValueError):
        fixed_token_auth("short")
    app = Cheema()
    with caplog.at_level(logging.WARNING, logger="cheema.events"):
        mcp = app.add_mcp(auth=fixed_token_auth("t" * 20), resource_url="http://127.0.0.1:8000/mcp")
    assert any("mcp.fixed_token_auth" in r.getMessage() or getattr(r, "event", "") == "mcp.fixed_token_auth" for r in caplog.records)

    @mcp.expose()
    @app.get("/hello")
    async def hello():
        """Hello."""
        return {"hi": True}

    client = TestClient(app)
    assert rpc(client, "tools/list").status_code == 401
    assert rpc(client, "tools/list", headers=bearer("u" * 20)).status_code == 401
    resp = call(client, "hello", {}, bearer("t" * 20))
    assert resp.json()["result"]["structuredContent"] == {"hi": True}


# -- write routes ------------------------------------------------------------------------

class NewOrder(Model):
    item: str
    quantity: int


def test_write_routes_need_allow_writes_and_expose():
    app = Cheema()
    mcp = app.add_mcp(allow_writes=True, include_tags=["orders"])
    store = []

    @mcp.expose()
    @app.post("/orders", tags=["orders"])
    async def create_order(order: NewOrder):
        """Create an order."""
        store.append(order.item)
        return {"id": len(store), "item": order.item}

    @mcp.expose()
    @app.delete("/orders/{order_id:int}")
    async def delete_order(order_id: int):
        """Delete an order."""
        return {"deleted": order_id}

    @app.put("/orders/{order_id:int}", tags=["orders"])
    async def replace_order(order_id: int):
        """Replace an order: in an included tag but not marked, so not a tool."""
        return {}

    client = TestClient(app)
    tools = {t["name"]: t for t in rpc(client, "tools/list").json()["result"]["tools"]}
    assert sorted(tools) == ["create_order", "delete_order"]
    assert tools["create_order"]["annotations"] == {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False}
    assert tools["delete_order"]["annotations"] == {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True}
    assert tools["create_order"]["inputSchema"]["required"] == ["body"]

    resp = call(client, "create_order", {"body": {"item": "pen", "quantity": 2}})
    assert resp.json()["result"]["structuredContent"] == {"id": 1, "item": "pen"}
    assert store == ["pen"]
    resp = call(client, "create_order", {})
    assert resp.json()["result"]["isError"] is True
    resp = call(client, "delete_order", {"order_id": 9})
    assert resp.json()["result"]["structuredContent"] == {"deleted": 9}

    app2 = Cheema()
    mcp2 = app2.add_mcp(include=["make"])

    @app2.post("/make")
    async def make():
        """Make."""
        return {}

    with pytest.raises(ValueError, match="allow_writes=True"):
        _ = mcp2.tools


# -- forwarded headers, audit, rate limits, CORS ------------------------------------------

def test_forward_headers():
    with pytest.raises(ValueError):
        Cheema().add_mcp(forward_headers=["cookie"])
    with pytest.raises(ValueError):
        Cheema().add_mcp(forward_headers=["bad header"])
    app = Cheema()
    mcp = app.add_mcp(forward_headers=["X-Tenant"])

    @mcp.expose()
    @app.get("/tenant")
    async def tenant(x_tenant: str | None = Header(default=None), x_other: str | None = Header(default=None)):
        """Which tenant."""
        return {"tenant": x_tenant, "other": x_other}

    resp = call(TestClient(app), "tenant", {}, {"X-Tenant": "acme", "X-Other": "no"})
    assert resp.json()["result"]["structuredContent"] == {"tenant": "acme", "other": None}


def test_tool_calls_are_audited():
    app = Cheema()
    audit = app.use_audit()
    auth = fixed_token_auth("t" * 20, subject="agent-1")
    mcp = app.add_mcp(auth=auth, resource_url=RESOURCE)

    @mcp.expose()
    @app.get("/login-check")
    async def login_check(password: str = ""):
        """Check."""
        return {"ok": True}

    call(TestClient(app), "login_check", {"password": "hunter2"}, bearer("t" * 20))
    (event,) = audit.query(action="mcp.tool_call")
    assert event.actor == "agent-1"
    assert event.target == "login_check"
    assert event.outcome == "success"
    assert event.details["status"] == 200
    assert event.details["arguments"]["password"] != "hunter2"


def test_rate_limits_count_tool_calls():
    app = Cheema()
    app.use_asgi(RateLimitMiddleware(max_requests=2, window_seconds=60))
    mcp = app.add_mcp()

    @mcp.expose()
    @app.get("/thing")
    async def thing():
        """Thing."""
        return {"ok": True}

    client = TestClient(app)
    results = [call(client, "thing").json() for _ in range(2)]
    assert results[0]["result"]["isError"] is False
    assert results[1]["result"]["isError"] is False
    # The third call to /mcp itself is over the limit.
    assert call(client, "thing").status_code == 429


def test_cors_leaves_the_metadata_route_working():
    app = Cheema()
    app.use_asgi(CORSMiddleware(allow_origins=["https://inspector.example"], allow_methods=["GET", "POST"], allow_headers=["authorization", "content-type"]))
    app.add_mcp(auth=fixed_token_auth("t" * 20), resource_url=RESOURCE)
    client = TestClient(app)
    path = "/.well-known/oauth-protected-resource/mcp"
    resp = client.get(path, headers={"Origin": "https://inspector.example"})
    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-origin") == "https://inspector.example"
    pre = client.request("OPTIONS", path, headers={"Origin": "https://inspector.example", "Access-Control-Request-Method": "GET"})
    assert pre.status_code in (200, 204)
    assert pre.headers.get("access-control-allow-origin") == "https://inspector.example"
