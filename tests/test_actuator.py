import asyncio
import logging
import os

import pytest

from cheema import Cheema, HTTPError, PrometheusMiddleware, RedirectResponse, Request
from cheema.actuator import MASK, mask_value, process_metrics, thread_dump
from cheema.testing import TestClient

ADMIN = {"x-admin": "yes"}


def admin_only(req: Request):
    return req.headers.get("x-admin") == "yes"


class FakeDB:
    kind = "fake"

    def __init__(self, ok=True):
        self.ok = ok
        self.name = "main"

    async def connect(self):
        return None

    async def close(self):
        return None

    async def acquire(self):  # pragma: no cover - not used here
        return None

    async def ping(self):
        if not self.ok:
            raise ConnectionError("down")
        return True

    def info(self):
        return {"backend": "fake"}


@pytest.fixture(autouse=True)
def _restore_logger_levels():
    names = ["cheema", "cheema.access", "actuator.test"]
    saved = {n: logging.getLogger(n).level for n in names}
    root = logging.getLogger().level
    yield
    for n, level in saved.items():
        logging.getLogger(n).setLevel(level)
    logging.getLogger().setLevel(root)


def test_defaults_health_only_and_index():
    app = Cheema()
    app.add_actuator()
    with TestClient(app) as c:
        index = c.get("/actuator").json()["_links"]
        assert set(index) == {"self", "health", "health-liveness", "health-readiness"}
        r = c.get("/actuator/health")
        assert r.status_code == 200 and r.json() == {"status": "UP"}
        assert r.headers["cache-control"] == "no-store"
        assert c.get("/actuator/health/liveness").json() == {"status": "UP"}
        assert c.get("/actuator/health/readiness").json() == {"status": "UP"}
        assert c.get("/actuator/info").status_code == 404
        assert "/actuator/health" not in c.get("/openapi.json").text


def test_setup_errors():
    app = Cheema()
    with pytest.raises(ValueError, match="need auth"):
        app.add_actuator(include=["health", "metrics"])
    with pytest.raises(ValueError, match="can't be public"):
        app.add_actuator(include=["loggers"], public=["loggers"])
    with pytest.raises(ValueError, match="unknown actuator endpoint"):
        app.add_actuator(include=["beans"])
    with pytest.raises(ValueError, match="start with /"):
        app.add_actuator("actuator")
    with pytest.raises(ValueError, match="show_details"):
        app.add_actuator(show_details="sometimes")
    # metrics can be opened to everyone on purpose
    app.add_actuator("/ops", include=["health", "metrics"], public=["health", "metrics"])
    with TestClient(app) as c:
        assert c.get("/ops/metrics").status_code == 200


def test_health_details_when_authorized_and_checks():
    app = Cheema()
    app.add_database(FakeDB(ok=True))
    app.add_actuator(include=["health"], auth=admin_only, health_checks={"cache": lambda: True, "queue": lambda: {"ok": True, "depth": 3}})
    with TestClient(app) as c:
        assert c.get("/actuator/health").json() == {"status": "UP"}
        body = c.get("/actuator/health", headers=ADMIN).json()
        comps = body["components"]
        assert comps["db"]["components"]["main"]["status"] == "UP"
        assert comps["cache"] == {"status": "UP"}
        assert comps["queue"]["details"]["depth"] == 3
        assert comps["diskSpace"]["status"] == "UP"
        assert comps["ping"] == {"status": "UP"}


def test_health_down_and_out_of_service():
    async def boom():
        raise RuntimeError("nope")

    app = Cheema()
    app.add_database(FakeDB(ok=False))
    app.add_actuator(show_details="always", health_checks={"boom": boom, "flag": lambda: False})
    with TestClient(app) as c:
        r = c.get("/actuator/health")
        assert r.status_code == 503
        body = r.json()
        assert body["status"] == "DOWN"
        assert body["components"]["db"]["status"] == "DOWN"
        assert body["components"]["boom"] == {"status": "DOWN", "details": {"error": "RuntimeError"}}
        assert body["components"]["flag"] == {"status": "DOWN"}
        # liveness ignores databases
        assert c.get("/actuator/health/liveness").status_code == 200
        assert c.get("/actuator/health/readiness").status_code == 503


