import asyncio
import io
import json
import os
import subprocess
import sys
import textwrap

import pytest

from cheema import Cheema, Model
from cheema.cli import main
from cheema.mcp import fixed_token_auth
from cheema.mcp.protocol import request_headers
from cheema.mcp.stdio import handle_line, pick_server, serve_stdio
from cheema.testing import MCPError, MCPTestClient

MODERN = "2026-07-28"
TOKEN = "stdio-token-for-tests-01"


class Order(Model):
    id: int
    item: str


def orders_app(**kwargs):
    app = Cheema(title="Orders", version="1.2.0")
    mcp = app.add_mcp(**kwargs)

    @mcp.expose()
    @app.get("/orders/{order_id:int}", response_model=Order)
    async def get_order(order_id: int):
        """Look up one order by id."""
        if order_id == 404:
            from cheema import HTTPError

            raise HTTPError(404, "no such order")
        return {"id": order_id, "item": "lamp"}

    @mcp.resource("orders://recent")
    async def recent():
        """Recent orders."""
        return [{"id": 1}, {"id": 2}]

    @mcp.prompt()
    def investigate(route: str):
        """Steps to find why a route got slow."""
        return f"Check {route}."

    return app, mcp


def modern(method, params=None, request_id=1):
    params = dict(params or {})
    params["_meta"] = {"io.modelcontextprotocol/protocolVersion": MODERN}
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}


# -- headers --------------------------------------------------------------------------------

