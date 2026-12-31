"""The app's own sign-in server for MCP clients (OAuthSignIn)."""

import base64
import hashlib
import html
import json
import re
import secrets
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from cheema import (
    Cheema,
    CSRFMiddleware,
    Depends,
    HTTPError,
    LoginGuard,
    jwt_auth,
    require_roles,
    require_scopes,
)
from cheema.mcp import OAuthSignIn, SQLiteOAuthStore
from cheema.testing import MCPError, MCPTestClient, TestClient

SECRET = "s" * 32
RESOURCE = "https://api.example.com/mcp"
CALLBACK = "http://127.0.0.1:5555/callback"
PASSWORDS = {"ann": "ann-pass", "bob": "bob-pass"}


def accounts():
    return {"ann": {"scope": "orders:read orders:write", "roles": []}, "bob": {"scope": "orders:read", "roles": ["admin"]}}


def make(users=None, *, app_options=None, **options):
    users = accounts() if users is None else users

    def claims(name):
        return {"sub": name, **users[name]} if name in users else None

    async def check(username, password):
        return claims(username) if PASSWORDS.get(username) == password else None

    options.setdefault("scopes", {"orders:read": "Read orders", "orders:write": "Change orders"})
    options.setdefault("secret", SECRET)
    options.setdefault("resource_url", RESOURCE)
    options.setdefault("load_user", claims)
    sign_in = OAuthSignIn(authenticate=check, **options)
    app = Cheema(title="orders", **(app_options or {}))
    mcp = app.add_mcp("/mcp", oauth=sign_in, allow_writes=True)

    @mcp.expose()
    @app.get("/orders")
    async def list_orders(user=Depends(require_scopes("orders:read", user=sign_in.auth))):
        """Orders."""
        return {"for": user["sub"]}

    @mcp.expose()
    @app.post("/orders")
    async def add_order(user=Depends(require_scopes("orders:write", user=sign_in.auth))):
        """Add an order."""
        return {"by": user["sub"]}

    @mcp.expose()
    @app.get("/stats")
    async def stats(user=Depends(require_roles("admin", user=sign_in.auth))):
        """Admin numbers."""
        return {"n": 1}

    return app, sign_in, users


class Agent:
    """Walks the flow an MCP client and its user's browser do."""

    def __init__(self, app, *, redirect=CALLBACK, resource=RESOURCE):
        self.web = TestClient(app)
        self.redirect = redirect
        self.resource = resource
        self.verifier = secrets.token_urlsafe(48)
        self.client_id = None

    def register(self, **data):
        data.setdefault("redirect_uris", [self.redirect])
        resp = self.web.post("/mcp/oauth/register", json=data)
        if resp.status_code == 201:
            self.client_id = resp.json()["client_id"]
        return resp

    def challenge(self):
        return base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).rstrip(b"=").decode()

    def authorize(self, **changes):
        if self.client_id is None:
            assert self.register().status_code == 201
        query = {"response_type": "code", "client_id": self.client_id, "redirect_uri": self.redirect, "code_challenge": self.challenge(), "code_challenge_method": "S256", "state": "xyz", "resource": self.resource}
        query.update(changes)
        return self.web.get("/mcp/oauth/authorize?" + urlencode({k: v for k, v in query.items() if v is not None}))

    def submit(self, page, username="ann", password=None, decision="allow", cookie=None):
        transaction = html.unescape(re.search(r'name="transaction" value="([^"]+)"', page.text).group(1))
        cookie = page.headers["set-cookie"].split(";")[0] if cookie is None else cookie
        form = {"transaction": transaction, "username": username, "password": PASSWORDS.get(username, "") if password is None else password, "decision": decision}
        return self.web.post("/mcp/oauth/authorize", data=form, headers={"cookie": cookie} if cookie else {})

    def code(self, username="ann", **changes):
        done = self.submit(self.authorize(**changes), username)
        assert done.status_code == 303, done.text
        return dict((k, v[0]) for k, v in parse_qs(urlsplit(done.headers["location"]).query).items())

    def token(self, **form):
        form.setdefault("client_id", self.client_id)
        return self.web.post("/mcp/oauth/token", data={k: v for k, v in form.items() if v is not None})

    def exchange(self, issued_code, /, **changes):
        form = {"grant_type": "authorization_code", "code": issued_code, "redirect_uri": self.redirect, "code_verifier": self.verifier}
        form.update(changes)
        return self.token(**form)

    def refresh(self, token, **changes):
        return self.token(grant_type="refresh_token", refresh_token=token, **changes)

    def sign_in(self, username="ann", **changes):
        return self.exchange(self.code(username, **changes)["code"]).json()


