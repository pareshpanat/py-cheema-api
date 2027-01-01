"""Running an app: several workers, shutdown, clients that leave, load, logs, metrics, health and the cheema commands."""
from __future__ import annotations

import http.client
import json
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from tools.release_check.common import (
    Reply,
    Server,
    WebSocketClient,
    cheema,
    environment,
    free_port,
    need,
    open_stream,
    read_until,
    request,
    start_server,
    stop,
    wait_until,
    write_app,
)


def raw(server: Server, data: bytes) -> bytes:
    """Send bytes as they are and read until the server closes the connection."""
    with socket.create_connection(("127.0.0.1", server.port), timeout=10) as sock:
        sock.sendall(data)
        got = b""
        while part := sock.recv(65536):
            got += part
        return got


# -- addresses ------------------------------------------------------------------------------------


def check_root_path() -> None:
    """Behind a proxy that serves the app under /api, every route, page, mount and redirect works"""
    source = """
    from cheema import Cheema, Request

    app, child = Cheema(access_log=True, log_format="json"), Cheema()

    @app.get("/orders/{n}")
    async def order(n: int, request: Request):
        return {"n": n, "url": request.url_path_for("order", n=5)}

    @child.get("/here")
    async def here():
        return {"child": True}

    app.mount("/shop", child)
    """
    with start_server(source, command="cheema", root_path="/api") as server:
        assert server.request("/orders/7").json() == {"n": 7, "url": "/api/orders/5"}
        for path in ("/docs", "/redoc", "/shop/here", "/shop/docs"):
            assert server.request(path).status == 200, path
        document = server.request("/openapi.json")
        assert document.status == 200 and "/orders/{n}" in document.json()["paths"]
        assert "/api/openapi.json" in server.request("/docs").text
        moved = server.request("/shop/here/")
        assert moved.status in (307, 308) and moved.headers["location"] == "/api/shop/here", moved.headers
        wait_until(lambda: "/api/orders/7" in server.output, 3, "the access line")
        assert "/api/api/" not in server.output


def check_gates_of_built_in_pages() -> None:
    """The docs, status, actuator and mounted pages keep strangers out with every kind of gate, and let users in"""
    source = """
    from cheema import Cheema, Depends, HTTPError, RedirectResponse, Request

    async def user(request: Request):
        if request.headers.get("x-key") != "right":
            raise HTTPError(401, "who are you?")
        return {"name": "ann"}

    async def dependency(request: Request, me=Depends(user)):
        if not me:
            raise HTTPError(403, "no")

    async def with_cleanup(me=Depends(user)):
        yield me

    async def redirects(request: Request):
        return True if request.headers.get("x-key") == "right" else RedirectResponse("/login", status=303)

    app = Cheema(docs_url=None, redoc_url=None, openapi_url=None)
    for name, gate in {"dependency": dependency, "yield": with_cleanup, "redirect": redirects}.items():
        part, child = Cheema(docs_auth=gate), Cheema()
        part.add_status_route("/status", auth=gate)
        part.add_actuator(include=["health", "env"], auth=gate)

        @child.get("/x")
        async def x():
            return "inside"

        part.mount("/child", child, auth=gate)
        app.mount("/" + name, part)
    """
    with start_server(source) as server:
        for name in ("dependency", "yield", "redirect"):
            for page in ("/docs", "/redoc", "/openapi.json", "/status", "/actuator/env", "/child/x"):
                refused = server.request(f"/{name}{page}").status
                allowed = server.request(f"/{name}{page}", headers={"x-key": "right"}).status
                assert refused in (401, 303) and allowed == 200, f"/{name}{page}: {refused} without a key, {allowed} with it"
            assert server.request(f"/{name}/actuator/health").status == 200


# -- health, shutdown and clients that leave ------------------------------------------------------


