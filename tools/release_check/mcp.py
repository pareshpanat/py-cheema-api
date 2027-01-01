"""The MCP endpoint as agents use it: over HTTP and stdio, with sign-in, and with other servers that misbehave."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import html
import json
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Iterator, Optional

from tools.release_check.common import (
    Reply,
    Server,
    environment,
    open_stream,
    read_until,
    request,
    start_server,
    wait_until,
    write_app,
)

ACCEPT = {"accept": "application/json, text/event-stream"}
SECRET = "release-check-" + "s" * 30


def rpc(server: Server, method: str, params: Any = None, *, path: str = "/mcp", token: Optional[str] = None, headers: Optional[dict[str, str]] = None, timeout: float = 15.0) -> Reply:
    sent = {**ACCEPT, **({"authorization": f"Bearer {token}"} if token else {}), **(headers or {})}
    return server.request(path, "POST", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}, headers=sent, timeout=timeout)


def answer(reply: Reply) -> dict[str, Any]:
    """The JSON-RPC answer in a plain or a streamed reply."""
    if "event-stream" in reply.headers.get("content-type", ""):
        messages = [json.loads(line[6:]) for line in reply.text.splitlines() if line.startswith("data: {")]
        return next(m for m in messages if m.get("id") == 1)
    return reply.json()


def call(server: Server, tool: str, arguments: Any = None, *, progress: bool = False, **options: Any) -> dict[str, Any]:
    params: dict[str, Any] = {"name": tool, "arguments": arguments or {}}
    if progress:
        params["_meta"] = {"progressToken": "p"}
    reply = rpc(server, "tools/call", params, **options)
    message = answer(reply)
    assert "result" in message, f"{tool}: {reply}"
    return message["result"]


def text(result: dict[str, Any]) -> str:
    return result["content"][0]["text"]


def jwt(**claims: Any) -> str:
    def part(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    claims = {"sub": "ann", "exp": int(time.time()) + 600, **claims}
    signed = part(b'{"alg":"HS256","typ":"JWT"}') + "." + part(json.dumps(claims).encode())
    return signed + "." + part(hmac.new(SECRET.encode(), signed.encode(), hashlib.sha256).digest())


# -- calls ----------------------------------------------------------------------------------------


def check_calls_over_http() -> None:
    """A tool call runs its own route with the values it was given, as the same HTTP request would"""
    source = """
    from cheema import Cheema, Request

    app = Cheema(title="shop")
    mcp = app.add_mcp("/mcp", exclude=["export_users"])

    @app.use
    async def who(request, call_next):
        request.state.user = "ann"
        return await call_next(request)

    @mcp.expose()
    @app.get("/users/export")
    async def export_users():
        "Everybody."
        return {"all": True}

    @mcp.expose()
    @mcp.expose_resource()
    @app.get("/users/{name}")
    async def get_user(name: str, request: Request):
        "A user."
        return {"name": name, "by": request.state.user}

    @mcp.expose()
    @app.get("/files/{path:path}")
    async def get_file(path: str):
        "A file."
        return {"path": path}
    """
    for options in ({}, {"root_path": "/api"}):
        with start_server(source, **options) as server:
            names = [t["name"] for t in answer(rpc(server, "tools/list"))["result"]["tools"]]
            assert sorted(names) == ["get_file", "get_user"], names
            for value in ("ann@example.com", "José Diaz", "50% off", "a+b", "日本", "..", "a?b#c"):
                expected = server.request("/users/" + urllib.parse.quote(value, safe="")).json()
                assert expected == {"name": value, "by": "ann"}, expected
                assert call(server, "get_user", {"name": value})["structuredContent"] == expected
            assert call(server, "get_user", {"name": "export"})["structuredContent"]["name"] == "export"
            assert call(server, "get_user", {"name": "a/b"})["isError"]
            assert call(server, "get_file", {"path": "a/b c.txt"})["structuredContent"] == {"path": "a/b c.txt"}
            read = answer(rpc(server, "resources/read", {"uri": "shop://users/Jos%C3%A9%20Diaz"}))["result"]
            assert json.loads(read["contents"][0]["text"])["name"] == "José Diaz"


def check_gates_and_endpoints() -> None:
    """Every kind of gate keeps callers without a token out, and a tool is offered only where it was marked"""
    source = f"""
    from cheema import Cheema, Depends, HTTPError, JSONResponse, Request, jwt_auth, require_scopes

    URL = "http://127.0.0.1/mcp"
    user = jwt_auth(secret={SECRET!r})
    app = Cheema()
    public = app.add_mcp("/mcp")

    async def dependency(me=Depends(user)):
        return me

    async def with_cleanup(me=Depends(user)):
        yield me

    def plain_with_cleanup(me=Depends(user)):
        yield me

    async def returns_a_reply(request: Request):
        if "authorization" not in request.headers:
            return JSONResponse({{"error": "no"}}, status=401)
        return await user(request)

    gates = {{
        "helper": user, "dependency": dependency, "async-yield": with_cleanup, "yield": plain_with_cleanup,
        "reply": returns_a_reply, "marker": Depends(user), "scopes": require_scopes("read", user=user),
    }}
    for name, gate in gates.items():
        endpoint = app.add_mcp("/" + name, auth=gate, resource_url=URL)

        @endpoint.expose(name="report")
        @app.get("/reports/" + name)
        async def report():
            "For those who signed in."
            return {{"ok": True}}
    """
    with start_server(source) as server:
        token = jwt(aud="http://127.0.0.1/mcp", scope="read")
        for path in ("/helper", "/dependency", "/async-yield", "/yield", "/reply", "/marker", "/scopes"):
            for method, params in (("tools/list", {}), ("tools/call", {"name": "report"})):
                refused = rpc(server, method, params, path=path)
                assert refused.status == 401 and "www-authenticate" in refused.headers, f"{path}: {refused}"
            assert call(server, "report", path=path, token=token)["structuredContent"] == {"ok": True}, path
        assert answer(rpc(server, "tools/list"))["result"]["tools"] == []
        assert "error" in answer(rpc(server, "tools/call", {"name": "report"}))


def check_tools_that_exit() -> None:
    """A tool that exits, raises or sends a broken reply gives an error, and the server and its audit log go on"""
    source = """
    import json, sys
    from cheema import Cheema, StreamingResponse

    app = Cheema()
    app.use_audit()
    mcp = app.add_mcp("/mcp", allow_writes=True)

    @app.command()
    def reindex():
        "Ends with an exit code."
        sys.exit(3)

    mcp.add_commands(["reindex"])

    @mcp.tool()
    def leave():
        "Exits."
        sys.exit(1)

    @mcp.tool()
    async def breaks():
        "Breaks off."
        async def rows():
            yield b"a"
            raise RuntimeError("lost the database")
        return StreamingResponse(rows())

    @app.get("/events")
    async def events():
        return [[e.target, e.outcome] for e in app.audit.query(action="mcp.tool_call")]
    """
    with start_server(source) as server:
        for progress in (False, True):
            result = call(server, "reindex", progress=progress)
            assert result["isError"] and '"exit_code":3' in text(result).replace(" ", ""), result
            for tool in ("leave", "breaks"):
                result = call(server, tool, progress=progress)
                assert result["isError"] and "database" not in text(result), result
            assert server.process.poll() is None, "the server ended"
        broken = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"leave","arguments":{"a":"\\ud800"}}}'
        reply = server.request("/mcp", "POST", body=broken, headers={**ACCEPT, "content-type": "application/json"})
        assert reply.status != 500 and "jsonrpc" in reply.json(), reply
        events = server.request("/events").json()
        for tool in ("reindex", "leave", "breaks"):
            assert events.count([tool, "failure"]) >= 2, events


def check_client_that_leaves() -> None:
    """A call whose client leaves is stopped and is in the audit log"""
    source = """
    import asyncio
    from cheema import Cheema, Depends
    from cheema.mcp import Progress, mcp_progress

    app = Cheema()
    app.use_audit()
    mcp = app.add_mcp("/mcp", allow_writes=True)
    state = {"steps": 0, "stopped": 0}

    @mcp.tool(read_only=False)
    async def purge(progress: Progress = Depends(mcp_progress)):
        "Takes a while."
        try:
            for step in range(200):
                state["steps"] = step
                progress(step, 200)
                await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            state["stopped"] += 1
            raise

    @app.get("/state")
    async def get_state():
        return {**state, "events": [[e.target, e.outcome] for e in app.audit.query(action="mcp.tool_call")]}
    """
    version = "2026-07-28"
    params = {"name": "purge", "arguments": {}, "_meta": {"progressToken": "p", "io.modelcontextprotocol/protocolVersion": version}}
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}).encode()
    headers = {**ACCEPT, "content-type": "application/json", "mcp-protocol-version": version, "mcp-method": "tools/call", "mcp-name": "purge"}
    with start_server(source) as server:
        sock = open_stream(server.url + "/mcp", "POST", headers=headers, body=body)
        read_until(sock, b"notifications/progress")
        sock.close()
        state = wait_until(lambda: (s := server.request("/state").json()) and s["events"] and s, 5, "the event")
        assert state["stopped"] == 1 and state["events"] == [["purge", "failure"]] and state["steps"] < 100, state


def check_slow_functions() -> None:
    """Plain resources and prompts that block, and very long URIs, hold up nobody else and end at the time limit"""
    source = """
    import time
    from cheema import Cheema

    app = Cheema()
    mcp = app.add_mcp("/mcp", timeout=1)

    @app.get("/ping")
    async def ping():
        return {}

    @mcp.resource("db://rows")
    def rows():
        time.sleep(2)
        return []

    @mcp.prompt()
    def report():
        "Slow."
        time.sleep(2)
        return "x"

    @mcp.resource("files://{name}.{part}.{ext}")
    async def file(name: str, part: str, ext: str):
        return {}
    """
    calls = [
        ("resources/read", {"uri": "db://rows"}, 2.0),
        ("prompts/get", {"name": "report"}, 2.0),
        ("resources/read", {"uri": "files://" + "." * 400_000 + "/"}, 1.0),
    ]
    with start_server(source) as server:
        for method, params, limit in calls:
            replies: list[tuple[float, Reply]] = []

            def ask() -> None:
                started = time.monotonic()
                reply = rpc(server, method, params)
                replies.append((time.monotonic() - started, reply))

            thread = threading.Thread(target=ask)
            thread.start()
            time.sleep(0.2)
            started = time.monotonic()
            assert server.request("/ping").status == 200
            waited = time.monotonic() - started
            thread.join()
            took, reply = replies[0]
            assert waited < 0.7, f"{method}: another request waited {waited:.1f} s"
            assert took < limit and "error" in answer(reply), f"{method}: {reply} after {took:.1f} s"


def check_scheduled_jobs() -> None:
    """A job started by an agent goes on after the call, runs once at a time, and only from the scheduler that is offered"""
    source = """
    import asyncio, time
    from cheema import Cheema, Scheduler

    app = Cheema(request_timeout=0.5)
    log = []
    public = app.add_scheduler(Scheduler(name="public"))
    private = app.add_scheduler(Scheduler(name="private"))

    @public.every(hours=1, name="sync")
    async def sync():
        log.append("sync start")
        await asyncio.sleep(1.5)
        log.append("sync end")

    @public.every(hours=1, name="export")
    def export():
        log.append("export start")
        time.sleep(1.5)
        log.append("export end")

    @private.every(hours=1, name="purge")
    async def purge():
        log.append("purge")

    app.add_mcp("/mcp", allow_writes=True, timeout=1).add_jobs(scheduler="public", allow_run=True)

    @app.get("/log")
    async def get_log():
        return log
    """
    with start_server(source) as server:
        for arguments in ({"job": "purge"}, {"job": "purge", "scheduler_name": "private"}):
            assert call(server, "run_scheduled_job", arguments)["isError"]
        for job in ("sync", "export"):
            first = call(server, "run_scheduled_job", {"job": job})
            assert not first["isError"] and first["structuredContent"]["status"] == "running", first
            call(server, "run_scheduled_job", {"job": job})
        log = wait_until(lambda: (got := server.request("/log").json()).count("export end") and got, 5, "the export")
        assert sorted(log) == ["export end", "export start", "sync end", "sync start"], log


# -- sign-in --------------------------------------------------------------------------------------


class Agent:
    """An MCP client and its user's browser, at one endpoint."""

    def __init__(self, server: Server, path: str):
        self.server, self.path, self.redirect = server, path, "http://127.0.0.1:5555/callback"
        self.verifier = secrets.token_urlsafe(48)
        reply = server.request(f"{path}/oauth/register", "POST", json={"redirect_uris": [self.redirect], "client_name": "check"})
        assert reply.status == 201, reply
        self.client_id = reply.json()["client_id"]

    def form(self, path: str, data: dict[str, str], **headers: str) -> Reply:
        sent = {"content-type": "application/x-www-form-urlencoded", **headers}
        return self.server.request(path, "POST", body=urllib.parse.urlencode(data), headers=sent)

    def code(self) -> str:
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).rstrip(b"=").decode()
        query = {"response_type": "code", "client_id": self.client_id, "redirect_uri": self.redirect, "code_challenge": challenge, "code_challenge_method": "S256", "state": "x"}
        page = self.server.request(f"{self.path}/oauth/authorize?" + urllib.parse.urlencode(query))
        found = re.search(r'name="transaction" value="([^"]+)"', page.text)
        assert found, page
        data = {"transaction": html.unescape(found.group(1)), "username": "ann", "password": "right", "decision": "allow"}
        done = self.form(f"{self.path}/oauth/authorize", data, cookie=page.headers["set-cookie"].split(";")[0])
        return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(done.headers["location"]).query))["code"]

    def exchange(self, code: str, path: Optional[str] = None) -> Reply:
        data = {"grant_type": "authorization_code", "client_id": self.client_id, "redirect_uri": self.redirect, "code_verifier": self.verifier, "code": code}
        return self.form(f"{path or self.path}/oauth/token", data)

    def refresh(self, token: str, path: Optional[str] = None) -> Reply:
        data = {"grant_type": "refresh_token", "client_id": self.client_id, "refresh_token": token}
        return self.form(f"{path or self.path}/oauth/token", data)