def test_request_headers_match_the_body():
    assert request_headers(modern("tools/call", {"name": "get_order"})) == {"mcp-protocol-version": MODERN, "mcp-method": "tools/call", "mcp-name": "get_order"}
    assert request_headers(modern("tools/list")) == {"mcp-protocol-version": MODERN, "mcp-method": "tools/list"}
    assert request_headers(modern("resources/read", {"uri": "orders://café"}))["mcp-name"].startswith("=?base64?")
    assert request_headers({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) == {}


# -- MCPTestClient --------------------------------------------------------------------------

def test_mcp_test_client_covers_tools_resources_and_prompts():
    app, _ = orders_app()
    with MCPTestClient(app) as mcp:
        assert mcp.tool_names() == ["get_order"]
        result = mcp.call_tool("get_order", {"order_id": 7})
        assert result["isError"] is False
        assert result["structuredContent"] == {"id": 7, "item": "lamp"}
        failed = mcp.call_tool("get_order", {"order_id": 404})
        assert failed["isError"] is True
        assert [r["uri"] for r in mcp.list_resources()] == ["orders://recent"]
        assert json.loads(mcp.read_resource("orders://recent")[0]["text"]) == [{"id": 1}, {"id": 2}]
        assert [p["name"] for p in mcp.list_prompts()] == ["investigate"]
        assert mcp.get_prompt("investigate", {"route": "/orders"})["messages"][0]["content"]["text"] == "Check /orders."


def test_mcp_test_client_raises_mcp_errors_and_sends_tokens():
    app, _ = orders_app(auth=fixed_token_auth(TOKEN), resource_url="https://api.example.com/mcp")
    with MCPTestClient(app) as anonymous:
        with pytest.raises(MCPError) as info:
            anonymous.list_tools()
        assert info.value.status == 401
    with MCPTestClient(app, token=TOKEN) as mcp:
        assert mcp.tool_names() == ["get_order"]
        with pytest.raises(MCPError) as info:
            mcp.request("nope/method")
        assert info.value.code == -32601


# -- stdio ----------------------------------------------------------------------------------

def test_pick_server_finds_the_endpoint():
    app, mcp = orders_app()
    assert pick_server(app, None) is mcp
    assert pick_server(app, "/mcp/") is mcp
    with pytest.raises(LookupError, match="no MCP endpoint at"):
        pick_server(app, "/other")
    second = app.add_mcp("/agents")
    with pytest.raises(LookupError, match="more than one"):
        pick_server(app, None)
    assert pick_server(app, "/agents") is second
    with pytest.raises(LookupError, match="add_mcp"):
        pick_server(Cheema(), None)


def test_serve_stdio_answers_each_line():
    app, mcp = orders_app()
    lines = [
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        "",
        "not json",
        json.dumps(modern("tools/call", {"name": "get_order", "arguments": {"order_id": 3}}, request_id=2)),
    ]
    out = io.StringIO()
    code = asyncio.run(serve_stdio(app, mcp, stdin=io.StringIO("\n".join(lines) + "\n"), stdout=out))
    assert code == 0
    answers = [json.loads(line) for line in out.getvalue().splitlines()]
    assert len(answers) == 3
    assert answers[0]["result"]["protocolVersion"] == "2025-06-18"
    assert answers[1]["error"]["code"] == -32700
    assert answers[2]["id"] == 2 and answers[2]["result"]["structuredContent"] == {"id": 3, "item": "lamp"}


def test_stdio_sends_the_token_and_reports_refusals():
    app, mcp = orders_app(auth=fixed_token_auth(TOKEN), resource_url="https://api.example.com/mcp")

    async def run(token):
        await app._run_startup()
        try:
            return json.loads(await handle_line(app, mcp, json.dumps(modern("tools/list")), token))
        finally:
            await app._run_shutdown()

    assert asyncio.run(run(TOKEN))["result"]["tools"][0]["name"] == "get_order"
    refused = asyncio.run(run(None))
    assert "error" in refused


# -- the command ----------------------------------------------------------------------------

APP_SOURCE = '''
from cheema import Cheema

print("hello from the app")  # must not reach standard output in stdio mode

app = Cheema(title="Stdio", version="1.0.0")
mcp = app.add_mcp(allow_writes=True)


@mcp.expose()
@app.get("/ping")
async def ping():
    """Say pong."""
    return {"pong": True}


@mcp.expose()
@app.post("/reset")
async def reset():
    """Reset the counters."""
    return {"reset": True}
'''


@pytest.fixture()
def app_dir(tmp_path):
    (tmp_path / "stdio_app.py").write_text(textwrap.dedent(APP_SOURCE))
    yield tmp_path
    sys.modules.pop("stdio_app", None)


def test_cheema_mcp_check_lists_tools_and_warns(app_dir, capsys):
    code = main(["mcp", "stdio_app:app", "--app-dir", str(app_dir), "--check"])
    out = capsys.readouterr().out
    assert code == 0
    assert "MCP endpoint /mcp: 2 tools, 0 resources, 0 prompts" in out
    assert "tool ping (GET /ping, read-only)" in out
    assert "tool reset (POST /reset, writes)" in out
    assert "warning: tools that write are offered and the endpoint has no auth=" in out


def test_cheema_mcp_check_warns_about_many_tools(tmp_path, capsys):
    routes = "\n".join(f'@app.get("/r{i}")\nasync def r{i}():\n    """Route {i}."""\n    return {{}}\n' for i in range(41))
    (tmp_path / "many_app.py").write_text(f"from cheema import Cheema\napp = Cheema()\n{routes}\napp.add_mcp(include_paths=['/r*'])\n")
    try:
        code = main(["mcp", "many_app:app", "--app-dir", str(tmp_path), "--check"])
    finally:
        sys.modules.pop("many_app", None)
    out = capsys.readouterr().out
    assert code == 0
    assert "41 tools is a lot" in out


def test_cheema_mcp_check_fails_on_a_bad_setup(tmp_path, capsys):
    (tmp_path / "bad_app.py").write_text("from cheema import Cheema\napp = Cheema()\napp.add_mcp(include=['missing'])\n")
    try:
        code = main(["mcp", "bad_app:app", "--app-dir", str(tmp_path), "--check"])
    finally:
        sys.modules.pop("bad_app", None)
    assert code == 1
    assert "missing" in capsys.readouterr().err


def test_cheema_mcp_needs_an_endpoint_and_a_set_token_variable(tmp_path, capsys, monkeypatch):
    (tmp_path / "plain_app.py").write_text("from cheema import Cheema\napp = Cheema()\napp.add_mcp()\n")
    (tmp_path / "none_app.py").write_text("from cheema import Cheema\napp = Cheema()\n")
    monkeypatch.delenv("NO_SUCH_TOKEN_VAR", raising=False)
    try:
        assert main(["mcp", "none_app:app", "--app-dir", str(tmp_path)]) == 1
        assert "add_mcp" in capsys.readouterr().err
        assert main(["mcp", "plain_app:app", "--app-dir", str(tmp_path), "--token-env", "NO_SUCH_TOKEN_VAR"]) == 1
        assert "NO_SUCH_TOKEN_VAR" in capsys.readouterr().err
    finally:
        sys.modules.pop("plain_app", None)
        sys.modules.pop("none_app", None)


def test_cheema_mcp_over_stdio_in_a_real_process(app_dir):
    messages = [
        modern("tools/list"),
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        modern("tools/call", {"name": "ping", "arguments": {}}, request_id=2),
    ]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([os.getcwd(), os.environ.get("PYTHONPATH", "")])}
    proc = subprocess.run(
        [sys.executable, "-m", "cheema.cli", "mcp", "stdio_app:app", "--app-dir", str(app_dir)],
        input="".join(json.dumps(m) + "\n" for m in messages),
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    answers = [json.loads(line) for line in proc.stdout.splitlines()]
    assert [a["id"] for a in answers] == [1, 2]
    assert [t["name"] for t in answers[0]["result"]["tools"]] == ["ping", "reset"]
    assert answers[1]["result"]["structuredContent"] == {"pong": True}
    assert "hello from the app" in proc.stderr