def check_health_that_blocks() -> None:
    """A health check that blocks is DOWN after its time limit and holds up no other request"""
    source = """
    import time
    from cheema import Cheema

    def slow():
        time.sleep(3)
        return True

    app = Cheema()
    app.add_actuator(health_checks={"slow": slow}, health_timeout=0.4)
    app.add_readiness_route("/ready", extra_checks={"queue": lambda: {"ok": False}}, timeout=0.4)

    @app.get("/ping")
    async def ping():
        return 1
    """
    with start_server(source) as server:
        replies: list[int] = []
        thread = threading.Thread(target=lambda: replies.append(server.request("/actuator/health").status))
        thread.start()
        time.sleep(0.1)
        started = time.monotonic()
        assert server.request("/ping").status == 200
        waited = time.monotonic() - started
        thread.join()
        assert waited < 0.3 and replies == [503], f"another request waited {waited:.1f} s, health said {replies}"
        assert server.request("/actuator/health/liveness").status == 200
        assert server.request("/ready").status == 503


def check_shutdown() -> None:
    """A server told to stop says so on the admin port, finishes what runs, ends quiet streams and exits soon"""
    admin = free_port()
    source = f"""
    import asyncio
    from cheema import Cheema, Depends, EventSourceResponse, NDJSONResponse

    app = Cheema(dependency_cleanup=True, shutdown_drain_timeout=10)
    app.add_actuator(port={admin})

    async def broken():
        yield 1
        raise RuntimeError("cleanup failed")

    @app.exception_handler(KeyError)
    async def on_key_error(request, exc):
        raise RuntimeError("the handler failed")

    @app.get("/key")
    async def key():
        raise KeyError("x")

    @app.get("/rows", dependencies=[Depends(broken)])
    async def rows():
        return NDJSONResponse(iter([{{"a": 1}}]))

    @app.get("/slow")
    async def slow():
        await asyncio.sleep(1)
        return "done"

    @app.get("/events")
    async def events():
        async def quiet():
            yield {{"data": "hello"}}
            await asyncio.sleep(3600)
        return EventSourceResponse(quiet(), ping_interval=0.5)

    @app.on_event("shutdown")
    async def stopped():
        print("shutdown ran", flush=True)
    """
    readiness = f"http://127.0.0.1:{admin}/actuator/health/readiness"
    with start_server(source, command="cheema") as server:
        for path in ("/key", "/rows"):  # requests that fail late must not count as running for ever
            try:
                server.request(path)
            except http.client.HTTPException:
                pass
        assert request(readiness).status == 200
        quiet = open_stream(server.url + "/events")
        read_until(quiet, b"hello")
        replies: list[Reply] = []
        running = threading.Thread(target=lambda: replies.append(server.request("/slow")))
        running.start()
        time.sleep(0.2)
        started = time.monotonic()
        server.process.terminate()
        wait_until(lambda: request(readiness).status == 503, 0.7, "the admin port to refuse traffic")
        assert server.process.wait(8) is not None
        took = time.monotonic() - started
        running.join()
        quiet.close()
        assert replies and replies[0].text == "done", replies
        assert took < 5, f"it took {took:.1f} s to stop"
        assert "shutdown ran" in server.output


def check_streams_with_clients_leaving() -> None:
    """Streams whose clients leave are stopped, cleaned up and give back their slots"""
    source = """
    import asyncio
    from cheema import BulkheadFullError, Cheema, Depends, StreamingResponse, bulkhead

    app = Cheema(stop_streams_on_disconnect=True, max_concurrency=20, dependency_cleanup=True)
    state = {"open": 0, "closed": 0, "left": 0}

    async def resource():
        state["open"] += 1
        try:
            yield 1
        finally:
            state["closed"] += 1

    @bulkhead(4, name="export")
    async def numbers():
        try:
            while True:
                yield b"x" * 1000
                await asyncio.sleep(0.01)
        finally:
            state["left"] += 1

    @app.get("/stream", dependencies=[Depends(resource)])
    async def stream():
        return StreamingResponse(numbers())

    @app.get("/state")
    async def get_state():
        return {**state, "bulkhead": numbers.bulkhead.active, "running": app._inflight_http}
    """
    with start_server(source) as server:
        for turn in range(1, 6):
            socks = [open_stream(server.url + "/stream") for _ in range(4)]
            for sock in socks:
                read_until(sock, b"xxx")
            assert server.request("/stream").status == 503, "a fifth stream got in"
            for sock in socks:
                sock.close()

            def ended() -> Any:
                state = server.request("/state").json()
                return state["left"] == 4 * turn and state["bulkhead"] == 0 and state["open"] == state["closed"] and state["running"] == 1 and state

            wait_until(ended, 5, "the streams to end")


