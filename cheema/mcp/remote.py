"""Tools from another MCP server, offered through the app's own endpoint.

``mcp.add_remote(url, ...)`` connects to an MCP server over Streamable HTTP, lists its tools
and offers the ones you choose under a prefix. A call to one of them is sent on to that server
and its answer comes back as it is, so the app's sign-in, audit log, timeouts and reply cap
still sit in front of it. ``mcp.add_databricks_genie()`` and ``mcp.add_snowflake_cortex()``
fill in the address and headers for Databricks Genie and Snowflake's managed MCP servers.

The connection uses only the standard library (``urllib``), so it needs no extra package. It
speaks the ``initialize`` handshake (2025-11-25 and older), keeps the ``Mcp-Session-Id`` a
server hands out, and reads answers sent as JSON or as server-sent events. It never follows a
redirect, so a token is only ever sent to the address you gave.

Each token gets its own session and its own list of tools, so when ``token`` is a function of
the request (for tokens issued per user), one user's session or tools are never used for
another.

Tools are pinned: each tool's name, description and schemas are fingerprinted, and a tool whose
definition changes after it was first listed (or that doesn't match ``pins=``, the fingerprints
you approved) is refused and logged as ``mcp.remote_tool_changed``, so a server can't slip new
instructions to the agent in a tool description.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import fnmatch
import hashlib
import hmac
import http.client
import inspect
import json
import os
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from typing import Any, Callable, Iterable, Mapping, Optional, Union
from urllib.parse import quote, urlsplit

from ..logs import log_event

CLIENT_VERSION = "2025-11-25"
MAX_REPLY_BYTES = 10 * 1024 * 1024
LIST_TIMEOUT = 15.0
RETRY_AFTER_FAILURE = 30.0
MAX_SESSIONS = 256
TokenSource = Union[str, Callable[..., Any], None]

_executor: Optional[concurrent.futures.ThreadPoolExecutor] = None


def _pool() -> concurrent.futures.ThreadPoolExecutor:
    # Calls to other servers can run for minutes; a pool of their own keeps them from using up
    # the threads the rest of the app shares (asyncio.to_thread).
    global _executor
    if _executor is None:
        _executor = concurrent.futures.ThreadPoolExecutor(max_workers=32, thread_name_prefix="cheema-mcp-remote")
    return _executor


class RemoteError(Exception):
    """The other server couldn't be reached, or answered with an error. ``refused`` is True when
    it turned down our credentials, so asking again won't help."""

    def __init__(self, message: str, *, refused: bool = False):
        super().__init__(message)
        self.refused = refused


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # urllib then raises HTTPError with the 3xx status


_OPENER = urllib.request.build_opener(_NoRedirect)


class _Session:
    __slots__ = ("session_id", "protocol", "tools", "listed_at", "failed_at", "refused", "lock")

    def __init__(self) -> None:
        self.session_id: Optional[str] = None
        self.protocol: Optional[str] = None
        self.tools: Optional[list[dict[str, Any]]] = None
        self.listed_at = 0.0
        self.failed_at = 0.0
        self.refused = False
        self.lock = asyncio.Lock()


class _SessionExpired(Exception):
    pass


class _TooLarge(Exception):
    pass


