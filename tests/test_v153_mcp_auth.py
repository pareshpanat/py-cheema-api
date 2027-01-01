"""Sign-in at the MCP endpoint: finding it, tokens that stay with their endpoint, and what a 403 says."""

import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import time

import pytest

from cheema import (
    APIRouter,
    Cheema,
    Depends,
    Header,
    HTTPError,
    jwt_auth,
    oauth2_bearer,
    require_roles,
    require_scopes,
)
from cheema.mcp import MemoryOAuthStore, OAuthSignIn, SQLiteOAuthStore
from cheema.testing import TestClient

SECRET = "s" * 40
BASE = "https://api.example.com"
CALLBACK = "http://127.0.0.1:5555/callback"


def make_token(**claims):
    def part(data):
        return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()

    claims = {"sub": "ann", "exp": int(time.time()) + 300, "aud": f"{BASE}/mcp", **claims}
    signed = f"{part({'alg': 'HS256', 'typ': 'JWT'})}.{part(claims)}"
    mac = base64.urlsafe_b64encode(hmac.new(SECRET.encode(), signed.encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
    return {"authorization": f"Bearer {signed}.{mac}"}


def rpc(client, method="tools/list", params=None, headers=None, path="/mcp"):
    return client.post(path, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}, headers=headers or {})


def test_app_wide_dependencies_dont_hide_where_to_sign_in():
    auth = jwt_auth(secret=SECRET)
    asked = []

    async def key(x_key: str = Header(default="")):
        asked.append(x_key)
        if x_key != "k":
            raise HTTPError(403, "no key")
        try:
            yield "session"
        finally:
            asked.append("closed")

    app = Cheema(dependencies=[Depends(auth), Depends(key)])
    app.add_mcp("/mcp", auth=auth, resource_url=f"{BASE}/mcp", authorization_servers=["https://login.example.com"])
    client = TestClient(app)
    refused = rpc(client)
    assert refused.status_code == 401 and asked == []
    assert f'resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp"' in refused.headers["www-authenticate"]
    assert client.get("/.well-known/oauth-protected-resource/mcp").json()["resource"] == f"{BASE}/mcp"
    assert client.get("/.well-known/oauth-protected-resource").status_code == 200
    # after signing in, the app's own dependencies still decide
    assert rpc(client, headers=make_token()).status_code == 403
    assert asked == [""]
    assert rpc(client, headers={**make_token(), "x-key": "k"}).json()["result"]["tools"] == []
    assert asked == ["", "k", "closed"]


def test_an_app_wide_sign_in_of_the_endpoints_own():
    sign_in = OAuthSignIn(resource_url=f"{BASE}/mcp", secret=SECRET, authenticate=lambda u, p: {"sub": u})
    app = Cheema(dependencies=[Depends(sign_in.auth)])
    app.add_mcp("/mcp", oauth=sign_in)
    client = TestClient(app)
    refused = rpc(client)
    assert refused.status_code == 401 and "resource_metadata=" in refused.headers["www-authenticate"]
    for path in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-authorization-server/mcp"):
        assert client.get(path).status_code == 200, path


def test_app_wide_dependencies_still_guard_an_endpoint_without_sign_in():
    async def key(x_key: str = Header(default="")):
        if x_key != "k":
            raise HTTPError(403, "no key")

    app = Cheema(dependencies=[Depends(key)])
    app.add_mcp("/mcp")
    assert rpc(TestClient(app)).status_code == 403
    assert rpc(TestClient(app), headers={"x-key": "k"}).status_code == 200

    @app.get("/other")
    async def other():
        return {}

    assert TestClient(app).get("/other").status_code == 403


def test_a_mounted_endpoint_names_the_metadata_it_serves():
    child = Cheema()
    child.add_mcp("/mcp", auth=jwt_auth(secret=SECRET), resource_url=f"{BASE}/v1/mcp", authorization_servers=["https://login.example.com"])
    app = Cheema()
    app.mount("/v1", child)
    client = TestClient(app)
    header = rpc(client, path="/v1/mcp").headers["www-authenticate"]
    url = header.split('resource_metadata="')[1].split('"')[0]
    assert url.startswith(BASE)
    assert client.get(url[len(BASE):]).json()["resource"] == f"{BASE}/v1/mcp"


def test_the_outer_app_can_serve_the_metadata_of_a_mounted_sign_in():
    """Clients look for it at the root of the host, so the outer app needs a route for it."""
    sign_in = OAuthSignIn(resource_url=f"{BASE}/v1/mcp", secret=SECRET, authenticate=lambda u, p: {"sub": u})
    child, app = Cheema(), Cheema()
    child.add_mcp("/mcp", oauth=sign_in)
    app.mount("/v1", child)

    @app.get("/.well-known/oauth-authorization-server/v1/mcp")
    async def metadata():
        return sign_in.metadata()

    client = TestClient(app)
    found = client.get("/.well-known/oauth-authorization-server/v1/mcp").json()
    assert found["issuer"] == f"{BASE}/v1/mcp"
    for name, method in (("token_endpoint", "POST"), ("registration_endpoint", "POST"), ("authorization_endpoint", "GET")):
        assert found[name].startswith(f"{BASE}/v1/") and client.request(method, found[name][len(BASE):]).status_code == 400, name


@pytest.mark.parametrize("claims,status", [({"scope": "orders:read"}, 200), ({"scope": "other"}, 403), ({}, 403), ({"scope": ["orders:read"]}, 200), ({"scope": "orders:read orders:write"}, 200)])
def test_only_a_missing_scope_sends_the_client_back_to_sign_in(claims, status):
    auth = jwt_auth(secret=SECRET)
    app = Cheema()
    mcp = app.add_mcp("/mcp", auth=auth, resource_url=f"{BASE}/mcp")

    @mcp.expose()
    @app.get("/orders/5")
    async def order(user=Depends(require_scopes("orders:read", user=auth))):
        """An order."""
        raise HTTPError(403, "order 5 belongs to someone else")

    reply = rpc(TestClient(app), "tools/call", {"name": "order"}, make_token(**claims))
    assert reply.status_code == status, reply.text
    if status == 200:
        result = reply.json()["result"]
        assert result["isError"] and "belongs to someone else" in result["content"][0]["text"]
    else:
        assert 'error="insufficient_scope"' in reply.headers["www-authenticate"] and "orders:read" in reply.headers["www-authenticate"]


def test_a_missing_role_is_not_a_missing_scope():
    auth = jwt_auth(secret=SECRET)
    app = Cheema()
    mcp = app.add_mcp("/mcp", auth=auth, resource_url=f"{BASE}/mcp")

    @mcp.expose()
    @app.get("/orders")
    async def orders(user=Depends(require_scopes("orders:read", user=auth)), admin=Depends(require_roles("admin", user=auth))):
        """Needs a scope and a role."""
        return {"ok": True}

    def answer(**claims):
        reply = rpc(TestClient(app), "tools/call", {"name": "orders"}, make_token(**claims))
        return reply.status_code, "insufficient_scope" in reply.headers.get("www-authenticate", ""), reply.json().get("result", {}).get("isError")

    assert answer(scope="orders:read", roles=["viewer"]) == (200, False, True)
    assert answer(scope="other", roles=["admin"]) == (403, True, None)
    assert answer(scope="orders:read", roles=["admin"]) == (200, False, False)


def test_a_scope_asked_for_after_the_router_signed_the_user_in():
    auth = oauth2_bearer("/token", secret=SECRET)
    app = Cheema()
    mcp = app.add_mcp("/mcp", auth=auth, resource_url=f"{BASE}/mcp")
    router = APIRouter(dependencies=[Depends(auth)])

    @mcp.expose()
    @router.get("/orders")
    async def orders(user=Depends(require_scopes("orders:read", user=auth))):
        """Orders."""
        return {"ok": True}

    app.include_router(router)
    refused = rpc(TestClient(app), "tools/call", {"name": "orders"}, make_token(scope="other"))
    assert refused.status_code == 403 and 'scope="orders:read"' in refused.headers["www-authenticate"]
    assert rpc(TestClient(app), "tools/call", {"name": "orders"}, make_token(scope="orders:read")).json()["result"]["isError"] is False


def sign_in_app(store, name="mcp", **options):
    sign_in = OAuthSignIn(resource_url=f"{BASE}/{name}", secret=SECRET, authenticate=lambda u, p: {"sub": u}, load_user=lambda sub: {"sub": sub}, store=store, **options)
    app = Cheema()
    app.add_mcp(f"/{name}", oauth=sign_in)
    return sign_in, app


async def grant(sign_in, client_id, verifier):
    """A code as the sign-in page stores it."""
    code = secrets.token_urlsafe(16)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    key = "code:" + hashlib.sha256(code.encode()).hexdigest()
    await sign_in.store.put(key, {"client": client_id, "redirect": CALLBACK, "challenge": challenge, "sub": "ann", "claims": {}, "scope": [], "family": "fam"}, 60)
    return code


def register(client, name, **data):
    return client.post(f"/{name}/oauth/register", json={"redirect_uris": [CALLBACK], **data})


def test_a_token_from_one_endpoint_is_no_use_at_another_with_the_same_store():
    store = MemoryOAuthStore()
    _, one = sign_in_app(store, "mcp")
    _, two = sign_in_app(store, "admin-mcp")
    web, other = TestClient(one), TestClient(two)
    client_id = register(web, "mcp").json()["client_id"]
    verifier = "v" * 50
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    page = web.get("/mcp/oauth/authorize", params={"response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK, "code_challenge": challenge, "code_challenge_method": "S256"})
    transaction = page.text.split('name="transaction" value="')[1].split('"')[0]
    done = web.post("/mcp/oauth/authorize", data={"transaction": transaction, "username": "ann", "password": "x", "decision": "allow"})
    code = done.headers["location"].split("code=")[1].split("&")[0]
    form = {"grant_type": "authorization_code", "client_id": client_id, "code": code, "code_verifier": verifier, "redirect_uri": CALLBACK}
    refused = other.post("/admin-mcp/oauth/token", data=form)
    assert refused.status_code == 400 and refused.json()["error"] == "invalid_grant"
    tokens = web.post("/mcp/oauth/token", data=form).json()  # and the code is still good where it belongs
    form = {"grant_type": "refresh_token", "client_id": client_id, "refresh_token": tokens["refresh_token"]}
    assert other.post("/admin-mcp/oauth/token", data=form).json()["error"] == "invalid_grant"
    assert "access_token" in web.post("/mcp/oauth/token", data=form).json()


def test_tokens_stored_before_they_named_their_endpoint_still_work():
    sign_in, app = sign_in_app(MemoryOAuthStore())
    client = TestClient(app)
    client_id = register(client, "mcp").json()["client_id"]
    old = {"client": client_id, "sub": "ann", "scope": [], "family": "fam", "expires": time.time() + 600}
    asyncio.run(sign_in.store.put("refresh:" + hashlib.sha256(b"old").hexdigest(), old, 600))
    assert "access_token" in client.post("/mcp/oauth/token", data={"grant_type": "refresh_token", "client_id": client_id, "refresh_token": "old"}).json()


@pytest.mark.parametrize("what", ["code", "refresh token"])
@pytest.mark.parametrize("kind", ["memory", "sqlite"])
def test_a_code_or_refresh_token_used_twice_at_once_ends_the_sign_in(tmp_path, kind, what):
    class Slow(SQLiteOAuthStore if kind == "sqlite" else MemoryOAuthStore):
        async def get(self, key):
            await asyncio.sleep(0.01)
            return await super().get(key)

        async def put(self, key, value, ttl):
            await asyncio.sleep(0.02)
            await super().put(key, value, ttl)

    sign_in, app = sign_in_app(Slow(str(tmp_path / "o.db")) if kind == "sqlite" else Slow())
    client_id = register(TestClient(app), "mcp").json()["client_id"]
    verifier = "v" * 50

    async def run():
        code = await grant(sign_in, client_id, verifier)
        raw = f"grant_type=authorization_code&client_id={client_id}&code={code}&code_verifier={verifier}&redirect_uri={CALLBACK}".encode()
        if what == "refresh token":
            token = json.loads((await sign_in._token(raw)).body)["refresh_token"]
            raw = f"grant_type=refresh_token&client_id={client_id}&refresh_token={token}".encode()
        replies = await asyncio.gather(sign_in._token(raw), sign_in._token(raw))
        ended = await sign_in.store.get("revoked:fam")
        return sorted(r.status for r in replies), ended

    statuses, ended = asyncio.run(run())
    assert statuses == [200, 400] and ended is not None


def test_registration_survives_a_broken_name_and_plain_string_options():
    sign_in, app = sign_in_app(MemoryOAuthStore(), scopes="orders:read orders:write", audiences="api", redirect_schemes="cursor")
    assert list(sign_in.scopes) == ["orders:read", "orders:write"] and sign_in.audiences == ("api",)
    assert sign_in.redirect_schemes == {"cursor"}
    client = TestClient(app)
    raw = b'{"redirect_uris": ["%s"], "client_name": "\\ud800"}' % CALLBACK.encode()
    reply = client.post("/mcp/oauth/register", content=raw)
    assert reply.status_code == 201 and "client_name" not in reply.json()
    assert register(client, "mcp", client_name="Zoë").json()["client_name"] == "Zoë"


@pytest.mark.parametrize("kind", ["async generator", "generator", "response", "depends", "false", "none", "error"])
def test_a_gate_of_any_shape_refuses_a_caller_without_a_token(kind):
    from cheema import Request, Response

    auth = jwt_auth(secret=SECRET)

    async def generator(req: Request):
        yield await auth(req)

    def plain(req: Request):
        if req.headers.get("authorization") is None:
            raise HTTPError(401, "no")
        yield {"aud": f"{BASE}/mcp"}

    gates = {
        "async generator": generator,
        "generator": plain,
        "response": lambda req: Response(status=401),
        "depends": Depends(auth),
        "false": lambda req: False,
        "none": lambda req: None,
        "error": lambda req: HTTPError(401, "no"),
    }
    app = Cheema()
    app.add_mcp("/mcp", auth=gates[kind], resource_url=f"{BASE}/mcp")
    client = TestClient(app)
    assert rpc(client).status_code == 401
    if kind in ("async generator", "generator", "depends"):
        assert rpc(client, headers=make_token()).status_code == 200