def check_load() -> None:
    """Thousands of mixed requests at once give only right answers, and nothing is left behind"""
    source = """
    import asyncio
    from cheema import Cheema, Depends, HTTPError, Model, NDJSONResponse, Request

    class Order(Model):
        id: int
        tags: list[str] = []

    async def caller(request: Request):
        yield request.headers.get("x-caller", "")

    app = Cheema(dependency_cleanup=True, max_concurrency=50)

    @app.get("/items/{n}")
    async def item(n: int, who=Depends(caller)):
        await asyncio.sleep(0)
        return {"n": n, "who": who}

    @app.post("/orders")
    def order(body: Order, who=Depends(caller)):
        body.tags.append(who)
        return body

    @app.get("/rows/{n}")
    async def rows(n: int):
        return NDJSONResponse({"i": i} for i in range(n))

    @app.get("/broken/{n}")
    async def broken(n: int):
        raise HTTPError(418, str(n))

    @app.get("/running")
    async def running():
        return {"requests": app._inflight_http, "tasks": len(asyncio.all_tasks())}
    """
    with start_server(source, log_level="critical") as server:
        before = server.request("/running").json()
        wrong: list[Any] = []

        def client(name: str) -> None:
            connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=15)
            headers = {"x-caller": name, "content-type": "application/json"}

            def ask(method: str, path: str, body: Any, status: int, expected: Any) -> None:
                connection.request(method, path, body=body, headers=headers)
                reply = connection.getresponse()
                data = reply.read()
                got = data.count(b"\n") if "ndjson" in reply.headers["content-type"] else json.loads(data)
                if (reply.status, got) != (status, expected):
                    wrong.append((path, reply.status, got))

            for n in range(60):
                ask("GET", f"/items/{n}", None, 200, {"n": n, "who": name})
                ask("POST", "/orders", json.dumps({"id": n}), 200, {"id": n, "tags": [name]})
                ask("GET", f"/rows/{n}", None, 200, n)
                ask("GET", f"/broken/{n}", None, 418, {"error": str(n), "detail": None})
            connection.close()

        threads = [threading.Thread(target=client, args=(f"client-{i}",)) for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not wrong, f"{len(wrong)} wrong answers: {wrong[:3]}"
        wait_until(lambda: server.request("/running").json()["tasks"] <= before["tasks"] + 1, 5, "the tasks to end")
        assert server.request("/running").json()["requests"] == 1


def check_requests_on_one_connection() -> None:
    """Requests sent together on one connection never see the user of the one before"""
    source = """
    from cheema import Cheema, Depends, Request, current_principal, require_roles

    def user(request: Request):
        name = request.headers.get("x-user")
        return {"sub": name, "roles": ["admin"]} if name else None

    app = Cheema()
    app.use_audit()

    @app.get("/admin", dependencies=[Depends(require_roles("admin", user=user))])
    async def admin():
        return {"user": current_principal()}

    @app.get("/open")
    async def anyone():
        return {"user": current_principal(), "audited": app.audit.record("page.view").actor}
    """
    with start_server(source) as server:
        both = raw(server, b"GET /admin HTTP/1.1\r\nhost: a\r\nx-user: alice\r\n\r\nGET /open HTTP/1.1\r\nhost: a\r\nconnection: close\r\n\r\n")
        first, second = both.split(b"HTTP/1.1 200")[1:]
        assert b"alice" in first and b"alice" not in second and b'"audited":null' in second, both


def check_websockets() -> None:
    """WebSocket routes get their dependencies, run background tasks, and log what goes wrong"""
    need("websockets")
    source = """
    from cheema import BackgroundTasks, Cheema, Depends, WebSocket, use_database
    from cheema.databases import SQLiteDatabase

    app = Cheema(log_format="json")
    app.add_database(SQLiteDatabase(":memory:"))
    app.state.greeting = "hello"
    done = []

    @app.websocket("/ok")
    async def ok(ws: WebSocket, tasks: BackgroundTasks, db=use_database(), greeting=app.state_dependency("greeting")):
        tasks.add_task(done.append, "task")
        await ws.accept()
        name = await ws.receive_text()
        rows = await db.fetch_all("SELECT 1 AS n")
        await ws.send_json({"text": f"{greeting} {name}", "n": rows[0]["n"]})

    @app.websocket("/broken")
    async def broken(ws: WebSocket):
        await ws.accept()
        raise LookupError("the handler failed")

    @app.get("/done")
    async def get_done():
        return done
    """
    with start_server(source) as server:
        with WebSocketClient(server.url + "/ok") as client:
            assert client.status == 101, server.output
            client.send("José")
            assert json.loads(client.receive()) == {"text": "hello José", "n": 1}
            assert client.receive() == 1000
        wait_until(lambda: server.request("/done").json() == ["task"], 3, "the background task")
        with WebSocketClient(server.url + "/broken") as client:
            assert client.receive() == 1011
        wait_until(lambda: "the handler failed" in server.output, 3, "the error in the log")


# -- logs and metrics -----------------------------------------------------------------------------


def check_logs() -> None:
    """Logs hold one valid JSON object a line, no secrets, and nothing that a client can add to or make disappear"""
    source = """
    import logging
    from cheema import Cheema, Model

    class Login(Model):
        name: str
        score: float = 0

    app = Cheema(log_format="json", redact_secrets=True)
    log = logging.getLogger("shop")

    @app.get("/boom")
    async def boom():
        raise RuntimeError("refused key sk_live_abcdefghijklmnop1234")

    @app.post("/login")
    async def login(body: Login):
        log.warning("failed login of %s", body.name, extra={"score": body.score, "url": "https://ann:hunter2secret@example.com/"})
        return 1
    """
    for log_format in ("json", "gelf", "gcp", "otel"):
        with start_server(source.replace('"json"', repr(log_format)), access_log=False) as server:
            server.request("/boom")
            reply = server.request("/login", "POST", body=b'{"name":"\\ud800bob","score":NaN}', headers={"content-type": "application/json"})
            assert reply.status == 200, reply
            server.request("/x%0AERROR%20made-up")
            wait_until(lambda: "made-up" in server.output, 3, "the last line")
            lines = server.output.splitlines()
            for line in lines:
                json.loads(line, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(f"{c} in {line[:200]}")))
            assert sum("failed login" in line for line in lines) == 1, "the line of a failed login is missing"
            assert "sk_live_" not in server.output and "hunter2secret" not in server.output
    # the server's own access log keeps working next to the filter
    with start_server("from cheema import Cheema\napp = Cheema(redact_secrets=True)") as server:
        server.request("/?password=hunter2secret")
        wait_until(lambda: server.output.count("GET /") >= 2, 3, "the access line")
        assert "hunter2secret" not in server.output + server.errors and "Logging error" not in server.errors, server.errors