def _takes_request(fn: Callable[..., Any]) -> bool:
    try:
        params = list(inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):
        return False
    positional = [p for p in params if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    if any(p.default is p.empty for p in positional) or any(p.kind is p.VAR_POSITIONAL for p in params):
        return True
    return len(positional) == 1 and positional[0].name == "request"  # def token(request=None)


class RemoteServer:
    """One upstream MCP server: its address, how to sign in, and which tools to offer."""

    def __init__(
        self,
        url: str,
        *,
        name: str,
        prefix: str = "",
        token: TokenSource = None,
        headers: Optional[dict[str, str]] = None,
        include: Union[str, Iterable[str]] = "*",
        exclude: Iterable[str] = (),
        read_only: Union[bool, Iterable[str], None] = None,
        timeout: float = 120.0,
        list_ttl: float = 300.0,
        pin: bool = True,
        pins: Union[None, str, "os.PathLike[str]", Mapping[str, str]] = None,
    ):
        parts = urlsplit(url)
        if parts.scheme not in ("https", "http") or not parts.netloc:
            raise ValueError(f"the remote MCP server URL must be an absolute http(s) URL, not {url!r}")
        if parts.scheme == "http" and parts.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise ValueError("the remote MCP server URL must use https (http is allowed only for localhost)")
        if parts.username or parts.password:
            raise ValueError("put credentials in token= or headers=, not in the URL")
        if token is not None and not isinstance(token, str) and not callable(token):
            raise TypeError("token must be a string or a function that returns one")
        if timeout <= 0:
            raise ValueError("timeout must be greater than 0")
        self.url = url
        self.name = name
        self.prefix = prefix
        self.token = token
        self._token_takes_request = callable(token) and _takes_request(token)
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        if "authorization" in self.headers and token is not None:
            raise ValueError("pass the token as token= or as an Authorization header, not both")
        self.include = (include,) if isinstance(include, str) else tuple(include)
        self.exclude = tuple(exclude)
        if read_only is None or isinstance(read_only, bool):
            self.read_only: Union[bool, frozenset[str], None] = read_only
        else:
            self.read_only = frozenset(read_only)
        self.timeout = float(timeout)
        self.list_timeout = min(self.timeout, LIST_TIMEOUT)
        self.list_ttl = float(list_ttl)
        self._sessions: OrderedDict[str, _Session] = OrderedDict()
        self._next_id = 0
        # Tool pinning: a tool's name, description and schemas are fingerprinted. With pins= only
        # the approved fingerprints are offered; otherwise the first one seen in this process is
        # kept, and a tool whose definition changes later is refused until approved().
        self.pin = bool(pin) or pins is not None
        self._pins_path: Optional[str] = None
        self._approved: Optional[dict[str, str]] = None
        if pins is not None:
            if isinstance(pins, Mapping):
                self._approved = {str(k): str(v) for k, v in pins.items()}
            else:
                self._pins_path = os.fspath(pins)
                self._approved = _read_pins(self._pins_path)
        self._first_seen: dict[str, str] = {}
        self._latest: dict[str, str] = {}
        self._refusals_logged: set[str] = set()

    def __repr__(self) -> str:
        return f"RemoteServer(name={self.name!r}, url={self.url!r})"

    # -- choosing tools ----------------------------------------------------------------------
    def wanted(self, tool_name: str) -> bool:
        if any(fnmatch.fnmatchcase(tool_name, pattern) for pattern in self.exclude):
            return False
        return any(fnmatch.fnmatchcase(tool_name, pattern) for pattern in self.include)

    # -- pinning -----------------------------------------------------------------------------
    def check_pin(self, definition: dict[str, Any]) -> Optional[str]:
        """Why a tool's definition isn't trusted (and isn't offered), or ``None`` when it is."""
        name = str(definition.get("name"))
        digest = fingerprint(definition)
        self._latest[name] = digest
        if not self.pin:
            return None
        if self._approved is not None:
            expected = self._approved.get(name)
            if expected is None:
                reason = "it isn't in the approved pins; approve it with approve() after checking it"
            elif not hmac.compare_digest(expected, digest):
                reason = "its name, description or schema changed since it was approved"
            else:
                return None
        else:
            first = self._first_seen.setdefault(name, digest)
            if hmac.compare_digest(first, digest):
                return None
            reason = "its name, description or schema changed since it was first listed"
        key = f"{name}:{digest}"
        if key not in self._refusals_logged:
            self._refusals_logged.add(key)
            log_event("mcp.remote_tool_changed", level=40, server=self.name, tool=name, reason=reason, fingerprint=digest)
        return reason

    def pins(self) -> dict[str, str]:
        """The fingerprint of each tool as last listed, to review and save as approved pins."""
        return dict(sorted(self._latest.items()))

    def approve(self, *names: str) -> dict[str, str]:
        """Trust the tools' current definitions (all listed tools when no names are given).

        With ``pins=`` a file, the file is written too. Returns the approved pins.
        """
        chosen = names or tuple(self._latest)
        unknown = [n for n in chosen if n not in self._latest]
        if unknown:
            raise KeyError(f"no listed tool named {', '.join(unknown)}; list the tools first")
        if self._approved is None and self._pins_path is None:
            for n in chosen:
                self._first_seen[n] = self._latest[n]
            return dict(self._first_seen)
        approved = dict(self._approved or {})
        for n in chosen:
            approved[n] = self._latest[n]
        self._approved = approved
        if self._pins_path is not None:
            _write_pins(self._pins_path, approved)
        return dict(approved)

    def is_read_only(self, definition: dict[str, Any]) -> bool:
        """Read-only when the app vouches for it (``read_only=``) or the server marks it so."""
        if self.read_only is True:
            return True
        if isinstance(self.read_only, frozenset) and definition.get("name") in self.read_only:
            return True
        annotations = definition.get("annotations") or {}
        return annotations.get("readOnlyHint") is True

    # -- signing in --------------------------------------------------------------------------
    async def resolve_token(self, request: Any = None) -> Optional[str]:
        """The token for this call: the string, or what the function returns (it may be async
        and may take the incoming ``Request``)."""
        source = self.token
        value: Any = source
        if callable(source):
            value = source(request) if self._token_takes_request else source()
            if inspect.isawaitable(value):
                value = await value
        token = str(value).strip() if value else ""  # one read from a file often ends in a newline
        if any(c < " " or c == "\x7f" or c > "\xff" for c in token):
            # http.client would refuse it too, with the token in its message
            raise RemoteError(f"the token for the {self.name} MCP server holds characters a header can't carry")
        return token or None

    def _session(self, token: Optional[str]) -> _Session:
        key = hashlib.sha256(token.encode("utf-8")).hexdigest() if token else ""
        session = self._sessions.get(key)
        if session is None:
            session = self._sessions[key] = _Session()
            while len(self._sessions) > MAX_SESSIONS:
                self._sessions.popitem(last=False)
        else:
            self._sessions.move_to_end(key)
        return session

    # -- talking to the server ---------------------------------------------------------------
    def _headers(self, session: _Session, token: Optional[str]) -> dict[str, str]:
        headers = {"content-type": "application/json", "accept": "application/json, text/event-stream", "user-agent": "cheema-mcp"}
        headers.update(self.headers)
        if token:
            headers["authorization"] = f"Bearer {token}"
        if session.session_id:
            headers["mcp-session-id"] = session.session_id
        if session.protocol:
            headers["mcp-protocol-version"] = session.protocol
        return headers

    def _too_large(self) -> RemoteError:
        return RemoteError(f"the {self.name} MCP server sent a reply over {MAX_REPLY_BYTES // (1024 * 1024)} MB")

    def _unreadable(self, exc: BaseException) -> RemoteError:
        # the message of some of these holds the header or body they are about
        detail = str(exc) if isinstance(exc, OSError) else type(exc).__name__
        return RemoteError(f"the {self.name} MCP server stopped answering: {detail}")

    def _post_sync(self, body: bytes, headers: dict[str, str], request_id: Any, timeout: float, on_progress: Optional[Callable[[dict[str, Any]], None]] = None) -> tuple[int, dict[str, str], Optional[dict[str, Any]]]:
        request = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
        try:
            resp = _OPENER.open(request, timeout=timeout)  # noqa: S310 (the URL is checked to be http(s))
        except urllib.error.HTTPError as exc:
            status = exc.code
            resp_headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
            if 300 <= status < 400:
                raise RemoteError(f"the {self.name} MCP server redirected the request (HTTP {status}); give its final address") from None
            try:
                raw = exc.read(MAX_REPLY_BYTES) if exc.fp is not None else b""
            except (OSError, http.client.HTTPException, ValueError) as broken:
                raise self._unreadable(broken) from None
            return status, resp_headers, _parse_json(raw)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RemoteError(f"couldn't reach the {self.name} MCP server: {getattr(exc, 'reason', exc)}") from None
        except (http.client.HTTPException, ValueError) as exc:
            # not an HTTP answer, or a header that can't be sent; the message may hold that header
            raise RemoteError(f"couldn't talk to the {self.name} MCP server: {type(exc).__name__}") from None
        deadline = time.monotonic() + timeout
        with resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            try:
                if "text/event-stream" in resp_headers.get("content-type", ""):
                    answer = _read_event_stream(resp, request_id, on_progress, deadline=deadline)
                else:
                    answer = _parse_json(_read_all(resp, deadline))
            except _TooLarge:
                raise self._too_large() from None
            except (OSError, http.client.HTTPException, ValueError) as exc:
                raise self._unreadable(exc) from None
            return resp.status, resp_headers, answer

    async def _send(self, session: _Session, token: Optional[str], message: dict[str, Any], timeout: float, on_progress: Optional[Callable[[dict[str, Any]], None]] = None) -> Optional[dict[str, Any]]:
        headers = self._headers(session, token)
        body = json.dumps(message).encode("utf-8")
        loop = asyncio.get_running_loop()
        status, resp_headers, answer = await loop.run_in_executor(_pool(), self._post_sync, body, headers, message.get("id"), timeout, on_progress)
        if resp_headers.get("mcp-session-id"):
            session.session_id = resp_headers["mcp-session-id"]
        if "id" not in message:
            return None
        if status in (401, 403):
            raise RemoteError(f"the {self.name} MCP server refused the credentials (HTTP {status})", refused=True)
        if status == 404 and session.session_id and message.get("method") != "initialize":
            raise _SessionExpired()
        if answer is None:
            raise RemoteError(f"the {self.name} MCP server answered HTTP {status} with no JSON-RPC reply")
        return answer

    async def _ensure_session(self, session: _Session, token: Optional[str]) -> None:
        async with session.lock:
            if session.protocol is not None:
                return
            session.session_id = None
            answer = await self._send(
                session,
                token,
                {
                    "jsonrpc": "2.0",
                    "id": self._new_id(),
                    "method": "initialize",
                    "params": {"protocolVersion": CLIENT_VERSION, "capabilities": {}, "clientInfo": {"name": "py-cheema-api", "version": "1"}},
                },
                self.list_timeout,
            )
            result = _result(answer, self.name)
            session.protocol = str(result.get("protocolVersion") or CLIENT_VERSION)
            await self._send(session, token, {"jsonrpc": "2.0", "method": "notifications/initialized"}, self.list_timeout)

    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    async def request(self, method: str, params: dict[str, Any], token: Optional[str] = None, *, timeout: Optional[float] = None, on_progress: Optional[Callable[[dict[str, Any]], None]] = None) -> dict[str, Any]:
        """Send one request, starting a session first and once more if the server dropped it."""
        session = self._session(token)
        for attempt in (1, 2):
            await self._ensure_session(session, token)
            try:
                request_id = self._new_id()
                sent = params if on_progress is None else {**params, "_meta": {"progressToken": request_id}}
                answer = await self._send(session, token, {"jsonrpc": "2.0", "id": request_id, "method": method, "params": sent}, timeout or self.timeout, on_progress)
                return _result(answer, self.name)
            except _SessionExpired:
                session.protocol = None
                if attempt == 2:
                    raise RemoteError(f"the {self.name} MCP server keeps dropping the session") from None
        raise RemoteError("unreachable")  # pragma: no cover

    async def list_tools(self, token: Optional[str] = None, *, force: bool = False) -> list[dict[str, Any]]:
        """The server's tools for this token, kept for ``list_ttl`` seconds. After a failure the
        last good list is used, and the server isn't asked again for 30 seconds."""
        session = self._session(token)
        now = time.monotonic()
        if not force and session.tools is not None and now - session.listed_at < self.list_ttl:
            return session.tools
        if not force and session.failed_at and now - session.failed_at < RETRY_AFTER_FAILURE:
            if session.tools is not None:
                return session.tools
            raise RemoteError(f"the {self.name} MCP server was unavailable a moment ago; trying again soon", refused=session.refused)
        try:
            tools: list[dict[str, Any]] = []
            cursor: Optional[str] = None
            async with asyncio.timeout(self.list_timeout):  # for all pages together
                for _ in range(20):
                    result = await self.request("tools/list", {"cursor": cursor} if cursor else {}, token, timeout=self.list_timeout)
                    tools.extend(t for t in result.get("tools") or [] if isinstance(t, dict) and isinstance(t.get("name"), str))
                    cursor = result.get("nextCursor")
                    if not cursor:
                        break
        except (RemoteError, TimeoutError) as exc:
            session.failed_at = time.monotonic()
            session.refused = isinstance(exc, RemoteError) and exc.refused
            if session.tools is not None:
                return session.tools
            if isinstance(exc, RemoteError):
                raise
            raise RemoteError(f"the {self.name} MCP server took longer than {self.list_timeout:g} seconds to list its tools") from None
        session.tools = tools
        session.listed_at = time.monotonic()
        session.failed_at = 0.0
        return tools

    async def call_tool(self, name: str, arguments: dict[str, Any], token: Optional[str] = None, *, on_progress: Optional[Callable[[dict[str, Any]], None]] = None) -> dict[str, Any]:
        """Call a tool. ``on_progress`` gets the params of each progress notification the server
        sends before its reply, from the thread that reads it."""
        return await self.request("tools/call", {"name": name, "arguments": arguments}, token, on_progress=on_progress)


def definition_problem(definition: dict[str, Any]) -> Optional[str]:
    """Why a listed tool can't be offered, or ``None``. One that clients can't read would make
    them refuse the whole list."""
    for key, kind, wanted in (("inputSchema", dict, "an object"), ("outputSchema", dict, "an object"), ("annotations", dict, "an object"), ("icons", list, "a list"), ("description", str, "text"), ("title", str, "text")):
        value = definition.get(key)
        if value is None and not (key == "inputSchema" and key in definition):
            continue
        if not isinstance(value, kind):
            return f"its {key} isn't {wanted}"
    try:
        json.dumps(definition, ensure_ascii=False).encode("utf-8")
    except (ValueError, RecursionError):
        return "its definition holds text that isn't valid Unicode, or is nested too deep"
    return None


def fingerprint(definition: dict[str, Any]) -> str:
    """A SHA-256 of the parts of a tool definition an agent reads: name, title, description, schemas, annotations."""
    keys = ("name", "title", "description", "inputSchema", "outputSchema", "annotations")
    canonical = json.dumps({k: definition.get(k) for k in keys}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _read_pins(path: str) -> dict[str, str]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
        raise ValueError(f"{path} must hold a JSON object of tool name to fingerprint")
    return dict(data)


def _write_pins(path: str, pins: dict[str, str]) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(dict(sorted(pins.items())), fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def _parse_json(raw: bytes) -> Optional[dict[str, Any]]:
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    try:
        message = json.loads(text)
    except (ValueError, RecursionError):  # ValueError: not JSON, or a number too long
        return None
    return message if isinstance(message, dict) else None


def _is_reply(message: Optional[dict[str, Any]], request_id: Any) -> bool:
    return message is not None and message.get("id") == request_id and ("result" in message or "error" in message)


def _read_all(resp: Any, deadline: float) -> bytes:
    """The whole reply. The socket's own timeout starts again with every byte that arrives, so a
    server that only trickles is stopped at ``deadline``."""
    chunks: list[bytes] = []
    total = 0
    while chunk := resp.read1(65536):
        total += len(chunk)
        if total > MAX_REPLY_BYTES:
            raise _TooLarge()
        chunks.append(chunk)
        if time.monotonic() > deadline:
            raise TimeoutError("timed out")
    return b"".join(chunks)


def _read_event_stream(resp: Any, request_id: Any, on_progress: Optional[Callable[[dict[str, Any]], None]] = None, *, deadline: float = float("inf")) -> Optional[dict[str, Any]]:
    """Read server-sent events until the reply to ``request_id`` arrives or the stream ends."""
    total = 0
    data_lines: list[str] = []
    while True:
        raw_line = resp.readline(MAX_REPLY_BYTES)
        if not raw_line:
            break
        total += len(raw_line)
        if total > MAX_REPLY_BYTES:
            raise _TooLarge()
        if time.monotonic() > deadline:
            raise TimeoutError("timed out")
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if line == "":
            message = _event_message(data_lines)
            data_lines = []
            if _is_reply(message, request_id):
                return message
            if on_progress is not None and message is not None and message.get("method") == "notifications/progress":
                params = message.get("params")
                if isinstance(params, dict) and params.get("progressToken") == request_id:
                    on_progress(params)
            continue
        if line.startswith("data:"):
            value = line[5:]
            data_lines.append(value[1:] if value.startswith(" ") else value)
    message = _event_message(data_lines)
    return message if _is_reply(message, request_id) else None


def _event_message(data_lines: list[str]) -> Optional[dict[str, Any]]:
    if not data_lines:
        return None
    try:
        message = json.loads("\n".join(data_lines))
    except (ValueError, RecursionError):
        return None
    return message if isinstance(message, dict) else None


def _result(answer: Optional[dict[str, Any]], name: str) -> dict[str, Any]:
    if answer is None:
        raise RemoteError(f"the {name} MCP server sent no reply")
    if "error" in answer:
        err = answer["error"] if isinstance(answer["error"], dict) else {}
        raise RemoteError(f"the {name} MCP server answered error {err.get('code')}: {err.get('message')}")
    result = answer.get("result")
    if not isinstance(result, dict):
        raise RemoteError(f"the {name} MCP server sent a reply with no result")
    return result


def tool_name(server: RemoteServer, upstream: str) -> str:
    """The name the app offers an upstream tool under: the prefix and the upstream name, cut to fit."""
    name = f"{server.prefix}{upstream}"
    name = "".join(c if c.isascii() and (c.isalnum() or c in "_-.") else "_" for c in name)
    return name[:128]


def genie_url(host: str, space_id: str) -> str:
    host = host.strip().rstrip("/")
    if not host.startswith(("https://", "http://")):
        host = f"https://{host}"
    if not space_id or "/" in space_id:
        raise ValueError("add_databricks_genie() needs the Genie space id (on the space's Settings tab)")
    return f"{host}/api/2.0/mcp/genie/{quote(space_id, safe='')}"


def snowflake_account_url(account: str) -> str:
    """``https://<account>.snowflakecomputing.com`` for an account identifier, with ``_`` as ``-``."""
    account = account.strip()
    if account.startswith(("https://", "http://")):
        return account.rstrip("/")
    return f"https://{account.replace('_', '-').lower()}.snowflakecomputing.com"


def cortex_url(account_url: str, database: str, schema: str, server: str) -> str:
    for label, value in (("database", database), ("schema", schema), ("server", server)):
        if not value:
            raise ValueError(f"add_snowflake_cortex() needs {label}=")
    db, sc, name = (quote(part, safe="") for part in (database, schema, server))
    return f"{account_url.rstrip('/')}/api/v2/databases/{db}/schemas/{sc}/mcp-servers/{name}"


def databricks_settings(database: Any) -> tuple[str, Optional[str]]:
    """The workspace host and token from a ``DatabricksSQLDatabase``."""
    kwargs = getattr(database, "connect_kwargs", None)
    if getattr(database, "kind", None) != "databricks" or not isinstance(kwargs, dict):
        raise TypeError("connection= must be a DatabricksSQLDatabase")
    return str(kwargs["server_hostname"]), kwargs.get("access_token")


def snowflake_settings(database: Any) -> str:
    """The account identifier from a ``SnowflakeDatabase``."""
    kwargs = getattr(database, "connect_kwargs", None)
    if getattr(database, "kind", None) != "snowflake" or not isinstance(kwargs, dict):
        raise TypeError("connection= must be a SnowflakeDatabase")
    return str(kwargs["account"])
