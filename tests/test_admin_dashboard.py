import base64
import hashlib
import importlib.util
import re
from pathlib import Path

import pytest

from cheema import Cheema
from cheema.observability import PrometheusMiddleware
from cheema.testing import TestClient

TOKEN = {"authorization": "Bearer t"}


def ops(req):
    return req.headers.get("authorization") == "Bearer t"


def make(**kwargs):
    app = Cheema(title="shop", version="2.3.0")
    app.use_asgi(PrometheusMiddleware())

    @app.get("/hello")
    async def hello():
        return {"hi": 1}

    @app.get("/other")
    async def other():
        return {"other": 1}

    kwargs.setdefault("include", ["health", "loggers", "admin"])
    kwargs.setdefault("auth", ops)
    actuator = app.add_actuator(**kwargs)
    return app, actuator


def test_admin_needs_auth_and_is_never_public():
    app = Cheema()
    with pytest.raises(ValueError, match="need auth"):
        app.add_actuator(include=["admin"])
    with pytest.raises(ValueError, match="can't be public"):
        app.add_actuator(include=["admin"], public=["admin"], auth=ops)
    with pytest.raises(ValueError, match="at least 1 second"):
        app.add_actuator(include=["admin"], auth=ops, admin_refresh=0.5)


def test_page_is_a_fixed_shell_with_a_strict_policy():
    app, _ = make()
    with TestClient(app) as c:
        r = c.get("/actuator/admin")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/html")
        assert r.headers["x-frame-options"] == "DENY"
        assert r.headers["x-content-type-options"] == "nosniff"
        html = r.text
        # nothing about the app is in the page itself
        assert "shop" not in html and "2.3.0" not in html
        csp = r.headers["content-security-policy"]
        assert "default-src 'none'" in csp and "connect-src 'self'" in csp and "unsafe-inline" not in csp
        for tag in ("style", "script"):
            body = re.search(rf"<{tag}>(.*?)</{tag}>", html, re.S).group(1)
            digest = base64.b64encode(hashlib.sha256(body.encode()).digest()).decode()
            assert f"'sha256-{digest}'" in csp
        assert c.get("/actuator/admin", headers={"if-none-match": r.headers["etag"]}).status_code == 304
        assert c.get("/actuator/admin", headers={"if-none-match": '"other"'}).status_code == 200


def test_summary_needs_auth_and_reports_the_app():
    app, actuator = make(admin_refresh=2)
    with TestClient(app) as c:
        for _ in range(3):
            c.get("/hello")
        c.get("/other")
        assert c.get("/actuator/admin/data").status_code == 401
        r = c.get("/actuator/admin/data", headers=TOKEN)
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        data = r.json()
    assert data["app"]["title"] == "shop" and data["app"]["version"] == "2.3.0"
    assert data["refresh_seconds"] == 2.0
    assert data["endpoints"] == ["health", "loggers", "admin"]
    assert data["status"] == "UP"
    assert set(data["components"]) >= {"livenessState", "readinessState", "diskSpace", "ping"}
    assert data["process"]["threads"] >= 1
    assert data["http"]["requests_total"] >= 5
    assert data["http"]["routes"][0] == {"route": "GET /hello", "count": 3, "mean_seconds": data["http"]["routes"][0]["mean_seconds"]}
    assert data["availability"] == {"liveness": "CORRECT", "readiness": "ACCEPTING_TRAFFIC"}


def test_busiest_routes_are_capped_at_ten():
    app = Cheema()
    app.use_asgi(PrometheusMiddleware())
    for n in range(15):
        async def handler(n: int = n):
            return {"n": n}

        app.get(f"/r{n}", name=f"r{n}")(handler)
    app.add_actuator(include=["admin"], auth=ops)
    with TestClient(app) as c:
        for n in range(15):
            for _ in range(n + 1):
                c.get(f"/r{n}")
        routes = c.get("/actuator/admin/data", headers=TOKEN).json()["http"]["routes"]
    assert len(routes) == 10
    assert routes[0]["route"] == "GET /r14" and routes[0]["count"] == 15


def test_one_summary_serves_every_viewer_for_a_second(monkeypatch):
    import cheema.actuator as mod

    clock = [1000.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock[0])
    calls = []

    def check():
        calls.append(1)
        return True

    app, actuator = make(health_checks={"custom": check}, admin_health_ttl=10)
    with TestClient(app) as c:
        first = c.get("/actuator/admin/data", headers=TOKEN).content
        assert c.get("/actuator/admin/data", headers=TOKEN).content == first
        assert len(calls) == 1
        clock[0] += 1.5  # the summary is rebuilt, the health checks are still cached
        second = c.get("/actuator/admin/data", headers=TOKEN).content
        assert second != first and len(calls) == 1
        clock[0] += 10  # now the health checks run again
        c.get("/actuator/admin/data", headers=TOKEN)
        assert len(calls) == 2
    assert actuator._admin_cache is not None and actuator._health_cache is not None


def test_health_failure_shows_in_the_summary():
    app, _ = make(health_checks={"payments": lambda: False}, admin_health_ttl=0)
    with TestClient(app) as c:
        data = c.get("/actuator/admin/data", headers=TOKEN).json()
    assert data["status"] == "DOWN" and data["components"]["payments"] == "DOWN"


def test_nothing_runs_when_nobody_is_watching():
    plain = Cheema()
    with_admin, _ = make()
    assert len(with_admin._startup_handlers) == len(plain._startup_handlers)
    assert len(with_admin.middleware._asgi_mws) == 1  # only the PrometheusMiddleware added in make()


def test_admin_on_the_separate_port():
    app, actuator = make(port=0)
    with TestClient(app) as c:
        assert actuator.port
        assert c.get("/actuator/admin").status_code == 404  # not on the app's own port
    assert actuator._server is None


def test_star_includes_the_dashboard():
    app = Cheema()
    actuator = app.add_actuator(include="*", auth=ops)
    assert "admin" in actuator.include


def test_benchmark_gate_passes():
    path = Path(__file__).resolve().parents[1] / "benchmarks" / "bench_admin.py"
    spec = importlib.util.spec_from_file_location("bench_admin", path)
    bench = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bench)
    report = bench.run(refreshes=100)
    assert report["closed"]["closed_extra_threads"] == 0
    assert report["closed"]["closed_extra_tasks"] == 0
    assert report["open"]["page_kib"] <= bench.LIMITS["page_kib"]
    assert report["open"]["summary_kib"] <= bench.LIMITS["summary_kib"]
