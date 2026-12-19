import asyncio
import json

import pytest

from cheema import Body, Cheema, Depends, Header, HTTPError, Model, Query
from cheema.mcp import MCPServer
from cheema.testing import TestClient

MODERN = "2026-07-28"


class Item(Model):
    id: int
    name: str
    note: str | None = None


class Wrapper(Model):
    item: Item
    count: int


def rpc(client, method, params=None, *, id=1, headers=None):
    body = {"jsonrpc": "2.0", "id": id, "method": method}
    if params is not None:
        body["params"] = params
    resp = client.post("/mcp", json=body, headers={"content-type": "application/json", **(headers or {})})
    return resp.status_code, resp.json()


def modern(client, method, params=None, *, name=None, headers=None):
    params = dict(params or {})
    params["_meta"] = {"io.modelcontextprotocol/protocolVersion": MODERN}
    hdrs = {"MCP-Protocol-Version": MODERN, "Mcp-Method": method}
    if name is not None:
        hdrs["Mcp-Name"] = name
    hdrs.update(headers or {})
    return rpc(client, method, params, headers=hdrs)


def tool_names(client):
    status, body = rpc(client, "tools/list")
    assert status == 200
    return [t["name"] for t in body["result"]["tools"]]


def make_app(**mcp_kwargs):
    app = Cheema(title="shop", version="9.9.9")
    mcp = app.add_mcp(**mcp_kwargs)
    return app, mcp


# -- choosing routes ---------------------------------------------------------------------

def test_nothing_is_exposed_by_default():
    app, _ = make_app()

    @app.get("/items/{item_id:int}")
    async def get_item(item_id: int):
        """One item."""
        return {"id": item_id}

    assert tool_names(TestClient(app)) == []


def test_expose_above_or_below_the_route_decorator():
    app, mcp = make_app()

    @mcp.expose()
    @app.get("/a")
    async def above():
        """Above."""
        return {}

    @app.get("/b")
    @mcp.expose
    async def below():
        """Below."""
        return {}

    assert tool_names(TestClient(app)) == ["above", "below"]


def test_include_by_name_and_tag_with_exclude():
    app, _ = make_app(include=["by_name"], include_tags=["reports"], exclude=["secret"])

    @app.get("/n")
    async def by_name():
        """By name."""
        return {}

    @app.get("/r/daily", tags=["reports"])
    async def daily():
        """Daily."""
        return {}

    @app.get("/r/secret", tags=["reports"])
    async def secret():
        """Secret."""
        return {}

    @app.get("/other")
    async def other():
        """Other."""
        return {}

    assert tool_names(TestClient(app)) == ["by_name", "daily"]


def test_include_by_path_pattern():
    app, _ = make_app(include_paths=["/reports/*"], exclude=["export_all"])

    @app.get("/reports/daily")
    async def daily():
        """Daily."""
        return {}

    @app.get("/reports/{report_id:int}")
    async def one_report(report_id: int):
        """One report."""
        return {}

    @app.get("/reports/export")
    async def export_all():
        """Export."""
        return {}

    @app.get("/orders")
    async def orders():
        """Orders."""
        return []

    assert tool_names(TestClient(app)) == ["daily", "one_report"]

    app2, mcp2 = make_app(include_paths=["/nothing/*"])

    @app2.get("/x")
    async def x():
        """X."""
        return {}

    with pytest.raises(ValueError, match="match no route"):
        _ = mcp2.tools


def test_unknown_include_or_exclude_names_fail_at_startup():
    app, _ = make_app(exclude=["nope"])

    @app.get("/x")
    async def x():
        """X."""
        return {}

    with pytest.raises(RuntimeError, match="names routes that don't exist: nope"):
        with TestClient(app):
            pass


def test_write_routes_never_become_tools():
    app, mcp = make_app(include_tags=["orders"])

    @app.get("/orders", tags=["orders"])
    async def list_orders():
        """List orders."""
        return []

    @app.post("/orders", tags=["orders"])
    async def create_order():
        """Create an order."""
        return {}

    assert tool_names(TestClient(app)) == ["list_orders"]

    app2, mcp2 = make_app()

    @mcp2.expose()
    @app2.delete("/orders/{order_id}")
    async def delete_order(order_id: int):
        """Delete."""
        return {}

    with pytest.raises(ValueError, match="allow_writes=True"):
        _ = mcp2.tools


def test_a_tool_needs_a_description():
    app, mcp = make_app()

    @mcp.expose()
    @app.get("/quiet")
    async def quiet():
        return {}

    with pytest.raises(ValueError, match="needs a description"):
        _ = mcp.tools


def test_tool_names_must_be_unique():
    app, mcp = make_app()

    @mcp.expose(name="same")
    @app.get("/one")
    async def one():
        """One."""
        return {}

    @mcp.expose(name="same")
    @app.get("/two")
    async def two():
        """Two."""
        return {}

    with pytest.raises(ValueError, match="same"):
        _ = mcp.tools


