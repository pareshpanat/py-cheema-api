"""Every ``auth=`` gate decides the same way, whatever shape the gate has."""
from __future__ import annotations

import asyncio
from typing import Annotated

import pytest

from cheema import (
    Cheema,
    Depends,
    Header,
    HTTPError,
    Query,
    RedirectResponse,
    Request,
    Security,
    WebSocket,
)
from cheema.authz import require_roles, require_scopes
from cheema.gates import ask_gate
from cheema.security import api_key_auth, basic_auth, bearer_auth, jwt_auth
from cheema.testing import AsyncTestClient, MCPTestClient, TestClient

USERS = {"admin-key": {"name": "ann", "scope": "admin", "scopes": ["admin"], "roles": ["admin"]}, "user-key": {"name": "bob", "scope": "", "roles": []}}
ADMIN, USER = {"x-key": "admin-key"}, {"x-key": "user-key"}


async def current(req: Request):
    user = USERS.get(req.headers.get("x-key", ""))
    if user is None:
        raise HTTPError(401, "who are you?")
    return user


async def maybe(req: Request):
    return USERS.get(req.headers.get("x-key", ""))


def closed(log):
    async def dependency(user=Depends(current)):
        try:
            yield user
        finally:
            log.append("closed")

    return dependency


CLOSED: list[str] = []


async def first_is_a_dependency(user=Depends(current)):
    return user


async def request_and_dependency(req, user=Depends(maybe)):
    if not user:
        raise HTTPError(401, "no user")


def plain_with_dependency(request, user=Depends(maybe)):
    return bool(user)


async def annotated(user: Annotated[dict, Depends(current)]):
    return user


async def async_yield(req: Request):
    yield await current(req)


def plain_yield(user=Depends(current)):
    yield user


async def from_header(x_key: str = Header(default=None)):
    return x_key in USERS


async def from_query(req, token: str = Query(default=None), level="admin"):
    assert level == "admin"  # an argument of its own, which the caller must not set
    if req.headers.get("x-key") is None:
        raise HTTPError(401, "no key")
    return True


async def gives_an_error(req):
    user = await maybe(req)
    return user or HTTPError(401, "returned, not raised")


async def redirects(req):
    return await maybe(req) or RedirectResponse("/login", status=303)


SIGNED_IN = [
    first_is_a_dependency, request_and_dependency, plain_with_dependency, annotated, async_yield, plain_yield,
    from_header, from_query, gives_an_error, redirects, closed(CLOSED), Depends(current), lambda req: req.headers.get("x-key") in USERS,
]


def places(gate):
    """``(name, answer(headers))`` for each place that takes a gate."""
    child = Cheema()

    @child.get("/s")
    async def s():
        return {"secret": 1}

    app = Cheema(docs_auth=gate)
    app.mount("/c", child, auth=gate)
    app.mount_host("private.test", child, auth=gate)
    app.add_status_route("/status", auth=gate)
    app.add_actuator(include=["health", "env"], auth=gate)
    client = TestClient(app)
    for path in ("/c/s", "/docs", "/redoc", "/openapi.json", "/status", "/actuator/env"):
        yield path, lambda headers, path=path: client.get(path, headers=headers).status_code
    yield "host", lambda headers: client.get("/s", headers={**headers, "host": "private.test"}).status_code


@pytest.mark.parametrize("gate", SIGNED_IN, ids=lambda g: getattr(g, "__name__", "Depends"))
def test_a_gate_keeps_strangers_out_and_lets_users_in(gate):
    for place, ask in places(gate):
        assert ask({}) in (401, 303), place
        assert ask(ADMIN) == 200, place


def mcp_status(gate, headers):
    app = Cheema()

    @app.get("/x", operation_id="x")
    async def x():
        """X."""
        return {"ok": True}

    app.add_mcp(include=["x"], auth=gate, resource_url="https://api.test/mcp", audience=False)

    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    return TestClient(app).post("/mcp", json=body, headers={"accept": "application/json, text/event-stream", "host": "api.test", **headers}).status_code


@pytest.mark.parametrize("gate", SIGNED_IN, ids=lambda g: getattr(g, "__name__", "Depends"))
def test_the_mcp_endpoint(gate):
    assert mcp_status(gate, {}) == 401
    if gate is not request_and_dependency:  # it returns None, which add_mcp() takes for nobody
        assert mcp_status(gate, ADMIN) == 200


