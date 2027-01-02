"""``cheema mcp``: serve an app's MCP endpoint over stdio, or check what it offers.

Over stdio, each line on standard input is one JSON-RPC message. It is posted to the app's MCP
endpoint in the same process, as an HTTP request would be, and the answer is written to
standard output as one line, after any progress notifications and questions the tool sends on
the way. Everything else the app prints or logs goes to standard error, so standard output
carries only MCP messages.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional, TextIO

from ..logs import error_logger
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


async def post(app: Any, path: str, body: bytes, headers: dict[str, str], *, on_message: Optional[Callable[[dict[str, Any]], None]] = None, reply_headers: Optional[dict[str, str]] = None) -> tuple[int, bytes]:
    """POST ``body`` to ``path`` through the app's ASGI interface and return status and body.

    When the reply is a stream of events, ``on_message`` gets each message before the last and
    the body returned is the last one. ``reply_headers`` is filled with the reply's headers.
    """
    given = {k.lower(): v for k, v in headers.items()}
    raw_headers = [(b"content-type", b"application/json"), (b"accept", b"application/json, text/event-stream"), (b"host", given.pop("host", "localhost").encode("latin-1")), (b"content-length", str(len(body)).encode("ascii"))]
    raw_headers.extend((k.encode("latin-1"), v.encode("latin-1")) for k, v in given.items())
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
    streaming = False
    pending = b""
    last: Optional[dict[str, Any]] = None

    async def send(message: dict[str, Any]):
        nonlocal status, streaming, pending, last
        if message["type"] == "http.response.start":
            status = int(message["status"])
            for key, value in message.get("headers", []):
                name = key.decode("latin-1").lower()
                if reply_headers is not None:
                    reply_headers[name] = value.decode("latin-1")
                if name == "content-type" and value.startswith(b"text/event-stream"):
                    streaming = True
        elif message["type"] == "http.response.body":
            if streaming:
                pending += message.get("body", b"")
                while b"\n\n" in pending:
                    event, pending = pending.split(b"\n\n", 1)
                    data = b"\n".join(line[5:].lstrip() for line in event.split(b"\n") if line.startswith(b"data:"))
                    if not data:
                        continue  # a keep-alive comment
                    if last is not None and on_message is not None:
                        on_message(last)
                    last = json.loads(data)
                    if "method" in last:  # a notification or a question: pass it on now
                        if on_message is not None:
                            on_message(last)
                        last = None
            else:
                chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                done.set()

    try:
        await app(scope, receive, send)
    finally:
        done.set()
    if streaming:
        return status, json.dumps(last).encode("utf-8") if last is not None else b""
    return status, b"".join(chunks)


async def handle_line(app: Any, server: Any, line: str, token: Optional[str], *, session: Optional[dict[str, str]] = None, write: Optional[Callable[[str], None]] = None) -> Optional[str]:
    """Answer one line from standard input; ``None`` when nothing goes back (a notification).

    ``write`` gets the progress notifications and questions that come before the answer, and
    ``session`` keeps the session id an ``initialize`` answer names.
    """
    text = line.strip()
    if not text:
        return None
    message = _parse(text)
    if message is _BAD_LINE:
        return json.dumps(p.error_body(None, p.PARSE_ERROR, "Parse error: the line isn't JSON"))
    try:
        return await _handle_message(app, server, text, message, token, session=session, write=write)
    except BaseException as exc:
        # one bad message must not end the server; a cancelled call and Ctrl-C still end it
        if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, GeneratorExit)):
            raise
        error_logger.error("a message on standard input failed with %s", type(exc).__name__, exc_info=(type(exc), exc, exc.__traceback__))
        return json.dumps(p.error_body(_request_id(message), p.INVALID_REQUEST if isinstance(exc, UnicodeError) else p.INTERNAL_ERROR, "The message couldn't be handled"))


_BAD_LINE = object()


def _parse(text: str) -> Any:
    try:
        return json.loads(text)
    except (ValueError, RecursionError):  # ValueError: not JSON, or a number too long
        return _BAD_LINE


def _request_id(message: Any) -> Any:
    """The id to answer with; ``None`` for a message without a proper one."""
    found = message.get("id") if isinstance(message, dict) else None
    return found if isinstance(found, (str, int, float)) else None


async def _handle_message(app: Any, server: Any, text: str, message: Any, token: Optional[str], *, session: Optional[dict[str, str]], write: Optional[Callable[[str], None]]) -> Optional[str]:
    headers = p.request_headers(message) if isinstance(message, dict) else {}
    if token:
        headers["authorization"] = f"Bearer {token}"
    if session and session.get("id"):
        headers["mcp-session-id"] = session["id"]

    def on_message(out: dict[str, Any]) -> None:
        if write is not None:
            write(json.dumps(out, separators=(",", ":"), ensure_ascii=False))

    replied: dict[str, str] = {}
    status, body = await post(app, server.path, text.encode("utf-8"), headers, on_message=on_message if write is not None else None, reply_headers=replied)
    if session is not None and replied.get("mcp-session-id"):
        session["id"] = replied["mcp-session-id"]
    if status == 202 or not body:
        return None
    request_id = _request_id(message)
    answer = _parse(body.decode("utf-8", "replace"))
    if answer is _BAD_LINE:
        return json.dumps(p.error_body(request_id, p.INTERNAL_ERROR, f"The endpoint answered HTTP {status} without JSON"))
    if isinstance(answer, dict) and "error" in answer and "jsonrpc" in answer:
        if request_id is not None:
            answer.setdefault("id", request_id)  # without it the client waits for its answer
        if status == 401 and not token and isinstance(answer["error"], dict):
            answer["error"]["message"] = f"{answer['error'].get('message')}: the endpoint needs a token; name the environment variable that holds one with --token-env"
    if isinstance(answer, dict) and "jsonrpc" not in answer:
        # an answer from the app rather than the endpoint, such as a 401 from auth
        detail = answer.get("error") or answer.get("detail") or f"HTTP {status}"
        return json.dumps(p.error_body(request_id, p.INTERNAL_ERROR, f"HTTP {status}: {detail}"))
    return json.dumps(answer, separators=(",", ":"), ensure_ascii=False)


async def serve_stdio(app: Any, server: Any, *, token: Optional[str] = None, stdin: Optional[TextIO] = None, stdout: Optional[TextIO] = None) -> int:
    """Run the stdio loop until standard input closes. The app starts first, without job workers,
    broker consumers, schedulers or ``after_startup`` hooks, and stops at the end.

    Requests are answered one at a time, in order. Input is still read while a tool runs, so the
    reply to a question it asked, or a ``notifications/cancelled``, reaches it."""
    reader = stdin if stdin is not None else _utf8(sys.stdin)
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
    session: dict[str, str] = {}
    requests: "asyncio.Queue[Optional[str]]" = asyncio.Queue()
    running: Optional[tuple[Any, "asyncio.Task[Optional[str]]"]] = None
    cancelled: set[str] = set()

    def write(line: str) -> None:
        writer.write(line.encode("utf-8", "replace").decode("utf-8") + "\n")
        writer.flush()

    async def take(line: str) -> None:
        nonlocal running
        message = _parse(line)
        if isinstance(message, dict) and "method" not in message and _request_id(message) in server._waiting:
            await handle_line(app, server, line, token, session=session)  # an answer to a question
            return
        if isinstance(message, dict) and message.get("method") == "notifications/cancelled":
            params = message.get("params")
            target = params.get("requestId") if isinstance(params, dict) else None
            target = target if isinstance(target, (str, int, float)) else None
            if running is not None and running[0] == target:
                running[1].cancel()
            elif target is not None:
                cancelled.add(json.dumps(target))
        requests.put_nowait(line)

    async def read() -> None:
        try:
            while True:
                line = await loop.run_in_executor(None, reader.readline)
                if not line:
                    break
                await take(line)
        finally:
            requests.put_nowait(None)  # also when reading fails, so the loop below ends
        # No more input, so no answer can come: stop waiting for one.
        while True:
            server.abandon_questions()
            await asyncio.sleep(0.05)

    reading = loop.create_task(read())
    try:
        while True:
            line = await requests.get()
            if line is None:
                break
            message = _parse(line)
            request_id = message.get("id") if isinstance(message, dict) else None
            if request_id is not None and json.dumps(request_id) in cancelled:
                cancelled.discard(json.dumps(request_id))
                continue
            task = loop.create_task(handle_line(app, server, line, token, session=session, write=write))
            running = (request_id, task)
            try:
                await asyncio.wait({task})
            finally:
                if not task.done():
                    task.cancel()
                running = None
            if task.cancelled():
                continue  # cancelled by the client: nothing is sent back
            answer = task.result()
            if answer is not None:
                write(answer)
    finally:
        failed = reading.done() and not reading.cancelled() and reading.exception()
        reading.cancel()
        await app._run_shutdown()
    if failed:
        raise failed
    return 0


def _utf8(stream: TextIO) -> TextIO:
    """MCP messages are UTF-8 whatever the system's own encoding is."""
    reconfigure = getattr(stream, "reconfigure", None)
    if callable(reconfigure):
        reconfigure(encoding="utf-8", errors="replace")
    return stream


