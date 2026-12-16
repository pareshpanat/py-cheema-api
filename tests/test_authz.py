import pytest

from cheema import (
    Cheema,
    Depends,
    Request,
    RoleHierarchy,
    TestClient,
    current_principal,
    require_roles,
    require_scopes,
    roles_of,
)
from cheema.audit import AuditLog, MemoryAuditSink

USERS = {
    "ana": {"sub": "ana", "roles": ["admin", "staff"], "scope": "orders:read orders:write"},
    "bob": {"sub": "bob", "roles": "staff", "scope": "orders:read"},
    "cy": {"sub": "cy", "realm_access": {"roles": ["editor"]}},
}


def get_user(req: Request):
    return USERS.get(req.headers.get("x-user", ""))


def make_app():
    app = Cheema()

    @app.get("/admin")
    async def admin(me=Depends(require_roles("admin", user=get_user))):
        return {"me": me["sub"], "current": current_principal()["sub"]}

    @app.get("/either")
    async def either(me=Depends(require_roles("admin", "auditor", any_of=True, user=get_user))):
        return {"ok": me["sub"]}

    @app.get("/write")
    async def write(me=Depends(require_scopes("orders:write", user=get_user))):
        return {"ok": True}

    @app.get("/nested")
    async def nested(me=Depends(require_roles("editor", user=get_user, claim="realm_access.roles"))):
        return {"ok": True}

    hierarchy = RoleHierarchy({"admin": ["staff"], "staff": ["viewer"]})

    @app.get("/viewer")
    async def viewer(me=Depends(require_roles("viewer", user=get_user, hierarchy=hierarchy))):
        return {"ok": True}

    return app


def test_roles_of_shapes():
    assert roles_of({"roles": ["a", "b"]}, "roles") == {"a", "b"}
    assert roles_of({"scope": "x y,z"}, "scope") == {"x", "y", "z"}
    assert roles_of({"roles": {"a": True, "b": False}}, "roles") == {"a"}
    assert roles_of({"realm": {"roles": ["r"]}}, "realm.roles") == {"r"}

    class U:
        roles = ("u",)

    assert roles_of(U(), "roles") == {"u"}
    assert roles_of(None, "roles") == set()
    assert roles_of({}, "roles") == set()


def test_roles_allow_deny_and_unauthenticated():
    client = TestClient(make_app())
    r = client.get("/admin", headers={"x-user": "ana"})
    assert r.status_code == 200 and r.json() == {"me": "ana", "current": "ana"}
    r = client.get("/admin", headers={"x-user": "bob"})
    assert r.status_code == 403
    r = client.get("/admin")
    assert r.status_code == 401 and r.headers.get("www-authenticate") == "Bearer"


def test_any_of_scopes_claim_path_and_hierarchy():
    client = TestClient(make_app())
    assert client.get("/either", headers={"x-user": "ana"}).status_code == 200
    assert client.get("/either", headers={"x-user": "bob"}).status_code == 403
    assert client.get("/write", headers={"x-user": "ana"}).status_code == 200
    assert client.get("/write", headers={"x-user": "bob"}).status_code == 403
    assert client.get("/nested", headers={"x-user": "cy"}).status_code == 200
    assert client.get("/viewer", headers={"x-user": "bob"}).status_code == 200
    assert client.get("/viewer", headers={"x-user": "cy"}).status_code == 403


def test_user_from_request_state():
    app = Cheema()

    async def set_user(req, call_next):
        req.state.user = USERS.get(req.headers.get("x-user", ""))
        return await call_next(req)

    app.use(set_user)

    @app.get("/s", dependencies=[Depends(require_roles("staff"))])
    async def s():
        return {"ok": True}

    client = TestClient(app)
    assert client.get("/s", headers={"x-user": "bob"}).status_code == 200
    assert client.get("/s", headers={"x-user": "cy"}).status_code == 403
    assert client.get("/s").status_code == 401


def test_denied_is_audited_once_audit_exists():
    app = make_app()
    client = TestClient(app)
    client.get("/admin", headers={"x-user": "bob"})
    assert app._audit is None  # no audit log was made just for this
    sink = MemoryAuditSink()
    app.use_audit(AuditLog([sink]))
    client.get("/admin", headers={"x-user": "bob"})
    events = sink.query(action="auth.forbidden")
    assert len(events) == 1
    assert events[0].actor == "bob" and events[0].outcome == "denied" and events[0].path == "/admin"


def test_needs_a_name_and_custom_status():
    with pytest.raises(ValueError):
        require_roles()
    app = Cheema()

    @app.get("/x")
    async def x(me=Depends(require_roles("admin", user=get_user, status=404))):
        return {}

    assert TestClient(app).get("/x", headers={"x-user": "bob"}).status_code == 404


def test_scopes_show_in_openapi():
    from cheema.security import oauth2_bearer

    auth = oauth2_bearer("/token", secret="s", scopes={"orders:write": "write orders"})
    app = Cheema()

    @app.get("/w")
    async def w(me=Depends(require_scopes("orders:write", user=auth))):
        return {}

    @app.get("/r")
    async def r(me=Depends(require_roles("admin", user=auth))):
        return {}

    spec = app.openapi()
    assert spec["paths"]["/w"]["get"]["security"] == [{"OAuth2": ["orders:write"]}]
    assert spec["paths"]["/r"]["get"]["security"] == [{"OAuth2": []}]