METRIC_LINE = re.compile(r'[a-zA-Z_:][\w:]*(\{(\w+="([^"\\\n]|\\["\\n])*",?)*\})? [-+.\deE]+|[a-zA-Z_:][\w:]*(\{.*\})? (NaN|[+-]Inf)')


def check_metrics() -> None:
    """The metrics page stays valid and small whatever clients ask for, and counts requests that fail"""
    source = """
    import os
    from cheema import Cheema, PrometheusMiddleware, StreamingResponse

    app, child = Cheema(), Cheema()
    app.use_asgi(PrometheusMiddleware())
    os.makedirs("files", exist_ok=True)
    app.mount_static("/static", "files")

    @child.get("/users/{n}")
    async def user(n: int):
        return n

    app.mount("/api", child)

    @app.get("/export")
    async def export():
        async def rows():
            yield "a"
            raise RuntimeError("lost the database")
        return StreamingResponse(rows())
    """
    with start_server(source) as server:
        for path in ("/static/x%22%7D%201%0Amade_up%7Bx%3D%22", "/static/x%5C", "/api/users/1", "/api/users/2", *(f"/static/{n}" for n in range(40)), *(f"/nope/{n}" for n in range(40))):
            server.request(path)
        for n in range(40):
            raw(server, b"ODD%d / HTTP/1.1\r\nhost: a\r\nconnection: close\r\n\r\n" % n)
        try:
            server.request("/export")
        except http.client.HTTPException:
            pass
        page = server.request("/metrics").text
        lines = [line for line in page.splitlines() if line and not line.startswith("#")]
        bad = [line for line in lines if not METRIC_LINE.fullmatch(line)]
        assert not bad and not any(line.startswith("made_up") for line in lines), bad[:3]
        totals = [line for line in lines if line.startswith("cheema_requests_total")]
        assert len(totals) < 12, f"{len(totals)} series"
        for route in ('route="/api/users/{n}"', 'route="/static/{path}"', 'route="/export"'):
            assert any(route in line for line in totals), f"{route} is missing in {totals}"


