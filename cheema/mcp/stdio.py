"""``cheema mcp``: serve an app's MCP endpoint over stdio, or check what it offers.

Over stdio, each line on standard input is one JSON-RPC message. It is posted to the app's MCP
endpoint in the same process, as an HTTP request would be, and the answer is written to
standard output as one line. Everything else the app prints or logs goes to standard error, so
standard output carries only MCP messages.
"""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any, Optional, TextIO

from . import protocol as p

MAX_TOOLS = 40
MAX_SCHEMA_CHARS = 8_000
MAX_DESCRIPTION_CHARS = 1_000


def pick_server(app: Any, path: Optional[str]) -> Any:
    """The app's MCP endpoint at ``path``, or its only one."""
    servers = list(getattr(app, "_mcp_servers", []))
    if not servers:
        raise LookupError("the app has no MCP endpoint; add one with app.add_mcp()")
    if path is None:
        if len(servers) > 1:
            raise LookupError(f"the app has more than one MCP endpoint; pass --path ({', '.join(s.path for s in servers)})")
        return servers[0]
    wanted = path.rstrip("/") or "/"
    for server in servers:
        if server.path == wanted:
            return server
    raise LookupError(f"no MCP endpoint at {path} (the app has: {', '.join(s.path for s in servers)})")


async def post(app: Any, path: str, body: bytes, headers: dict[str, str]) -> tuple[int, bytes]:
    """POST ``body`` to ``path`` through the app's ASGI interface and return status and body."""
    raw_headers = [(b"content-type", b"application/json"), (b"accept", b"application/json, text/event-stream"), (b"host", b"localhost"), (b"content-length", str(len(body)).encode("ascii"))]
    raw_headers.extend((k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items())
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": b"",
        "root_path": "",
        "headers": raw_headers,
        "client": ("127.0.0.1", 0),
        "server": ("localhost", 80),
        "extensions": {},
    }
    sent = False
    done = asyncio.Event()

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await done.wait()
        return {"type": "http.disconnect"}

    status = 500
    chunks: list[bytes] = []

    async def send(message: dict[str, Any]):
        nonlocal status
        if message["type"] == "http.response.start":
            status = int(message["status"])
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                done.set()

    try:
        await app(scope, receive, send)
    finally:
        done.set()
    return status, b"".join(chunks)


async def handle_line(app: Any, server: Any, line: str, token: Optional[str]) -> Optional[str]:
    """Answer one line from standard input; ``None`` when nothing goes back (a notification)."""
    text = line.strip()
    if not text:
        return None
    try:
        message = json.loads(text)
    except json.JSONDecodeError:
        return json.dumps(p.error_body(None, p.PARSE_ERROR, "Parse error: the line isn't JSON"))
    headers = p.request_headers(message) if isinstance(message, dict) else {}
    if token:
        headers["authorization"] = f"Bearer {token}"
    status, body = await post(app, server.path, text.encode("utf-8"), headers)
    if status == 202 or not body:
        return None
    try:
        answer = json.loads(body)
    except json.JSONDecodeError:
        request_id = message.get("id") if isinstance(message, dict) else None
        return json.dumps(p.error_body(request_id, p.INTERNAL_ERROR, f"The endpoint answered HTTP {status} without JSON"))
    if isinstance(answer, dict) and "jsonrpc" not in answer:
        # an answer from the app rather than the endpoint, such as a 401 from auth
        request_id = message.get("id") if isinstance(message, dict) else None
        detail = answer.get("error") or answer.get("detail") or f"HTTP {status}"
        return json.dumps(p.error_body(request_id, p.INTERNAL_ERROR, f"HTTP {status}: {detail}"))
    return json.dumps(answer, separators=(",", ":"), ensure_ascii=False)


async def serve_stdio(app: Any, server: Any, *, token: Optional[str] = None, stdin: Optional[TextIO] = None, stdout: Optional[TextIO] = None) -> int:
    """Run the stdio loop until standard input closes. The app starts first, without job workers,
    broker consumers, schedulers or ``after_startup`` hooks, and stops at the end."""
    reader = stdin if stdin is not None else sys.stdin
    writer = stdout if stdout is not None else sys.stdout
    for name in getattr(app, "_job_queues", {}):
        app._job_queue_workers[name] = False
    for name in getattr(app, "_brokers", {}):
        app._broker_consume[name] = False
    for name in getattr(app, "_schedulers", {}):
        app._scheduler_run[name] = False
    app._run_after_startup = False
    if getattr(app, "banner", None) is None:
        app.banner = False
    # A local agent's own process: no HTTP listener, so production mode's HTTP checks don't apply.
    app._security_checked = True
    await app._run_startup()
    print(f"cheema: MCP endpoint {server.path} on stdio ({len(server.tools)} tools)", file=sys.stderr, flush=True)
    loop = asyncio.get_running_loop()
    try:
        while True:
            line = await loop.run_in_executor(None, reader.readline)
            if not line:
                break
            answer = await handle_line(app, server, line, token)
            if answer is not None:
                writer.write(answer + "\n")
                writer.flush()
    finally:
        await app._run_shutdown()
    return 0


def check_report(server: Any) -> tuple[list[str], list[str]]:
    """What ``cheema mcp --check`` prints: summary lines and warnings."""
    tools = server.tools
    resources = server.resources
    prompts = server.prompts
    lines = [f"MCP endpoint {server.path}: {len(tools)} tools, {len(resources)} resources, {len(prompts)} prompts"]
    for remote in getattr(server, "_remotes", []):
        lines.append(f"  plus tools from {remote.name} at {remote.url}, listed when an agent asks")
    for name, tool in tools.items():
        definition = tool.definition()
        kind = "read-only" if definition["annotations"]["readOnlyHint"] else "writes"
        lines.append(f"  tool {name} ({tool.method} {tool.path}, {kind})")
    for res in resources:
        lines.append(f"  resource {res.uri}")
    for name in prompts:
        lines.append(f"  prompt {name}")
    warnings: list[str] = []
    if len(tools) > MAX_TOOLS:
        warnings.append(f"{len(tools)} tools is a lot for an agent to choose from; more than {MAX_TOOLS} tends to make tool choice worse. Consider exclude=[...] or fewer tags.")
    for name, tool in tools.items():
        size = len(json.dumps(tool.input_schema)) + len(json.dumps(tool.output_schema or {}))
        if size > MAX_SCHEMA_CHARS:
            warnings.append(f"tool {name}: its schemas are {size:,} characters; agents read them on every call, so consider a smaller model or fewer fields.")
        if len(tool.description) > MAX_DESCRIPTION_CHARS:
            warnings.append(f"tool {name}: its description is {len(tool.description):,} characters; a few sentences is usually enough (set description= on @mcp.expose()).")
    if not server.auth and any(not t.definition()["annotations"]["readOnlyHint"] for t in tools.values()):
        warnings.append("tools that write are offered and the endpoint has no auth=; anyone who can reach it can call them.")
    return lines, warnings
