"""A tool call runs its own route, with the values it was given, on the endpoint it was offered by."""

import asyncio
import functools

import pytest

from cheema import Cheema, Depends, HTTPError, Model, Request, StreamingResponse
from cheema.mcp import fixed_token_auth
from cheema.testing import MCPError, MCPTestClient, TestClient

TOKEN = "routes-test-token-000001"


def text(result):
    return result["content"][0]["text"]


def users_app(**options):
    app = Cheema(title="shop")
    mcp = app.add_mcp("/mcp", **options)

    @mcp.expose()
    @app.get("/users/{user_id}")
    async def get_user(user_id: str):
        """A user."""
        return {"user": user_id}

    return app, mcp


@pytest.mark.parametrize("value", ["ann@example.com", "José Diaz", "50%", "a+b c", "a%20b", "x?y#z", "..", "日本"])
def test_a_path_argument_reaches_the_route_as_it_was_given(value):
    app, _ = users_app()
    seen = []

    class Watch:
        def __init__(self, inner):
            self.inner = inner

        async def __call__(self, scope, receive, send):
            if "cheema.mcp_call" in scope:
                seen.append((scope["path"], scope["raw_path"]))
            await self.inner(scope, receive, send)

    app.use_asgi(Watch)
    assert MCPTestClient(app).call_tool("get_user", {"user_id": value})["structuredContent"] == {"user": value}
    (path, raw), = seen
    assert path == f"/users/{value}"
    assert raw.isascii() and b" " not in raw and b"?" not in raw


def test_an_argument_never_turns_into_another_route(tmp_path):
    (tmp_path / "logo").write_text("a file")
    ran = []
    app, mcp = users_app(exclude=["export_all"])

    @app.get("/users/export")
    async def export_all():
        """Everybody."""
        ran.append("export")
        return {"all": True}

    @app.get("/users/{user_id}/secret")
    async def secret(user_id: str):
        ran.append("secret")
        return {}

    child = Cheema()

    @child.get("/")
    async def inside():
        ran.append("mounted")
        return {}

    app.mount("/users/admin", child)
    app.mount_static("/users", str(tmp_path))
    agent = MCPTestClient(app)
    for value in ("export", "admin", "logo"):
        assert agent.call_tool("get_user", {"user_id": value})["structuredContent"] == {"user": value}
    result = agent.call_tool("get_user", {"user_id": "5/secret"})
    assert result["isError"] and "404" in text(result) and "'/'" in text(result)
    assert ran == []
    # over plain HTTP the paths still mean what they did
    web = TestClient(app)
    assert web.get("/users/export").json() == {"all": True}
    assert web.get("/users/logo").text == "a file"
    assert web.get("/users/5").json() == {"user": "5"}


def test_a_value_the_converter_refuses_is_a_tool_error():
    app = Cheema()
    mcp = app.add_mcp("/mcp")
    audit = app.use_audit()

    @mcp.expose()
    @app.get("/orders/{order_id:int}")
    async def get_order(order_id: int):
        """An order."""
        return {"id": order_id}

    @app.get("/orders/stats")
    async def stats():
        return {"total": 1}

    agent = MCPTestClient(app)
    assert agent.call_tool("get_order", {"order_id": 7})["structuredContent"] == {"id": 7}
    for bad in ("stats", "", "7/x"):
        result = agent.call_tool("get_order", {"order_id": bad})
        assert result["isError"] and text(result).startswith("HTTP 404"), bad
    assert [e.outcome for e in audit.query(action="mcp.tool_call")] == ["failure"] * 3 + ["success"]


def test_path_converter_and_several_parameters_in_a_segment():
    app = Cheema(title="files")
    mcp = app.add_mcp("/mcp")

    @mcp.expose()
    @app.get("/files/{name}.{ext}")
    async def one(name: str, ext: str):
        """A file."""
        return {"name": name, "ext": ext}

    @mcp.expose()
    @mcp.expose_resource()
    @app.get("/tree/{path:path}")
    async def tree(path: str):
        """A path."""
        return {"path": path}

    agent = MCPTestClient(app)
    assert agent.call_tool("one", {"name": "v1.2", "ext": "gz"})["structuredContent"] == {"name": "v1.2", "ext": "gz"}
    # as the router reads /tree//etc/passwd: a handler never gets an absolute path
    assert agent.call_tool("tree", {"path": "/etc//passwd"})["structuredContent"] == {"path": "etc/passwd"}
    assert agent.read_resource("files://tree/a/b%20c.txt")[0]["text"] == '{"path":"a/b c.txt"}'