def claims_of(token):
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def test_discovery_leads_a_client_from_the_401_to_the_sign_in_page():
    app, _, _ = make()
    web = TestClient(app)
    refused = web.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert refused.status_code == 401
    assert 'resource_metadata="https://api.example.com/.well-known/oauth-protected-resource/mcp"' in refused.headers["www-authenticate"]
    resource = web.get("/.well-known/oauth-protected-resource/mcp").json()
    assert resource["authorization_servers"] == [RESOURCE]
    assert resource["scopes_supported"] == ["orders:read", "orders:write"]
    for path in ("/.well-known/oauth-authorization-server/mcp", "/.well-known/oauth-authorization-server"):
        meta = web.get(path).json()
        assert meta["issuer"] == RESOURCE
        assert meta["authorization_endpoint"] == f"{RESOURCE}/oauth/authorize"
        assert meta["code_challenge_methods_supported"] == ["S256"]
        assert meta["authorization_response_iss_parameter_supported"] is True
        assert "refresh_token" in meta["grant_types_supported"]
    assert not any(p.startswith(("/mcp/oauth", "/.well-known")) for p in web.get("/openapi.json").json()["paths"])


def test_sign_in_gives_a_token_with_the_users_own_permissions():
    app, _, _ = make()
    agent = Agent(app)
    back = agent.code("ann")
    assert back["state"] == "xyz" and back["iss"] == RESOURCE
    issued = agent.exchange(back["code"]).json()
    assert issued["token_type"] == "Bearer" and issued["expires_in"] == 3600
    claims = claims_of(issued["access_token"])
    assert (claims["sub"], claims["aud"], claims["iss"], claims["scope"]) == ("ann", RESOURCE, RESOURCE, "orders:read orders:write")
    with MCPTestClient(app, token=issued["access_token"]) as ann:
        assert ann.call_tool("list_orders")["structuredContent"] == {"for": "ann"}
        assert ann.call_tool("add_order")["structuredContent"] == {"by": "ann"}
        assert ann.call_tool("stats")["isError"] is True  # not an admin
    bob = Agent(app).sign_in("bob")
    with MCPTestClient(app, token=bob["access_token"]) as agent_of_bob:
        assert agent_of_bob.call_tool("stats")["structuredContent"] == {"n": 1}
        with pytest.raises(MCPError) as refused:
            agent_of_bob.call_tool("add_order")  # bob can't write, and neither can his agent
        assert refused.value.status == 403


def test_the_client_gets_no_more_scopes_than_it_asked_for():
    app, _, _ = make()
    issued = Agent(app).sign_in("ann", scope="orders:read admin:everything")
    assert issued["scope"] == "orders:read"
    with MCPTestClient(app, token=issued["access_token"]) as agent:
        with pytest.raises(MCPError):
            agent.call_tool("add_order")


def test_the_page_says_who_asks_and_where_the_answer_goes():
    app, _, _ = make()
    agent = Agent(app)
    agent.register(client_name='<script>alert("x")</script>')
    page = agent.authorize(scope="orders:read")
    assert page.status_code == 200
    assert "<script>" not in page.text and "&lt;script&gt;" in page.text
    assert "an app on this computer" in page.text and "Read orders" in page.text and "Change orders" not in page.text
    assert page.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert page.headers["cache-control"] == "no-store"
    cookie = page.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=Lax" in cookie and "Secure" in cookie and "Path=/mcp/oauth/authorize" in cookie


def test_wrong_password_shows_the_page_again_and_then_locks():
    app, _, _ = make(guard=LoginGuard(max_failures=3))
    agent = Agent(app)
    page = agent.authorize()
    for _ in range(3):
        again = agent.submit(page, "ann", password="nope")
        assert again.status_code == 401 and "Wrong username or password" in again.text
    locked = agent.submit(page, "ann")
    assert locked.status_code == 429 and "location" not in locked.headers


