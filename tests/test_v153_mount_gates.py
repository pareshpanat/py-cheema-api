import pytest

from cheema import Cheema, Request, SecurityPolicy, SessionMiddleware, login_required
from cheema.testing import TestClient


def _app(name):
    app = Cheema(openapi_url=None, docs_url=None, redoc_url=None)

    @app.get("/x")
    async def x():
        return name

    return app


def test_a_second_mount_at_a_prefix_leaves_the_first_ones_gate():
    app = Cheema()
    app.mount("/admin", _app("a"), auth=lambda req: False)
    app.mount("/admin", _app("b"))
    app.mount_host("h.test", _app("a"), auth=lambda req: False)
    app.mount_host("h.test", _app("b"))
    c = TestClient(app)
    assert c.get("/admin/x").status_code == 401
    assert c.get("/x", headers={"host": "h.test"}).status_code == 401
    late = Cheema()
    late.mount("/admin", _app("a"))
    late.mount("/admin", _app("a"), auth=lambda req: False)  # closes the prefix, as it did
    assert TestClient(late).get("/admin/x").status_code == 401
    late.mount("/admin", _app("a"), auth=lambda req: True)  # the last gate given counts
    assert TestClient(late).get("/admin/x").status_code == 200


def test_a_gate_covers_only_the_mounts_that_have_it():
    def codes(app):
        return {f.code for f in app.security_report(SecurityPolicy.strict())}

    child, app = _app("c"), Cheema()
    app.mount("/in", child, auth=lambda req: False)
    assert "route_without_auth" not in codes(child)
    app.mount("/out", child)
    assert "route_without_auth" in codes(child)
    other = _app("o")
    app.mount_host("h.test", other)
    app.mount_host("g.test", other, auth=lambda req: False)
    assert "route_without_auth" in codes(other)


@pytest.mark.parametrize("kind", ["sync", "async"])
def test_login_required_check_sync_and_async(kind):
    def is_admin(user):
        return user == "admin"

    async def is_admin_async(user):
        return user == "admin"

    gate = login_required(check=is_admin if kind == "sync" else is_admin_async)
    app = Cheema()

    async def with_user(req):
        req.scope["cheema.session"] = {"user": req.headers.get("x-user")}
        return await gate(req) if kind == "async" else gate(req)

    app.mount("/a", _app("a"), auth=with_user)
    c = TestClient(app)
    assert c.get("/a/x", headers={"x-user": "viewer"}).status_code == 403
    assert c.get("/a/x", headers={"x-user": "admin"}).status_code == 200
    docs = Cheema(docs_auth=with_user)
    assert TestClient(docs).get("/openapi.json", headers={"x-user": "viewer"}).status_code == 403


def test_login_required_with_an_async_check_as_the_gate_itself():
    async def check(user):
        return user == "admin"

    for user, status in (("viewer", 403), ("admin", 200)):
        app = Cheema()
        app.mount("/a", _app("a"), auth=login_required(check=check))

        async def signed_in(scope, receive, send, app=app, user=user):
            await app({**scope, "cheema.session": {"user": user}}, receive, send)

        assert TestClient(signed_in).get("/a/x").status_code == status


def test_the_sign_in_page_is_shown_instead_of_the_docs_and_the_status_page():
    gate = login_required(login_url="/login")
    app = Cheema(docs_auth=gate)
    app.use_asgi(SessionMiddleware(secret_key="k" * 40))
    app.add_status_route(auth=gate)

    @app.post("/login")
    async def login(req: Request):
        req.set_session_value("user", "ann")

    c = TestClient(app)
    paths = ("/openapi.json", "/docs", "/redoc", "/admin/status")
    for path in paths:
        r = c.get(path)
        assert r.status_code in (302, 303, 307) and r.headers["location"].startswith("/login"), path
    c.post("/login")
    assert [c.get(path).status_code for path in paths] == [200] * 4