def test_a_parameter_read_from_the_request_is_an_argument_too():
    app = Cheema()
    mcp = app.add_mcp("/mcp")

    @mcp.expose()
    @app.get("/teams/{team}/members/{number:int}")
    async def member(request: Request):
        """A member."""
        return dict(request.path_params)

    agent = MCPTestClient(app)
    schema = agent.list_tools()[0]["inputSchema"]
    assert schema["properties"]["number"]["type"] == "integer" and sorted(schema["required"]) == ["number", "team"]
    assert agent.call_tool("member", {"team": "red", "number": 3})["structuredContent"] == {"team": "red", "number": "3"}
    assert agent.call_tool("member", {"team": "red"})["isError"]


def test_a_handler_can_still_send_a_request_of_its_own_from_its_scope():
    app, mcp = users_app()

    @mcp.expose()
    @app.get("/both/{user_id}")
    async def both(user_id: str, request: Request):
        """Through another route."""
        sent = []

        async def send(message):
            sent.append(message)

        await app({**request.scope, "path": "/users/" + user_id}, None, send)
        return {"inner": sent[-1]["body"].decode()}

    assert MCPTestClient(app).call_tool("both", {"user_id": "9"})["structuredContent"] == {"inner": '{"user":"9"}'}


def test_the_call_cannot_change_the_outer_requests_state():
    app = Cheema()
    mcp = app.add_mcp("/mcp")
    outer = []

    @app.use
    async def who(request, call_next):
        if request.path == "/mcp":
            request.state.user = "ann"
        response = await call_next(request)
        if request.path == "/mcp":
            outer.append((request.state.user, request.state.get("seen")))
        return response

    @mcp.expose()
    @app.get("/me")
    async def me(request: Request):
        """Who."""
        name, request.state.user, request.state.seen = request.state.user, "changed", True
        return {"user": name}

    assert MCPTestClient(app).call_tool("me")["structuredContent"] == {"user": "ann"}
    assert outer == [("ann", None)]


def test_a_mounted_apps_route_finds_what_the_mounts_gate_gave():
    child = Cheema()
    mcp = child.add_mcp("/mcp")

    @mcp.expose()
    @child.get("/me")
    async def me(request: Request):
        """Who."""
        return {"user": request.scope["cheema.mount_auth"]}

    app = Cheema()
    app.mount("/v1", child, auth=lambda req: "ann")
    assert MCPTestClient(app, "/v1/mcp").call_tool("me")["structuredContent"] == {"user": "ann"}


def test_a_mark_counts_only_for_the_endpoint_that_made_it():
    app = Cheema()
    public = app.add_mcp("/mcp")
    admin = app.add_mcp("/admin-mcp", auth=fixed_token_auth(TOKEN), resource_url="https://api.example.com/admin-mcp")

    def logged(fn):
        @functools.wraps(fn)
        async def inner(*args, **kwargs):
            return await fn(*args, **kwargs)

        return inner

    @admin.expose()
    @admin.expose_resource()
    @app.get("/above")
    async def above():
        """Marked above the route."""
        return {}

    @app.get("/below")
    @admin.expose()
    async def below():
        """Marked below the route."""
        return {}

    @app.get("/wrapped")
    @logged
    @admin.expose(name="renamed")
    async def wrapped():
        """Marked below another decorator."""
        return {}

    @public.expose(name="both_public")
    @admin.expose(name="both_admin")
    @app.get("/both")
    async def both():
        """On both."""
        return {}

    assert MCPTestClient(app).tool_names() == ["both_public"]
    with pytest.raises(MCPError):  # no resources here
        MCPTestClient(app).list_resources()
    secret = MCPTestClient(app, "/admin-mcp", token=TOKEN)
    assert secret.tool_names() == ["above", "below", "both_admin", "renamed"]
    assert len(secret.list_resources()) == 1


def test_marking_a_wrapper_does_not_mark_what_it_was_made_from():
    app = Cheema()
    first, second = app.add_mcp("/one"), app.add_mcp("/two")

    async def plain():
        """Plain."""
        return {}

    first.expose(plain)
    wrapper = functools.wraps(plain)(lambda: {})
    second.expose(name="other")(wrapper)
    app.get("/plain")(plain)
    app.get("/wrapper", operation_id="wrapper_op")(wrapper)
    assert MCPTestClient(app, "/two").tool_names() == ["other"]
    assert sorted(t.path for t in first.tools.values()) == ["/plain", "/wrapper"]