@contextmanager
def message_streams() -> Iterator[tuple[TextIO, TextIO]]:
    """Standard input and output, kept for the MCP messages alone.

    Meanwhile everything else the process prints goes to standard error, and its input is
    empty. That covers the programs it starts and C code too, which write to the file
    descriptor rather than to ``sys.stdout``.
    """
    real = sys.stdin, sys.stdout
    kept: list[tuple[int, int]] = []  # the descriptor and the copy of what it was
    sys.stdout.flush()
    try:
        reader, writer = real
        try:
            if (sys.stdin.fileno(), sys.stdout.fileno(), sys.stderr.fileno()) == (0, 1, 2):
                kept = [(0, os.dup(0)), (1, os.dup(1))]
                nothing = os.open(os.devnull, os.O_RDONLY)
                os.dup2(nothing, 0)
                os.close(nothing)
                os.dup2(2, 1)
                reader = open(kept[0][1], encoding="utf-8", errors="replace", closefd=False)
                writer = open(kept[1][1], "w", encoding="utf-8", errors="replace", newline="\n", closefd=False)
                sys.stdin = open(0, closefd=False)
        except (OSError, ValueError, AttributeError):  # streams that a test or a host program replaced
            pass
        sys.stdout = sys.stderr
        yield _utf8(reader), _utf8(writer)
    finally:
        for number, copy in kept:
            os.dup2(copy, number)
            os.close(copy)
        sys.stdin, sys.stdout = real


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