def test_availability_states():
    app = Cheema()
    app.add_actuator(show_details="never")
    with TestClient(app) as c:
        app.set_availability(readiness="refusing_traffic")
        r = c.get("/actuator/health/readiness")
        assert r.status_code == 503 and r.json() == {"status": "OUT_OF_SERVICE"}
        assert c.get("/actuator/health").json() == {"status": "OUT_OF_SERVICE"}
        app.set_availability(readiness="ACCEPTING_TRAFFIC", liveness="BROKEN")
        assert c.get("/actuator/health/liveness").status_code == 503
        assert c.get("/actuator/health").json() == {"status": "DOWN"}
        app.set_availability(liveness="CORRECT")
        assert app.availability == {"liveness": "CORRECT", "readiness": "ACCEPTING_TRAFFIC"}
    with pytest.raises(ValueError):
        app.set_availability(liveness="fine")
    with pytest.raises(ValueError):
        app.set_availability(readiness="open")


def test_readiness_refuses_traffic_at_shutdown():
    app = Cheema()
    seen = {}

    @app.on_event("shutdown")
    def _shutdown():
        seen["readiness"] = app.availability["readiness"]

    with TestClient(app):
        assert app.availability["readiness"] == "ACCEPTING_TRAFFIC"
    assert seen["readiness"] == "REFUSING_TRAFFIC"


def test_auth_gate_variants():
    def gate(req: Request):
        mode = req.headers.get("x-mode")
        if mode == "raise":
            raise HTTPError(403, "Forbidden")
        if mode == "redirect":
            return RedirectResponse("/login")
        return mode == "ok"

    app = Cheema()
    app.add_actuator(include=["health", "env"], auth=gate)
    with TestClient(app) as c:
        assert c.get("/actuator/env").status_code == 401
        assert c.get("/actuator/env", headers={"x-mode": "raise"}).status_code == 403
        r = c.get("/actuator/env", headers={"x-mode": "redirect"})
        assert r.status_code in (302, 307) and r.headers["location"] == "/login"
        assert c.get("/actuator/env", headers={"x-mode": "ok"}).status_code == 200
        # a refused gate hides health details instead of failing health
        assert c.get("/actuator/health", headers={"x-mode": "raise"}).json() == {"status": "UP"}
        assert c.get("/actuator/health", headers={"x-mode": "redirect"}).json() == {"status": "UP"}
        assert "components" in c.get("/actuator/health", headers={"x-mode": "ok"}).json()


def test_info_merges_dict_and_async_callable():
    app = Cheema(title="shop", version="2.0")
    app.add_actuator(include=["health", "info"], info={"app": {"team": "payments"}, "build": {"commit": "abc123"}})
    other = Cheema()

    async def info():
        return {"git": {"branch": "main"}}

    other.add_actuator(include=["info"], public=["info"], info=info)
    with TestClient(app) as c:
        body = c.get("/actuator/info").json()
        assert body["app"] == {"title": "shop", "version": "2.0", "team": "payments"}
        assert body["build"] == {"commit": "abc123"}
        assert body["python"]["version"]
        assert body["cheema"]["version"]
    with TestClient(other) as c:
        assert c.get("/actuator/info").json()["git"] == {"branch": "main"}


def test_metrics_and_prometheus():
    app = Cheema()
    app.use_asgi(PrometheusMiddleware())
    app.add_database(FakeDB())

    @app.get("/hi")
    async def hi():
        return {"ok": True}

    app.add_actuator(include=["metrics", "prometheus"], auth=admin_only)
    with TestClient(app) as c:
        c.get("/hi")
        c.get("/hi")
        m = c.get("/actuator/metrics", headers=ADMIN).json()
        assert m["process"]["pid"] == os.getpid()
        assert m["process"]["cpu_user_seconds"] >= 0
        assert m["http"]["requests_by_status"]["200"] >= 2
        assert m["http"]["routes"]["GET /hi"]["count"] == 2
        assert m["databases"]["main"] == {"backend": "fake"}
        text = c.get("/actuator/prometheus", headers=ADMIN)
        assert text.headers["content-type"].startswith("text/plain")
        assert 'cheema_requests_total{method="GET",route="/hi",status="200"' in text.text
        assert "process_cpu_seconds_total" in text.text
        assert "cheema_inflight_requests" in text.text


def test_metrics_without_prometheus_middleware():
    app = Cheema()
    app.add_actuator(include=["metrics", "prometheus"], auth=admin_only)
    with TestClient(app) as c:
        m = c.get("/actuator/metrics", headers=ADMIN).json()
        assert "requests_total" not in m["http"]
        assert "process_threads" in c.get("/actuator/prometheus", headers=ADMIN).text