# -- tool definitions --------------------------------------------------------------------

def test_tool_definition_comes_from_the_route():
    app, mcp = make_app()

    @mcp.expose(title="Find item")
    @app.get("/items/{item_id:int}", response_model=Wrapper, summary="Get an item")
    async def get_item(item_id: int, limit: int = Query(default=10, ge=1, description="How many")):
        """Look up one item and how many there are."""
        return {"item": {"id": item_id, "name": "pen"}, "count": limit}

    status, body = rpc(TestClient(app), "tools/list")
    (tool,) = body["result"]["tools"]
    assert tool["name"] == "get_item"
    assert tool["title"] == "Find item"
    assert tool["description"] == "Look up one item and how many there are."
    schema = tool["inputSchema"]
    assert schema["type"] == "object"
    assert schema["required"] == ["item_id"]
    assert schema["properties"]["item_id"]["type"] == "integer"
    assert schema["properties"]["limit"]["minimum"] == 1
    assert schema["properties"]["limit"]["description"] == "How many"
    out = tool["outputSchema"]
    assert out["type"] == "object"
    assert out["properties"]["item"]["type"] == ["object", "null"]
    assert out["properties"]["item"]["properties"]["note"]["type"] == ["string", "null"]
    assert tool["annotations"]["readOnlyHint"] is True
    assert "#/components" not in json.dumps(tool)


def test_tools_are_listed_in_name_order():
    app, mcp = make_app(include_tags=["t"])
    for name in ("zeta", "alpha", "mid"):
        async def handler():
            """A route."""
            return {}

        handler.__name__ = name
        app.get(f"/{name}", tags=["t"])(handler)
    assert tool_names(TestClient(app)) == ["alpha", "mid", "zeta"]


def test_routes_needing_a_header_cannot_be_tools():
    app, mcp = make_app()

    @mcp.expose()
    @app.get("/h")
    async def needs_header(x_tenant: str = Header()):
        """Needs a header."""
        return {}

    with pytest.raises(ValueError, match="header"):
        _ = mcp.tools


# -- tool calls --------------------------------------------------------------------------

def test_call_returns_structured_content():
    app, mcp = make_app()

    @mcp.expose()
    @app.get("/items/{item_id:int}", response_model=Item)
    async def get_item(item_id: int, upper: bool = False):
        """One item."""
        return {"id": item_id, "name": "PEN" if upper else "pen"}

    status, body = rpc(TestClient(app), "tools/call", {"name": "get_item", "arguments": {"item_id": 4, "upper": True}})
    result = body["result"]
    assert status == 200
    assert result["isError"] is False
    assert result["structuredContent"] == {"id": 4, "name": "PEN", "note": None}
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]


def test_route_errors_become_tool_errors():
    app, mcp = make_app()

    @mcp.expose()
    @app.get("/boom")
    async def boom():
        """Always fails."""
        raise HTTPError(409, "Already shipped")

    _, body = rpc(TestClient(app), "tools/call", {"name": "boom", "arguments": {}})
    assert body["result"]["isError"] is True
    assert "HTTP 409" in body["result"]["content"][0]["text"]
    assert "Already shipped" in body["result"]["content"][0]["text"]


def test_unknown_arguments_and_tools():
    app, mcp = make_app()

    @mcp.expose()
    @app.get("/items/{item_id:int}")
    async def get_item(item_id: int):
        """One item."""
        return {}

    client = TestClient(app)
    _, body = rpc(client, "tools/call", {"name": "get_item", "arguments": {"item_id": 1, "colour": "red"}})
    assert body["result"]["isError"] is True
    assert "colour" in body["result"]["content"][0]["text"]
    _, body = rpc(client, "tools/call", {"name": "get_item", "arguments": {}})
    assert body["result"]["isError"] is True
    assert "item_id" in body["result"]["content"][0]["text"]
    status, body = rpc(client, "tools/call", {"name": "missing", "arguments": {}})
    assert status == 200
    assert body["error"]["code"] == -32602


def test_calls_run_the_routes_own_auth_with_the_callers_token():
    app, mcp = make_app()

    def current_user(authorization: str | None = Header(default=None)):
        if authorization != "Bearer ok":
            raise HTTPError(401, "Unauthorized")
        return "ann"

    @mcp.expose()
    @app.get("/me")
    async def me(user: str = Depends(current_user)):
        """Who is calling."""
        return {"user": user}

    client = TestClient(app)
    _, body = rpc(client, "tools/call", {"name": "me", "arguments": {}})
    assert body["result"]["isError"] is True
    assert "401" in body["result"]["content"][0]["text"]
    _, body = rpc(client, "tools/call", {"name": "me", "arguments": {}}, headers={"Authorization": "Bearer ok"})
    assert body["result"]["structuredContent"] == {"user": "ann"}