def check_sign_in() -> None:
    """Sign-in from the first 401 to a refreshed token, each token good at its own endpoint and used once, across workers"""
    source = f"""
    import os
    from cheema import Cheema, Depends, require_roles
    from cheema.mcp import OAuthSignIn, SQLiteOAuthStore

    base = os.environ["BASE"]

    def sign_in(path):
        return OAuthSignIn(
            resource_url=base + path, secret={SECRET!r}, store=SQLiteOAuthStore("oauth.db"),
            authenticate=lambda user, password: {{"sub": user}} if password == "right" else None, load_user=lambda sub: {{"sub": sub}},
        )

    one, two = sign_in("/mcp"), sign_in("/admin-mcp")
    app = Cheema(dependencies=[Depends(one.auth)])
    app.add_mcp("/mcp", oauth=one)
    app.add_mcp("/admin-mcp", oauth=two)
    """
    # two workers can't be told apart from outside, and share the file, as two machines would share a database
    with start_server(source, env={"BASE": "http://127.0.0.1"}, workers=2) as server:
        refused = rpc(server, "tools/list")
        url = re.search(r'resource_metadata="http://127.0.0.1([^"]+)"', refused.headers["www-authenticate"])
        assert refused.status == 401 and url, refused.headers
        metadata = server.request(url.group(1))
        assert metadata.status == 200 and metadata.json()["resource"] == "http://127.0.0.1/mcp", metadata
        assert server.request("/.well-known/oauth-authorization-server/mcp").status == 200

        agent = Agent(server, "/mcp")
        code = agent.code()
        assert agent.exchange(code, "/admin-mcp").status == 400, "a code was good at the other endpoint"
        tokens = agent.exchange(code).json()
        assert rpc(server, "tools/list", token=tokens["access_token"]).status == 200
        assert rpc(server, "tools/list", path="/admin-mcp", token=tokens["access_token"]).status == 401
        assert agent.refresh(tokens["refresh_token"], "/admin-mcp").status == 400, "a token was good at the other endpoint"
        newer = agent.refresh(tokens["refresh_token"]).json()
        assert rpc(server, "tools/list", token=newer["access_token"]).status == 200
        # used a second time, the sign-in ends, for the newer token too
        assert agent.refresh(tokens["refresh_token"]).status == 400
        assert agent.refresh(newer["refresh_token"]).status == 400

        for _ in range(3):  # two at the same moment: one gets a token at most, and the sign-in ends
            token = agent.exchange(agent.code()).json()["refresh_token"]
            replies: list[Reply] = []
            threads = [threading.Thread(target=lambda: replies.append(agent.refresh(token))) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            good = [r.json() for r in replies if r.status == 200]
            assert len(good) <= 1, "one refresh token gave two new ones"
            assert all(agent.refresh(g["refresh_token"]).status == 400 for g in good), "the sign-in went on"


def check_refused_roles_and_scopes() -> None:
    """Only a missing scope sends a client back to sign in; a missing role is an error with its reason"""
    source = f"""
    from cheema import APIRouter, Cheema, Depends, HTTPError, oauth2_bearer, require_roles, require_scopes

    user = oauth2_bearer("/token", secret={SECRET!r})
    app = Cheema()
    mcp = app.add_mcp("/mcp", auth=user, resource_url="http://127.0.0.1/mcp")
    router = APIRouter(dependencies=[Depends(user)])

    @mcp.expose()
    @router.get("/orders")
    async def orders(me=Depends(require_scopes("orders:read", user=user)), admin=Depends(require_roles("admin", user=user))):
        "Needs a scope and a role."
        return {{"ok": True}}

    app.include_router(router)
    """
    with start_server(source) as server:
        def ask(**claims: Any) -> Reply:
            return rpc(server, "tools/call", {"name": "orders"}, token=jwt(aud="http://127.0.0.1/mcp", **claims))

        refused = ask(scope="other", roles=["admin"])
        assert refused.status == 403 and 'scope="orders:read"' in refused.headers.get("www-authenticate", ""), refused.headers
        refused = ask(scope="orders:read", roles=["viewer"])
        assert refused.status == 200 and "www-authenticate" not in refused.headers and answer(refused)["result"]["isError"], refused
        assert answer(ask(scope="orders:read", roles=["admin"]))["result"]["structuredContent"] == {"ok": True}


# -- stdio ----------------------------------------------------------------------------------------


@contextlib.contextmanager
def stdio(source: str, *args: str, **env: str) -> Iterator[tuple[Callable[[Any], None], list[bytes], subprocess.Popen]]:
    """``cheema mcp`` with what sends it a message, the lines it has written, and its process."""
    with tempfile.TemporaryDirectory() as folder:
        write_app(folder, source)
        process = subprocess.Popen([sys.executable, "-m", "cheema", "mcp", "main:app", *args], cwd=folder, env=environment(**env), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        assert process.stdin and process.stdout
        written: list[bytes] = []
        reader = threading.Thread(target=lambda: written.extend(iter(process.stdout.readline, b"")), daemon=True)  # type: ignore[union-attr]
        reader.start()

        def send(message: Any) -> None:
            assert process.stdin
            process.stdin.write(message if isinstance(message, bytes) else json.dumps(message, ensure_ascii=False).encode() + b"\n")
            process.stdin.flush()

        try:
            yield send, written, process
        finally:
            with contextlib.suppress(OSError):
                process.stdin.close()
            try:
                process.wait(10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def check_stdio() -> None:
    """cheema mcp goes on after bad messages, a tool that exits and programs that print, and writes only UTF-8 messages"""
    source = """
    import os, subprocess, sys
    from cheema import Cheema

    app = Cheema()
    mcp = app.add_mcp("/mcp")

    @mcp.tool()
    def echo(text: str):
        "Prints in every way there is."
        print("from print")
        os.write(1, b"from C code\\n")
        subprocess.run([sys.executable, "-c", "print('from a program')"])
        return {"text": text}

    @mcp.tool()
    def leave():
        "Exits."
        sys.exit(4)
    """
    modern = {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}}
    bad: list[Any] = [
        b"not json\n", b'{"jsonrpc":"2.0","id":1,"method":"\xff"}\n', b"[" * 100_000 + b"\n", b'{"jsonrpc":"2.0","id":' + b"1" * 5000 + b',"method":"ping"}\n',
        {"jsonrpc": "2.0", "id": [1], "result": {}}, {"jsonrpc": "2.0", "id": 1, "method": "日本", "params": modern},
        b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"\\ud83d"}}\n',
    ]
    with stdio(source, PYTHONIOENCODING="cp1252") as (send, written, process):
        def ask(number: int, method: str, **params: Any) -> dict[str, Any]:
            send({"jsonrpc": "2.0", "id": number, "method": method, "params": params})
            return wait_until(lambda: next((m for m in map(json.loads, list(written)) if m.get("id") == number), None), 10, f"the answer to {method}")

        assert "result" in ask(100, "ping")
        for number, message in enumerate(bad, 101):
            send(message)
            assert "result" in ask(number, "ping"), message
        assert ask(200, "tools/call", name="echo", arguments={"text": "日本 é"})["result"]["structuredContent"] == {"text": "日本 é"}
        assert ask(201, "tools/call", name="leave")["result"]["isError"]
        assert "result" in ask(202, "ping") and process.poll() is None
        assert all(line.startswith(b"{") for line in written), written
    assert process.returncode == 0, process.returncode


