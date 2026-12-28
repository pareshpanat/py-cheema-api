"""Production mode: deny by default, the startup check and the default protections."""

import asyncio
import contextlib
import io
import logging

import pytest

from cheema import (
    APIRouter,
    Cheema,
    CORSMiddleware,
    Depends,
    InsecureSettingsError,
    RateLimitMiddleware,
    SecurityHeadersMiddleware,
    SecurityPolicy,
    SessionMiddleware,
    TrustedHostMiddleware,
    api_key_auth,
    auth_check,
    jwt_auth,
    public,
    rate_limit_key,
    require_roles,
)
from cheema.cli import build_parser, main
from cheema.mcp import fixed_token_auth
from cheema.production import is_production, secret_problem
from cheema.testing import TestClient

STRONG = "k3Y-" + "abcdefghijklmnopqrstuvwxyz0123456789"
QUIET = dict(docs_url=None, redoc_url=None, openapi_url=None)
STRICT = SecurityPolicy.strict()


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("CHEEMA_ENV", "CHEEMA_PROFILE", "CHEEMA_SECURITY_CHECK", "CHEEMA_ALLOWED_HOSTS", "CHEEMA_DEBUG", "CHEEMA_DEV_SERVER"):
        monkeypatch.delenv(name, raising=False)


def codes(app, level=None):
    return [f.code for f in app.security_report() if level is None or f.level == level]


def errors(app):
    return codes(app, "error")


async def call(app, path="/", *, method="GET", headers=None, scheme="http"):
    sent = []
    scope = {"type": "http", "method": method, "path": path, "query_string": b"", "scheme": scheme, "headers": headers or [(b"host", b"api.example.com")]}
    events = [{"type": "http.request", "body": b"", "more_body": False}]

    async def receive():
        return events.pop(0) if events else {"type": "http.disconnect"}

    async def send(msg):
        sent.append(msg)

    await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    return start["status"], {k.decode().lower(): v.decode() for k, v in start["headers"]}


# -- when production mode is on -----------------------------------------------------------------
def test_production_comes_from_the_argument_then_env_then_profiles(monkeypatch):
    assert Cheema().production is False
    assert Cheema(production=True).production is True
    monkeypatch.setenv("CHEEMA_PROFILE", "eu,prod")
    assert Cheema().production is True
    assert Cheema(production=False).production is False
    monkeypatch.setenv("CHEEMA_ENV", "development")
    assert Cheema().production is False  # an explicit CHEEMA_ENV wins over the profile
    monkeypatch.setenv("CHEEMA_ENV", "Production")
    assert Cheema().production is True
    assert is_production(environ={"CHEEMA_ENV": "prod"}) is True
    assert is_production(environ={}) is False


def test_production_reads_the_profiles_of_the_apps_config(monkeypatch, tmp_path):
    app = Cheema()
    app.add_config(directory=tmp_path, environ={"CHEEMA_PROFILE": "production"})
    assert app.production is True


# -- deny by default ----------------------------------------------------------------------------
def test_routes_without_auth_are_listed():
    app = Cheema(production=True, security=STRICT, **QUIET)

    @app.get("/orders")
    async def orders():
        return []

    @app.websocket("/live")
    async def live(ws):
        pass

    [finding] = [f for f in app.security_report() if f.code == "route_without_auth"]
    assert finding.level == "error"
    assert any(i.startswith("GET /orders") for i in finding.items)
    assert any(i.startswith("WEBSOCKET /live") for i in finding.items)
    assert "@public" in finding.fix


def test_known_auth_dependencies_cover_a_route():
    app = Cheema(production=True, security=STRICT, **QUIET)
    jwt = jwt_auth(STRONG)

    @app.get("/a")
    async def a(user=Depends(jwt)):
        return user

    @app.get("/b", dependencies=[Depends(api_key_auth())])
    async def b():
        return {}

    @app.get("/c")
    async def c(user=Depends(require_roles("admin", user=jwt))):
        return user

    def current_user(token=Depends(jwt)):
        return token

    @app.get("/d")
    async def d(user=Depends(current_user)):  # auth found through a nested dependency
        return user

    assert "route_without_auth" not in codes(app)


def test_public_marks_a_route_either_side_of_the_route_decorator():
    app = Cheema(production=True, security=STRICT, **QUIET)

    @app.get("/health")
    @public
    async def health():
        return {"ok": True}

    @public
    @app.get("/ping")
    async def ping():
        return "pong"

    assert "route_without_auth" not in codes(app)