def check_metrics_of_several_workers() -> None:
    """Metrics of several workers add up to the number of requests"""
    source = """
    import os
    from cheema import Cheema, PrometheusMiddleware

    app = Cheema()
    app.use_asgi(PrometheusMiddleware(multiprocess_dir="metrics"))

    @app.get("/pid")
    async def pid():
        return os.getpid()
    """
    with start_server(source, command="cheema", workers=2) as server:
        answered = [server.request("/pid").text for _ in range(60)]
        wait_until(lambda: answered.append(server.request("/pid").text) or len(set(answered)) == 2, 10, "both workers to answer")
        seen = {}
        for _ in range(40):  # either worker may answer
            for labels, value in re.findall(r'^cheema_requests_total\{([^}]*route="/pid"[^}]*)\} (\d+)', server.request("/metrics").text, re.M):
                seen[labels] = int(value)
        assert sum(seen.values()) == len(answered), f"{seen} for {len(answered)} requests"


def check_audit_log_of_several_processes() -> None:
    """A chained audit log that several processes write to at once verifies"""
    code = """
        import sys, threading, time
        from cheema import AuditLog, SQLiteAuditSink

        log = AuditLog([SQLiteAuditSink("audit.db")], chain=True)
        time.sleep(max(0, float(sys.argv[1]) - time.time()))
        threads = [threading.Thread(target=lambda: [log.record("x", details={"m": {2: "a", 10: "b"}}) for _ in range(20)]) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        sys.exit(log.failed)
    """
    with tempfile.TemporaryDirectory() as folder:
        write_app(folder, code)
        start = str(time.time() + 1.5)
        writers = [subprocess.Popen([sys.executable, "main.py", start], cwd=folder, env=environment()) for _ in range(3)]
        assert [w.wait(20) for w in writers] == [0, 0, 0]

        from cheema import AuditLog, SQLiteAuditSink

        log = AuditLog([SQLiteAuditSink(f"{folder}/audit.db")], chain=True)
        problems = log.verify()
        assert problems == [] and len(log.query(limit=1000)) == 180, problems[:3]


# -- commands -------------------------------------------------------------------------------------