def test_the_form_needs_its_own_cookie_and_an_untouched_transaction():
    app, _, _ = make()
    agent = Agent(app)
    page = agent.authorize()
    agent.web._cookies.clear()  # as in a browser that didn't load the page
    assert agent.submit(page, cookie="").status_code == 400
    assert agent.submit(page, cookie="cheema_signin_abc=xyz").status_code == 400
    other = agent.authorize()
    agent.web._cookies.clear()
    assert agent.submit(page, cookie=other.headers["set-cookie"].split(";")[0]).status_code == 400
    forged = agent.web.post("/mcp/oauth/authorize", data={"transaction": "a.b", "username": "ann", "password": "ann-pass", "decision": "allow"})
    assert forged.status_code == 400


def test_cancel_goes_back_with_access_denied_without_a_password():
    app, _, _ = make()
    agent = Agent(app)
    done = agent.submit(agent.authorize(), "", password="", decision="deny")
    query = parse_qs(urlsplit(done.headers["location"]).query)
    assert done.status_code == 303 and query["error"] == ["access_denied"] and query["state"] == ["xyz"] and "code" not in query


@pytest.mark.parametrize(
    "changes,error",
    [
        ({"response_type": "token"}, "unsupported_response_type"),
        ({"code_challenge": None}, "invalid_request"),
        ({"code_challenge_method": "plain"}, "invalid_request"),
        ({"resource": "https://other.example.com/mcp"}, "invalid_target"),
    ],
)
def test_bad_authorization_requests_go_back_with_an_error(changes, error):
    app, _, _ = make()
    resp = Agent(app).authorize(**changes)
    assert resp.status_code == 302
    query = parse_qs(urlsplit(resp.headers["location"]).query)
    assert query["error"] == [error] and query["iss"] == [RESOURCE]


@pytest.mark.parametrize("changes", [{"client_id": "cm1.e30.forged"}, {"client_id": None}, {"redirect_uri": "https://evil.example.com/cb"}, {"redirect_uri": None}, {"redirect_uri": "http://127.0.0.1:5555/other"}])
def test_an_unknown_client_or_address_is_never_redirected_to(changes):
    app, _, _ = make()
    resp = Agent(app).authorize(**changes)
    assert resp.status_code == 400 and "location" not in resp.headers


def test_which_redirect_addresses_can_register():
    app, _, _ = make()
    agent = Agent(app)
    for bad in ([], ["https://evil.example.com/cb"], ["http://example.com/cb"], ["javascript:alert(1)"], ["cursor://callback"], ["http://127.0.0.1/cb#frag"], ["https://user:pw@claude.ai/cb"], ["http://127.0.0.1:abc/cb"], "x"):
        assert agent.register(redirect_uris=bad).status_code == 400, bad
    assert agent.register(redirect_uris=["http://localhost:1/cb", "http://[::1]/cb"]).status_code == 201
    hosted, _, _ = make(redirect_hosts=["claude.ai"], redirect_schemes=["cursor"])
    other = Agent(hosted, redirect="https://claude.ai/api/mcp/auth_callback")
    assert other.register().status_code == 201
    assert "claude.ai" in other.authorize().text
    assert other.register(redirect_uris=["cursor://anysphere.cursor-mcp/oauth/callback"]).status_code == 201
    assert other.register(redirect_uris=["https://claude.ai.evil.com/cb"]).status_code == 400
    anywhere, _, _ = make(redirect_hosts=["*"])
    assert Agent(anywhere, redirect="https://x.example.org/cb").register().status_code == 201


def test_a_loopback_port_may_differ_at_sign_in():
    app, _, _ = make()
    agent = Agent(app, redirect="http://127.0.0.1:1111/callback")
    agent.register()
    agent.redirect = "http://127.0.0.1:2222/callback"
    assert agent.exchange(agent.code()["code"]).status_code == 200


def test_a_code_works_once_and_a_replay_ends_the_sign_in():
    app, _, _ = make()
    agent = Agent(app)
    code = agent.code()["code"]
    issued = agent.exchange(code).json()
    replay = agent.exchange(code)
    assert replay.status_code == 400 and replay.json()["error"] == "invalid_grant"
    assert agent.refresh(issued["refresh_token"]).json()["error"] == "invalid_grant"