def test_app_and_router_dependencies_cover_their_routes():
    jwt = jwt_auth(STRONG)
    app = Cheema(production=True, security=STRICT, dependencies=[Depends(jwt)], **QUIET)

    @app.get("/x")
    async def x():
        return {}

    assert "route_without_auth" not in codes(app)

    app2 = Cheema(production=True, security=STRICT, **QUIET)
    router = APIRouter(dependencies=[Depends(jwt)])

    @router.get("/y")
    async def y():
        return {}

    app2.include_router(router, prefix="/r")
    assert "route_without_auth" not in codes(app2)


def test_auth_check_marks_your_own_dependency_or_middleware():
    app = Cheema(production=True, security=STRICT, **QUIET)

    @auth_check
    async def session_user(req):
        return req.headers.get("x-user")

    @app.get("/me")
    async def me(user=Depends(session_user)):
        return user

    assert "route_without_auth" not in codes(app)

    app2 = Cheema(production=True, security=STRICT, **QUIET)

    @app2.get("/all")
    async def everything():
        return {}

    assert "route_without_auth" in codes(app2)

    @auth_check
    class GatewayAuth:
        def __call__(self, inner):
            return inner

    app2.use_asgi(GatewayAuth())
    assert "route_without_auth" not in codes(app2)


def test_public_paths_and_turning_deny_by_default_off():
    app = Cheema(production=True, security=SecurityPolicy.strict(public_paths=["/public/*", "/about"]), **QUIET)

    @app.get("/public/{name}")
    async def pub(name: str):
        return name

    @app.get("/about")
    async def about():
        return "hi"

    assert "route_without_auth" not in codes(app)
    app2 = Cheema(production=True, **QUIET)  # deny by default is off unless you opt in

    @app2.get("/open")
    async def opened():
        return {}

    assert "route_without_auth" not in codes(app2)


def test_framework_routes_count_as_covered():
    app = Cheema(production=True, security=STRICT, **QUIET)
    app.add_actuator(include=["health", "info", "metrics"], auth=lambda r: False)
    app.add_readiness_route()
    app.add_status_route(auth=lambda r: False)
    app.add_mcp(auth=jwt_auth(STRONG, audience="https://api.example.com/mcp"), resource_url="https://api.example.com/mcp", authorization_servers=["https://login.example.com"])
    assert "route_without_auth" not in codes(app)
    app.add_status_route("/open-status")  # no auth: shows the app's status to everyone
    assert "route_without_auth" in codes(app)


def test_a_cheema_app_mounted_with_auth_is_covered():
    child = Cheema(production=True, security=STRICT)  # its docs are behind the parent's gate too

    @child.get("/inside")
    async def inside():
        return {}

    parent = Cheema(production=True, security=STRICT, **QUIET)
    parent.mount("/child", child, auth=lambda r: True)
    assert errors(child) == []
    other = Cheema(production=True, security=STRICT, **QUIET)
    other.mount("/open", Cheema(**QUIET))
    assert "mount_without_auth" in codes(other, "warning")


# -- the other checks ---------------------------------------------------------------------------
def test_secret_problem():
    assert secret_problem("changeme") == "is a well-known default value"
    assert "characters long" in secret_problem("short-but-random-91")
    assert secret_problem("a" * 40) == "repeats too few different characters"
    assert secret_problem(STRONG) is None
    assert secret_problem(None) is None


def test_weak_session_and_jwt_secrets_are_refused():
    app = Cheema(production=True, **QUIET)
    app.use_asgi(SessionMiddleware("secret", https_only=True))
    weak = jwt_auth("dev-secret")

    @app.get("/me")
    async def me(user=Depends(weak)):
        return user

    [finding] = [f for f in app.security_report() if f.code == "weak_secret"]
    assert "SessionMiddleware secret_key is a well-known default value" in finding.items
    assert any(i.startswith("jwt_auth secret is 10 characters long") for i in finding.items)
    assert "token_urlsafe" in finding.fix
    good = Cheema(production=True, **QUIET)
    good.use_asgi(SessionMiddleware(STRONG, https_only=True))
    assert "weak_secret" not in codes(good)
    # RS256 keys aren't HMAC secrets
    rs = Cheema(production=True, **QUIET)

    @rs.get("/x")
    async def x(user=Depends(jwt_auth(algorithms=["RS256"], public_key="-----BEGIN PUBLIC KEY-----"))):
        return user

    assert "weak_secret" not in codes(rs)