def test_loggers_view_and_change():
    logging.getLogger("actuator.test")
    app = Cheema()
    app.add_actuator(include=["loggers"], auth=admin_only)
    with TestClient(app) as c:
        assert c.get("/actuator/loggers").status_code == 401
        body = c.get("/actuator/loggers", headers=ADMIN).json()
        assert "ROOT" in body["loggers"] and "actuator.test" in body["loggers"]
        assert body["levels"][0] == "CRITICAL"
        r = c.post("/actuator/loggers/actuator.test", json={"configuredLevel": "warn"}, headers=ADMIN)
        assert r.status_code == 204
        assert logging.getLogger("actuator.test").level == logging.WARNING
        assert c.get("/actuator/loggers/actuator.test", headers=ADMIN).json() == {"configuredLevel": "WARNING", "effectiveLevel": "WARNING"}
        assert c.post("/actuator/loggers/actuator.test", json={"configuredLevel": None}, headers=ADMIN).status_code == 204
        assert logging.getLogger("actuator.test").level == logging.NOTSET
        assert c.post("/actuator/loggers/actuator.test", json={"configuredLevel": "LOUD"}, headers=ADMIN).status_code == 400
        assert c.post("/actuator/loggers/actuator.test", json={"configuredLevel": 10}, headers=ADMIN).status_code == 400
        assert c.post("/actuator/loggers/actuator.test", json={"level": "DEBUG"}, headers=ADMIN).status_code == 400
        assert c.post("/actuator/loggers/actuator.test", headers=ADMIN).status_code == 400
        assert c.post("/actuator/loggers/actuator.test", json={"configuredLevel": "DEBUG"}).status_code == 401
        assert c.post("/actuator/loggers/ROOT", json={"configuredLevel": "ERROR"}, headers=ADMIN).status_code == 204
        assert logging.getLogger().level == logging.ERROR
        assert c.get("/actuator/loggers/root", headers=ADMIN).json()["configuredLevel"] == "ERROR"
        assert c.post("/actuator/loggers/ROOT", json={"configuredLevel": None}, headers=ADMIN).status_code == 400
        assert c.get("/actuator/loggers/no.such.logger", headers=ADMIN).status_code == 404
        assert c.post("/actuator/loggers/no.such.logger", json={"configuredLevel": "DEBUG"}, headers=ADMIN).status_code == 404
        assert "no.such.logger" not in logging.Logger.manager.loggerDict