def check_stdio_without_a_token() -> None:
    """cheema mcp answers a client that lacks a token with its request's id, and takes one from --token-env"""
    source = f"""
    from cheema import Cheema, jwt_auth

    app = Cheema()
    app.add_mcp("/mcp", auth=jwt_auth(secret={SECRET!r}), resource_url="http://127.0.0.1/mcp")
    """
    first = {"jsonrpc": "2.0", "id": 7, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "c", "version": "1"}}}
    for args, env, key in (((), {}, "error"), (("--token-env", "AGENT_TOKEN"), {"AGENT_TOKEN": jwt(aud="http://127.0.0.1/mcp")}, "result")):
        with stdio(source, *args, **env) as (send, written, process):
            send(first)
            got = json.loads(wait_until(lambda: written and written[0], 10, "the answer"))
            assert got["id"] == 7 and key in got, got


# -- other servers --------------------------------------------------------------------------------


class Other(ThreadingHTTPServer):
    """Another MCP server, which misbehaves as ``listing`` and ``calling`` say."""

    daemon_threads = True

    def __init__(self, tools: list[Any], listing: Any = None, calling: Any = None):
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                pass

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                method, odd = body.get("method"), {"tools/list": listing, "tools/call": calling}.get(body.get("method"))
                if odd is not None:
                    self.close_connection = True
                    with contextlib.suppress(OSError):
                        odd(self.wfile) if callable(odd) else self.wfile.write(odd)
                    return
                results = {"initialize": {"protocolVersion": "2025-11-25", "capabilities": {}}, "tools/list": {"tools": tools}}
                data = json.dumps({"jsonrpc": "2.0", "id": body.get("id"), "result": results.get(method, {"content": []})}).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        super().__init__(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}/mcp"
        threading.Thread(target=self.serve_forever, args=(0.05,), daemon=True).start()