def test_cors_open_to_every_origin_is_refused():
    for mw in (CORSMiddleware(), CORSMiddleware(allow_origins=["*"]), CORSMiddleware(allow_origins=[], allow_origin_regex=r".*")):
        app = Cheema(production=True, **QUIET)
        app.use_asgi(mw)
        assert "cors_any_origin" in errors(app)
    ok = Cheema(production=True, **QUIET)
    ok.use_asgi(CORSMiddleware(allow_origins=["https://app.example.com"], allow_origin_regex=r"https://[a-z]+\.example\.com"))
    assert "cors_any_origin" not in codes(ok)


def test_public_docs_are_refused_unless_protected_or_allowed():
    assert "docs_public" in errors(Cheema(production=True))
    assert "docs_public" not in codes(Cheema(production=True, docs_auth=lambda r: False))
    assert "docs_public" not in codes(Cheema(production=True, security=SecurityPolicy(public_docs=True)))
    assert "docs_public" not in codes(Cheema(production=True, **QUIET))


def test_mcp_needs_real_auth():
    app = Cheema(production=True, **QUIET)
    app.add_mcp()
    assert "mcp_without_auth" in errors(app)
    app2 = Cheema(production=True, **QUIET)
    app2.add_mcp(auth=fixed_token_auth("t" * 8 + "0123456789"), resource_url="https://api.example.com/mcp")
    assert "mcp_fixed_token" in errors(app2)


def test_debug_and_dev_server_are_refused(monkeypatch):
    monkeypatch.setenv("CHEEMA_DEBUG", "1")
    monkeypatch.setenv("CHEEMA_DEV_SERVER", "1")
    [finding] = [f for f in Cheema(production=True, **QUIET).security_report() if f.code == "debug_mode"]
    assert len(finding.items) == 2


def test_warnings():
    app = Cheema(production=True, **QUIET)
    app.use_asgi(SessionMiddleware(STRONG))
    found = codes(app, "warning")
    assert {"session_cookie_not_secure", "no_allowed_hosts", "no_rate_limit"} <= set(found)
    app.use_asgi(TrustedHostMiddleware(["api.example.com"]))
    app.use_asgi(RateLimitMiddleware(100, key_func=rate_limit_key))
    assert {"no_allowed_hosts", "no_rate_limit"}.isdisjoint(codes(app))
    logging.getLogger("cheema").setLevel(logging.DEBUG)
    try:
        assert "debug_logging" in codes(app, "warning")
    finally:
        logging.getLogger("cheema").setLevel(logging.NOTSET)


def test_ignore_skips_a_finding():
    app = Cheema(production=True, security=SecurityPolicy(ignore=["docs_public", "no_rate_limit"]))
    assert "docs_public" not in codes(app)
    assert "no_rate_limit" not in codes(app)


def test_policy_validates_the_check_mode():
    with pytest.raises(ValueError):
        SecurityPolicy(startup_check="maybe")


# -- refusing to start --------------------------------------------------------------------------
def unsafe_app(**kwargs):
    kwargs.setdefault("security", STRICT)
    app = Cheema(production=True, **kwargs)

    @app.get("/orders")
    async def orders():
        return []

    return app


def test_by_default_production_only_warns_and_changes_nothing(caplog, monkeypatch):
    monkeypatch.setenv("CHEEMA_PROFILE", "prod")
    app = Cheema()
    app.use_asgi(CORSMiddleware())
    app.use_asgi(SessionMiddleware("changeme"))

    @app.get("/orders")
    async def orders():
        return []

    assert app.production is True
    assert "route_without_auth" not in codes(app)  # deny by default is opt-in
    assert {"weak_secret", "cors_any_origin", "docs_public"} <= set(errors(app))
    with caplog.at_level(logging.WARNING, logger="cheema.events"), TestClient(app) as c:
        r = c.get("/orders")
        assert r.status_code == 200
        assert "x-content-type-options" not in r.headers  # headers are opt-in
        assert c.get("/docs").status_code == 200
    logged = " ".join(rec.getMessage() for rec in caplog.records)
    assert "the API docs and schema are open to everyone" in logged
    assert asyncio.run(call(app, "/orders"))[0] == 200


def test_strict_turns_on_three_options():
    policy = SecurityPolicy.strict(headers=False)
    assert (policy.deny_by_default, policy.headers, policy.startup_check) == (True, False, "refuse")
    default = SecurityPolicy()
    assert (default.deny_by_default, default.headers, default.startup_check) == (False, False, "warn")


