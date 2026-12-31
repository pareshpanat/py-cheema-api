"""A route's own access rules hold when an agent calls it as a tool."""

import itertools

import pytest

from cheema import (
    APIRouter,
    Cheema,
    Depends,
    Header,
    HTTPError,
    Request,
    SessionMiddleware,
    jwt_auth,
    require_roles,
    require_scopes,
)
from cheema.mcp import Elicit, mcp_elicit
from cheema.middleware import RateLimitMiddleware
from cheema.testing import MCPTestClient
from tests.test_mcp_auth import SECRET, make_token

auth = jwt_auth(secret=SECRET)
OWNERS = {1: "ann", 2: "bob"}


def token(sub="ann", **claims):
    return make_token(sub=sub, **claims)


def call(app, name, arguments=None, *, token=None, headers=None, **more):
    with MCPTestClient(app, token=token, headers=headers) as client:
        result = client.call_tool(name, arguments, **more)
    return result["isError"], result["content"][0]["text"]


def base(**options):
    app = Cheema(title="orders", **options)
    return app, app.add_mcp("/mcp", allow_writes=True), []


def test_each_user_sees_only_their_own_records():
    app, mcp, _ = base()

    @mcp.expose()
    @app.get("/orders/{order_id:int}")
    def get_order(order_id: int, user=Depends(auth)):
        """An order."""
        if OWNERS.get(order_id) != user["sub"]:
            raise HTTPError(404, "Not Found")
        return {"id": order_id}

    assert call(app, "get_order", {"order_id": 1}, token=token("ann"))[0] is False
    failed, text = call(app, "get_order", {"order_id": 2}, token=token("ann"))
    assert failed and "404" in text
    assert call(app, "get_order", {"order_id": 2}, token=token("bob"))[0] is False


@pytest.mark.parametrize(
    "bearer",
    [None, "junk", make_token(secret="x" * 32), make_token(exp=1), "eyJhbGciOiJub25lIn0.eyJzdWIiOiJhbm4iLCJleHAiOjk5OTk5OTk5OTl9."],
    ids=["none", "junk", "wrong-signature", "expired", "alg-none"],
)
def test_bad_tokens_run_nothing(bearer):
    app, mcp, ran = base()

    @mcp.expose()
    @app.post("/orders")
    def add(user=Depends(auth)):
        """Add."""
        ran.append(user)
        return {}

    failed, text = call(app, "add", token=bearer)
    assert failed and "401" in text and ran == []


def test_roles_scopes_router_and_app_wide_dependencies():
    def tenant(req: Request, x_tenant: str = Header(default="")):
        if x_tenant == "blocked" and req.path != "/mcp":
            raise HTTPError(403, "tenant blocked")

    app = Cheema(dependencies=[Depends(tenant)])
    mcp = app.add_mcp("/mcp", forward_headers=["x-tenant"])
    router = APIRouter(prefix="/admin", dependencies=[Depends(require_roles("admin", user=auth))])

    @router.get("/stats")
    def stats():
        """Stats."""
        return {}

    @app.get("/notes")
    def notes(user=Depends(require_scopes("notes:read", user=auth))):
        """Notes."""
        return {}

    mcp.expose(stats)
    mcp.expose(notes)
    app.include_router(router)

    assert call(app, "stats", token=token())[0] is True
    assert call(app, "stats", token=token(roles=["admin"]))[0] is False
    assert call(app, "notes", token=token(scope="other"))[0] is True
    assert call(app, "notes", token=token(scope="notes:read"))[0] is False
    failed, text = call(app, "notes", token=token(scope="notes:read"), headers={"x-tenant": "blocked"})
    assert failed and "tenant blocked" in text


def test_function_tools_and_resources_keep_their_dependencies():
    app, mcp, _ = base()

    @mcp.tool()
    def whoami(user=Depends(auth)) -> str:
        """Who."""
        return user["sub"]

    @mcp.resource("me://profile")
    def profile(user=Depends(require_roles("admin", user=auth))):
        """Profile."""
        return {"sub": user["sub"]}

    assert call(app, "whoami", token=token("cy")) == (False, "cy")
    assert call(app, "whoami")[0] is True
    from cheema.testing import MCPError

    with MCPTestClient(app, token=token()) as client, pytest.raises(MCPError, match="403"):
        client.read_resource("me://profile")


def test_middleware_auth_and_rate_limits_apply_to_tool_calls():
    app, mcp, ran = base()

    @mcp.expose()
    @app.get("/internal/report")
    def report():
        """Report."""
        ran.append(1)
        return {}

    async def gate(req, call_next):
        if req.path.startswith("/internal") and req.headers.get("authorization") != "Bearer staff":
            raise HTTPError(403, "staff only")
        return await call_next()

    app.use(gate)
    assert call(app, "report", token="visitor")[0] is True and ran == []
    assert call(app, "report", token="staff")[0] is False

    limited, mcp2, _ = base()

    @mcp2.expose()
    @limited.get("/cheap")
    def cheap():
        """Cheap."""
        return {}

    others = itertools.count()
    by_tool = lambda scope: "tools" if "cheema.mcp_call" in scope else str(next(others))  # noqa: E731
    limited.use_asgi(RateLimitMiddleware(max_requests=3, window_seconds=60, key_func=by_tool))
    with MCPTestClient(limited) as client:
        outcomes = [client.call_tool("cheap")["isError"] for _ in range(5)]
    assert outcomes == [False, False, False, True, True]


def test_a_session_cookie_never_reaches_a_tool():
    app, mcp, ran = base()
    app.use_asgi(SessionMiddleware(secret_key="c" * 32))

    @app.get("/login")
    def login(req: Request):
        req.set_session_value("user", "ann")
        return {}

    @mcp.expose()
    @app.get("/mine")
    def mine(req: Request):
        """Mine."""
        if not req.session.get("user"):
            raise HTTPError(401, "sign in")
        ran.append(1)
        return {}

    from cheema.testing import TestClient

    cookie = TestClient(app).get("/login").headers["set-cookie"].split(";")[0]
    assert call(app, "mine", headers={"cookie": cookie})[0] is True and ran == []


def test_a_question_comes_after_the_permission_check_and_is_checked_again_after_the_answer():
    app, mcp, ran = base()
    allowed = {"ann"}

    def may_delete(user=Depends(auth)):
        if user["sub"] not in allowed:
            raise HTTPError(403, "not allowed")
        return user

    @mcp.expose()
    @app.delete("/all")
    def wipe(ask: Elicit = Depends(mcp_elicit), user=Depends(may_delete)):
        """Wipe."""
        if ask.confirm("Wipe?"):
            ran.append(user["sub"])
        return {}

    asked: list = []
    failed, text = call(app, "wipe", token=token("bob"), answer=lambda q: asked.append(q) or True)
    assert failed and "403" in text and asked == []

    def revoke_while_asking(question):
        allowed.clear()
        return True

    failed, text = call(app, "wipe", token=token("ann"), answer=revoke_while_asking)
    assert failed and "403" in text and ran == []