def test_calls_go_through_http_middleware():
    app, mcp = make_app()
    seen = []

    async def record(req, call_next):
        seen.append((req.method, req.path))
        return await call_next(req)

    app.use(record)

    @mcp.expose()
    @app.get("/ping")
    async def ping():
        """Ping."""
        return {"ok": True}

    rpc(TestClient(app), "tools/call", {"name": "ping", "arguments": {}})
    assert ("POST", "/mcp") in seen
    assert ("GET", "/ping") in seen


def test_query_lists_and_json_body():
    app, mcp = make_app()

    @mcp.expose()
    @app.get("/search")
    async def search(tag: list[str] = Query(default=[]), exact: bool = False):
        """Search."""
        return {"tag": tag, "exact": exact}

    _, body = rpc(TestClient(app), "tools/call", {"name": "search", "arguments": {"tag": ["a", "b"], "exact": True}})
    assert body["result"]["structuredContent"] == {"tag": ["a", "b"], "exact": True}


def test_large_replies_are_cut():
    app, mcp = make_app(max_result=2048)

    @mcp.expose()
    @app.get("/big")
    async def big():
        """Big."""
        return {"data": "x" * 10_000}

    _, body = rpc(TestClient(app), "tools/call", {"name": "big", "arguments": {}})
    result = body["result"]
    assert "structuredContent" not in result
    assert "Cut at 2048 bytes" in result["content"][0]["text"]
    assert len(result["content"][0]["text"]) < 2200


def test_slow_calls_are_stopped():
    app, mcp = make_app(timeout=0.05)

    @mcp.expose()
    @app.get("/slow")
    async def slow():
        """Slow."""
        await asyncio.sleep(1)
        return {}

    _, body = rpc(TestClient(app), "tools/call", {"name": "slow", "arguments": {}})
    assert body["result"]["isError"] is True
    assert "longer than" in body["result"]["content"][0]["text"]


def test_tool_call_does_not_wait_for_a_second_concurrency_slot():
    app = Cheema(max_concurrency=1)
    mcp = app.add_mcp()

    @mcp.expose()
    @app.get("/one")
    async def one():
        """One."""
        return {"ok": True}

    _, body = rpc(TestClient(app), "tools/call", {"name": "one", "arguments": {}})
    assert body["result"]["structuredContent"] == {"ok": True}


# -- protocol ----------------------------------------------------------------------------

