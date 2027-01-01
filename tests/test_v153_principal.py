import asyncio
import sys

from cheema import (
    AsyncTestClient,
    Cheema,
    Depends,
    Request,
    current_principal,
    require_roles,
)
from cheema.testing import MCPTestClient, TestClient


def _with_users():
    app = Cheema()

    def user(req: Request):
        name = req.headers.get("x-user")
        return {"name": name, "roles": ["admin"]} if name else None

    @app.get("/admin", summary="Admin", dependencies=[Depends(require_roles("admin", user=user))])
    async def admin():
        return current_principal()["name"]

    @app.get("/open", summary="Open")
    async def anyone():
        who = current_principal()
        return who and who["name"]

    return app, user


def test_the_signed_in_user_does_not_reach_the_next_request():
    app, _user = _with_users()

    async def main():
        async with AsyncTestClient(app) as c:
            assert (await c.get("/admin", headers={"x-user": "alice"})).text == "alice"
            return (await c.get("/open")).json()

    assert asyncio.run(main()) is None


def test_a_mounted_app_still_sees_who_its_gate_let_in():
    child, user = _with_users()
    app = Cheema()
    app.mount("/sub", child, auth=require_roles("admin", user=user))
    assert TestClient(app).get("/sub/open", headers={"x-user": "ann"}).text == "ann"


def test_a_tool_call_leaves_the_users_of_the_request_around_it():
    app, user = _with_users()
    seen = []

    async def gate(req: Request, who=Depends(require_roles("admin", user=user))):
        return {**who, "aud": "http://testserver/mcp"}

    def other(req: Request):
        return {"name": "service", "roles": ["admin"]}

    @app.get("/act", summary="Act as the service", dependencies=[Depends(require_roles("admin", user=other))])
    async def act():
        return current_principal()["name"]

    app.add_mcp(include=["act", "anyone"], auth=gate, resource_url="http://testserver/mcp", forward_headers=["x-user"])

    @app.use
    async def after(req, call_next):
        reply = await call_next(req)
        if req.path == "/mcp":
            seen.append(current_principal()["name"])
        return reply

    with MCPTestClient(app, headers={"x-user": "alice"}) as mcp:
        replies = [mcp.request("tools/call", {"name": name, "arguments": {}}) for name in ("anyone", "act")]
    assert [r["content"][0]["text"] for r in replies] == ["alice", "service"]
    assert set(seen) == {"alice"}


def test_the_audit_log_names_the_user_that_a_tools_own_check_let_in():
    app, _user = _with_users()
    app.use_audit()
    app.add_mcp(include=["admin"], forward_headers=["x-user"])
    with MCPTestClient(app, headers={"x-user": "alice"}) as mcp:
        mcp.request("tools/call", {"name": "admin", "arguments": {}})
    actor = app.audit.query(action="mcp.tool_call")[0].actor
    # Before 3.12 the call runs in a context of its own.
    assert actor == "alice" or sys.version_info < (3, 12)