def check_remote_servers() -> None:
    """Other servers that are slow, broken or away cost only their own tools, and no token reaches the log"""
    ask = {"name": "ask", "description": "Ask.", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}}
    head = b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\nconnection: close\r\n"

    def drips(out: Any) -> None:
        out.write(head + b"content-length: 100000\r\n\r\n")
        for _ in range(40):
            out.write(b" ")
            out.flush()
            time.sleep(0.2)

    others = {
        "good": Other([ask]),
        "definitions": Other([{**ask, "name": "a", "annotations": "read-only"}, {**ask, "name": "b", "description": "\ud83d"}, {**ask, "name": "c", "inputSchema": None}, ask]),
        "slow": Other([ask], listing=drips),
        "no_http": Other([ask], calling=b"SSH-2.0-x\r\n"),
        "chunks": Other([ask], calling=head + b"transfer-encoding: chunked\r\n\r\nzz\r\n"),
        "nested": Other([ask], calling=head + b"\r\n" + b"[" * 200_000),
    }
    urls = {**{name: other.url for name, other in others.items()}, "away": "http://127.0.0.1:9/mcp"}
    source = f"""
    from cheema import Cheema

    app = Cheema(log_format="json")
    mcp = app.add_mcp("/mcp")

    @mcp.tool()
    async def own():
        "Our own."
        return {{}}

    for name, url in {urls!r}.items():
        mcp.add_remote(url, name=name, prefix=name + "_", timeout=1.5, token="token-of-ours\\n" if name == "good" else None)
    """
    try:
        with start_server(source) as server:
            started = time.monotonic()
            names = {t["name"] for t in answer(rpc(server, "tools/list"))["result"]["tools"]}
            took = time.monotonic() - started
            assert names == {"own", "good_ask", "definitions_ask", "no_http_ask", "chunks_ask", "nested_ask"}, names
            assert took < 6, f"the list took {took:.1f} s"
            assert not call(server, "good_ask").get("isError")
            for name in ("no_http", "chunks", "nested", "away"):
                assert call(server, f"{name}_ask")["isError"], name
            assert call(server, "own")["isError"] is False
            assert "token-of-ours" not in server.output + server.errors
    finally:
        for other in others.values():
            other.shutdown()
            other.server_close()