def test_startup_refuses_and_names_each_fix():
    app = unsafe_app()
    with pytest.raises(InsecureSettingsError) as info:
        asyncio.run(app._run_startup())
    text = str(info.value)
    assert "refusing to start in production" in text
    assert "GET /orders" in text and "docs_auth" in text and "CHEEMA_SECURITY_CHECK=warn" in text
    assert {f.code for f in info.value.findings} == {"route_without_auth", "docs_public"}
    with pytest.raises(RuntimeError, match="refusing to start"):
        with TestClient(unsafe_app()):
            pass


def test_requests_get_503_when_the_lifespan_never_ran():
    app = unsafe_app()
    status, _ = asyncio.run(call(app, "/orders"))
    assert status == 503
    status, _ = asyncio.run(call(app, "/orders"))  # stays refused
    assert status == 503


def test_warn_mode_and_the_env_override_start_anyway(monkeypatch, caplog):
    app = unsafe_app(security=SecurityPolicy.strict(startup_check="warn"))
    with caplog.at_level(logging.WARNING, logger="cheema.events"), TestClient(app) as c:
        assert c.get("/orders").status_code == 200
    assert any("no auth check" in r.getMessage() for r in caplog.records)
    monkeypatch.setenv("CHEEMA_SECURITY_CHECK", "warn")
    with TestClient(unsafe_app()) as c:
        assert c.get("/orders").status_code == 200
    monkeypatch.setenv("CHEEMA_SECURITY_CHECK", "off")
    with TestClient(unsafe_app()) as c:
        assert c.get("/orders").status_code == 200


def secure_app(**kwargs):
    kwargs.setdefault("security", STRICT)
    app = Cheema(production=True, **QUIET, **kwargs)
    jwt = jwt_auth(STRONG)

    @app.get("/me")
    async def me(user=Depends(jwt, cache=True)):
        return user

    @app.get("/health")
    @public
    async def health():
        return {"ok": True}

    @app.get("/page")
    @public
    async def page():
        from cheema import HTMLResponse

        return HTMLResponse("<p>hi</p>", headers=[(b"x-frame-options", b"SAMEORIGIN")])

    return app


def test_a_secure_app_starts_and_gets_security_headers():
    app = secure_app()
    with TestClient(app) as c:
        r = c.get("/health")
        assert r.status_code == 200
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["x-frame-options"] == "DENY"
        assert r.headers["referrer-policy"] == "strict-origin-when-cross-origin"
        assert r.headers["content-security-policy"] == "default-src 'none'; frame-ancestors 'none'"
        assert "strict-transport-security" not in r.headers  # plain HTTP
        assert "cache-control" not in r.headers
        page = c.get("/page")
        assert page.headers["x-frame-options"] == "SAMEORIGIN"  # the route's own header stays
        assert "content-security-policy" not in page.headers  # HTML pages set their own
        r = c.get("/me", headers={"authorization": "Bearer nope"})
        assert r.status_code == 401
        assert r.headers["cache-control"] == "no-store"
    assert any(isinstance(m, SecurityHeadersMiddleware) for m in app.middleware._asgi_mws)


def test_hsts_on_https_only():
    app = secure_app()
    asyncio.run(app._run_startup())
    _, headers = asyncio.run(call(app, "/health", scheme="https"))
    assert headers["strict-transport-security"] == "max-age=31536000"


def test_development_apps_are_unchanged():
    app = Cheema()

    @app.get("/x")
    async def x():
        return {}

    with TestClient(app) as c:
        r = c.get("/x")
        assert r.status_code == 200
        assert "x-content-type-options" not in r.headers


def test_allowed_hosts_add_a_host_check(monkeypatch):
    monkeypatch.setenv("CHEEMA_ALLOWED_HOSTS", "api.example.com, *.example.org")
    app = secure_app()
    asyncio.run(app._run_startup())
    assert "no_allowed_hosts" not in codes(app)
    assert asyncio.run(call(app, "/health"))[0] == 200
    assert asyncio.run(call(app, "/health", headers=[(b"host", b"a.example.org")]))[0] == 200
    assert asyncio.run(call(app, "/health", headers=[(b"host", b"evil.test")]))[0] == 400


def test_headers_can_be_turned_off_or_tuned():
    app = secure_app(security=SecurityPolicy(headers=False))
    asyncio.run(app._run_startup())
    assert not any(isinstance(m, SecurityHeadersMiddleware) for m in app.middleware._asgi_mws)
    app2 = secure_app(security=SecurityPolicy(headers={"frame_options": "SAMEORIGIN", "hsts_include_subdomains": True}))
    asyncio.run(app2._run_startup())
    _, headers = asyncio.run(call(app2, "/health", scheme="https"))
    assert headers["x-frame-options"] == "SAMEORIGIN"
    assert headers["strict-transport-security"] == "max-age=31536000; includeSubDomains"