@pytest.mark.parametrize(
    "changes",
    [{"code_verifier": "w" * 50}, {"code_verifier": None}, {"redirect_uri": "http://127.0.0.1:5555/other"}, {"code": "guess"}, {"grant_type": "password"}, {"resource": "https://other.example.com"}, {"client_id": "nobody"}],
)
def test_the_token_endpoint_refuses_what_does_not_match(changes):
    app, _, _ = make()
    agent = Agent(app)
    resp = agent.exchange(agent.code()["code"], **changes)
    assert resp.status_code == 400 and "access_token" not in resp.json()
    assert resp.headers["cache-control"] == "no-store"


def test_a_code_belongs_to_the_client_it_was_given_to():
    app, _, _ = make()
    agent, thief = Agent(app), Agent(app)
    code = agent.code()["code"]
    thief.register()
    thief.register(client_name="thief")
    assert thief.exchange(code, code_verifier=agent.verifier).json()["error"] == "invalid_grant"


def test_refresh_rotates_and_a_reused_token_ends_the_sign_in():
    app, _, _ = make()
    agent = Agent(app)
    first = agent.sign_in()
    second = agent.refresh(first["refresh_token"]).json()
    assert second["refresh_token"] != first["refresh_token"]
    assert agent.refresh(first["refresh_token"]).json()["error"] == "invalid_grant"
    assert agent.refresh(second["refresh_token"]).json()["error"] == "invalid_grant"


def test_refresh_picks_up_the_users_current_permissions():
    app, _, users = make()
    agent = Agent(app)
    issued = agent.sign_in()
    users["ann"]["scope"] = "orders:read"
    narrower = agent.refresh(issued["refresh_token"]).json()
    assert narrower["scope"] == "orders:read"
    users["ann"]["scope"] = "orders:read orders:write"
    users["ann"]["roles"] = ["admin"]
    later = agent.refresh(narrower["refresh_token"], scope="orders:read").json()
    assert later["scope"] == "orders:read" and claims_of(later["access_token"])["roles"] == ["admin"]
    del users["ann"]
    assert agent.refresh(later["refresh_token"]).json()["error"] == "invalid_grant"


def test_no_refresh_tokens_without_a_way_to_check_the_user_again():
    app, _, _ = make(load_user=None)
    agent = Agent(app)
    issued = agent.sign_in()
    assert "refresh_token" not in issued
    assert agent.refresh("x").json()["error"] == "unsupported_grant_type"


def test_tokens_are_for_this_endpoint_only():
    app, _, _ = make()
    other, _, _ = make(resource_url="https://other.example.com/mcp")
    token = Agent(app).sign_in()["access_token"]
    with MCPTestClient(other, token=token) as agent, pytest.raises(MCPError) as refused:
        agent.list_tools()
    assert refused.value.status == 401


def test_routes_with_the_same_secret_accept_the_tokens_and_others_do_not():
    app, _, _ = make(audiences=["orders-api"])
    existing = jwt_auth(secret=SECRET, audience="orders-api")
    separate = jwt_auth(secret="t" * 32)

    @app.get("/existing")
    async def old(user=Depends(existing)):
        return {"sub": user["sub"]}

    @app.get("/separate")
    async def new(user=Depends(separate)):
        return {}

    token = Agent(app).sign_in()["access_token"]
    web = TestClient(app)
    auth = {"authorization": f"Bearer {token}"}
    assert web.get("/existing", headers=auth).json() == {"sub": "ann"}
    assert web.get("/separate", headers=auth).status_code == 401


def test_app_wide_auth_and_csrf_do_not_block_signing_in():
    def deny_all():
        raise HTTPError(401, "no")

    app, _, _ = make(app_options={"dependencies": [Depends(deny_all)]})
    guarded, _, _ = make()
    guarded.use_asgi(CSRFMiddleware(use_session=False))
    assert Agent(app).register().status_code == 201
    assert Agent(app).authorize().status_code == 200
    with TestClient(guarded):  # exempting happens at startup
        agent = Agent(guarded)
        assert agent.exchange(agent.code()["code"]).status_code == 200


def test_sqlite_store_is_shared_between_workers(tmp_path):
    path = str(tmp_path / "oauth.db")
    first, _, _ = make(store=SQLiteOAuthStore(path))
    second, _, _ = make(store=SQLiteOAuthStore(path))
    agent = Agent(first)
    code = agent.code()["code"]
    agent.web = TestClient(second)
    issued = agent.exchange(code).json()
    agent.web = TestClient(first)
    assert agent.exchange(code).json()["error"] == "invalid_grant"
    assert agent.refresh(issued["refresh_token"]).json()["error"] == "invalid_grant"  # the replay ended it
    with pytest.raises(ValueError):
        SQLiteOAuthStore(":memory:")


