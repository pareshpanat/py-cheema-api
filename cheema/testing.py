from __future__ import annotations

import asyncio
import json
import mimetypes
import time
from contextlib import contextmanager
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from string import punctuation
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlencode, urljoin, urlsplit
from uuid import uuid4

_UNSET = object()


def _split_path_and_query(path: str, params: dict | None) -> tuple[str, bytes]:
    clean_path, sep, embedded_qs = path.partition("?")
    pairs = parse_qsl(embedded_qs, keep_blank_values=True) if sep else []
    if params:
        for k, v in params.items():
            if isinstance(v, (list, tuple)):
                pairs.extend((k, item) for item in v)
            else:
                pairs.append((k, v))
    qs = urlencode(pairs).encode("utf-8") if pairs else b""
    return clean_path, qs


def _scope_path(path: str) -> dict[str, Any]:
    """The path as a server puts it in the scope: decoded, and as it was sent."""
    return {"path": unquote(path), "raw_path": quote(path, safe=punctuation).encode("ascii")}


def _store_cookie(jar: dict[str, str], header: str) -> None:
    """Keep or drop the cookie of one ``Set-Cookie`` header."""
    pair, *attributes = header.split(";")
    name, sep, value = pair.partition("=")
    if not sep:
        return
    expired = value in ("", '""')
    found = {k.strip().lower(): v.strip() for k, _, v in (a.partition("=") for a in attributes)}
    try:
        if "max-age" in found:
            expired = expired or int(found["max-age"]) <= 0
        elif "expires" in found:
            expired = expired or parsedate_to_datetime(found["expires"]).timestamp() <= time.time()
    except (TypeError, ValueError):
        pass  # a browser ignores an attribute it can't read
    if expired:
        jar.pop(name, None)
    else:
        jar[name] = value


def _redirected(response: TestResponse, method: str, path: str, sent: dict) -> tuple[str, str, dict] | None:
    """The method, path and arguments of the request a redirect asks for, or ``None`` when there
    is none, or when it leads to another site."""
    location = response.headers.get("location")
    if response.status_code not in (301, 302, 303, 307, 308) or not location:
        return None
    headers = sent["headers"] or {}
    host = next((v for k, v in headers.items() if k.lower() == "host"), None)
    url = urlsplit(urljoin(f"http://{host or 'testserver'}{path}", location))
    if url.hostname not in {"testserver", "localhost", "127.0.0.1", urlsplit(f"//{host or ''}").hostname}:
        return None
    path = url.path + (f"?{url.query}" if url.query else "")
    sent = {**sent, "params": None}
    if response.status_code not in (307, 308) and method.upper() != "HEAD":
        method = "GET"
        sent.update(json_body=None, data=None, content=None, headers={k: v for k, v in headers.items() if k.lower() != "content-type"})
    return method, path, sent


def _multipart_request(sent: dict, files: Any) -> dict:
    """The arguments of a request that carries ``files``."""
    if files is None:
        return sent
    if sent["json_body"] is not None or sent["content"] is not None or (sent["data"] is not None and not isinstance(sent["data"], dict)):
        raise TypeError("files= goes with a data= dict only")
    content, content_type = _encode_multipart(sent["data"] or {}, files)
    return {**sent, "data": None, "content": content, "headers": {**(sent["headers"] or {}), "content-type": content_type}}


def _pop_json_alias(kwargs: dict) -> None:
    if "json" in kwargs:
        if kwargs.get("json_body") is not None:
            raise TypeError("pass either 'json' or 'json_body', not both")
        kwargs["json_body"] = kwargs.pop("json")


@dataclass(slots=True)
class TestResponse:
    status_code: int
    headers: dict[str, str]
    content: bytes

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", "ignore")

    def json(self):
        if not self.content:
            return None
        return json.loads(self.content.decode("utf-8"))


