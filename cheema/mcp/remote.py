"""Tools from another MCP server, offered through the app's own endpoint.

``mcp.add_remote(url, ...)`` connects to an MCP server over Streamable HTTP, lists its tools
and offers the ones you choose under a prefix. A call to one of them is sent on to that server
and its answer comes back as it is, so the app's sign-in, audit log, timeouts and reply cap
still sit in front of it. ``mcp.add_databricks_genie()`` and ``mcp.add_snowflake_cortex()``
fill in the address and headers for Databricks Genie and Snowflake's managed MCP servers.

The connection uses only the standard library (``urllib``), so it needs no extra package. It
speaks the ``initialize`` handshake (2025-11-25 and older), keeps the ``Mcp-Session-Id`` a
server hands out, and reads answers sent as JSON or as server-sent events.
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Iterable, Optional, Union
from urllib.parse import quote, urlsplit

CLIENT_VERSION = "2025-11-25"
TokenSource = Union[str, Callable[[], Any], None]


class RemoteError(Exception):
    """The other server couldn't be reached, or answered with an error."""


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
        forward_auth: bool = False,
        timeout: float = 120.0,
        list_ttl: float = 300.0,
    ):
        parts = urlsplit(url)
        if parts.scheme not in ("https", "http") or not parts.netloc:
            raise ValueError(f"the remote MCP server URL must be an absolute http(s) URL, not {url!r}")
        if parts.scheme == "http" and parts.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise ValueError("the remote MCP server URL must use https (http is allowed only for localhost)")
        if token is not None and forward_auth:
            raise ValueError("pass token= or forward_auth=True, not both")
        if timeout <= 0:
            raise ValueError("timeout must be greater than 0")
        self.url = url
        self.name = name
        self.prefix = prefix
        self.token = token
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.include = (include,) if isinstance(include, str) else tuple(include)
        self.exclude = tuple(exclude)
        if read_only is None or isinstance(read_only, bool):
            self.read_only: Union[bool, frozenset[str], None] = read_only
        else:
            self.read_only = frozenset(read_only)
        self.forward_auth = bool(forward_auth)
        self.timeout = float(timeout)
        self.list_ttl = float(list_ttl)
        self._session_id: Optional[str] = None
        self._protocol: Optional[str] = None
        self._lock = asyncio.Lock()
        self._tools: Optional[list[dict[str, Any]]] = None
        self._listed_at = 0.0
        self._next_id = 0

    # -- choosing tools ----------------------------------------------------------------------
    def wanted(self, tool_name: str) -> bool:
        if any(fnmatch.fnmatchcase(tool_name, pattern) for pattern in self.exclude):
            return False
        return any(fnmatch.fnmatchcase(tool_name, pattern) for pattern in self.include)

    def is_read_only(self, definition: dict[str, Any]) -> bool:
        """Read-only when the app vouches for it (``read_only=``) or the server marks it so."""
        if self.read_only is True:
            return True
        if isinstance(self.read_only, frozenset) and definition.get("name") in self.read_only:
            return True
        annotations = definition.get("annotations") or {}
        return annotations.get("readOnlyHint") is True

    # -- talking to the server ---------------------------------------------------------------
    async def _token(self) -> Optional[str]:
        source = self.token
        if source is None:
            return None
        if isinstance(source, str):
            return source
        value = source()
        if asyncio.iscoroutine(value) or isinstance(value, asyncio.Future):
            value = await value
        return str(value) if value else None

    async def _headers(self, caller_auth: Optional[str]) -> dict[str, str]:
        headers = {"content-type": "application/json", "accept": "application/json, text/event-stream", "user-agent": "cheema-mcp"}
        headers.update(self.headers)
        if self.forward_auth:
            if caller_auth:
                headers["authorization"] = caller_auth
        else:
            token = await self._token()
            if token:
                headers["authorization"] = f"Bearer {token}"
        if self._session_id:
            headers["mcp-session-id"] = self._session_id
        if self._protocol:
            headers["mcp-protocol-version"] = self._protocol
        return headers

    def _post_sync(self, body: bytes, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        request = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as resp:  # noqa: S310 (the URL is checked to be http(s))
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, exc.read() or b""
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RemoteError(f"couldn't reach the {self.name} MCP server: {getattr(exc, 'reason', exc)}") from None

    async def _send(self, message: dict[str, Any], caller_auth: Optional[str]) -> Optional[dict[str, Any]]:
        headers = await self._headers(caller_auth)
        status, resp_headers, raw = await asyncio.to_thread(self._post_sync, json.dumps(message).encode("utf-8"), headers)
        if "mcp-session-id" in resp_headers:
            self._session_id = resp_headers["mcp-session-id"]
        if status == 202 or ("id" not in message):
            return None
        if status in (401, 403):
            raise RemoteError(f"the {self.name} MCP server refused the credentials (HTTP {status})")
        if status == 404 and self._session_id:
            raise _SessionExpired()
        answer = _read_answer(raw, resp_headers.get("content-type", ""), message.get("id"))
        if answer is None:
            raise RemoteError(f"the {self.name} MCP server answered HTTP {status} with no JSON-RPC reply")
        return answer

    async def _ensure_session(self, caller_auth: Optional[str]) -> None:
        if self._protocol is not None:
            return
        self._session_id = None
        answer = await self._send(
            {
                "jsonrpc": "2.0",
                "id": self._new_id(),
                "method": "initialize",
                "params": {"protocolVersion": CLIENT_VERSION, "capabilities": {}, "clientInfo": {"name": "py-cheema-api", "version": "1"}},
            },
            caller_auth,
        )
        result = _result(answer, self.name)
        self._protocol = str(result.get("protocolVersion") or CLIENT_VERSION)
        await self._send({"jsonrpc": "2.0", "method": "notifications/initialized"}, caller_auth)

    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    async def request(self, method: str, params: dict[str, Any], caller_auth: Optional[str] = None) -> dict[str, Any]:
        """Send one request, starting a session first and once more if the server dropped it."""
        for attempt in (1, 2):
            async with self._lock:
                await self._ensure_session(caller_auth)
            try:
                answer = await self._send({"jsonrpc": "2.0", "id": self._new_id(), "method": method, "params": params}, caller_auth)
                return _result(answer, self.name)
            except _SessionExpired:
                self._protocol = None
                if attempt == 2:
                    raise RemoteError(f"the {self.name} MCP server keeps dropping the session") from None
        raise RemoteError("unreachable")  # pragma: no cover

    async def list_tools(self, caller_auth: Optional[str] = None, *, force: bool = False) -> list[dict[str, Any]]:
        """The server's tools, cached for ``list_ttl`` seconds."""
        if not force and self._tools is not None and time.monotonic() - self._listed_at < self.list_ttl:
            return self._tools
        tools: list[dict[str, Any]] = []
        cursor: Optional[str] = None
        for _ in range(20):
            result = await self.request("tools/list", {"cursor": cursor} if cursor else {}, caller_auth)
            tools.extend(t for t in result.get("tools", []) if isinstance(t, dict) and isinstance(t.get("name"), str))
            cursor = result.get("nextCursor")
            if not cursor:
                break
        self._tools = tools
        self._listed_at = time.monotonic()
        return tools

    async def call_tool(self, name: str, arguments: dict[str, Any], caller_auth: Optional[str] = None) -> dict[str, Any]:
        return await self.request("tools/call", {"name": name, "arguments": arguments}, caller_auth)


class _SessionExpired(Exception):
    pass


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


def _read_answer(raw: bytes, content_type: str, request_id: Any) -> Optional[dict[str, Any]]:
    """The JSON-RPC reply in a JSON body, or the reply to ``request_id`` in an event stream."""
    text = raw.decode("utf-8", errors="replace")
    if "text/event-stream" in content_type:
        found = None
        for event in text.replace("\r\n", "\n").split("\n\n"):
            data = "\n".join(line[5:].lstrip() for line in event.split("\n") if line.startswith("data:"))
            if not data:
                continue
            try:
                message = json.loads(data)
            except json.JSONDecodeError:
                continue
            if isinstance(message, dict) and message.get("id") == request_id and ("result" in message or "error" in message):
                found = message
        return found
    try:
        message = json.loads(text) if text.strip() else None
    except json.JSONDecodeError:
        return None
    return message if isinstance(message, dict) else None


def tool_name(server: RemoteServer, upstream: str) -> str:
    """The name the app offers an upstream tool under: the prefix and the upstream name, cut to fit."""
    name = f"{server.prefix}{upstream}"
    name = "".join(c if c.isalnum() or c in "_-." else "_" for c in name)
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
        raise TypeError("database= must be a DatabricksSQLDatabase")
    return str(kwargs["server_hostname"]), kwargs.get("access_token")


def snowflake_settings(database: Any) -> str:
    """The account identifier from a ``SnowflakeDatabase``."""
    kwargs = getattr(database, "connect_kwargs", None)
    if getattr(database, "kind", None) != "snowflake" or not isinstance(kwargs, dict):
        raise TypeError("database= must be a SnowflakeDatabase")
    return str(kwargs["account"])