def test_a_function_tool_may_run_past_the_apps_request_timeout():
    app = Cheema(request_timeout=0.1)
    mcp = app.add_mcp("/mcp", timeout=5)

    @mcp.tool()
    async def slow():
        """Takes its time."""
        await asyncio.sleep(0.25)
        return {"ok": True}

    @mcp.resource("slow://report")
    async def report():
        """Too."""
        await asyncio.sleep(0.25)
        return {"ok": True}

    agent = MCPTestClient(app)
    assert agent.call_tool("slow")["structuredContent"] == {"ok": True}
    assert agent.read_resource("slow://report")[0]["text"] == '{"ok":true}'


def test_a_pattern_passes_over_hidden_routes():
    app = Cheema()
    app.add_mcp("/mcp", auth=fixed_token_auth(TOKEN), resource_url="https://api.example.com/mcp", include_paths="/*")
    app.add_mcp("/other")

    @app.get("/shown")
    async def shown():
        """Shown."""
        return {}

    @app.get("/hidden", include_in_schema=False)
    async def hidden():
        """Hidden."""
        return {}

    with MCPTestClient(app, token=TOKEN) as agent:
        assert agent.tool_names() == ["shown"]
    named = Cheema()
    named.add_mcp("/mcp", include=["hidden"])
    named.get("/hidden", include_in_schema=False)(hidden)
    with pytest.raises(RuntimeError, match="include_in_schema=False"):
        TestClient(named).__enter__()


def test_a_plain_string_is_one_item_of_a_list_option():
    app = Cheema()
    mcp = app.add_mcp(
        "/mcp", auth=fixed_token_auth(TOKEN), resource_url="https://api.example.com/mcp", include_tags="reports", exclude="private",
        scopes="orders:read", authorization_servers="https://login.example.com", forward_headers="X-Tenant", allowed_origins="https://app.example.com",
    )

    @app.get("/report", tags=["reports"])
    async def report(request: Request):
        """Report."""
        return {"tenant": request.headers.get("x-tenant")}

    @app.get("/private", tags=["reports"])
    async def private():
        """Private."""
        return {}

    agent = MCPTestClient(app, token=TOKEN, headers={"x-tenant": "acme", "origin": "https://app.example.com"})
    assert agent.tool_names() == ["report"]
    assert agent.call_tool("report")["structuredContent"] == {"tenant": "acme"}
    meta = mcp.protected_resource_metadata()
    assert meta["scopes_supported"] == ["orders:read"] and meta["authorization_servers"] == ["https://login.example.com"]
    assert Cheema().add_mcp("/mcp", include_tags="").include_tags == ()


def test_types_local_to_a_factory_work_on_tools_and_resources():
    def make():
        class Order(Model):
            sku: str

        def tenant() -> str:
            return "acme"

        app = Cheema()
        mcp = app.add_mcp("/mcp")

        @mcp.tool()
        async def check(order: "Order", who: str = Depends(tenant)):
            """Check."""
            return {"sku": order.sku, "who": who}

        async def direct(order: "Order"):
            """Direct."""
            return {"sku": order.sku}

        mcp.tool(direct)
        return app

    agent = MCPTestClient(make())
    assert agent.call_tool("check", {"body": {"sku": "a1"}})["structuredContent"] == {"sku": "a1", "who": "acme"}
    assert agent.call_tool("direct", {"body": {"sku": "a1"}})["structuredContent"] == {"sku": "a1"}


def test_two_endpoints_keep_their_tools_apart_while_a_route_streams():
    app = Cheema()
    mcp = app.add_mcp("/mcp")

    @mcp.expose()
    @app.get("/rows/{n:int}")
    async def rows(n: int):
        """Rows."""
        if n > 5:
            raise HTTPError(400, "too many")

        async def body():
            for i in range(n):
                yield str(i).encode()

        return StreamingResponse(body(), media_type="text/plain")

    agent = MCPTestClient(app)
    assert text(agent.call_tool("rows", {"n": 3})) == "012"
    assert "too many" in text(agent.call_tool("rows", {"n": 6}))