def _encode_multipart(data: dict, files: Any) -> tuple[bytes, str]:
    """``files`` is ``{field: file}`` or ``[(field, file), ...]``, where a file is bytes, an open
    file, or ``(filename, bytes_or_file, content_type)``."""
    boundary = "cheema-test-" + uuid4().hex
    parts: list[bytes] = []

    def part(disposition: str, body: bytes, content_type: str | None = None):
        head = f"--{boundary}\r\nContent-Disposition: form-data; {disposition}\r\n"
        if content_type:
            head += f"Content-Type: {content_type}\r\n"
        parts.append(head.encode("utf-8") + b"\r\n" + body + b"\r\n")

    def quoted(value: Any) -> str:
        return str(value).replace("\\", "\\\\").replace('"', "%22").replace("\r", "%0D").replace("\n", "%0A")

    for name, value in data.items():
        for item in value if isinstance(value, (list, tuple)) else [value]:
            part(f'name="{quoted(name)}"', str(item).encode("utf-8"))
    for name, value in files.items() if isinstance(files, dict) else files:
        filename, content_type = getattr(value, "name", name), None
        if isinstance(value, tuple):
            filename, value, *rest = value
            content_type = rest[0] if rest else None
        if hasattr(value, "read"):
            value = value.read()
        if isinstance(value, str):
            value = value.encode("utf-8")
        filename = str(filename).replace("\\", "/").rsplit("/", 1)[-1]
        part(f'name="{quoted(name)}"; filename="{quoted(filename)}"', bytes(value), content_type or mimetypes.guess_type(filename)[0] or "application/octet-stream")
    parts.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class TestClient:
    __test__ = False

    def __init__(self, app):
        self.app = app
        self._cookies: dict[str, str] = {}
        self._entered = False
        self._override_stack: list[dict] = []
        self._runner: asyncio.Runner | None = None

    def _run(self, coro):
        # Inside `with TestClient(app)` every call shares one event loop, as under a real
        # server, so tasks and connections created at startup (a lifespan, a mounted app)
        # keep working across requests. Outside it, each call gets a fresh loop.
        if self._runner is not None:
            return self._runner.run(coro)
        return asyncio.run(coro)

    def __enter__(self):
        self._runner = asyncio.Runner()
        try:
            self._runner.run(self._lifespan_startup())
        except BaseException:
            self._runner.close()
            self._runner = None
            raise
        self._entered = True
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            self._run(self._lifespan_shutdown())
        finally:
            if self._runner is not None:
                self._runner.close()
                self._runner = None
            self._entered = False

    async def _lifespan_startup(self):
        sent = []
        recv_q = [{"type": "lifespan.startup"}]

        async def receive():
            if recv_q:
                return recv_q.pop(0)
            await asyncio.sleep(3600)
            return {"type": "lifespan.shutdown"}

        async def send(msg):
            sent.append(msg)

        task = asyncio.create_task(self.app({"type": "lifespan"}, receive, send))
        while True:
            if any(m.get("type") == "lifespan.startup.complete" for m in sent):
                break
            failed = [m for m in sent if m.get("type") == "lifespan.startup.failed"]
            if failed:
                reason = failed[0].get("message")
                raise RuntimeError(f"lifespan startup failed: {reason}" if reason else "lifespan startup failed")
            if task.done():
                break
            await asyncio.sleep(0)
        task.cancel()
        try:
            await task
        except BaseException:
            pass

    async def _lifespan_shutdown(self):
        sent = []
        recv_q = [{"type": "lifespan.shutdown"}]

        async def receive():
            if recv_q:
                return recv_q.pop(0)
            return {"type": "lifespan.shutdown"}

        async def send(msg):
            sent.append(msg)

        await self.app({"type": "lifespan"}, receive, send)
        while True:
            if any(m.get("type") == "lifespan.shutdown.complete" for m in sent):
                break
            if any(m.get("type") == "lifespan.shutdown.failed" for m in sent):
                raise RuntimeError("lifespan shutdown failed")
            await asyncio.sleep(0)

    def request(self, method: str, path: str, *, headers: dict[str, str] | None = None, params: dict[str, str] | None = None, json_body=None, json=_UNSET, data=None, content: bytes | str | None = None, files: Any = None, follow_redirects: bool = False) -> TestResponse:
        if json is not _UNSET:
            if json_body is not None:
                raise TypeError("pass either 'json' or 'json_body', not both")
            json_body = json
        sent = _multipart_request({"headers": headers, "params": params, "json_body": json_body, "data": data, "content": content}, files)
        response = self._run(self._request(method, path, **sent))
        for _ in range(10 if follow_redirects else 0):
            following = _redirected(response, method, path, sent)
            if following is None:
                break
            method, path, sent = following
            response = self._run(self._request(method, path, **sent))
        return response

    async def _request(self, method: str, path: str, *, headers: dict[str, str] | None = None, params: dict[str, str] | None = None, json_body=None, data=None, content: bytes | str | None = None) -> TestResponse:
        hdrs = {k.lower(): v for k, v in (headers or {}).items()}
        path, qs = _split_path_and_query(path, params)
        if json_body is not None:
            body = json.dumps(json_body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            hdrs.setdefault("content-type", "application/json")
        elif data is not None:
            if isinstance(data, dict):
                body = urlencode(data, doseq=True).encode("utf-8")
                hdrs.setdefault("content-type", "application/x-www-form-urlencoded")
            elif isinstance(data, bytes):
                body = data
            else:
                body = str(data).encode("utf-8")
        elif content is not None:
            body = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        else:
            body = b""

        if self._cookies:
            cookie = "; ".join(f"{k}={v}" for k, v in self._cookies.items())
            hdrs.setdefault("cookie", cookie)

        scope_headers = [(k.encode("latin1"), v.encode("latin1")) for k, v in hdrs.items()]
        sent = []
        scope = {
            "type": "http",
            "method": method.upper(),
            **_scope_path(path),
            "query_string": qs,
            "headers": scope_headers,
        }
        events = [{"type": "http.request", "body": body, "more_body": False}]
        ended = asyncio.Event()

        async def receive():
            if events:
                return events.pop(0)
            if scope.get("cheema.wait_for_disconnect"):
                await ended.wait()  # as a server does: the client is still reading
            return {"type": "http.disconnect"}

        async def send(msg):
            sent.append(msg)
            if msg["type"] == "http.response.body" and not msg.get("more_body"):
                ended.set()

        await self.app(scope, receive, send)
        start = next(x for x in sent if x["type"] == "http.response.start")
        body_bytes = b"".join(x.get("body", b"") for x in sent if x["type"] == "http.response.body")
        out_headers = {}
        for k, v in start.get("headers", []):
            key = k.decode("latin1").lower()
            out_headers[key] = v.decode("latin1")
            if key == "set-cookie":
                _store_cookie(self._cookies, out_headers[key])
        return TestResponse(status_code=int(start["status"]), headers=out_headers, content=body_bytes)

    def get(self, path: str, **kwargs):
        _pop_json_alias(kwargs)
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs):
        _pop_json_alias(kwargs)
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs):
        _pop_json_alias(kwargs)
        return self.request("PUT", path, **kwargs)

    def patch(self, path: str, **kwargs):
        _pop_json_alias(kwargs)
        return self.request("PATCH", path, **kwargs)

    def delete(self, path: str, **kwargs):
        _pop_json_alias(kwargs)
        return self.request("DELETE", path, **kwargs)

    def options(self, path: str, **kwargs):
        _pop_json_alias(kwargs)
        return self.request("OPTIONS", path, **kwargs)

    def head(self, path: str, **kwargs):
        _pop_json_alias(kwargs)
        return self.request("HEAD", path, **kwargs)

    @contextmanager
    def dependency_override(self, original, override):
        with self.app.override_dependency(original, override):
            yield

    @contextmanager
    def dependency_overrides(self, overrides: dict):
        with self.app.override_dependencies(overrides):
            yield

    @contextmanager
    def override_scope(self, name: str = "scope"):
        snapshot = dict(self.app.dependency_overrides)
        self._override_stack.append(snapshot)
        try:
            with self.app.override_scope(name):
                yield
        finally:
            prev = self._override_stack.pop() if self._override_stack else snapshot
            self.app.dependency_overrides = prev


