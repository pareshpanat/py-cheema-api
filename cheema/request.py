from __future__ import annotations

import asyncio
import http.cookies
import json
import math
import re
import sys
import time
from dataclasses import dataclass, field
from tempfile import SpooledTemporaryFile
from typing import Any, AsyncIterator, Dict, Optional
from urllib.parse import parse_qs

from .errors import HTTPError
from .models import _CHECK_ANNOTATED, _TEXT_BODY

MAX_QUERY_FIELDS = 2048
# Multipart text that belongs to no field or file: what comes before the first part, and one part's headers.
MAX_MULTIPART_HEADERS = 64 * 1024


class State:
    def __init__(self):
        self.__dict__["_store"] = {}

    def __getattr__(self, name: str):
        try:
            # Not self._store: a copy being built has none yet, and would ask here for it forever.
            return self.__dict__["_store"][name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value: Any):
        self._store[name] = value

    def __delattr__(self, name: str):
        try:
            del self._store[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __contains__(self, name: str) -> bool:
        return name in self._store

    def get(self, name: str, default: Any = None):
        return self._store.get(name, default)

    def __copy__(self) -> "State":
        other = State()
        other._store.update(self._store)
        return other


def session_state(scope: dict) -> Optional[dict]:
    """The session that ``SessionMiddleware`` loaded, shared by every copy of this scope.

    A mounted app works on a copy, and so does the app behind some middleware, so a change marked
    in the scope alone would never reach ``SessionMiddleware``. The scope's own ``cheema.session*``
    keys are kept up to date for code that reads them, and a change written straight into them
    counts too. ``None`` without ``SessionMiddleware``.
    """
    state = scope.get("cheema.session_state")
    if state is None or "data" not in state:
        return None
    seen = scope.get("cheema.session_seen")
    if seen is None or seen[0] != state["changes"]:
        share_session(scope, state)  # changed through another copy
        return state
    now = (scope.get("cheema.session"), scope.get("cheema.session_dirty"), scope.get("cheema.session_clear"), scope.get("cheema.session_rotate"))
    if now[0] is not seen[1] or now[1:] != seen[2:]:
        state.update(data=now[0] if isinstance(now[0], dict) else {}, dirty=bool(now[1]), clear=bool(now[2]), rotate=bool(now[3]))
        state["csrf_new"] = state["csrf_new"] and bool(now[1])
        state["changes"] += 1
        share_session(scope, state)
    return state


def share_session(scope: dict, state: dict) -> None:
    """Write the shared session state into this scope's own keys."""
    dirty = state["dirty"] or state["csrf_new"]
    scope["cheema.session"] = state["data"]
    scope["cheema.session_dirty"] = dirty
    scope["cheema.session_clear"] = state["clear"]
    scope["cheema.session_rotate"] = state["rotate"]
    scope["cheema.session_seen"] = (state["changes"], state["data"], dirty, state["clear"], state["rotate"])


def _change_session(scope: dict, data: dict, *, dirty: bool = True, clear: bool = False, rotate: Optional[bool] = None) -> None:
    state = session_state(scope)
    if state is not None:
        state.update(data=data, dirty=dirty, clear=clear, csrf_new=state["csrf_new"] and not clear)
        if rotate is not None:
            state["rotate"] = rotate
        state["changes"] += 1
        share_session(scope, state)
        return
    scope["cheema.session"] = data
    scope["cheema.session_dirty"] = dirty
    scope["cheema.session_clear"] = clear
    if rotate is not None:
        scope["cheema.session_rotate"] = rotate


def session_as_text(data: dict) -> Optional[str]:
    """What a session holds, to see later whether it was changed. ``None`` if that can't be told."""
    try:
        return json.dumps(data, default=repr)
    except Exception:  # whatever the repr() of something in it may raise
        return None


def note_csrf_read(scope: dict) -> None:
    """Remember that this reply may hold the visitor's CSRF token, so no cache keeps it for others."""
    state = scope.get("cheema.session_state")
    if state is not None:
        state["csrf_read"] = True


_COOKIE_ESCAPE = re.compile(r"\\(?:([0-3][0-7][0-7])|(.))")


def _cookie_value(raw: str) -> str:
    """Undo the quotes and escapes of a value ``set_cookie()`` wrote, and only of such a value."""
    if len(raw) < 2 or raw[0] != '"' or raw[-1] != '"':
        return raw
    # Not http.cookies._unquote(), which takes seconds for a long value on older Python versions.
    value = _COOKIE_ESCAPE.sub(lambda m: chr(int(m[1], 8)) if m[1] else m[2], raw[1:-1])
    return value if http.cookies._quote(value) == raw else raw


def _parse_cookies(lines: list[str]) -> Dict[str, str]:
    """All cookies of a request. HTTP/2 clients may spread them over several ``Cookie`` lines."""
    out: Dict[str, str] = {}
    for token in "; ".join(lines).split(";"):
        token = token.strip()
        if not token or "=" not in token:
            continue
        k, v = token.split("=", 1)
        out[k.strip()] = _cookie_value(v.strip())
    return out


_PARAM_MARK = re.compile(r'\\["\\]|[";]')


def _split_params(value: str) -> list[str]:
    """Split a header value at each ``;`` that isn't inside quotes."""
    if '"' not in value or ("\\" not in value and not any(";" in text for text in value.split('"')[1::2])):
        return value.split(";")
    parts: list[str] = []
    start, quoted = 0, False
    for m in _PARAM_MARK.finditer(value):
        mark = m.group()
        if mark == '"':
            quoted = not quoted
        elif mark == ";" and not quoted:
            parts.append(value[start : m.start()])
            start = m.end()
    if quoted:  # a quote that is never closed, such as a name that ends in a backslash
        return value.split(";")
    return [*parts, value[start:]]


def _parse_content_type(value: str):
    parts = [p.strip() for p in _split_params(value) if p.strip()]
    if not parts:
        return "", {}
    media_type = parts[0].lower()
    params: dict[str, str] = {}
    for p in parts[1:]:
        if "=" not in p:
            continue
        k, v = p.split("=", 1)
        params[k.strip().lower()] = v.strip().strip('"')
    return media_type, params

def _parse_disposition(value: str):
    parts = [p.strip() for p in _split_params(value) if p.strip()]
    disp = parts[0].lower() if parts else ""
    params: dict[str, str] = {}
    for p in parts[1:]:
        if "=" not in p:
            continue
        k, v = p.split("=", 1)
        params[k.strip().lower()] = v.strip().strip('"')
    return disp, params

def _scope_state(scope: dict) -> State:
    state = scope.get("state")
    if state is None:
        state = State()
        scope["state"] = state
        return state
    if isinstance(state, State):
        return state
    wrapped = State()
    if isinstance(state, dict):
        for k, v in state.items():
            setattr(wrapped, str(k), v)
    scope["state"] = wrapped
    return wrapped


@dataclass(slots=True)
class UploadFile:
    filename: str
    content_type: str
    file: Any
    size: int

    async def read(self) -> bytes:
        self.file.seek(0)
        return self.file.read()

    async def close(self):
        self.file.close()

    def seek(self, offset: int):
        """Move ``file`` to ``offset``, for code that reads ``file`` itself. ``read()`` always returns the whole file."""
        self.file.seek(offset)

    @property
    def spooled_to_disk(self) -> bool:
        return bool(getattr(self.file, "_rolled", False))

@dataclass(slots=True)
class WebSocket:
    scope: dict
    _receive: Any
    _send: Any
    path_params: Optional[Dict[str, str]] = None
    accepted: bool = False
    closed: bool = False
    _query_multi: Optional[Dict[str, list[str]]] = None
    _headers_multi: Optional[Dict[str, list[str]]] = None
    _cookies: Optional[Dict[str, str]] = None
    _last_activity: float = 0.0
    close_code: Optional[int] = None
    close_reason: Optional[str] = None

    def __post_init__(self):
        self._last_activity = time.monotonic()

    @property
    def path(self)->str: return self.scope["path"]

    @property
    def app(self):
        return self.scope.get("app")

    @property
    def state(self) -> State:
        return _scope_state(self.scope)

    @property
    def session(self) -> Dict[str, Any]:
        """The session ``SessionMiddleware`` loaded for this connection (read-only here)."""
        data = self.scope.get("cheema.session")
        return data if isinstance(data, dict) else {}

    @property
    def headers(self)->Dict[str,str]:
        out={}
        for k,v in self.headers_multi.items():
            out[k] = v[-1] if v else ""
        return out

    @property
    def headers_multi(self)->Dict[str,list[str]]:
        if self._headers_multi is not None:
            return self._headers_multi
        out: Dict[str, list[str]] = {}
        for k, v in self.scope.get("headers", []):
            name = k.decode("latin1").lower()
            out.setdefault(name, []).append(v.decode("latin1"))
        self._headers_multi = out
        return out

    @property
    def query_params_multi(self)->Dict[str,list[str]]:
        if self._query_multi is not None:
            return self._query_multi
        raw=self.scope.get("query_string", b"").decode("utf-8","ignore")
        try:
            parsed = parse_qs(raw, keep_blank_values=True, max_num_fields=MAX_QUERY_FIELDS)
        except ValueError as exc:
            raise HTTPError(413, "Too many query parameters", {"max_fields": MAX_QUERY_FIELDS}) from exc
        self._query_multi = {k: list(v) for k, v in parsed.items()}
        return self._query_multi

    @property
    def query_params(self)->Dict[str,str]:
        out={}
        for k,v in self.query_params_multi.items():
            out[k] = v[0] if v else ""
        return out

    @property
    def cookies(self)->Dict[str,str]:
        if self._cookies is not None:
            return self._cookies
        self._cookies = _parse_cookies(self.headers_multi.get("cookie", []))
        return self._cookies

    @property
    def requested_subprotocols(self) -> list[str]:
        raw = self.headers.get("sec-websocket-protocol", "")
        if not raw:
            return []
        return [x.strip() for x in raw.split(",") if x.strip()]

    @property
    def idle_seconds(self) -> float:
        return max(0.0, time.monotonic() - self._last_activity)

    def touch(self):
        self._last_activity = time.monotonic()

    def select_subprotocol(self, allowed: list[str]) -> Optional[str]:
        allowed_set = {x.strip().lower() for x in allowed}
        for requested in self.requested_subprotocols:
            if requested.lower() in allowed_set:
                return requested  # as the client wrote it: it refuses a spelling it didn't offer
        return None

    async def accept_subprotocol(self, allowed: list[str], fallback: Optional[str] = None):
        chosen = self.select_subprotocol(allowed)
        if chosen is None:
            chosen = fallback
        await self.accept(subprotocol=chosen)
        return chosen

    async def accept(self, subprotocol: Optional[str] = None):
        msg = {"type": "websocket.accept"}
        if subprotocol:
            msg["subprotocol"] = subprotocol
        await self._send(msg)
        self.accepted = True
        self.touch()

    async def receive(self):
        while True:
            event = await self._receive()
            if event.get("type") == "websocket.connect":
                continue
            self.touch()
            if event.get("type") == "websocket.disconnect":
                code = event.get("code")
                self.close_code = normalize_ws_close_code(code if isinstance(code, int) else 1000)
                reason = event.get("reason")
                self.close_reason = str(reason) if isinstance(reason, str) and reason else ws_close_reason(self.close_code)
                self.closed = True
            return event

    async def receive_text(self) -> str:
        event = await self.receive()
        if event.get("type") == "websocket.disconnect":
            raise RuntimeError("WebSocket disconnected")
        if "text" in event and event["text"] is not None:
            return event["text"]
        data = event.get("bytes", b"")
        return data.decode("utf-8", "ignore")

    async def receive_json(self):
        return json.loads(await self.receive_text())

    async def send_text(self, text: str):
        await self._send({"type": "websocket.send", "text": text})
        self.touch()

    async def send_bytes(self, data: bytes):
        await self._send({"type": "websocket.send", "bytes": bytes(data)})
        self.touch()

    async def send_json(self, data: Any):
        text = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
        if not text.isascii():
            try:
                text.encode("utf-8")
            except UnicodeEncodeError:  # half of a surrogate pair: only its JSON escape can be sent
                text = json.dumps(data, separators=(",", ":"))
        await self.send_text(text)

    async def send_ping(self, payload: str = "cheema:ping"):
        await self.send_text(payload)

    async def send_pong(self, payload: str = "cheema:pong"):
        await self.send_text(payload)

    async def receive_with_idle_timeout(self, timeout: float, close_code: int = 1001, reason: str = "Idle timeout"):
        try:
            return await asyncio.wait_for(self.receive(), timeout=float(timeout))
        except TimeoutError as exc:
            await self.close(close_code, reason=reason)
            raise exc

    def start_heartbeat(self, *, interval: float = 20.0, idle_timeout: float = 60.0, ping_payload: str = "cheema:ping", close_code: int = 1001, close_reason: str = "Idle timeout"):
        """Send ``ping_payload`` every ``interval`` seconds in a task, until the connection ends.

        A ping counts as activity, like every message in or out, so ``idle_timeout`` closes only
        a connection that was quiet for that long between two pings: it needs an ``interval``
        longer than ``idle_timeout``. To close clients that send nothing, read with
        ``receive_with_idle_timeout()``.
        """
        async def _runner():
            while not self.closed:
                await asyncio.sleep(float(interval))
                if self.closed:
                    return
                try:
                    if idle_timeout > 0 and self.idle_seconds >= float(idle_timeout):
                        await self.close(close_code, reason=close_reason)
                        return
                    await self.send_ping(ping_payload)
                except Exception:  # the client has gone; whoever reads from it is told
                    return
        return asyncio.create_task(_runner())

    async def close(self, code: int = 1000, reason: Optional[str] = None):
        if self.closed:
            return
        normalized = normalize_ws_close_code(code)
        message = {"type": "websocket.close", "code": normalized}
        if reason:
            message["reason"] = str(reason)
        await self._send(message)
        self.close_code = normalized
        self.close_reason = str(reason) if reason else ws_close_reason(normalized)
        self.closed = True

    async def close_with_reason(self, code: int = 1000, reason: Optional[str] = None):
        await self.close(code=code, reason=reason)


WS_CLOSE_REASONS: dict[int, str] = {
    1000: "Normal Closure",
    1001: "Going Away",
    1002: "Protocol Error",
    1003: "Unsupported Data",
    1007: "Invalid Payload Data",
    1008: "Policy Violation",
    1009: "Message Too Big",
    1010: "Mandatory Extension",
    1011: "Internal Error",
    1012: "Service Restart",
    1013: "Try Again Later",
    1014: "Bad Gateway",
}


def normalize_ws_close_code(code: int) -> int:
    try:
        value = int(code)
    except Exception:
        return 1000
    if value in WS_CLOSE_REASONS:
        return value
    if 3000 <= value <= 4999:
        return value
    return 1000


def ws_close_reason(code: int) -> str:
    normalized = normalize_ws_close_code(code)
    if 3000 <= normalized <= 4999 and normalized not in WS_CLOSE_REASONS:
        return "Application Defined"
    return WS_CLOSE_REASONS.get(normalized, "Normal Closure")


class ConnectionManager:
    """The open WebSockets of this process, to send a message to all of them or to a group.

    A broadcast goes to every client at the same time. One that hasn't taken a message after
    ``send_timeout`` seconds is removed and its connection closed (1013).
    """

    send_timeout: float = 10.0
    # How long a broadcast waits for its slowest clients before it leaves them to catch up on their own.
    _patience: float = 1.0

    def __init__(self):
        self._connections: dict[int, WebSocket] = {}
        self._groups: dict[str, set[int]] = {}
        self._behind: dict[int, asyncio.Task] = {}
        self._closing: set[asyncio.Task] = set()

    def _key(self, ws: WebSocket) -> int:
        return id(ws)

    @property
    def active_count(self) -> int:
        return len(self._connections)

    def list_groups(self) -> list[str]:
        return sorted(name for name, members in self._groups.items() if members)

    async def connect(self, ws: WebSocket, *, subprotocol: Optional[str] = None, groups: Optional[list[str]] = None):
        await ws.accept(subprotocol=subprotocol)
        self.add(ws, groups=groups)

    def add(self, ws: WebSocket, *, groups: Optional[list[str]] = None):
        key = self._key(ws)
        self._connections[key] = ws
        for group in groups or []:
            self.join(group, ws)

    def remove(self, ws: WebSocket):
        key = self._key(ws)
        self._connections.pop(key, None)
        for group_name in list(self._groups.keys()):
            members = self._groups[group_name]
            members.discard(key)
            if not members:
                self._groups.pop(group_name, None)

    async def disconnect(self, ws: WebSocket, code: int = 1000, reason: Optional[str] = None):
        self.remove(ws)
        if not ws.closed:
            await ws.close(code, reason=reason)

    def join(self, group: str, ws: WebSocket):
        key = self._key(ws)
        self._connections[key] = ws
        self._groups.setdefault(group, set()).add(key)

    def leave(self, group: str, ws: WebSocket):
        key = self._key(ws)
        members = self._groups.get(group)
        if members is None:
            return
        members.discard(key)
        if not members:
            self._groups.pop(group, None)

    async def send_text(self, ws: WebSocket, message: str):
        await ws.send_text(message)

    async def send_json(self, ws: WebSocket, payload: Any):
        await ws.send_json(payload)

    async def broadcast_text(self, message: str, *, group: Optional[str] = None, exclude: Optional[WebSocket] = None):
        await self._broadcast(lambda ws: ws.send_text(message), group=group, exclude=exclude)

    async def broadcast_json(self, payload: Any, *, group: Optional[str] = None, exclude: Optional[WebSocket] = None):
        await self._broadcast(lambda ws: ws.send_json(payload), group=group, exclude=exclude)

    async def _broadcast(self, sender, *, group: Optional[str], exclude: Optional[WebSocket]):
        exclude_key = self._key(exclude) if exclude is not None else None
        if group is None:
            keys = list(self._connections.keys())
        else:
            keys = list(self._groups.get(group, set()))

        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.send_timeout
        # Python 3.12 can run a task right away, and a message that goes out at once then costs no more than before.
        eager: dict[str, Any] = {"eager_start": True} if sys.version_info >= (3, 12) else {}
        sends: dict[asyncio.Task, WebSocket] = {}
        for key in keys:
            if exclude_key is not None and key == exclude_key:
                continue
            ws = self._connections.get(key)
            if ws is None:
                continue
            if ws.closed:
                self.remove(ws)
                continue
            earlier = self._behind.get(key)
            task = asyncio.Task(self._send_one(ws, sender, earlier), loop=loop, **eager)
            if task.done():
                continue
            if earlier is None:
                sends[task] = ws
            else:  # still busy with an earlier message: this one waits its turn, and nobody waits for it
                self._fall_behind(ws, task, deadline)
        if not sends:
            return
        try:
            _, slow = await asyncio.wait(sends, timeout=min(self._patience, self.send_timeout))
        except BaseException:
            for task in sends:
                task.cancel()
            raise
        for task in slow:
            self._fall_behind(sends[task], task, deadline)

    async def _send_one(self, ws: WebSocket, sender, earlier: Optional[asyncio.Task]):
        if earlier is not None:
            await asyncio.wait([earlier])
            if self._key(ws) not in self._connections:  # dropped, or gone, meanwhile
                return
        try:
            value = sender(ws)
            if asyncio.iscoroutine(value):
                await value
        except Exception:
            self.remove(ws)

    def _fall_behind(self, ws: WebSocket, task: asyncio.Task, deadline: float):
        key = self._key(ws)
        timer = asyncio.get_running_loop().call_at(deadline, self._drop, ws, task)
        self._behind[key] = task

        def done(_task: asyncio.Task):
            timer.cancel()
            if self._behind.get(key) is task:
                del self._behind[key]

        task.add_done_callback(done)

    def _drop(self, ws: WebSocket, task: asyncio.Task):
        if task.done():
            return
        self.remove(ws)
        task.cancel()
        closing = asyncio.ensure_future(self._close_slow(ws))
        self._closing.add(closing)  # the event loop itself keeps no hold on a task
        closing.add_done_callback(self._closing.discard)

    async def _close_slow(self, ws: WebSocket):
        try:
            async with asyncio.timeout(self.send_timeout):  # this may wait for the client as well
                await ws.close(1013, reason="Too slow")
        except Exception:
            pass

def _origin_for_scope(scope: dict, host_header: Optional[str]) -> str:
    scheme = str(scope.get("scheme") or "http")
    host = (host_header or "").strip()
    if not host:
        server = scope.get("server")
        if server:
            server_host, server_port = server[0], server[1]
            default_port = {"http": 80, "https": 443, "ws": 80, "wss": 443}.get(scheme)
            host = str(server_host) if server_port in (None, default_port) else f"{server_host}:{server_port}"
        else:
            host = "localhost"
    return f"{scheme}://{host}"

def _not_json(name: str):
    raise ValueError(f"{name} is not valid JSON")


def _finite_float(text: str) -> float:
    number = float(text)
    if not math.isfinite(number):
        raise ValueError(f"{text} is out of range")
    return number


@dataclass(slots=True)
class Request:
    scope: dict
    _body: Optional[bytes] = None
    path_params: Optional[Dict[str, str]] = None
    _query_multi: Optional[Dict[str, list[str]]] = None
    _headers_multi: Optional[Dict[str, list[str]]] = None
    _cookies: Optional[Dict[str, str]] = None
    _form_multi: Optional[Dict[str, list[Any]]] = None
    multipart_limits: Optional[dict[str, int]] = None
    _form_streamed: bool = False
    _route: Any = field(default=None, repr=False, compare=False)  # the route that is answering

    @property
    def method(self)->str: return self.scope["method"]
    @property
    def path(self)->str: return self.scope["path"]
    @property
    def app(self):
        return self.scope.get("app")

    @property
    def state(self) -> State:
        return _scope_state(self.scope)

    @property
    def base_url(self) -> str:
        """Scheme, host and root path the app is served at, e.g. ``https://api.example.com/api``."""
        return _origin_for_scope(self.scope, self.headers.get("host")) + str(self.scope.get("root_path") or "")

    def url_path_for(self, name: str, /, **path_params: Any) -> str:
        """Path of a named route, including the app's root path (mount prefix)."""
        app = self.app
        if app is None or not hasattr(app, "url_path_for"):
            raise RuntimeError("url_path_for() needs the request to be served by a Cheema app")
        return str(self.scope.get("root_path") or "") + app.url_path_for(name, **path_params)

    def url_for(self, name: str, /, **path_params: Any) -> str:
        """Absolute URL of a named route, e.g. ``request.url_for("read_item", item_id=3)``."""
        return _origin_for_scope(self.scope, self.headers.get("host")) + self.url_path_for(name, **path_params)

    @property
    def request_id(self)->Optional[str]:
        rid = self.scope.get("cheema.request_id")
        return str(rid) if rid is not None else None

    @property
    def csrf_token(self)->Optional[str]:
        token = self.scope.get("cheema.csrf_token")
        if token is None:
            return None
        note_csrf_read(self.scope)
        return str(token)

    @property
    def headers(self)->Dict[str,str]:
        out={}
        for k,v in self.headers_multi.items():
            out[k] = v[-1] if v else ""
        return out

    @property
    def headers_multi(self)->Dict[str,list[str]]:
        if self._headers_multi is not None:
            return self._headers_multi
        out: Dict[str, list[str]] = {}
        for k, v in self.scope.get("headers", []):
            name = k.decode("latin1").lower()
            out.setdefault(name, []).append(v.decode("latin1"))
        self._headers_multi = out
        return out

    @property
    def query_params(self)->Dict[str,str]:
        out={}
        for k,v in self.query_params_multi.items():
            out[k] = v[0] if v else ""
        return out

    @property
    def query_params_multi(self)->Dict[str,list[str]]:
        if self._query_multi is not None:
            return self._query_multi
        raw=self.scope.get("query_string", b"").decode("utf-8","ignore")
        try:
            parsed = parse_qs(raw, keep_blank_values=True, max_num_fields=MAX_QUERY_FIELDS)
        except ValueError as exc:
            raise HTTPError(413, "Too many query parameters", {"max_fields": MAX_QUERY_FIELDS}) from exc
        self._query_multi = {k: list(v) for k, v in parsed.items()}
        return self._query_multi

    @property
    def cookies(self)->Dict[str,str]:
        if self._cookies is not None:
            return self._cookies
        self._cookies = _parse_cookies(self.headers_multi.get("cookie", []))
        return self._cookies

    @property
    def session(self) -> Dict[str, Any]:
        state = session_state(self.scope)
        if state is not None:
            if state.get("look_for_changes") and "before" not in state:
                state["before"] = session_as_text(state["data"])
            return state["data"]
        data = self.scope.setdefault("cheema.session", {})
        if not isinstance(data, dict):
            data = {}
            self.scope["cheema.session"] = data
        return data

    def set_session(self, data: Dict[str, Any]):
        _change_session(self.scope, dict(data))

    def set_session_value(self, key: str, value: Any):
        data = self.session
        data[key] = value
        _change_session(self.scope, data)

    def rotate_session(self):
        """Give this visitor a new session id and keep their session data. Call it when someone signs in.

        With ``SessionMiddleware(backend=...)`` the session id is kept between requests, so an
        id an attacker planted in a victim's browser would become the victim's signed-in
        session. Rotating makes a new id, saves the data under it and deletes the old one.
        Without a backend the cookie holds the data itself and is re-issued on every change, so
        this only makes sure it is sent again.
        """
        _change_session(self.scope, dict(self.session), rotate=True)

    def clear_session(self):
        _change_session(self.scope, {}, dirty=False, clear=True, rotate=False)

    def _receiver(self, receive):
        """What to read the body with: ``receive``, or the one the app is answering this request with."""
        receive = receive or self.scope.get("cheema.receive")
        if receive is None:
            raise RuntimeError("the request body can't be read here without the ASGI receive function: pass it in")
        if self._form_streamed:
            raise RuntimeError(
                "the request body was already read as a multipart form, which isn't kept: "
                "call body() before the form is read, or use the form"
            )
        return receive

    async def stream(self, receive=None):
        if self._body is not None:
            yield self._body
            return
        receive = self._receiver(receive)
        chunks = []
        more = True
        while more:
            event=await receive()
            if event["type"]=="http.disconnect":
                # A server repeats this for every later call without waiting, so
                # reading on would spin and freeze every other request.
                raise HTTPError(400, "Client disconnected before the body was complete")
            if event["type"]!="http.request":
                continue
            chunk = event.get("body", b"")
            chunks.append(chunk)
            yield chunk
            more=bool(event.get("more_body", False))
        self._body=b"".join(chunks)

    async def body(self, receive=None)->bytes:
        if self._body is not None:
            return self._body
        chunks = []
        async for c in self.stream(receive):
            chunks.append(c)
        if self._body is None:
            self._body = b"".join(chunks)
        return self._body

    async def json(self, receive=None):
        b=await self.body(receive)
        if not b:
            return None
        try:
            if getattr(self.scope.get("app"), "strict_json", False):
                return json.loads(b.decode("utf-8"), parse_constant=_not_json, parse_float=_finite_float)
            return json.loads(b.decode("utf-8"))
        except json.JSONDecodeError as exc:
            where = {"line": exc.lineno, "column": exc.colno, "message": exc.msg}
            raise HTTPError(422, "Malformed JSON body", where) from exc
        except (ValueError, RecursionError) as exc:  # not UTF-8, not a finite number, or nested too deeply
            raise HTTPError(422, "Malformed JSON body") from exc

    def _limit(self, key: str, default: int):
        if not self.multipart_limits:
            return default
        return int(self.multipart_limits.get(key, default))

    async def form_multi(self, receive=None)->Dict[str,list[Any]]:
        if self._form_multi is not None:
            return self._form_multi
        content_type = self.headers.get("content-type", "")
        media_type, params = _parse_content_type(content_type)
        out: Dict[str, list[Any]] = {}

        max_fields = self._limit("max_fields", 1000)
        max_file_size = self._limit("max_file_size", 10_000_000)
        max_part_size = self._limit("max_part_size", 10_000_000)
        spool_threshold = self._limit("spool_threshold", 1_000_000)
        if media_type == "application/x-www-form-urlencoded":
            b = await self.body(receive)
            field_count = 0
            try:
                parsed = parse_qs(b.decode("utf-8", "ignore"), keep_blank_values=True, max_num_fields=max_fields)
            except ValueError as exc:
                raise HTTPError(413, "Too many form fields", {"max_fields": max_fields}) from exc
            for k, vals in parsed.items():
                field_count += len(vals)
                if field_count > max_fields:
                    raise HTTPError(413, "Too many form fields", {"max_fields": max_fields})
                out[k] = list(vals)
            self._form_multi = out
            return out
        if media_type != "multipart/form-data":
            self._form_multi = out
            return out
        boundary = params.get("boundary")
        if not boundary:
            self._form_multi = out
            return out
        if self._body is not None:
            chunks = [self._body]
            async def _receive_ignored():
                return {"type": "http.disconnect"}
            await self._parse_multipart_stream(chunks, out, boundary=boundary, max_fields=max_fields, max_file_size=max_file_size, max_part_size=max_part_size, spool_threshold=spool_threshold)
        else:
            receive = self._receiver(receive)
            self._form_streamed = True
            await self._parse_multipart_stream(self._iter_http_chunks(receive), out, boundary=boundary, max_fields=max_fields, max_file_size=max_file_size, max_part_size=max_part_size, spool_threshold=spool_threshold)
        self._form_multi = out
        return out

    async def form(self, receive=None)->Dict[str, Any]:
        multi = await self.form_multi(receive)
        out: Dict[str, Any] = {}
        for k, vals in multi.items():
            out[k] = vals if len(vals) > 1 else vals[0]
        return out

    async def parse_payload(self, receive=None, *, media_type: Optional[str] = None):
        content_type = media_type or self.headers.get("content-type", "")
        ctype, _ = _parse_content_type(content_type)
        if not ctype:
            ctype = "application/json"
        if _CHECK_ANNOTATED.get():
            _TEXT_BODY.set(not (ctype == "application/json" or ctype.endswith("+json")))
        if ctype == "application/json" or ctype.endswith("+json"):
            return await self.json(receive)
        if ctype == "application/x-www-form-urlencoded":
            b = await self.body(receive)
            max_fields = self._limit("max_fields", 1000)
            try:
                parsed = parse_qs(b.decode("utf-8", "ignore"), keep_blank_values=True, max_num_fields=max_fields)
            except ValueError as exc:
                raise HTTPError(413, "Too many form fields", {"max_fields": max_fields}) from exc
            out = {}
            for k, vals in parsed.items():
                out[k] = vals if len(vals) > 1 else vals[0]
            return out
        if ctype == "multipart/form-data":
            return await self.form(receive)
        if ctype.startswith("text/"):
            b = await self.body(receive)
            return b.decode("utf-8", "ignore")
        return await self.body(receive)

    async def _iter_http_chunks(self, receive) -> AsyncIterator[bytes]:
        while True:
            event = await receive()
            if event.get("type") != "http.request":
                if event.get("type") == "http.disconnect":
                    # Ending quietly would hand the handler half a file as if it were whole.
                    raise HTTPError(400, "Client disconnected before the body was complete")
                continue
            chunk = bytes(event.get("body", b""))
            if chunk:
                yield chunk
            if not event.get("more_body", False):
                return

    async def _parse_multipart_stream(self, chunks, out: Dict[str, list[Any]], *, boundary: str, max_fields: int, max_file_size: int, max_part_size: int, spool_threshold: int):
        delim = ("--" + boundary).encode("latin1")
        boundary_marker = b"\r\n" + delim
        buffer = b""
        iterator = chunks.__aiter__() if hasattr(chunks, "__aiter__") else iter(chunks)
        field_count = 0

        async def _next_chunk():
            if hasattr(iterator, "__anext__"):
                try:
                    return await iterator.__anext__()
                except StopAsyncIteration:
                    return None
            try:
                return next(iterator)
            except StopIteration:
                return None

        def _too_long():
            return HTTPError(413, "Multipart headers too large", {"max_header_size": MAX_MULTIPART_HEADERS})

        while True:
            start = buffer.find(delim)
            if start > MAX_MULTIPART_HEADERS or (start < 0 and len(buffer) > MAX_MULTIPART_HEADERS + len(delim)):
                raise _too_long()
            if start >= 0:
                buffer = buffer[start + len(delim):]
                break
            nxt = await _next_chunk()
            if nxt is None:
                return
            buffer += nxt

        if buffer.startswith(b"--"):
            return
        if buffer.startswith(b"\r\n"):
            buffer = buffer[2:]

        while True:
            while (end := buffer.find(b"\r\n\r\n")) < 0:
                if len(buffer) > MAX_MULTIPART_HEADERS + 3:
                    raise _too_long()
                nxt = await _next_chunk()
                if nxt is None:
                    return
                buffer += nxt
            if end > MAX_MULTIPART_HEADERS:
                raise _too_long()
            raw_headers, buffer = buffer[:end], buffer[end + 4:]
            headers: dict[str, str] = {}
            # Browsers send file names as UTF-8. Reading them that way is opt-in, since an app may
            # already decode the Latin-1 text it gets itself.
            utf8 = bool(getattr(self.scope.get("app"), "utf8_filenames", False))
            for line in raw_headers.split(b"\r\n"):
                if b":" not in line:
                    continue
                k, v = line.split(b":", 1)
                key = k.decode("latin1").lower().strip()
                try:
                    headers[key] = v.decode("utf-8" if utf8 and key == "content-disposition" else "latin1").strip()
                except UnicodeDecodeError:
                    headers[key] = v.decode("latin1").strip()
            disp, disp_params = _parse_disposition(headers.get("content-disposition", ""))
            # A part without a name can't be given to anyone: it is read past, and the others kept.
            name = disp_params.get("name") if disp == "form-data" else None
            field_count += 1
            if field_count > max_fields:
                raise HTTPError(413, "Too many form fields", {"max_fields": max_fields})

            filename = disp_params.get("filename") if name else None
            size = 0
            text_chunks: list[bytes] = []
            file_obj = SpooledTemporaryFile(max_size=spool_threshold, mode="w+b") if filename is not None else None

            while True:
                idx = buffer.find(boundary_marker)
                if idx >= 0:
                    data = buffer[:idx]
                    buffer = buffer[idx + 2:]  # now starts with --boundary
                    if data:
                        size += len(data)
                        if size > max_part_size:
                            raise HTTPError(413, "Multipart part too large", {"max_part_size": max_part_size})
                        if file_obj is not None:
                            if size > max_file_size:
                                raise HTTPError(413, "Uploaded file too large", {"max_file_size": max_file_size})
                            file_obj.write(data)
                        else:
                            text_chunks.append(data)
                    break
                keep = len(boundary_marker) + 8
                if len(buffer) > keep:
                    data = buffer[:-keep]
                    buffer = buffer[-keep:]
                    if data:
                        size += len(data)
                        if size > max_part_size:
                            raise HTTPError(413, "Multipart part too large", {"max_part_size": max_part_size})
                        if file_obj is not None:
                            if size > max_file_size:
                                raise HTTPError(413, "Uploaded file too large", {"max_file_size": max_file_size})
                            file_obj.write(data)
                        else:
                            text_chunks.append(data)
                nxt = await _next_chunk()
                if nxt is None:
                    data = buffer
                    buffer = b""
                    if data:
                        size += len(data)
                        if size > max_part_size:
                            raise HTTPError(413, "Multipart part too large", {"max_part_size": max_part_size})
                        if file_obj is not None:
                            if size > max_file_size:
                                raise HTTPError(413, "Uploaded file too large", {"max_file_size": max_file_size})
                            file_obj.write(data)
                        else:
                            text_chunks.append(data)
                    break
                buffer += nxt

            if file_obj is not None:
                file_obj.seek(0)
                value: Any = UploadFile(
                    filename=filename or "",
                    content_type=headers.get("content-type", "application/octet-stream"),
                    file=file_obj,
                    size=size,
                )
            else:
                value = b"".join(text_chunks).decode("utf-8", "ignore")
            if name:
                out.setdefault(name, []).append(value)

            if not buffer.startswith(delim):
                while not buffer.startswith(delim):
                    nxt = await _next_chunk()
                    if nxt is None:
                        return
                    buffer += nxt
            buffer = buffer[len(delim):]
            while len(buffer) < 2:  # whether this is the last boundary may come in the next chunk
                nxt = await _next_chunk()
                if nxt is None:
                    return
                buffer += nxt
            if buffer.startswith(b"--"):
                return
            if buffer.startswith(b"\r\n"):
                buffer = buffer[2:]