def test_env_masks_secrets(monkeypatch):
    monkeypatch.setenv("SHOP_DB_PASSWORD", "hunter2")
    monkeypatch.setenv("SHOP_DATABASE_URL", "postgresql://app:s3cret@db:5432/shop")
    monkeypatch.setenv("SHOP_REGION", "eu-west-1")
    monkeypatch.setenv("SHOP_INTERNAL_HOST", "10.0.0.5")
    monkeypatch.setenv("CHEEMA_PROFILE", "prod, eu")
    # A prod profile turns production mode on, which refuses public API docs.
    app = Cheema(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_actuator(include=["env"], auth=admin_only, env_mask=["internal"])
    with TestClient(app) as c:
        body = c.get("/actuator/env", headers=ADMIN).json()
        env = body["environment"]
        assert env["SHOP_DB_PASSWORD"] == MASK
        assert env["SHOP_DATABASE_URL"] == f"postgresql://app:{MASK}@db:5432/shop"
        assert env["SHOP_REGION"] == "eu-west-1"
        assert env["SHOP_INTERNAL_HOST"] == MASK
        assert body["activeProfiles"] == ["prod", "eu"]


def test_mask_value_edges():
    assert mask_value("API_KEY", "") == ""
    assert mask_value("NAME", "x") == "x"
    assert mask_value("URL", "https://example.com/a@b") == "https://example.com/a@b"
    assert mask_value("URL", "redis://:pw@cache:6379/0") == f"redis://:{MASK}@cache:6379/0"


def test_threaddump_mappings_startup_status(tmp_path):
    sub = Cheema()
    app = Cheema()
    app.mount("/sub", sub, name="sub")
    app.mount_static("/static", str(tmp_path))

    @app.get("/items/{item_id}", tags=["items"])
    async def get_item(item_id: int):
        return {"id": item_id}

    @app.on_event("startup")
    async def _warm():
        await asyncio.sleep(0)

    app.add_actuator(include=["threaddump", "mappings", "startup", "status"], auth=admin_only)
    with TestClient(app) as c:
        dump = c.get("/actuator/threaddump", headers=ADMIN).json()
        assert any(t["name"] == "MainThread" for t in dump["threads"])
        assert all(isinstance(t["stack"], list) for t in dump["threads"])
        assert dump["tasks"], "the request's own task is listed"
        maps = c.get("/actuator/mappings", headers=ADMIN).json()
        route = next(r for r in maps["routes"] if r["path"] == "/items/{item_id}")
        assert route["handler"].endswith("get_item") and route["tags"] == ["items"]
        assert maps["mounts"] == [{"prefix": "/sub", "app": "Cheema"}]
        assert maps["static"][0]["prefix"] == "/static"
        startup = c.get("/actuator/startup", headers=ADMIN).json()
        assert [s["step"] for s in startup["steps"]] == ["settings", "state_resources", "lifespan", "startup_handlers", "mounts", "job_workers"]
        assert startup["startup_seconds"] >= 0 and startup["ready_at"] >= startup["started_at"]
        status = c.get("/actuator/status", headers=ADMIN).json()
        assert status["route_count"] >= 1


def test_startup_info_before_start():
    app = Cheema()
    assert app.startup_info == {"started_at": None, "ready_at": None, "startup_seconds": None, "steps": []}


def test_helpers_run_outside_a_loop():
    assert process_metrics()["pid"] == os.getpid()
    assert thread_dump()["tasks"] == []


async def _http(port, raw):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(raw)
    await writer.drain()
    data = await reader.read()
    writer.close()
    return data.decode("latin-1")


def _run_lifespan(app, body):
    async def main():
        queue: asyncio.Queue = asyncio.Queue()
        sent: list = []

        async def receive():
            return await queue.get()

        async def send(msg):
            sent.append(msg)

        await queue.put({"type": "lifespan.startup"})
        task = asyncio.create_task(app({"type": "lifespan"}, receive, send))
        while not sent:
            await asyncio.sleep(0.01)
        assert sent[0]["type"] == "lifespan.startup.complete"
        try:
            await body()
        finally:
            await queue.put({"type": "lifespan.shutdown"})
            await task

    asyncio.run(main())


def test_separate_port():
    app = Cheema()

    @app.get("/hi")
    async def hi():
        return {"ok": True}

    act = app.add_actuator(include=["health", "loggers"], auth=lambda r: r.headers.get("authorization") == "Bearer t", port=0)

    async def body():
        port = act.port
        assert port
        out = await _http(port, b"GET /actuator/health HTTP/1.1\r\nhost: x\r\n\r\n")
        assert out.startswith("HTTP/1.1 200 OK") and out.endswith('{"status":"UP"}')
        assert "connection: close" in out
        out = await _http(port, b"HEAD /actuator/health HTTP/1.1\r\nhost: x\r\n\r\n")
        assert out.startswith("HTTP/1.1 ") and "UP" not in out
        assert (await _http(port, b"GET /actuator/loggers HTTP/1.1\r\n\r\n")).startswith("HTTP/1.1 401")
        payload = b'{"configuredLevel":"DEBUG"}'
        out = await _http(port, b"POST /actuator/loggers/actuator.test HTTP/1.1\r\nauthorization: Bearer t\r\ncontent-type: application/json\r\ncontent-length: %d\r\n\r\n" % len(payload) + payload)
        assert out.startswith("HTTP/1.1 204")
        assert logging.getLogger("actuator.test").level == logging.DEBUG
        assert (await _http(port, b"GET /hi HTTP/1.1\r\n\r\n")).startswith("HTTP/1.1 404")
        assert (await _http(port, b"GET /actuator/health?x=1 HTTP/1.1\r\ntransfer-encoding: chunked\r\n\r\n")).startswith("HTTP/1.1 411")
        assert (await _http(port, b"GET /actuator/health HTTP/1.1\r\ncontent-length: 2000000\r\n\r\n")).startswith("HTTP/1.1 413")
        assert (await _http(port, b"GET /actuator/health HTTP/1.1\r\ncontent-length: x\r\n\r\n")).startswith("HTTP/1.1 400")
        assert (await _http(port, b"NONSENSE\r\n\r\n")).startswith("HTTP/1.1 400")
        assert (await _http(port, b"GET / HTTP/1.1\r\nbroken header\r\n\r\n")).startswith("HTTP/1.1 400")
        many = b"".join(b"x-h%d: v\r\n" % i for i in range(101))
        assert (await _http(port, b"GET / HTTP/1.1\r\n" + many + b"\r\n")).startswith("HTTP/1.1 431")

    _run_lifespan(app, body)
    assert act._server is None
    with TestClient(app) as c:
        assert c.get("/actuator/health").status_code == 404
        assert c.get("/hi").status_code == 200


def test_separate_port_in_use_is_logged(caplog):
    import socket

    holder = socket.socket()
    holder.bind(("127.0.0.1", 0))
    holder.listen()
    port = holder.getsockname()[1]
    try:
        app = Cheema()
        act = app.add_actuator(port=port)

        async def body():
            assert act.port is None

        with caplog.at_level(logging.WARNING, logger="cheema"):
            _run_lifespan(app, body)
        assert any("actuator port not opened" in r.getMessage() for r in caplog.records)
    finally:
        holder.close()