def check_commands() -> None:
    """Every cheema command works, and a wrong name or option is one line, not a traceback"""
    source = """
    from cheema import Cheema, JobQueue, SQLiteJobStore
    from cheema.databases import SQLiteDatabase

    app = Cheema(title="shop")
    app.add_database(SQLiteDatabase("shop.db"))
    app.add_migrations("migrations")
    app.add_mcp("/mcp", include=["orders"])
    jobs = app.add_job_queue(JobQueue(SQLiteJobStore("jobs.db")), workers=False)

    @app.get("/orders")
    async def orders():
        "All orders."
        return []

    @app.command()
    def report(fmt: str = "%Y-%m-%d", loud: bool = False):
        "Print a report."
        return fmt.upper() if loud else fmt
    """
    with tempfile.TemporaryDirectory() as folder:
        write_app(folder, source)
        migrations = Path(folder) / "migrations"
        migrations.mkdir()
        (migrations / "V1__orders.sql").write_text("CREATE TABLE orders (id INTEGER, note TEXT);\nINSERT INTO orders VALUES (1, 'a;b');\n")

        def run(*args: str) -> subprocess.CompletedProcess:
            done = cheema(*args, cwd=folder)
            assert "Traceback" not in done.stderr, f"cheema {' '.join(args)}: {done.stderr}"
            return done

        works: list[tuple[tuple[str, ...], str]] = [
            (("--version",), "py-cheema-api"),
            (("openapi", "main:app"), '"/orders"'),
            (("cmd",), "report"),
            (("cmd", "report", "--help"), "%Y-%m-%d"),
            (("cmd", "report"), "%Y-%m-%d"),
            (("cmd", "report", "--loud"), "%Y-%M-%D"),
            (("migrate", "status"), "orders"),
            (("migrate",), ""),
            (("migrate", "validate"), ""),
            (("mcp", "main:app", "--check"), "orders"),
            (("worker", "main:app", "--burst"), ""),
        ]
        for args, shown in works:
            done = run(*args)
            assert done.returncode == 0 and shown in done.stdout + done.stderr, f"cheema {' '.join(args)}: {done}"
        assert json.loads(run("migrate", "status", "--json").stdout), "no status"
        run("security", "main:app", "--strict")
        refused: list[tuple[str, ...]] = [
            ("openapi", "nowhere:app"), ("cmd", "--app", "nowhere:app", "x"), ("migrate", "status", "--app", "nowhere:app"), ("worker", "nowhere:app"),
            ("mcp", "nowhere:app"), ("security", "nowhere:app"), ("cmd", "nothing"), ("worker", "main:app", "--queue", "nothing"), ("dev", "main:app", "--reload-interval", "-1"),
        ]
        for args in refused:
            assert run(*args).returncode not in (0, None), f"cheema {' '.join(args)} went on"


def check_reload() -> None:
    """cheema dev serves the new code after a change, survives a syntax error, and leaves no server behind"""
    def source(answer: str) -> str:
        return f"import os\nfrom cheema import Cheema\napp = Cheema()\n\n@app.get('/')\nasync def root():\n    return [os.getpid(), {answer!r}]\n"

    with tempfile.TemporaryDirectory() as folder:
        write_app(folder, source("one"))
        port = free_port()
        url = f"http://127.0.0.1:{port}/"

        def get() -> Any:
            try:
                return request(url, timeout=2).json()
            except (OSError, http.client.HTTPException):
                return None

        with open(Path(folder) / "output", "wb") as output:
            process = subprocess.Popen([sys.executable, "-m", "cheema", "dev", "main:app", "--port", str(port), "--reload-interval", "0.1"], cwd=folder, env=environment(), stdout=output, stderr=subprocess.STDOUT)
        try:
            wait_until(lambda: (got := get()) and got[1] == "one", 10, "the server")
            write_app(folder, "def broken(:\n")
            wait_until(lambda: get() is None, 10, "the broken version")
            write_app(folder, source("two"))
            wait_until(lambda: (got := get()) and got[1] == "two", 10, "the new version")
        finally:
            stop(process)
        assert get() is None, "a server was left behind"
