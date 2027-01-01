"""Every place a dependency asks for scopes checks them, whoever looked the user up first."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time

import pytest

from cheema import (
    APIRouter,
    Cheema,
    Depends,
    HTTPError,
    Request,
    Security,
    WebSocket,
)
from cheema.authz import require_roles, require_scopes
from cheema.security import (
    api_key_auth,
    jwt_auth,
    oauth2_authorization_code,
    oauth2_bearer,
    oauth2_client_credentials,
    websocket_jwt_auth,
)
from cheema.testing import AsyncTestClient, MCPTestClient, TestClient

KEY = "k" * 40


def token(scope: str) -> str:
    def part(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    head = part(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = part(json.dumps({"sub": "u", "scope": scope, "exp": int(time.time()) + 600}).encode())
    return f"{head}.{body}.{part(hmac.new(KEY.encode(), f'{head}.{body}'.encode(), hashlib.sha256).digest())}"


def bearer(scope: str) -> dict[str, str]:
    return {"authorization": f"Bearer {token(scope)}"}


user = oauth2_bearer("/token", secret=KEY)


def statuses(app: Cheema, path: str = "/x") -> tuple[int, int, int]:
    """No token, a token with ``read``, a token with ``read admin``."""
    client = TestClient(app)
    return (
        client.get(path).status_code,
        client.get(path, headers=bearer("read")).status_code,
        client.get(path, headers=bearer("read admin")).status_code,
    )


ONLY_ADMIN = (401, 403, 200)


def test_the_app_looks_the_user_up_first():
    for first in (Depends(user), Security(user, scopes=["read"])):
        app = Cheema(dependencies=[first])

        @app.get("/x")
        async def x(me=Security(user, scopes=["admin"])):
            return {"ok": True}

        assert statuses(app) == ONLY_ADMIN


def test_a_router_or_an_include_looks_the_user_up_first():
    router = APIRouter(dependencies=[Depends(user)])

    @router.get("/x")
    async def x(me=Security(user, scopes=["admin"])):
        return {"ok": True}

    app = Cheema()
    app.include_router(router)
    assert statuses(app) == ONLY_ADMIN

    plain = APIRouter()

    @plain.get("/x", dependencies=[Security(user, scopes=["admin"])])
    async def y():
        return {"ok": True}

    included = Cheema()
    included.include_router(plain, dependencies=[Depends(user)])
    assert statuses(included) == ONLY_ADMIN


def test_the_route_or_an_earlier_parameter_looks_the_user_up_first():
    app = Cheema()

    @app.get("/x", dependencies=[Depends(user), Security(user, scopes=["admin"])])
    async def x():
        return {"ok": True}

    @app.get("/y")
    async def y(me=Depends(user), again=Security(user, scopes=["admin"])):
        return {"ok": True}

    assert statuses(app) == ONLY_ADMIN
    assert statuses(app, "/y") == ONLY_ADMIN


def test_dependencies_of_dependencies():
    async def plain(me=Depends(user)):
        return me

    async def guarded(me=Security(user, scopes=["admin"])):
        return me

    async def outer(a=Depends(plain), b=Depends(guarded)):
        return a

    app = Cheema()

    @app.get("/x")
    async def x(me=Depends(outer)):
        return {"ok": True}

    @app.get("/y")
    async def y(a=Depends(plain), b=Security(user, scopes=["admin"])):
        return {"ok": True}

    assert statuses(app) == ONLY_ADMIN
    assert statuses(app, "/y") == ONLY_ADMIN


def test_each_use_needs_its_own_scopes_and_the_user_is_looked_up_once():
    calls = []

    async def counted(me=Depends(user)):
        calls.append(1)
        return me

    app = Cheema()

    @app.get("/x")
    async def x(a=Security(counted, scopes=["read"]), b=Security(counted, scopes=["admin"]), c=Depends(counted)):
        return {"ok": True}

    client = TestClient(app)
    assert client.get("/x", headers=bearer("admin")).status_code == 403
    assert client.get("/x", headers=bearer("read")).status_code == 403
    calls.clear()
    assert client.get("/x", headers=bearer("read admin")).status_code == 200
    assert len(calls) == 1


def test_without_the_cache_and_with_an_override():
    app = Cheema(dependencies=[Depends(user)])

    @app.get("/x")
    async def x(me=Security(user, scopes=["admin"], cache=False)):
        return {"ok": True}

    assert statuses(app) == ONLY_ADMIN

    app = Cheema(dependencies=[Depends(user)])

    @app.get("/x")
    async def y(me=Security(user, scopes=["admin"])):
        return {"ok": True}

    async def fake():
        return {"scope": "read"}

    app.dependency_overrides[user] = fake
    assert TestClient(app).get("/x").status_code == 403


@pytest.mark.parametrize(
    "helper",
    [
        jwt_auth(KEY),
        oauth2_bearer("/token", secret=KEY),
        oauth2_authorization_code("/authorize", "/token", secret=KEY),
        oauth2_client_credentials("/token", secret=KEY),
    ],
    ids=["jwt", "password", "code", "client"],
)
def test_every_token_helper(helper):
    app = Cheema(dependencies=[Depends(helper)])

    @app.get("/x")
    async def x(me=Security(helper, scopes=["admin"])):
        return {"ok": True}

    assert statuses(app) == ONLY_ADMIN


def test_a_user_that_carries_no_claims_is_refused_wherever_scopes_are_asked():
    key = api_key_auth()
    app = Cheema(dependencies=[Depends(key)])

    @app.get("/x")
    async def x(me=Security(key, scopes=["admin"])):
        return {"ok": True}

    assert TestClient(app).get("/x", headers={"x-api-key": "anything"}).status_code == 403


def test_a_websocket():
    who = websocket_jwt_auth(KEY)
    app = Cheema()
    ran = []

    @app.websocket("/ws", dependencies=[Depends(who)])
    async def ws(socket: WebSocket, me=Security(who, scopes=["admin"])):
        ran.append(me["scope"])
        await socket.accept()
        await socket.close()

    async def connect(scope):
        async with AsyncTestClient(app) as client:
            try:
                await client.websocket_connect("/ws", params={"token": token(scope)})
            except Exception:
                return "refused"
        return "open"

    assert asyncio.run(connect("read")) == "refused"
    assert ran == []
    asyncio.run(connect("read admin"))
    assert ran == ["read admin"]


def test_an_mcp_tool():
    ran = []
    app = Cheema(dependencies=[Depends(user)])

    @app.get("/wipe", operation_id="wipe")
    async def wipe(me=Security(user, scopes=["admin"])):
        """Wipe it."""
        ran.append(1)
        return {"ok": True}

    app.add_mcp(include=["wipe"])
    with MCPTestClient(app, headers=bearer("read")) as mcp:
        mcp.request("tools/call", {"name": "wipe", "arguments": {}})
    assert ran == []
    with MCPTestClient(app, headers=bearer("read admin")) as mcp:
        mcp.request("tools/call", {"name": "wipe", "arguments": {}})
    assert ran == [1]


def test_a_mounted_app():
    child = Cheema(dependencies=[Depends(user)])

    @child.get("/x")
    async def x(me=Security(user, scopes=["admin"])):
        return {"ok": True}

    app = Cheema()
    app.mount("/child", child)
    assert statuses(app, "/child/x") == ONLY_ADMIN


# --- require_scopes, which checks the scopes itself -----------------------------------------


def as_user(value):
    async def who():
        return value

    return who


def answer(dependencies) -> tuple[int, dict]:
    app = Cheema()

    @app.get("/x", dependencies=dependencies)
    async def x():
        return {"ok": True}

    reply = TestClient(app).get("/x")
    return reply.status_code, reply.json()


OK = (200, {"ok": True})


@pytest.mark.parametrize(
    "options, value",
    [
        ({"any_of": True}, {"scope": "a"}),
        ({"claim": "permissions"}, {"permissions": ["a", "b"]}),
        ({"claim": "scp"}, {"scp": "a b"}),
        ({"claim": "x.y"}, {"x": {"y": ["a", "b"]}}),
        ({}, type("Person", (), {"scope": "a b"})()),
        ({}, {"scope": "a b"}),
    ],
    ids=["any", "claim", "scp", "dotted", "object", "plain"],
)
def test_require_scopes_lets_in_who_has_what_it_asks_for(options, value):
    who = as_user(value)
    check = require_scopes("a", "b", user=who, **options)
    assert answer([Depends(check)]) == OK
    assert answer([Depends(who), Depends(check)]) == OK


REFUSED = {"error": "Insufficient scope", "detail": {"required": ["a", "b"], "mode": "all", "missing": ["b"]}}


def test_require_scopes_refuses_the_same_way_whoever_looked_the_user_up():
    who = as_user({"scope": "a"})
    nobody = as_user(None)
    for first in ([], [Depends(who), Depends(nobody)]):
        assert answer([*first, Depends(require_scopes("a", "b", user=who))]) == (403, REFUSED)
        assert answer([*first, Depends(require_scopes("a", "b", user=who, status=404))]) == (404, {**REFUSED, "error": "Forbidden"})
        assert answer([*first, Depends(require_scopes("a", "b", user=nobody))])[0] == 401


def test_a_refused_scope_is_logged_and_audited(caplog):
    app = Cheema()
    app.use_audit()

    @app.get("/x", dependencies=[Depends(require_scopes("a", user=as_user({"scope": "b"})))])
    async def x():
        return {"ok": True}

    with caplog.at_level("WARNING"):
        assert TestClient(app).get("/x").status_code == 403
    assert any("auth.forbidden" in r.getMessage() or getattr(r, "event", "") == "auth.forbidden" for r in caplog.records)


def test_require_scopes_does_not_switch_off_another_check():
    who = as_user({"scope": "a", "permissions": ["write"]})
    first = require_scopes("a", "admin", any_of=True, user=who)
    assert answer([Depends(first), Security(who, scopes=["admin"])])[0] == 403
    other = require_scopes("write", claim="permissions", user=who)
    assert answer([Depends(other), Security(who, scopes=["write"])])[0] == 403
    assert answer([Depends(require_roles("a", claim="scope", user=who)), Security(who, scopes=["admin"])])[0] == 403


def test_a_claim_that_cannot_be_read_lets_nobody_in():
    class Broken:
        @property
        def scope(self):
            raise RuntimeError("detached")

    assert answer([Depends(require_scopes("a", user=as_user(Broken())))])[0] == 403


@pytest.mark.parametrize("claim", ["scope", "scopes", "dependency", "use_cache", "cache", "call"])
@pytest.mark.parametrize("make", [require_scopes, require_roles], ids=["scopes", "roles"])
def test_a_check_called_by_hand_lets_nobody_in(make, claim):
    check = make("admin", "True", "deny", any_of=True, user=as_user({claim: "admin"}), claim=claim)
    with pytest.raises(HTTPError) as refused:
        asyncio.run(check(Request({"type": "http", "method": "GET", "path": "/", "headers": []})))
    assert refused.value.status == 403