def test_claims_that_look_secret_are_not_put_in_a_token():
    users = accounts()
    users["ann"]["password_hash"] = "$scrypt$..."
    app, _, _ = make(users)
    agent = Agent(app)
    with TestClient(app) as web:
        agent.web = web
        assert agent.submit(agent.authorize(), "ann").status_code == 500


def test_an_expired_code_is_refused(monkeypatch):
    app, _, _ = make(code_ttl=1)
    agent = Agent(app)
    code = agent.code()["code"]
    import time

    real = time.time
    monkeypatch.setattr("cheema.mcp.oauth.time.time", lambda: real() + 5)
    assert agent.exchange(code).json()["error"] == "invalid_grant"


@pytest.mark.parametrize(
    "options,match",
    [
        ({"resource_url": "http://api.example.com/mcp"}, "https"),
        ({"resource_url": "api.example.com/mcp"}, "absolute"),
        ({"secret": "short"}, "32"),
        ({"redirect_schemes": ["javascript"]}, "app schemes"),
        ({"access_ttl": 0}, "lifetimes"),
    ],
)
def test_configuration_is_checked(options, match):
    with pytest.raises(ValueError, match=match):
        make(**options)


def test_one_sign_in_serves_one_matching_endpoint():
    _, sign_in, _ = make()
    with pytest.raises(ValueError, match="one MCP endpoint"):
        Cheema().add_mcp("/mcp", oauth=sign_in)
    fresh = OAuthSignIn(resource_url=RESOURCE, secret=SECRET, authenticate=lambda u, p: None)
    with pytest.raises(ValueError, match="end with"):
        Cheema().add_mcp("/agents", oauth=fresh)
    with pytest.raises(ValueError, match="not both"):
        Cheema().add_mcp("/mcp", oauth=fresh, auth=jwt_auth(secret=SECRET))
    with pytest.raises(ValueError, match="resource_url"):
        Cheema().add_mcp("/mcp", oauth=fresh, resource_url="https://elsewhere.example.com/mcp")


def test_questions_and_sign_in_together_share_no_extra_setting():
    from cheema.mcp import Elicit, mcp_elicit

    apps = []
    for _ in range(2):
        app, sign_in, _ = make()
        mcp = app._mcp_servers[0]

        @mcp.expose()
        @app.delete("/orders")
        def drop(ask: Elicit = Depends(mcp_elicit), user=Depends(require_scopes("orders:write", user=sign_in.auth))):
            """Drop."""
            return {"dropped": ask.confirm("Drop?")}

        apps.append(app)
    assert apps[0]._mcp_servers[0]._state_key == apps[1]._mcp_servers[0]._state_key
    token = Agent(apps[0]).sign_in()["access_token"]
    with MCPTestClient(apps[0], token=token) as agent:
        assert agent.call_tool("drop", answer=lambda q: True)["structuredContent"] == {"dropped": True}


# The addresses Cursor registers in one request: its app address, its web one and a loopback one.
CURSOR = ["cursor://anysphere.cursor-mcp/oauth/callback", "https://www.cursor.com/agents/mcp/oauth/callback", "http://localhost:8787/callback"]


def test_a_client_with_several_addresses_registers_the_allowed_ones():
    app, _, _ = make()
    agent = Agent(app, redirect="http://localhost:8787/callback")
    resp = agent.register(redirect_uris=CURSOR)
    assert resp.status_code == 201 and resp.json()["redirect_uris"] == ["http://localhost:8787/callback"]
    assert agent.exchange(agent.code()["code"]).status_code == 200
    for dropped in CURSOR[:2]:  # not registered, so never a place to send anyone
        refused = agent.authorize(redirect_uri=dropped)
        assert refused.status_code == 400 and "location" not in refused.headers
    hosted, _, _ = make(redirect_hosts=["www.cursor.com"], redirect_schemes=["cursor"])
    assert Agent(hosted).register(redirect_uris=CURSOR).json()["redirect_uris"] == CURSOR
    mixed = Agent(app).register(redirect_uris=["https://evil.example.com/cb", 7, "http://127.0.0.1/cb"])
    assert mixed.status_code == 201 and mixed.json()["redirect_uris"] == ["http://127.0.0.1/cb"]
