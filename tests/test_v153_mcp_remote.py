"""Other MCP servers that are slow, broken or away."""

import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from cheema import Cheema, Request
from cheema.mcp.remote import RemoteServer
from cheema.testing import MCPError, MCPTestClient

ASK = {"name": "ask", "description": "Ask.", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}}


class Other:
    """An MCP server whose tool list and answers a test chooses."""

    def __init__(self, tools=(ASK,), call=None, listing=None):
        self.headers = []
        other = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                other.headers.append({k.lower(): v for k, v in self.headers.items()})
                method = body.get("method")
                if method == "tools/list" and listing is not None:
                    return listing(self, body)
                if method == "tools/call" and call is not None:
                    return call(self, body)
                results = {"initialize": {"protocolVersion": "2025-11-25", "capabilities": {}}, "tools/list": {"tools": list(tools)}, "tools/call": {"content": [{"type": "text", "text": "x" * 3000}]}}
                self.reply(json.dumps({"jsonrpc": "2.0", "id": body.get("id"), "result": results.get(method, {})}).encode())

            def reply(self, data):
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/mcp"
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def app_with(other, **options):
    app = Cheema()
    mcp = app.add_mcp("/mcp", max_result=1024)

    @mcp.tool()
    async def own():
        """Own."""
        return {}

    return app, mcp.add_remote(getattr(other, "url", other), **{"name": "other", "prefix": "o_", **options})


BAD = {
    "annotations": {**ASK, "name": "bad", "annotations": "read-only"},
    "text": {**ASK, "name": "bad", "description": "half \ud83d"},
    "schema": {**ASK, "name": "bad", "inputSchema": None},
    "output": {**ASK, "name": "bad", "outputSchema": []},
    "icons": {**ASK, "name": "bad", "icons": "x"},
}


@pytest.mark.parametrize("kind", BAD)
def test_one_bad_definition_hides_only_that_tool(kind, caplog):
    with Other([BAD[kind], {**ASK, "outputSchema": None, "title": None}]) as other, caplog.at_level(logging.WARNING, "cheema.events"):
        app, _ = app_with(other)
        tools = MCPTestClient(app).list_tools()
    assert [t["name"] for t in tools] == ["o_ask", "own"]
    assert None not in tools[0].values()
    assert [r.reason for r in caplog.records if getattr(r, "event", "") == "mcp.remote_tool_skipped"]


@pytest.mark.parametrize("answer", [b"nonsense\r\n\r\n", b"HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\nzz\r\n", None, b'{"jsonrpc": "2.0", "id": ' + b"9" * 5000 + b"}"])
def test_a_broken_answer_is_a_tool_error(answer):
    def call(handler, body):
        data = answer if answer is not None else b"[" * 200_000
        if data.startswith((b"{", b"[")):
            return handler.reply(data)
        handler.wfile.write(data)
        handler.close_connection = True

    with Other(call=call) as other:
        app, _ = app_with(other)
        audit = app.use_audit()
        result = MCPTestClient(app).call_tool("o_ask")
    assert result["isError"] and "other" in result["content"][0]["text"].lower()
    assert audit.query(action="mcp.tool_call")[0].outcome == "failure"


def test_listing_stops_at_its_limit_however_slowly_the_answer_comes():
    def listing(handler, body):
        handler.send_response(200)
        handler.send_header("content-type", "application/json")
        handler.send_header("content-length", "1000")
        handler.end_headers()
        for _ in range(8):
            handler.wfile.write(b" ")
            handler.wfile.flush()
            time.sleep(0.1)

    with Other(listing=listing) as other:
        app, _ = app_with(other, timeout=0.25)
        started = time.monotonic()
        assert MCPTestClient(app).tool_names() == ["own"]
        assert time.monotonic() - started < 0.7


def test_a_tool_of_a_server_that_is_away_is_a_tool_error():
    app, _ = app_with("http://127.0.0.1:9/mcp", timeout=1)
    agent = MCPTestClient(app)
    for _ in range(2):
        result = agent.call_tool("o_ask")
        assert result["isError"] and "can't be reached" in result["content"][0]["text"]
    with pytest.raises(MCPError, match="Unknown tool"):
        agent.call_tool("something_else")


def test_a_cut_reply_of_a_tool_with_an_output_schema_is_an_error():
    for schema, is_error in (({"type": "object"}, True), (None, False)):
        with Other([{**ASK, "outputSchema": schema}]) as other:
            app, _ = app_with(other)
            result = MCPTestClient(app).call_tool("o_ask")
        assert result["isError"] is is_error and "Cut at 1024" in result["content"][0]["text"]


def test_a_token_never_reaches_the_log(caplog):
    with Other() as other, caplog.at_level(logging.INFO, "cheema.events"):
        app, _ = app_with(other, token="dapi-SECRET\n")  # as read from a file
        assert MCPTestClient(app).tool_names() == ["o_ask", "own"]
        assert other.headers[-1]["authorization"] == "Bearer dapi-SECRET"
        app, _ = app_with(other, token="dapi-SECRET\nx: y")
        assert MCPTestClient(app).tool_names() == ["own"]
        app, _ = app_with(other, headers={"x-key": "SECRET\n"})
        assert MCPTestClient(app).tool_names() == ["own"]
    assert caplog.records and "SECRET" not in " ".join(str(vars(r)) for r in caplog.records)


def test_a_token_function_gets_the_request_when_it_asks_for_it():
    def optional(request=None):
        return request.headers["x-user"] if request is not None else "shared"

    with Other() as other:
        app, _ = app_with(other, token=optional)
        assert "o_ask" in MCPTestClient(app, headers={"x-user": "ann"}).tool_names()
        assert other.headers[-1]["authorization"] == "Bearer ann"

    def takes(fn):
        return RemoteServer("http://localhost/mcp", name="x", token=fn)._token_takes_request

    def typed(req: Request):
        return "t"

    assert takes(typed) and not takes(lambda: "t") and not takes(lambda region="eu": "t")
    assert not takes(lambda request=None, region="eu": "t")