class WebSocketTestSession:
    __test__ = False

    def __init__(self, app, scope: dict):
        self.app = app
        self.scope = scope
        self._to_app: asyncio.Queue[dict] = asyncio.Queue()
        self._from_app: asyncio.Queue[dict] = asyncio.Queue()
        self._prefetched: list[dict] = []
        self._task: asyncio.Task | None = None
        self.accepted = False
        self.closed = False
        self.subprotocol: str | None = None

    async def _receive(self):
        return await self._to_app.get()

    async def _send(self, msg):
        await self._from_app.put(msg)

    async def connect(self, *, timeout: float = 1.0):
        if self.accepted:
            return self  # websocket_connect() has connected; ``async with`` must not do it again
        await self._to_app.put({"type": "websocket.connect"})
        self._task = asyncio.create_task(self.app(self.scope, self._receive, self._send))
        while True:
            msg = await asyncio.wait_for(self._from_app.get(), timeout=timeout)
            typ = msg.get("type")
            if typ == "websocket.accept":
                self.accepted = True
                self.subprotocol = msg.get("subprotocol")
                return self
            if typ == "websocket.close":
                self.closed = True
                raise RuntimeError("WebSocket connection closed during handshake")
            self._prefetched.append(msg)

    async def __aenter__(self):
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.close()

    async def send_text(self, text: str):
        await self._to_app.put({"type": "websocket.receive", "text": text})

    async def send_bytes(self, data: bytes):
        await self._to_app.put({"type": "websocket.receive", "bytes": bytes(data)})

    async def send_json(self, data):
        await self.send_text(json.dumps(data, separators=(",", ":"), ensure_ascii=False))

    async def receive(self):
        if self._prefetched:
            msg = self._prefetched.pop(0)
        else:
            msg = await self._from_app.get()
        if msg.get("type") == "websocket.close":
            self.closed = True
        return msg

    async def receive_text(self) -> str:
        while True:
            msg = await self.receive()
            typ = msg.get("type")
            if typ == "websocket.send":
                text = msg.get("text")
                if text is not None:
                    return str(text)
                data = msg.get("bytes", b"")
                return bytes(data).decode("utf-8", "ignore")
            if typ == "websocket.close":
                raise RuntimeError("WebSocket closed")

    async def receive_json(self):
        return json.loads(await self.receive_text())

    async def close(self, code: int = 1000):
        if self.closed:
            return
        await self._to_app.put({"type": "websocket.disconnect", "code": int(code)})
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=1.0)
            except TimeoutError:
                self._task.cancel()
                try:
                    await self._task
                except BaseException:
                    pass
        self.closed = True