@pytest.mark.parametrize(
    "gate",
    [
        Security(current, scopes=["admin"]), require_scopes("admin", user=current), require_roles("admin", user=current),
        require_scopes("admin", user=current, claim="roles"), require_scopes("admin", user=current, claim="scopes"),
    ],
    ids=["security", "scopes", "roles", "claim", "claim-scopes"],
)
def test_a_gate_that_asks_for_rights(gate):
    for place, ask in (*places(gate), ("/mcp", lambda headers: mcp_status(gate, headers))):
        assert ask({}) == 401, place
        assert ask(USER) == 403, place
        assert ask(ADMIN) == 200, place


@pytest.mark.parametrize(
    "helper",
    [api_key_auth(auto_error=False), basic_auth(auto_error=False), bearer_auth(auto_error=False), jwt_auth("k" * 40, auto_error=False)],
    ids=["key", "basic", "bearer", "jwt"],
)
def test_a_sign_in_helper_that_finds_nobody_is_a_refusal(helper):
    async def passes_it_on(user=Depends(helper)):
        return user

    for gate in (helper, Depends(helper), passes_it_on):
        for place, ask in places(gate):
            assert ask({}) == 401, place


def test_a_gate_of_your_own_that_returns_none_still_lets_the_request_in():
    async def only_raises(req):
        if "x-key" not in req.headers:
            raise HTTPError(401, "no key")

    for place, ask in places(only_raises):
        assert ask({}) == 401, place
        assert ask(ADMIN) == 200, place


def test_a_yield_gate_is_closed_once_it_has_answered():
    CLOSED.clear()
    child = Cheema()

    @child.get("/s")
    async def s(req: Request):
        return {"user": req.scope["cheema.mount_auth"]["name"]}

    app = Cheema()
    app.mount("/c", child, auth=closed(CLOSED))
    assert TestClient(app).get("/c/s", headers=ADMIN).json() == {"user": "ann"}
    assert CLOSED == ["closed"]


def test_a_gate_is_not_open_to_a_websocket():
    child = Cheema()

    @child.websocket("/ws")
    async def ws(socket: WebSocket):
        await socket.accept()
        await socket.close()

    app = Cheema()
    app.mount("/c", child, auth=first_is_a_dependency)

    async def connect(headers):
        async with AsyncTestClient(app) as client:
            try:
                await client.websocket_connect("/c/ws", headers=headers)
            except Exception:
                return "refused"
            return "open"

    assert asyncio.run(connect({})) == "refused"
    assert asyncio.run(connect(ADMIN)) == "open"


def test_overrides_reach_what_a_gate_depends_on():
    child = Cheema()

    @child.get("/s")
    async def s():
        return {"secret": 1}

    app = Cheema()
    app.mount("/c", child, auth=first_is_a_dependency)
    app.dependency_overrides[current] = lambda: {"name": "test"}
    assert TestClient(app).get("/c/s").status_code == 200


def test_something_that_is_no_gate_is_refused_at_set_up():
    for wrong in ("secret", {"user": "x"}):
        with pytest.raises(TypeError):
            Cheema(docs_auth=wrong)
        with pytest.raises(TypeError):
            Cheema().mount("/c", Cheema(), auth=wrong)


def test_a_gate_that_answers_with_an_object_of_ours_is_an_error():
    async def wrong(req):
        return Depends(current)

    req = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b""})
    with pytest.raises(TypeError):
        asyncio.run(ask_gate(wrong, req))


def test_public_health_answers_when_the_gate_breaks():
    app = Cheema()
    app.add_actuator(include=["health", "env"], auth=lambda req: req.headers["authorization"] == "x")
    client = TestClient(app)
    for path in ("/actuator/health", "/actuator/health/liveness", "/actuator/health/readiness"):
        assert client.get(path).json()["status"] == "UP", path
    assert client.get("/actuator/env").status_code == 500


def test_mcp_signed_in_user_reaches_the_tools():
    app = Cheema()

    @app.get("/x", operation_id="x")
    async def x():
        """X."""
        return {"ok": True}

    app.add_mcp(include=["x"], auth=async_yield, resource_url="https://api.test/mcp", audience=False)
    with MCPTestClient(app, headers=ADMIN) as mcp:
        assert mcp.request("tools/call", {"name": "x", "arguments": {}})["isError"] is False
