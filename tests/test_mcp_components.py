import base64

import pytest

from cheema import Cheema, Depends, Header, Model, Response
from cheema.testing import TestClient

MODERN = "2026-07-28"


def rpc(client, method, params=None, headers=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    resp = client.post("/mcp", json=body, headers=headers or {})
    return resp.status_code, resp.json()


class Summary(Model):
    day: str
    orders: int
    refunds: int


class Filter(Model):
    status: str
    limit: int = 10


def make_app(**kwargs):
    app = Cheema(title="Orders", version="1.2.0")
    return app, app.add_mcp(**kwargs)


# -- tools that aren't routes ------------------------------------------------------------

def test_custom_tool_with_arguments_body_and_dependencies():
    app, mcp = make_app()

    def tenant(x_tenant: str | None = Header(default=None)):
        return x_tenant or "default"

    @mcp.tool(title="Daily summary")
    async def summarize_orders(day: str, include_refunds: bool = True, who: str = Depends(tenant)) -> Summary:
        """Totals and refund count for one day."""
        return {"day": f"{day}@{who}", "orders": 12, "refunds": 2 if include_refunds else 0}

    @mcp.tool
    def find_orders(query: Filter):
        """Find orders by status."""
        return {"status": query.status, "limit": query.limit}

    client = TestClient(app)
    _, body = rpc(client, "tools/list")
    tools = {t["name"]: t for t in body["result"]["tools"]}
    assert sorted(tools) == ["find_orders", "summarize_orders"]
    summary = tools["summarize_orders"]
    assert summary["title"] == "Daily summary"
    assert summary["description"] == "Totals and refund count for one day."
    assert summary["inputSchema"]["required"] == ["day"]
    assert summary["annotations"]["readOnlyHint"] is True
    assert tools["find_orders"]["inputSchema"]["required"] == ["body"]

    _, body = rpc(client, "tools/call", {"name": "summarize_orders", "arguments": {"day": "mon", "include_refunds": False}})
    assert body["result"]["structuredContent"] == {"day": "mon@default", "orders": 12, "refunds": 0}
    _, body = rpc(client, "tools/call", {"name": "find_orders", "arguments": {"body": {"status": "open"}}})
    assert body["result"]["structuredContent"] == {"status": "open", "limit": 10}
    _, body = rpc(client, "tools/call", {"name": "find_orders", "arguments": {"body": {"limit": 3}}})
    assert body["result"]["isError"] is True
    assert "422" in body["result"]["content"][0]["text"]


def test_custom_tool_routes_are_hidden_from_http_and_openapi():
    app, mcp = make_app()

    @mcp.tool
    async def secret_tool():
        """Only for agents."""
        return {"ok": True}

    client = TestClient(app)
    assert client.post("/mcp/_cheema/tool/secret_tool").status_code == 404
    assert not any("_cheema" in path for path in client.get("/openapi.json").json()["paths"])
    _, body = rpc(client, "tools/call", {"name": "secret_tool", "arguments": {}})
    assert body["result"]["structuredContent"] == {"ok": True}


def test_custom_write_tools_need_allow_writes():
    app, mcp = make_app()

    @mcp.tool(read_only=False, destructive=True)
    async def purge_cache():
        """Empty the cache."""
        return {}

    with pytest.raises(ValueError, match="allow_writes=True"):
        _ = mcp.tools

    app2, mcp2 = make_app(allow_writes=True)

    @mcp2.tool(read_only=False, destructive=True)
    async def purge():
        """Empty the cache."""
        return {"purged": True}

    tool = mcp2.tools["purge"].definition()
    assert tool["annotations"] == {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False}


def test_custom_tool_names_clash_with_route_tools():
    app, mcp = make_app()

    @mcp.expose()
    @app.get("/same")
    async def same():
        """Route."""
        return {}

    @mcp.tool(name="same")
    async def other():
        """Tool."""
        return {}

    with pytest.raises(ValueError, match="same"):
        _ = mcp.tools


# -- resources ---------------------------------------------------------------------------

def test_function_resources_and_templates():
    app, mcp = make_app()
    calls = []

    @mcp.resource("orders://recent", description="The newest orders.", max_rows=3)
    async def recent_orders():
        calls.append("recent")
        return [{"id": i, "item": f"item-{i}"} for i in range(10)]

    @mcp.resource("orders://{order_id}/items", mime_type="text/csv")
    def order_items(order_id: int):
        """Items in one order."""
        return [{"order": order_id, "sku": "A-1"}, {"order": order_id, "sku": "=B-2"}]

    client = TestClient(app)
    _, body = rpc(client, "initialize", {"protocolVersion": "2025-11-25"})
    assert body["result"]["capabilities"]["resources"] == {"listChanged": False}
    assert "prompts" not in body["result"]["capabilities"]

    _, body = rpc(client, "resources/list")
    assert body["result"]["resources"] == [{"uri": "orders://recent", "name": "recent_orders", "mimeType": "application/json", "description": "The newest orders."}]
    _, body = rpc(client, "resources/templates/list")
    assert body["result"]["resourceTemplates"] == [{"uriTemplate": "orders://{order_id}/items", "name": "order_items", "mimeType": "text/csv", "description": "Items in one order."}]

    _, body = rpc(client, "resources/read", {"uri": "orders://recent"})
    (item,) = body["result"]["contents"]
    assert item["uri"] == "orders://recent" and item["mimeType"] == "application/json"
    assert item["text"] == '[{"id":0,"item":"item-0"},{"id":1,"item":"item-1"},{"id":2,"item":"item-2"}]'
    assert item["_meta"] == {"cheema/rowLimit": 3}

    _, body = rpc(client, "resources/read", {"uri": "orders://42/items"})
    (item,) = body["result"]["contents"]
    assert item["mimeType"] == "text/csv"
    assert item["text"].splitlines() == ["order,sku", "42,A-1", "42,'=B-2"]

    _, body = rpc(client, "resources/read", {"uri": "orders://nope"})
    assert body["error"]["code"] == -32602
    assert client.get("/mcp/_cheema/resource/0").status_code == 404


def test_route_resources():
    app, mcp = make_app()

    @mcp.expose_resource()
    @app.get("/orders/{order_id:int}", summary="One order")
    async def get_order(order_id: int):
        """One order by id."""
        if order_id == 404:
            from cheema import HTTPError

            raise HTTPError(404, "No such order")
        return {"id": order_id}

    @app.get("/catalog")
    @mcp.expose_resource(uri="catalog://all", name="catalog")
    async def catalog():
        """Everything we sell."""
        return [{"sku": "A-1"}]

    client = TestClient(app)
    _, body = rpc(client, "resources/templates/list")
    (template,) = body["result"]["resourceTemplates"]
    assert template["uriTemplate"] == "orders://orders/{order_id}"
    assert template["title"] == "One order"
    _, body = rpc(client, "resources/list")
    assert body["result"]["resources"][0]["uri"] == "catalog://all"

    _, body = rpc(client, "resources/read", {"uri": "orders://orders/7"})
    assert body["result"]["contents"][0]["text"] == '{"id":7}'
    _, body = rpc(client, "resources/read", {"uri": "orders://orders/404"})
    assert body["error"]["code"] == -32602
    _, body = rpc(client, "resources/read", {"uri": "catalog://all"})
    assert body["result"]["contents"][0]["text"] == '[{"sku":"A-1"}]'


def test_route_resource_rules():
    app, mcp = make_app()

    @mcp.expose_resource(uri="orders://{id}")
    @app.get("/orders/{order_id:int}")
    async def get_order(order_id: int):
        """One order."""
        return {}

    with pytest.raises(ValueError, match="path parameters"):
        _ = mcp.resources

    app2, mcp2 = make_app()

    @mcp2.expose_resource()
    @app2.post("/orders")
    async def create():
        """Create."""
        return {}

    with pytest.raises(ValueError, match="only GET"):
        _ = mcp2.resources

    with pytest.raises(ValueError, match="scheme"):
        make_app()[1].resource("recent")
    app3, mcp3 = make_app()
    with pytest.raises(ValueError, match="doesn't take"):
        mcp3.resource("orders://{order_id}")(lambda: [])


def test_binary_resources_come_as_blobs():
    app, mcp = make_app()

    @mcp.resource("files://logo", mime_type="image/png")
    async def logo():
        return Response(body=b"\x89PNG", headers=[(b"content-type", b"image/png")])

    _, body = rpc(TestClient(app), "resources/read", {"uri": "files://logo"})
    item = body["result"]["contents"][0]
    assert item["mimeType"] == "image/png"
    assert base64.b64decode(item["blob"]) == b"\x89PNG"


def test_modern_resource_reads_check_the_name_header():
    app, mcp = make_app()

    @mcp.resource("orders://recent")
    async def recent():
        return []

    client = TestClient(app)
    meta = {"io.modelcontextprotocol/protocolVersion": MODERN}
    headers = {"MCP-Protocol-Version": MODERN, "Mcp-Method": "resources/read", "Mcp-Name": "orders://recent"}
    status, body = rpc(client, "resources/read", {"uri": "orders://recent", "_meta": meta}, headers)
    assert status == 200
    assert body["result"]["cacheScope"] == "private" and body["result"]["ttlMs"] == 0
    headers["Mcp-Name"] = "orders://other"
    status, body = rpc(client, "resources/read", {"uri": "orders://recent", "_meta": meta}, headers)
    assert (status, body["error"]["code"]) == (400, -32020)


def test_no_resources_means_no_resource_methods():
    app, mcp = make_app()
    _, body = rpc(TestClient(app), "resources/list")
    assert body["error"]["code"] == -32601


# -- prompts -----------------------------------------------------------------------------

def test_prompts():
    app, mcp = make_app()

    @mcp.prompt(title="Investigate latency")
    def investigate_latency(route: str, window: str = "1h"):
        """Steps to find why a route got slow."""
        return f"Check p95 for {route} over {window}, then recent 5xx errors."

    @mcp.prompt
    async def review(order_id: str):
        return [("user", f"Review order {order_id}."), ("assistant", "Looking at it."), {"role": "user", "content": "Go on."}]

    client = TestClient(app)
    _, body = rpc(client, "initialize", {"protocolVersion": "2025-11-25"})
    assert body["result"]["capabilities"]["prompts"] == {"listChanged": False}
    _, body = rpc(client, "prompts/list")
    prompts = body["result"]["prompts"]
    assert [p["name"] for p in prompts] == ["investigate_latency", "review"]
    assert prompts[0] == {
        "name": "investigate_latency",
        "title": "Investigate latency",
        "description": "Steps to find why a route got slow.",
        "arguments": [{"name": "route", "required": True}, {"name": "window", "required": False}],
    }

    _, body = rpc(client, "prompts/get", {"name": "investigate_latency", "arguments": {"route": "/orders"}})
    assert body["result"]["messages"] == [{"role": "user", "content": {"type": "text", "text": "Check p95 for /orders over 1h, then recent 5xx errors."}}]
    _, body = rpc(client, "prompts/get", {"name": "review", "arguments": {"order_id": "9"}})
    assert [m["role"] for m in body["result"]["messages"]] == ["user", "assistant", "user"]

    _, body = rpc(client, "prompts/get", {"name": "investigate_latency", "arguments": {}})
    assert body["error"]["code"] == -32602
    _, body = rpc(client, "prompts/get", {"name": "investigate_latency", "arguments": {"route": "/x", "extra": "1"}})
    assert body["error"]["code"] == -32602
    _, body = rpc(client, "prompts/get", {"name": "missing"})
    assert body["error"]["code"] == -32602


def test_prompt_names_must_be_unique():
    app, mcp = make_app()

    @mcp.prompt(name="p")
    def one():
        return "1"

    with pytest.raises(ValueError, match="p"):
        mcp.prompt(name="p")(lambda: "2")


def test_resource_reads_are_audited():
    app = Cheema()
    audit = app.use_audit()
    mcp = app.add_mcp()

    @mcp.resource("orders://recent")
    async def recent():
        return []

    rpc(TestClient(app), "resources/read", {"uri": "orders://recent"})
    (event,) = audit.query(action="mcp.resource_read")
    assert event.target == "orders://recent" and event.outcome == "success"