def test_initialize_negotiates_a_handshake_version():
    app, mcp = make_app(instructions="Order lookups.")
    client = TestClient(app)
    _, body = rpc(client, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
    result = body["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["serverInfo"] == {"name": "shop", "version": "9.9.9"}
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    assert result["instructions"] == "Order lookups."
    _, body = rpc(client, "initialize", {"protocolVersion": "2099-01-01"})
    assert body["result"]["protocolVersion"] == "2025-11-25"
    resp = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert resp.status_code == 202
    assert rpc(client, "ping")[1]["result"] == {}


def test_modern_requests_check_headers():
    app, mcp = make_app()

    @mcp.expose()
    @app.get("/t")
    async def t():
        """T."""
        return {"ok": 1}

    client = TestClient(app)
    status, body = modern(client, "tools/call", {"name": "t", "arguments": {}}, name="t")
    assert status == 200
    assert body["result"]["resultType"] == "complete"
    assert body["result"]["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "shop"

    status, body = modern(client, "tools/call", {"name": "t", "arguments": {}}, name="other")
    assert (status, body["error"]["code"]) == (400, -32020)
    status, body = modern(client, "tools/call", {"name": "t", "arguments": {}})
    assert (status, body["error"]["code"]) == (400, -32020)
    status, body = modern(client, "tools/list", headers={"Mcp-Method": "tools/call"})
    assert (status, body["error"]["code"]) == (400, -32020)
    status, body = modern(client, "tools/call", {"name": "t", "arguments": {}}, name="=?base64?dA==?=")
    assert status == 200


def test_modern_version_errors_and_discover():
    app, mcp = make_app()
    client = TestClient(app)
    status, body = rpc(
        client,
        "tools/list",
        {"_meta": {"io.modelcontextprotocol/protocolVersion": "2099-01-01"}},
        headers={"MCP-Protocol-Version": "2099-01-01", "Mcp-Method": "tools/list"},
    )
    assert (status, body["error"]["code"]) == (400, -32022)
    assert MODERN in body["error"]["data"]["supported"]

    status, body = modern(client, "server/discover")
    result = body["result"]
    assert status == 200
    assert MODERN in result["supportedVersions"]
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    assert result["cacheScope"] == "public" and result["ttlMs"] > 0

    status, body = modern(client, "resources/list")
    assert (status, body["error"]["code"]) == (404, -32601)
    status, body = modern(client, "tools/list")
    assert body["result"]["tools"] == [] and body["result"]["cacheScope"] == "public"


def test_bad_bodies_and_methods():
    app, mcp = make_app()
    client = TestClient(app)
    assert client.post("/mcp", content=b"{not json", headers={"content-type": "application/json"}).status_code == 400
    resp = client.post("/mcp", json=[{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}])
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == -32600
    assert client.get("/mcp").status_code == 405
    assert client.delete("/mcp").status_code == 405
    status, body = rpc(client, "nope/method")
    assert body["error"]["code"] == -32601


def test_origin_is_checked():
    app, mcp = make_app(allowed_origins=["https://app.example.com"])
    client = TestClient(app)
    status, body = rpc(client, "tools/list", headers={"Origin": "https://evil.example"})
    assert status == 403
    status, body = rpc(client, "tools/list", headers={"Origin": "https://app.example.com"})
    assert status == 200


def test_mcp_endpoint_is_not_in_openapi():
    app, mcp = make_app()

    @mcp.expose()
    @app.get("/visible")
    async def visible():
        """Visible."""
        return {}

    paths = TestClient(app).get("/openapi.json").json()["paths"]
    assert "/mcp" not in paths and "/visible" in paths


def test_add_mcp_returns_the_server_and_checks_arguments():
    app = Cheema()
    assert isinstance(app.add_mcp("/agents"), MCPServer)
    with pytest.raises(ValueError):
        Cheema().add_mcp("agents")
    with pytest.raises(ValueError):
        Cheema().add_mcp(max_result=10)


def test_body_routes_get_a_body_argument():
    app, mcp = make_app()

    @mcp.expose()
    @app.get("/lookup")
    async def lookup(item: Item = Body()):
        """Lookup by example."""
        return {"got": item.name}

    status, body = rpc(TestClient(app), "tools/list")
    schema = body["result"]["tools"][0]["inputSchema"]
    assert schema["properties"]["body"] == {"$ref": "#/$defs/Item"}
    assert "Item" in schema["$defs"]
    _, body = rpc(TestClient(app), "tools/call", {"name": "lookup", "arguments": {"body": {"id": 1, "name": "pen"}}})
    assert body["result"]["structuredContent"] == {"got": "pen"}


# -- the official MCP client, when installed ---------------------------------------------

def test_official_mcp_client_both_eras():
    pytest.importorskip("mcp.client.streamable_http")
    httpx2 = pytest.importorskip("httpx2")
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    app, mcp = make_app()

    @mcp.expose()
    @app.get("/items/{item_id:int}", response_model=Item)
    async def get_item(item_id: int):
        """One item."""
        return {"id": item_id, "name": "pen"}

    async def run(mode):
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as hc:
            async with Client(streamable_http_client("http://test/mcp", http_client=hc), mode=mode) as client:
                tools = await client.list_tools()
                result = await client.call_tool("get_item", {"item_id": 3})
                return [t.name for t in tools.tools], result.structured_content

    for mode in ("auto", "legacy"):
        names, data = asyncio.run(run(mode))
        assert names == ["get_item"]
        assert data == {"id": 3, "name": "pen", "note": None}


def _hs256(claims, secret):
    import base64
    import hashlib
    import hmac

    def b64(data):
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

    head = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = b64(json.dumps(claims).encode())
    sig = hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{b64(sig)}"


def test_jwt_scopes_apply_to_tool_calls():
    import time

    from cheema import jwt_auth, require_scopes

    secret = "s" * 32
    app, mcp = make_app()
    auth = jwt_auth(secret=secret)

    @mcp.expose()
    @app.get("/orders/{order_id:int}")
    async def get_order(order_id: int, user=Depends(require_scopes("orders:read", user=auth))):
        """One order."""
        return {"id": order_id}

    client = TestClient(app)
    _, body = rpc(client, "tools/list")
    assert body["result"]["tools"][0]["inputSchema"]["properties"] == {"order_id": {"type": "integer"}}
    exp = int(time.time()) + 60
    good = _hs256({"sub": "ann", "scope": "orders:read", "exp": exp}, secret)
    weak = _hs256({"sub": "ann", "scope": "orders:list", "exp": exp}, secret)
    _, body = rpc(client, "tools/call", {"name": "get_order", "arguments": {"order_id": 2}}, headers={"Authorization": f"Bearer {good}"})
    assert body["result"]["structuredContent"] == {"id": 2}
    _, body = rpc(client, "tools/call", {"name": "get_order", "arguments": {"order_id": 2}}, headers={"Authorization": f"Bearer {weak}"})
    assert body["result"]["isError"] is True
    assert "403" in body["result"]["content"][0]["text"]