class AsyncTestClient:
    __test__ = False

    def __init__(self, app):
        self.app = app
        self._cookies: dict[str, str] = {}
        self._entered = False
        self._override_stack: list[dict] = []

    async def __aenter__(self):
        await self._lifespan_startup()
        self._entered = True
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self._lifespan_shutdown()
        self._entered = False

    async def _lifespan_startup(self):
        sent = []
        recv_q = [{"type": "lifespan.startup"}]

        async def receive():
            if recv_q:
                return recv_q.pop(0)
            await asyncio.sleep(3600)
            return {"type": "lifespan.shutdown"}

        async def send(msg):
            sent.append(msg)

        task = asyncio.create_task(self.app({"type": "lifespan"}, receive, send))
        while True:
            if any(m.get("type") == "lifespan.startup.complete" for m in sent):
                break
            failed = [m for m in sent if m.get("type") == "lifespan.startup.failed"]
            if failed:
                reason = failed[0].get("message")
                raise RuntimeError(f"lifespan startup failed: {reason}" if reason else "lifespan startup failed")
            if task.done():
                break
            await asyncio.sleep(0)
        task.cancel()
        try:
            await task
        except BaseException:
            pass

    async def _lifespan_shutdown(self):
        sent = []
        recv_q = [{"type": "lifespan.shutdown"}]

        async def receive():
            if recv_q:
                return recv_q.pop(0)
            return {"type": "lifespan.shutdown"}

        async def send(msg):
            sent.append(msg)

        await self.app({"type": "lifespan"}, receive, send)
        while True:
            if any(m.get("type") == "lifespan.shutdown.complete" for m in sent):
                break
            if any(m.get("type") == "lifespan.shutdown.failed" for m in sent):
                raise RuntimeError("lifespan shutdown failed")
            await asyncio.sleep(0)

    def _apply_cookie_jar(self, headers: dict[str, str]):
        if self._cookies:
            cookie = "; ".join(f"{k}={v}" for k, v in self._cookies.items())
            headers.setdefault("cookie", cookie)

    def _update_cookie_jar(self, response_headers: list[tuple[bytes, bytes]]):
        for k, v in response_headers:
            if k.decode("latin1").lower() == "set-cookie":
                _store_cookie(self._cookies, v.decode("latin1"))

    async def request(self, method: str, path: str, *, headers: dict[str, str] | None = None, params: dict[str, str] | None = None, json_body=None, data=None, content: bytes | str | None = None, files: Any = None, follow_redirects: bool = False, **extra) -> TestResponse:
        if "json" in extra:
            if json_body is not None:
                raise TypeError("pass either 'json' or 'json_body', not both")
            json_body = extra.pop("json")
        if extra:
            raise TypeError(f"request() got unexpected keyword arguments: {sorted(extra)}")
        sent = _multipart_request({"headers": headers, "params": params, "json_body": json_body, "data": data, "content": content}, files)
        response = await self._request(method, path, **sent)
        for _ in range(10 if follow_redirects else 0):
            following = _redirected(response, method, path, sent)
            if following is None:
                break
            method, path, sent = following
            response = await self._request(method, path, **sent)
        return response

    async def _request(self, method: str, path: str, *, headers: dict[str, str] | None = None, params: dict[str, str] | None = None, json_body=None, data=None, content: bytes | str | None = None) -> TestResponse:
        hdrs = {k.lower(): v for k, v in (headers or {}).items()}
        path, qs = _split_path_and_query(path, params)
        if json_body is not None:
            body = json.dumps(json_body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            hdrs.setdefault("content-type", "application/json")
        elif data is not None:
            if isinstance(data, dict):
                body = urlencode(data, doseq=True).encode("utf-8")
                hdrs.setdefault("content-type", "application/x-www-form-urlencoded")
            elif isinstance(data, bytes):
                body = data
            else:
                body = str(data).encode("utf-8")
        elif content is not None:
            body = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        else:
            body = b""

        self._apply_cookie_jar(hdrs)
        scope_headers = [(k.encode("latin1"), v.encode("latin1")) for k, v in hdrs.items()]
        sent = []
        scope = {
            "type": "http",
            "method": method.upper(),
            **_scope_path(path),
            "query_string": qs,
            "headers": scope_headers,
        }
        events = [{"type": "http.request", "body": body, "more_body": False}]
        ended = asyncio.Event()

        async def receive():
            if events:
                return events.pop(0)
            if scope.get("cheema.wait_for_disconnect"):
                await ended.wait()  # as a server does: the client is still reading
            return {"type": "http.disconnect"}

        async def send(msg):
            sent.append(msg)
            if msg["type"] == "http.response.body" and not msg.get("more_body"):
                ended.set()

        await self.app(scope, receive, send)
        start = next(x for x in sent if x["type"] == "http.response.start")
        body_bytes = b"".join(x.get("body", b"") for x in sent if x["type"] == "http.response.body")
        self._update_cookie_jar(start.get("headers", []))
        out_headers = {}
        for k, v in start.get("headers", []):
            out_headers[k.decode("latin1").lower()] = v.decode("latin1")
        return TestResponse(status_code=int(start["status"]), headers=out_headers, content=body_bytes)

    async def get(self, path: str, **kwargs):
        _pop_json_alias(kwargs)
        return await self.request("GET", path, **kwargs)

    async def post(self, path: str, **kwargs):
        _pop_json_alias(kwargs)
        return await self.request("POST", path, **kwargs)

    async def put(self, path: str, **kwargs):
        _pop_json_alias(kwargs)
        return await self.request("PUT", path, **kwargs)

    async def patch(self, path: str, **kwargs):
        _pop_json_alias(kwargs)
        return await self.request("PATCH", path, **kwargs)

    async def delete(self, path: str, **kwargs):
        _pop_json_alias(kwargs)
        return await self.request("DELETE", path, **kwargs)

    async def options(self, path: str, **kwargs):
        _pop_json_alias(kwargs)
        return await self.request("OPTIONS", path, **kwargs)

    async def head(self, path: str, **kwargs):
        _pop_json_alias(kwargs)
        return await self.request("HEAD", path, **kwargs)

    async def websocket_connect(self, path: str, *, headers: dict[str, str] | None = None, params: dict[str, str] | None = None, subprotocols: list[str] | None = None):
        hdrs = {k.lower(): v for k, v in (headers or {}).items()}
        self._apply_cookie_jar(hdrs)
        if subprotocols:
            hdrs["sec-websocket-protocol"] = ",".join(subprotocols)
        path, query_string = _split_path_and_query(path, params)
        scope = {
            "type": "websocket",
            **_scope_path(path),
            "query_string": query_string,
            "subprotocols": list(subprotocols or []),
            "headers": [(k.encode("latin1"), v.encode("latin1")) for k, v in hdrs.items()],
        }
        session = WebSocketTestSession(self.app, scope)
        await session.connect()
        return session

    @contextmanager
    def dependency_override(self, original, override):
        with self.app.override_dependency(original, override):
            yield

    @contextmanager
    def dependency_overrides(self, overrides: dict):
        with self.app.override_dependencies(overrides):
            yield

    @contextmanager
    def override_scope(self, name: str = "scope"):
        snapshot = dict(self.app.dependency_overrides)
        self._override_stack.append(snapshot)
        try:
            with self.app.override_scope(name):
                yield
        finally:
            prev = self._override_stack.pop() if self._override_stack else snapshot
            self.app.dependency_overrides = prev


class MCPError(Exception):
    """A JSON-RPC error from the MCP endpoint: ``code``, ``message`` and ``data``."""

    def __init__(self, code: int, message: str, data=None, status: int = 200):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.data = data
        self.status = status


class MCPTestClient:
    """Calls an app's MCP endpoint the way an agent does, without a running server.

    ``MCPTestClient(app)`` speaks the 2026-07-28 protocol to the endpoint at ``path`` with the
    right headers, so tests go through the same checks as a real client. Use it as a context
    manager to run the app's startup and shutdown. ``token`` is sent as a bearer token and
    ``headers`` with every request. A JSON-RPC error raises ``MCPError``; a tool's own error
    comes back as a result with ``isError`` set, as it does for an agent.

    ``call_tool`` takes ``progress=``, called with each progress notification's params, and
    ``answer=``, which plays the user when a tool asks something: it gets the question's params
    and returns True (accept), False (decline), None (close) or a dict of form values.
    """

    __test__ = False
    PROTOCOL_VERSION = "2026-07-28"

    def __init__(self, app, path: str = "/mcp", *, token: str | None = None, headers: dict[str, str] | None = None):
        self.app = app
        self.path = path
        self.client = TestClient(app)
        self.headers = dict(headers or {})
        if token:
            self.headers["authorization"] = f"Bearer {token}"
        self._next_id = 0

    def __enter__(self):
        self.client.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self.client.__exit__(exc_type, exc, tb)

    def request(self, method: str, params: dict | None = None) -> dict:
        """Send one request and return its ``result``."""
        message, headers = self._message(method, params)
        resp = self.client.post(self.path, json=message, headers=headers)
        try:
            body = resp.json()
        except ValueError:
            raise MCPError(-32603, f"HTTP {resp.status_code} without JSON", status=resp.status_code) from None
        return self._result(body, resp.status_code)

    def _message(self, method: str, params: dict | None) -> tuple[dict, dict]:
        from .mcp.protocol import META_PROTOCOL_VERSION, request_headers

        self._next_id += 1
        params = dict(params or {})
        meta = dict(params.get("_meta") or {})
        meta.setdefault(META_PROTOCOL_VERSION, self.PROTOCOL_VERSION)
        params["_meta"] = meta
        message = {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params}
        return message, {**request_headers(message), **self.headers}

    @staticmethod
    def _result(body, status: int) -> dict:
        if not isinstance(body, dict) or "jsonrpc" not in body:
            raise MCPError(-32603, f"HTTP {status}: {body}", status=status)
        if "error" in body:
            err = body["error"]
            raise MCPError(err.get("code", -32603), err.get("message", ""), err.get("data"), status=status)
        return body["result"]

    def _request_streaming(self, method: str, params: dict, progress) -> dict:
        from .mcp.stdio import post

        message, headers = self._message(method, params)
        headers = {"accept": "application/json, text/event-stream", **headers}

        def on_message(out: dict) -> None:
            if out.get("method") == "notifications/progress" and progress is not None:
                progress(out["params"])

        lowered = {k.lower(): v for k, v in headers.items() if k.lower() not in ("accept", "content-type", "content-length")}
        status, raw = self.client._run(post(self.app, self.path, json.dumps(message).encode("utf-8"), lowered, on_message=on_message))
        try:
            body = json.loads(raw)
        except ValueError:
            raise MCPError(-32603, f"HTTP {status} without JSON", status=status) from None
        return self._result(body, status)

    def list_tools(self) -> list[dict]:
        return self.request("tools/list")["tools"]

    def tool_names(self) -> list[str]:
        return [t["name"] for t in self.list_tools()]

    def call_tool(self, name: str, arguments: dict | None = None, *, progress=None, answer=None) -> dict:
        """The tool's result: ``content``, ``isError`` and, for JSON replies, ``structuredContent``."""
        params: dict = {"name": name, "arguments": arguments or {}}
        if progress is None and answer is None:
            return self.request("tools/call", params)
        meta: dict = {}
        if progress is not None:
            meta["progressToken"] = f"test-{self._next_id + 1}"
        if answer is not None:
            meta["io.modelcontextprotocol/clientCapabilities"] = {"elicitation": {}}
        sent = dict(params, _meta=meta)
        for _ in range(20):
            result = self._request_streaming("tools/call", sent, progress)
            if result.get("resultType") != "input_required":
                return result
            responses = {}
            for key, question in (result.get("inputRequests") or {}).items():
                reply = answer(question["params"])
                if reply is None:
                    responses[key] = {"action": "cancel"}
                elif reply is False:
                    responses[key] = {"action": "decline"}
                else:
                    responses[key] = {"action": "accept", "content": {} if reply is True else dict(reply)}
            sent = dict(params, _meta=meta, inputResponses=responses, requestState=result.get("requestState"))
        raise MCPError(-32603, "the tool kept asking for input")

    def list_resources(self) -> list[dict]:
        return self.request("resources/list")["resources"]

    def list_resource_templates(self) -> list[dict]:
        return self.request("resources/templates/list")["resourceTemplates"]

    def read_resource(self, uri: str) -> list[dict]:
        """The resource's ``contents``."""
        return self.request("resources/read", {"uri": uri})["contents"]

    def list_prompts(self) -> list[dict]:
        return self.request("prompts/list")["prompts"]

    def get_prompt(self, name: str, arguments: dict | None = None) -> dict:
        return self.request("prompts/get", {"name": name, "arguments": arguments or {}})
