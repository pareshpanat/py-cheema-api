import asyncio
import sqlite3
import threading
import time
import urllib.error
import urllib.request

from cheema import Cheema
from cheema.testing import TestClient

# -- health checks ------------------------------------------------------------------------------


def _checked(checks, timeout=0.15):
    app = Cheema()
    app.add_actuator(health_checks=checks, health_timeout=timeout, show_details="always")
    app.add_readiness_route("/ready", extra_checks=checks, timeout=timeout)
    return app


def test_a_blocking_check_times_out_and_holds_nothing_up():
    release, calls = threading.Event(), []

    def slow():
        calls.append(threading.current_thread())
        release.wait(5)
        return True

    app = _checked({"slow": slow, "fine": lambda: True}, timeout=0.5)  # about 50 ticks, so a busy machine still gets 5

    async def scenario():
        async def call(path):
            out = []

            async def send(message):
                out.append(message)

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            await app({"type": "http", "method": "GET", "path": path, "headers": [], "query_string": b""}, receive, send)
            return out[0]["status"]

        ticks = 0

        async def tick():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        ticking = asyncio.ensure_future(tick())
        statuses = await asyncio.gather(*(call("/actuator/health/readiness") for _ in range(5)))
        ticking.cancel()
        assert statuses == [503] * 5 and ticks >= 5
        assert len(calls) == 1  # the others waited for the same run
        release.set()
        await asyncio.sleep(0.05)
        assert await call("/actuator/health/readiness") == 200

    asyncio.run(scenario())
    assert calls[0] is not threading.main_thread()


def test_checks_run_side_by_side_and_keep_their_order():
    async def wait():
        await asyncio.sleep(0.1)

    app = _checked({"b": wait, "a": lambda: time.sleep(0.1), "c": wait}, timeout=2.0)
    with TestClient(app) as client:
        began = time.perf_counter()
        body = client.get("/actuator/health/readiness").json()
        assert time.perf_counter() - began < 0.28
        assert list(body["components"]) == ["readinessState", "b", "a", "c"]
        assert list(client.get("/ready").json()["checks"]) == ["b", "a", "c"]


def test_both_routes_read_a_result_the_same_way():
    def boom():
        raise ValueError("secret detail")

    async def pinged():
        return "pong"

    checks = {
        "none": lambda: None, "no": lambda: False, "ok_false": lambda: {"ok": False}, "down": lambda: {"status": "DOWN"},
        "ok": lambda: {"ok": True, "n": 1}, "boom": boom, "later": lambda: pinged(), "zero": lambda: 0,
    }
    up = {"none", "ok", "later", "zero"}
    with TestClient(_checked(checks)) as client:
        for _ in range(2):  # a check that returns a coroutine is asked directly from the second time
            ready = client.get("/ready").json()
            assert {n for n, c in ready["checks"].items() if c["ok"]} == up
            health = client.get("/actuator/health/readiness").json()["components"]
            assert {n for n, c in health.items() if c["status"] == "UP"} == up | {"readinessState"}
    assert health["boom"] == {"status": "DOWN", "details": {"error": "ValueError"}}
    assert health["ok"] == {"status": "UP", "details": {"ok": True, "n": 1}}
    assert health["none"] == {"status": "UP"}


def test_checks_that_need_the_servers_thread_still_work():
    made = {}

    def sqlite_ok():
        return made["db"].execute("select 1").fetchone() == (1,)

    def loop_ok():
        return asyncio.get_running_loop().is_running()

    app = _checked({"db": sqlite_ok, "loop": loop_ok})

    @app.on_event("startup")
    async def connect():
        made["db"] = sqlite3.connect(":memory:")

    with TestClient(app) as client:
        assert client.get("/ready").status_code == 200
        assert client.get("/actuator/health").status_code == 200


def test_a_check_that_exits_is_down():
    with TestClient(_checked({"exit": lambda: exit(3), "stop": lambda: next(iter(()))})) as client:
        assert {c["ok"] for c in client.get("/ready").json()["checks"].values()} == {False}


# -- admin port ---------------------------------------------------------------------------------


def _get(port, path, headers=None):
    try:
        with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers or {}), timeout=5) as reply:
            return reply.status
    except urllib.error.HTTPError as exc:
        return exc.code


def test_a_gate_on_the_admin_port_sees_the_main_app():
    seen = []

    def gate(req):
        seen.append(req.app)
        return req.headers.get("x-token") == req.app.state.ops_token

    app = Cheema()
    app.add_state_resource("ops_token", lambda app: "t")
    actuator = app.add_actuator(include=["health", "env"], auth=gate, port=0)

    async def scenario():
        await app._run_startup()
        try:
            assert await asyncio.to_thread(_get, actuator.port, "/actuator/env", {"x-token": "t"}) == 200
            assert await asyncio.to_thread(_get, actuator.port, "/actuator/env") == 401
            assert await asyncio.to_thread(_get, actuator.port, "/actuator/health") == 200
        finally:
            await app._run_shutdown()

    asyncio.run(scenario())
    assert seen and all(a is app for a in seen)


def test_admin_port_refuses_traffic_once_the_server_is_told_to_stop():
    app = Cheema()
    actuator = app.add_actuator(port=0)

    async def scenario():
        from cheema import response

        await app._run_startup()
        try:
            await asyncio.sleep(0)
            assert await asyncio.to_thread(_get, actuator.port, "/actuator/health/readiness") == 200
            response._tell_streams()  # what the signal handler calls
            await asyncio.sleep(0.05)
            assert await asyncio.to_thread(_get, actuator.port, "/actuator/health/readiness") == 503
            assert await asyncio.to_thread(_get, actuator.port, "/actuator/health/liveness") == 200
        finally:
            await app._run_shutdown()
        assert actuator._stop_watch is None

    asyncio.run(scenario())
