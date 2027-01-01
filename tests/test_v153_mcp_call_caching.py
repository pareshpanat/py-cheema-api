"""The response caches and the tool calls of an MCP endpoint."""
import pytest

from cheema import Cheema, HTTPError, ResponseCacheMiddleware, RouteCache
from cheema.request import Request
from cheema.testing import MCPTestClient, TestClient

KINDS = ["middleware", "route"]
SAME = {"host": "testserver", "accept": "application/json"}  # what a tool call sends


def make(kind, **mcp_options):
    app = Cheema()
    mcp = app.add_mcp("/mcp", **mcp_options)
    app.cache = type(app.cache)()
    if kind == "middleware":
        app.use(ResponseCacheMiddleware(ttl_seconds=60))
    return app, mcp, {"cache": RouteCache(60)} if kind == "route" else {}


def text(client, tool, arguments=None):
    return client.call_tool(tool, arguments)["content"][0]["text"]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("tool_first", [True, False])
def test_a_tool_reply_is_not_cached_for_an_address_of_another_route(kind, tool_first):
    app, mcp, cached = make(kind)

    @mcp.expose()
    @app.get("/users/{name}", **cached)
    def user(name: str):
        """One user."""
        return {"user": name}

    @app.get("/users/export", **cached)
    def export():
        return {"all": "users"}

    http, agent = TestClient(app), MCPTestClient(app, headers={"host": "testserver"})
    calls = [lambda: text(agent, "user", {"name": "export"}), lambda: http.get("/users/export", headers=SAME).text]
    got = [call() for call in calls] if tool_first else [call() for call in calls[::-1]][::-1]
    assert got == ['{"user":"export"}', '{"all":"users"}']


@pytest.mark.parametrize("kind", KINDS)
def test_a_caller_the_endpoint_signed_in_gets_no_reply_of_another(kind):
    async def gate(req: Request):
        user = {"k1": "ann", "k2": "bob"}.get(req.headers.get("x-key", ""))
        if user is None:
            raise HTTPError(401, "no key")
        req.state.user = user
        return {"sub": user}

    app, mcp, cached = make(kind, auth=gate, resource_url="http://localhost/mcp", audience=False)

    @mcp.expose()
    @app.get("/me", **cached)
    def me(req: Request):
        """Who is calling."""
        return {"me": req.state.user}

    assert [text(MCPTestClient(app, headers={"x-key": key}), "me") for key in ("k1", "k2")] == ['{"me":"ann"}', '{"me":"bob"}']


@pytest.mark.parametrize("kind", KINDS)
def test_open_tools_still_share_the_cache_with_http(kind):
    app, mcp, cached = make(kind)
    runs = []

    @mcp.expose()
    @app.get("/report/{day}", **cached)
    def report(day: str):
        """A slow report."""
        runs.append(day)
        return {"day": day}

    http, agent = TestClient(app), MCPTestClient(app, headers={"host": "testserver"})
    assert http.get("/report/mon", headers=SAME).json() == {"day": "mon"}
    assert text(agent, "report", {"day": "mon"}) == '{"day":"mon"}'
    assert runs == ["mon"]