def check_odd_requests() -> None:
    """The endpoint answers wrong and odd requests with JSON-RPC errors, never with a 500"""
    source = """
    from cheema import Cheema

    app = Cheema()
    mcp = app.add_mcp("/mcp")

    @mcp.tool()
    def echo(a: str = ""):
        "Echo."
        return {"a": a}

    @mcp.prompt()
    def shout(name: str):
        "Shout."
        return name.upper()
    """
    bodies = [
        b"", b"[]", b"5", b"null", b"[" * 100_000, b'{"jsonrpc":"2.0","id":' + b"9" * 5000 + b',"method":"ping"}',
        b'{"jsonrpc":"2.0","id":"\\ud800","method":"ping"}', b'{"jsonrpc":"2.0","id":1,"method":"\\ud800"}',
        b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"\\ud800"}}', b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":[]}',
        b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"echo","arguments":{"a":"\\ud800"}}}',
        b'{"jsonrpc":"2.0","id":1,"method":"resources/read","params":{"uri":5}}', b'{"jsonrpc":"2.0","id":1,"method":"prompts/get","params":{"name":"shout","arguments":{"name":5}}}',
        b'[{"jsonrpc":"2.0","id":1,"method":"ping"}]', b"\xff\xfe",
    ]
    with start_server(source) as server:
        for body in bodies:
            reply = request(server.url + "/mcp", "POST", body=body, headers={**ACCEPT, "content-type": "application/json"})
            assert reply.status < 500, f"{body[:80]!r}: {reply}"
            assert reply.json().get("jsonrpc") == "2.0", f"{body[:80]!r}: {reply}"
        assert call(server, "echo", {"a": "still here"})["structuredContent"] == {"a": "still here"}