def test_commands_skip_the_http_check():
    app = unsafe_app()

    @app.command()
    def hello():
        print("hi")

    from cheema.commands import run_command

    assert run_command(app, "hello", []) == 0


def test_rate_limit_key_uses_the_token_or_the_address():
    a = rate_limit_key({"headers": [(b"authorization", b"Bearer abc")], "client": ("1.2.3.4", 1)})
    b = rate_limit_key({"headers": [(b"authorization", b"Bearer xyz")], "client": ("1.2.3.4", 1)})
    assert a.startswith("user:") and a != b and "abc" not in a
    assert rate_limit_key({"headers": [], "client": ("1.2.3.4", 1)}) == "ip:1.2.3.4"


# -- command line -------------------------------------------------------------------------------
def test_cli_security_command(tmp_path, monkeypatch, capsys):
    import sys

    (tmp_path / "unsafe_main.py").write_text("from cheema import Cheema\napp = Cheema()\n@app.get('/x')\nasync def x():\n    return {}\n")
    (tmp_path / "safe_main.py").write_text("from cheema import Cheema, public\napp = Cheema(docs_url=None, redoc_url=None, openapi_url=None)\n@app.get('/x')\n@public\nasync def x():\n    return {}\n")
    monkeypatch.setattr(sys, "path", list(sys.path))
    assert main(["security", "unsafe_main:app", "--app-dir", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "error: [docs_public]" in out and "route_without_auth" not in out and "production mode is off" in out
    assert main(["security", "unsafe_main:app", "--app-dir", str(tmp_path), "--strict"]) == 1
    assert "error: [route_without_auth]" in capsys.readouterr().out
    assert main(["security", "safe_main:app", "--app-dir", str(tmp_path), "--strict"]) == 0
    assert build_parser().parse_args(["run", "main:app", "--production"]).production is True


# -- findings without a logging setup ------------------------------------------------------------


@contextlib.contextmanager
def no_logging_setup(monkeypatch):
    """Loggers as a new process has them: pytest's own handlers are taken off for the block."""
    with monkeypatch.context() as patch:
        patch.setattr(logging.getLogger(), "handlers", [])
        loggers = {logging.getLogger("cheema"): [logging.NullHandler()], logging.getLogger("cheema.events"): []}
        levels = {logger: logger.level for logger in loggers}
        for logger, handlers in loggers.items():
            patch.setattr(logger, "handlers", handlers)
            patch.setattr(logger, "propagate", True)
            patch.setattr(logger, "disabled", False)
            logger.setLevel(logging.NOTSET)  # setLevel also clears logging's level cache
        try:
            yield patch
        finally:
            for logger, level in levels.items():
                logger.setLevel(level)


def test_findings_are_printed_once_when_logging_is_not_set_up(monkeypatch, capsys):
    with no_logging_setup(monkeypatch), TestClient(Cheema(production=True)):
        pass
    err = capsys.readouterr().err
    assert err.count("error: [docs_public] the API docs and schema are open to everyone") == 1
    assert "warning: [no_allowed_hosts]" in err and "Fix: " in err


def test_findings_are_not_printed_when_a_handler_will_write_them(monkeypatch, capsys):
    stream = io.StringIO()
    with no_logging_setup(monkeypatch) as patch:
        patch.setattr(logging.getLogger(), "handlers", [logging.StreamHandler(stream)])
        with TestClient(Cheema(production=True)):
            pass
    assert stream.getvalue().count("the API docs and schema are open to everyone") == 1
    assert "docs_public" not in capsys.readouterr().err


def test_a_raised_logger_level_still_silences_findings(monkeypatch, capsys):
    with no_logging_setup(monkeypatch):
        logging.getLogger("cheema").setLevel(logging.CRITICAL)
        with TestClient(Cheema(production=True)):
            pass
    assert "docs_public" not in capsys.readouterr().err


def test_nothing_is_printed_outside_production(monkeypatch, capsys):
    with no_logging_setup(monkeypatch), TestClient(Cheema()):
        pass
    assert "security check" not in capsys.readouterr().err


def test_a_refusal_prints_the_warnings_and_leaves_the_errors_to_the_exception(monkeypatch, capsys):
    app = Cheema(production=True, security=SecurityPolicy(startup_check="refuse"))
    with no_logging_setup(monkeypatch), pytest.raises(InsecureSettingsError, match="docs_public"):
        asyncio.run(app._run_startup())
    err = capsys.readouterr().err
    assert "warning: [no_allowed_hosts]" in err and "docs_public" not in err
