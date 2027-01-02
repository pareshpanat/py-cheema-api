"""An MCP endpoint that serves chosen routes as agent tools.

``app.add_mcp("/mcp")`` returns an ``MCPServer``. Routes join with ``@mcp.expose()`` or by
tag, name or path; nothing is exposed by default, and write routes need ``allow_writes=True``.
Every tool call is sent through the app as an ordinary HTTP request, so middleware, the
route's dependencies (auth, scopes, roles), validation and rate limits all apply.
"""

from __future__ import annotations

import asyncio
import copy
import fnmatch
import functools
import hashlib
import hmac
import inspect
import json
import re
import secrets
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional
from urllib.parse import quote, urlencode, urlsplit

from ..deps import (
    Body,
    Depends,
    ParamSpec,
    prepare_annotations,
    resolve_dependencies,
    run_cleanups,
)
from ..errors import HTTPError
from ..gates import ask_gate, gate_call
from ..logs import error_logger, log_event
from ..production import _mark_gate, _route_calls
from ..request import Request, State
from ..response import JSONResponse, Response, StreamingResponse
from ..routing import Match, _is_valid_converter_value, _segment_params, _segment_parts
from ..security import api_key_headers
from . import protocol as p
from .components import (
    ROWS_CUT_HEADER,
    MCPPrompt,
    MCPResource,
    capped_handler,
    check_uri,
    prompt_arguments,
    template_variables,
)
from .interact import (
    SCOPE_KEY,
    CallState,
    InputNeeded,
    mcp_elicit,
    mcp_progress,
    open_state,
    seal_state,
)

_TOOL_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_READ_METHODS = {"GET", "HEAD"}
_SKIP_HEADERS_FOR_TOOLS = {"header", "cookie"}
_MARK = "__cheema_mcp_expose__"
_RESOURCE_MARK = "__cheema_mcp_resource__"
_FIXED_TOKEN = "__cheema_mcp_fixed_token__"
_HEADER_NAME = re.compile(r"^[a-z0-9!#$%&'*+.^_`|~-]+$")
_NEVER_FORWARD = {"authorization", "host", "cookie", "content-length", "content-type", "transfer-encoding", "connection", "te", "upgrade", "trailer", "keep-alive", "proxy-authorization"}
_LIST_TTL_MS = 300_000
_ELICIT_SESSION = "cheema-elicit-"
_KEEPALIVE_SECONDS = 15.0
_MAX_WAITING = 100
_MAX_URI = 8192  # resources/read refuses a longer one before looking for it
_PATH_SAFE = "/:@!$&'()*+,;=~"  # what a URL path may hold as it is
_PARAM_SCHEMAS: dict[str, dict[str, Any]] = {"int": {"type": "integer"}, "float": {"type": "number"}, "uuid": {"type": "string", "format": "uuid"}}


@dataclass(frozen=True)
class _ExposeOptions:
    name: Optional[str] = None
    title: Optional[str] = None
    description: Optional[str] = None


@dataclass(frozen=True)
class _ResourceOptions:
    uri: Optional[str] = None
    name: Optional[str] = None
    title: Optional[str] = None
    description: Optional[str] = None
    mime_type: str = "application/json"


@dataclass
class MCPTool:
    """One tool: where it calls and what it tells the client."""

    name: str
    method: str
    path: str
    route_name: str
    title: Optional[str]
    description: str
    input_schema: dict[str, Any]
    output_schema: Optional[dict[str, Any]]
    path_params: tuple[str, ...]
    query_params: tuple[str, ...]
    body_key: Optional[str]
    scopes: tuple[str, ...] = ()
    read_only: Optional[bool] = None
    destructive: Optional[bool] = None
    arguments_as_body: bool = False
    own_auth: bool = False
    remote: Any = None
    remote_name: Optional[str] = None
    upstream: Optional[dict[str, Any]] = None
    reports: bool = False  # takes Depends(mcp_progress), so it is expected to run long
    route: Any = None  # the app's route a call runs, whatever other route its path would fit

    def definition(self) -> dict[str, Any]:
        if self.upstream is not None:
            # a tool from another MCP server: its own definition, under our name and read-only verdict
            remote_def = {k: v for k, v in self.upstream.items() if v is not None and k in ("description", "inputSchema", "outputSchema", "title", "icons")}
            remote_def["name"] = self.name
            remote_def.setdefault("inputSchema", {"type": "object"})
            annotations = dict(self.upstream.get("annotations") or {})
            annotations["readOnlyHint"] = bool(self.read_only)
            if self.read_only:
                annotations["destructiveHint"] = False
            remote_def["annotations"] = annotations
            return remote_def
        tool: dict[str, Any] = {"name": self.name, "description": self.description, "inputSchema": self.input_schema}
        if self.title:
            tool["title"] = self.title
        if self.output_schema is not None:
            tool["outputSchema"] = self.output_schema
        read_only = self.method in _READ_METHODS if self.read_only is None else self.read_only
        destructive = self.method == "DELETE" if self.destructive is None else self.destructive
        tool["annotations"] = {
            "readOnlyHint": read_only,
            "destructiveHint": bool(destructive) and not read_only,
            "idempotentHint": read_only or self.method in ("PUT", "DELETE"),
        }
        return tool


class MCPServer:
    """The endpoint returned by ``app.add_mcp()``.

    ``include`` names routes (by route name or operation id), ``include_tags`` names tags and
    ``include_paths`` gives path patterns (``"/reports/*"``) whose GET and HEAD routes become
    tools; ``exclude`` keeps routes out even when a tag or pattern includes them. ``@mcp.expose()`` marks single routes. Requests that carry an ``Origin``
    header are refused unless the origin is in ``allowed_origins``. A tool's reply is cut at
    ``max_result`` bytes and a call is stopped after ``timeout`` seconds.

    With ``auth``, the endpoint itself needs a token: it serves OAuth protected resource
    metadata for ``resource_url``, answers 401 and 403 with ``WWW-Authenticate`` challenges and
    checks that a JWT's audience is ``resource_url`` (or ``audience``). Write routes become tools
    only with ``allow_writes=True`` and ``@mcp.expose()`` on the route. ``forward_headers``
    names request headers sent on to the route besides ``Authorization``.

    A tool can report progress and ask the user a question (``Depends(mcp_progress)``,
    ``Depends(mcp_elicit)``). A question waits ``elicitation_timeout`` seconds for its answer;
    ``state_secret`` signs what the client carries between asking and answering, and every
    worker needs the same one. ``oauth=OAuthSignIn(...)`` adds a sign-in server of the app's
    own and sets ``auth``, ``resource_url`` and ``authorization_servers`` from it.
    """

    def __init__(
        self,
        app: Any,
        path: str = "/mcp",
        *,
        name: Optional[str] = None,
        version: Optional[str] = None,
        instructions: Optional[str] = None,
        include: Iterable[str] = (),
        include_tags: Iterable[str] = (),
        include_paths: Iterable[str] = (),
        exclude: Iterable[str] = (),
        allowed_origins: Iterable[str] = (),
        max_result: int = 256_000,
        timeout: float = 30.0,
        auth: Optional[Callable[..., Any]] = None,
        resource_url: Optional[str] = None,
        authorization_servers: Iterable[str] = (),
        scopes: Iterable[str] = (),
        audience: Any = None,
        allow_writes: bool = False,
        forward_headers: Iterable[str] = (),
        oauth: Any = None,
        elicitation_timeout: float = 300.0,
        state_secret: Optional[str] = None,
    ):
        if oauth is not None:
            if auth is not None and auth is not oauth.auth:
                raise ValueError("pass auth= or oauth=, not both")
            if resource_url is not None and resource_url.rstrip("/") != oauth.resource_url:
                raise ValueError("resource_url must be the one OAuthSignIn was given (or leave it out)")
            auth = oauth.auth
            resource_url = oauth.resource_url
            authorization_servers = _names(authorization_servers) or (oauth.issuer,)
            scopes = _names(scopes) or tuple(oauth.scopes)
        if elicitation_timeout <= 0:
            raise ValueError("elicitation_timeout must be greater than 0")
        if state_secret is not None and len(state_secret) < 32:
            raise ValueError("state_secret needs at least 32 characters")
        if not path.startswith("/"):
            raise ValueError("the MCP path must start with '/'")
        if max_result < 1024:
            raise ValueError("max_result must be at least 1024 bytes")
        if timeout <= 0:
            raise ValueError("timeout must be greater than 0")
        if auth is not None and not callable(gate_call(auth)):
            raise TypeError("auth must be a callable that takes the Request, such as jwt_auth(...)")
        if auth is not None and not resource_url:
            raise ValueError("auth needs resource_url, the public URL of this MCP endpoint (https://api.example.com/mcp)")
        if resource_url is not None:
            parts = urlsplit(resource_url)
            if parts.scheme not in ("https", "http") or not parts.netloc or parts.fragment or parts.query:
                raise ValueError("resource_url must be an absolute http(s) URL with no query or fragment")
        forwarded = tuple(h.strip().lower() for h in _names(forward_headers))
        for header in forwarded:
            if not _HEADER_NAME.match(header):
                raise ValueError(f"forward_headers has an invalid header name: {header!r}")
            if header in _NEVER_FORWARD:
                raise ValueError(f"forward_headers can't include {header!r}")
        self.app = app
        self.path = path.rstrip("/") or "/"
        self.name = name or getattr(app, "_title", "py-cheema-api")
        self.version = version or getattr(app, "_version", "0.1.0")
        self.instructions = instructions
        self.include = _names(include)
        self.include_tags = _names(include_tags)
        self.include_paths = _names(include_paths)
        self.exclude = _names(exclude)
        self.allowed_origins = {o.rstrip("/").lower() for o in _names(allowed_origins)}
        self.max_result = int(max_result)
        self.timeout = float(timeout)
        self.auth = auth
        self.resource_url = resource_url.rstrip("/") if resource_url else None
        self.authorization_servers = _names(authorization_servers)
        self.scopes = tuple(name for item in _names(scopes) for name in item.split())
        self.audience = audience
        self.allow_writes = bool(allow_writes)
        self.forward_headers = forwarded
        # Marks are also kept on the function, so a decorator that copies its attributes carries
        # them on, under this key: another endpoint of the app must not read them as its own.
        self._mark_key = object()
        self._marked: dict[Any, _ExposeOptions] = {}
        self._resource_marked: dict[Any, _ResourceOptions] = {}
        self._custom_tools: list[tuple[Callable[..., Any], _ExposeOptions, bool, bool, str]] = []
        self._custom_resources: list[MCPResource] = []
        self._prompt_list: list[MCPPrompt] = []
        self._extra_tools: list[MCPTool] = []
        self._command_tools: list[tuple[str, Any, dict[str, Any], list[str], str]] = []
        self._tool_conditions: dict[str, Callable[[], bool]] = {}
        self._remotes: list[Any] = []
        self._remote_skips_logged: set[str] = set()
        self._tools: Optional[dict[str, MCPTool]] = None
        self._resources: Optional[list[MCPResource]] = None
        self.oauth = oauth
        self.elicitation_timeout = float(elicitation_timeout)
        # Signs requestState. Without a shared secret each process makes its own, so with
        # several workers an answer that reaches another worker is refused.
        if state_secret is not None:
            self._state_key = hashlib.sha256(b"cheema.mcp.state:" + state_secret.encode("utf-8")).digest()
        elif oauth is not None:
            self._state_key = oauth.derived_key("mcp.state")
        else:
            self._state_key = secrets.token_bytes(32)
        # Questions put to clients of the older protocol, waiting for their reply.
        self._waiting: dict[str, tuple["asyncio.Future[Any]", str]] = {}
        self._asking = 0  # calls that have been admitted to put questions that way
        self._answered: dict[str, float] = {}  # requestState already used, until it expires

    # -- choosing routes -----------------------------------------------------------------
    def _mark(self, func: Callable[..., Any], attribute: str, options: Any) -> None:
        marks = getattr(func, attribute, None)
        try:
            # a new dict: the old one may be shared with a function this one was wrapped from
            setattr(func, attribute, {**(marks if isinstance(marks, dict) else {}), self._mark_key: options})
        except (AttributeError, TypeError):
            pass

    def _mark_of(self, func: Callable[..., Any], attribute: str) -> Any:
        marks = getattr(func, attribute, None)
        return marks.get(self._mark_key) if isinstance(marks, dict) else None

    def expose(self, fn: Optional[Callable[..., Any]] = None, *, name: Optional[str] = None, title: Optional[str] = None, description: Optional[str] = None):
        """Make a route an MCP tool. Works above or below the route decorator.

        ``name`` defaults to the route's operation id, ``title`` to its summary and
        ``description`` to its description or docstring.
        """
        options = _ExposeOptions(name=name, title=title, description=description)

        def deco(func: Callable[..., Any]):
            self._marked[func] = options
            self._mark(func, _MARK, options)
            self._tools = None
            return func

        return deco(fn) if fn is not None else deco

    def tool(self, fn: Optional[Callable[..., Any]] = None, *, name: Optional[str] = None, title: Optional[str] = None, description: Optional[str] = None, read_only: bool = True, destructive: bool = False):
        """Make a function an MCP tool that isn't a route.

        Its parameters work as a route's do: plain values are arguments, a model is the
        ``body`` argument, and ``Depends(...)`` runs as usual. The call still goes through
        the app, so middleware and dependencies apply. ``read_only=False`` needs
        ``allow_writes=True`` on ``add_mcp()``.
        """

        def deco(func: Callable[..., Any]):
            # app.route() below looks for names where it is called from, which is here
            prepare_annotations(sys._getframe(1 if fn is None else 2).f_locals, calls=[func])
            tool_name = name or func.__name__
            if not _TOOL_NAME.match(tool_name):
                raise ValueError(f"MCP tool name {tool_name!r} must be 1-128 letters, digits, '_', '-' or '.'")
            hidden = f"{self._hidden_prefix}tool/{tool_name}"
            self.app.route("POST", hidden, name=f"cheema_mcp_tool_{tool_name}", include_in_schema=False, dependencies=[Depends(_only_from_mcp)])(func)
            self._custom_tools.append((func, _ExposeOptions(name=tool_name, title=title, description=description), bool(read_only), bool(destructive), hidden))
            self._tools = None
            return func

        return deco(fn) if fn is not None else deco

    def resource(self, uri: str, *, name: Optional[str] = None, title: Optional[str] = None, description: Optional[str] = None, mime_type: str = "application/json", max_rows: int = 1000):
        """Make a function a read-only MCP resource at ``uri``.

        ``{name}`` parts of the URI (``orders://{order_id}/items``) make it a template and are
        passed to the function as arguments. Lists, generators and tables stop at
        ``max_rows`` rows; ``mime_type="text/csv"`` sends them as CSV. Dependencies work as
        on a route.
        """
        check_uri(uri)
        if max_rows < 1:
            raise ValueError("max_rows must be at least 1")
        variables = template_variables(uri)

        def deco(func: Callable[..., Any]):
            params = set(inspect.signature(func).parameters)
            missing = [v for v in variables if v not in params]
            if missing:
                raise ValueError(f"resource {uri!r} has variables the function doesn't take: {', '.join(missing)}")
            if any(r.uri == uri for r in self._custom_resources):
                raise ValueError(f"two MCP resources use the URI {uri!r}")
            hidden = f"{self._hidden_prefix}resource/{len(self._custom_resources)}"
            handler = capped_handler(func, max_rows=max_rows, mime_type=mime_type, encoders=self.app._json_encoders)
            prepare_annotations(sys._getframe(1).f_locals, calls=[func, handler])
            self.app.route("GET", hidden, name=f"cheema_mcp_resource_{len(self._custom_resources)}", include_in_schema=False, dependencies=[Depends(_only_from_mcp)])(handler)
            self._custom_resources.append(
                MCPResource(
                    uri=uri,
                    name=name or func.__name__,
                    title=title,
                    description=description or inspect.getdoc(func),
                    mime_type=mime_type,
                    method="GET",
                    path=hidden,
                    variables=variables,
                    via_query=True,
                    max_rows=max_rows,
                )
            )
            self._resources = None
            return func

        return deco

    def expose_resource(self, fn: Optional[Callable[..., Any]] = None, *, uri: Optional[str] = None, name: Optional[str] = None, title: Optional[str] = None, description: Optional[str] = None, mime_type: str = "application/json"):
        """Make a GET route an MCP resource. Works above or below the route decorator.

        The URI defaults to the route path under the server's name, so ``/orders/{order_id}``
        on a server named ``orders`` becomes ``orders://orders/{order_id}``. Its variables
        must be the route's path parameters.
        """
        if uri is not None:
            check_uri(uri)
        options = _ResourceOptions(uri=uri, name=name, title=title, description=description, mime_type=mime_type)

        def deco(func: Callable[..., Any]):
            self._resource_marked[func] = options
            self._mark(func, _RESOURCE_MARK, options)
            self._resources = None
            return func

        return deco(fn) if fn is not None else deco

    def prompt(self, fn: Optional[Callable[..., Any]] = None, *, name: Optional[str] = None, title: Optional[str] = None, description: Optional[str] = None):
        """Make a function an MCP prompt.

        Its parameters are the prompt's arguments (text; those without a default are
        required). It returns a string, or a list of strings, ``(role, text)`` pairs or
        ``{"role": ..., "content": ...}`` dicts.
        """

        def deco(func: Callable[..., Any]):
            prompt_name = name or func.__name__
            if any(pr.name == prompt_name for pr in self._prompt_list):
                raise ValueError(f"two MCP prompts are named {prompt_name!r}")
            self._prompt_list.append(MCPPrompt(name=prompt_name, title=title, description=description or inspect.getdoc(func), fn=func, arguments=prompt_arguments(func)))
            return func

        return deco(fn) if fn is not None else deco

    # -- ops, jobs and commands -----------------------------------------------------------
    def add_ops(self, actuator: Any, include: Iterable[str] = ("health", "info", "metrics", "circuitbreakers")) -> None:
        """Offer actuator endpoints as read-only tools: ``get_health``, ``get_info``, ``get_metrics``,
        ``get_circuit_breakers`` by default, and ``get_scheduled_tasks``, ``get_startup``,
        ``get_features``, ``get_migrations``, ``get_mappings``, ``get_status`` and
        ``get_audit_events`` when named (``"*"`` takes every one the actuator includes).

        ``actuator`` is what ``app.add_actuator()`` returned. Each tool calls the actuator's own
        route, so the actuator's ``auth`` still applies. ``env``, ``threaddump``, ``loggers``,
        ``prometheus`` and ``admin`` are never offered.
        """
        from .ops import ops_tools

        self._extra_tools.extend(ops_tools(actuator, include))
        self._tools = None

    def add_jobs(self, *, scheduler: Optional[str] = None, allow_run: bool = False) -> None:
        """Offer ``list_scheduled_jobs`` and ``get_job_queues`` as read-only tools, and with
        ``allow_run=True`` (and ``allow_writes=True`` on ``add_mcp()``) ``run_scheduled_job``,
        which runs a job now. ``scheduler`` limits them to one scheduler by name. A tool with
        nothing behind it (no schedulers, or no job queues) isn't offered.
        """
        from .ops import add_jobs

        add_jobs(self, scheduler=scheduler, allow_run=allow_run)

    def add_commands(self, include: Iterable[str]) -> None:
        """Offer the named ``@app.command()`` functions as tools (``seed-users`` becomes
        ``seed_users``). Commands can change data, so this needs ``allow_writes=True`` on
        ``add_mcp()``. Arguments come from the function's parameters; the reply holds the result,
        or the exit code when the command returns an ``int``.
        """
        from .ops import add_commands

        add_commands(self, include)

    # -- tools from other MCP servers ----------------------------------------------------
    def add_remote(
        self,
        url: str,
        *,
        name: Optional[str] = None,
        prefix: str = "",
        token: Any = None,
        headers: Optional[dict[str, str]] = None,
        include: Any = "*",
        exclude: Iterable[str] = (),
        read_only: Any = None,
        timeout: float = 120.0,
        pin: bool = True,
        pins: Any = None,
    ) -> Any:
        """Offer tools from another MCP server (Streamable HTTP) through this endpoint.

        The server's tools are listed when an agent first asks and kept for five minutes. Each
        one is offered as ``prefix`` + its own name when ``include`` (names or ``*`` patterns)
        matches it and ``exclude`` doesn't. A tool counts as read-only when the server marks it
        ``readOnlyHint`` or you vouch for it with ``read_only=True`` or ``read_only=[names]``;
        any other tool is offered only with ``allow_writes=True`` on ``add_mcp()``.

        ``token`` is sent as a bearer token. It can be a string, or a function (async or not)
        that returns one, for tokens that expire; a function that takes one argument gets the
        incoming ``Request``, so it can exchange the caller's identity for a token of their
        own. Each token gets its own session and tool list. A call stops after ``timeout``
        seconds, and the answer goes back to the agent as the server gave it, cut at
        ``max_result``. Returns the ``RemoteServer``.

        Tools are pinned: ``pin=True`` (the default) remembers each tool's name, description and
        schemas when it is first listed and refuses the tool if they change, until you call
        ``server.approve(name)``. ``pins=`` takes approved fingerprints (a dict, or a JSON file
        path that ``approve()`` writes to); then only tools that match them are offered.
        ``server.pins()`` shows the current fingerprints. ``include`` and ``exclude`` are the
        allow list. ``pin=False`` turns pinning off.
        """
        from .remote import RemoteServer

        server = RemoteServer(
            url,
            name=name or urlsplit(url).netloc,
            prefix=prefix,
            token=token,
            headers=headers,
            include=include,
            exclude=exclude,
            read_only=read_only,
            timeout=timeout,
            pin=pin,
            pins=pins,
        )
        self._remotes.append(server)
        self._set_endpoint_timeout()
        return server

    def add_databricks_genie(
        self,
        space_id: str,
        *,
        host: Optional[str] = None,
        token: Any = None,
        connection: Any = None,
        prefix: str = "genie_",
        include: Any = "*",
        timeout: float = 120.0,
        pin: bool = True,
        pins: Any = None,
    ) -> Any:
        """Offer a Databricks Genie space's tools, from Databricks' managed MCP server for Genie.

        ``host`` is the workspace host (``adb-123.4.azuredatabricks.net``) and ``token`` a
        personal access token or OAuth token (or a function for tokens that expire or are issued
        per user, as on ``add_remote()``), or pass ``connection=`` a ``DatabricksSQLDatabase``
        to take both from it. Genie only reads data, so its tools are offered as read-only. A
        workspace admin has to turn on managed MCP servers.
        """
        from .remote import databricks_settings, genie_url

        if connection is not None:
            conn_host, conn_token = databricks_settings(connection)
            host = host or conn_host
            if token is None:
                token = conn_token
        if not host:
            raise ValueError("add_databricks_genie() needs host= (the workspace host) or connection=")
        if token is None:
            raise ValueError("add_databricks_genie() needs token= or connection= with an access token")
        return self.add_remote(genie_url(host, space_id), name=f"Databricks Genie {space_id}", prefix=prefix, token=token, include=include, read_only=True, timeout=timeout, pin=pin, pins=pins)

    def add_snowflake_cortex(
        self,
        database: str,
        schema: str,
        server: str,
        *,
        account: Optional[str] = None,
        token: Any = None,
        connection: Any = None,
        token_type: Optional[str] = None,
        prefix: str = "cortex_",
        include: Any = "*",
        read_only: Any = None,
        timeout: float = 900.0,
        pin: bool = True,
        pins: Any = None,
    ) -> Any:
        """Offer the tools of a Snowflake-managed MCP server (``CREATE MCP SERVER``), such as
        Cortex Analyst, Cortex Search and Cortex Agents tools.

        ``database``, ``schema`` and ``server`` name the MCP server object. ``account`` is the
        account identifier (``myorg-myaccount``) or account URL, or pass ``connection=`` a
        ``SnowflakeDatabase`` to take it from there. ``token`` is an OAuth token or programmatic
        access token (or a function, as on ``add_remote()``); ``token_type=
        "PROGRAMMATIC_ACCESS_TOKEN"`` adds the header Snowflake reads for those. Snowflake
        doesn't mark tools read-only, so name the ones that only read in ``read_only=[...]``
        (such as Cortex Analyst and Cortex Search tools); the rest need ``allow_writes=True``.
        """
        from .remote import cortex_url, snowflake_account_url, snowflake_settings

        if connection is not None and account is None:
            account = snowflake_settings(connection)
        if not account:
            raise ValueError("add_snowflake_cortex() needs account= or connection=")
        if token is None:
            raise ValueError("add_snowflake_cortex() needs token=")
        headers = {"X-Snowflake-Authorization-Token-Type": token_type} if token_type else None
        url = cortex_url(snowflake_account_url(account), database, schema, server)
        return self.add_remote(url, name=f"Snowflake {database}.{schema}.{server}", prefix=prefix, token=token, headers=headers, include=include, read_only=read_only, timeout=timeout, pin=pin, pins=pins)

    def _set_endpoint_timeout(self) -> None:
        # The app's request_timeout (10 seconds by default) would otherwise cut a slow tool call
        # short; the endpoint gets as long as its slowest tool may take, plus a little.
        longest = max([self.timeout, *(r.timeout for r in self._remotes)])
        overrides = getattr(self.app, "_path_timeouts", None)
        if isinstance(overrides, dict):
            overrides[self.path] = longest + 5.0

    async def _remote_tools_for(self, req: Optional[Request], unavailable: Optional[list[Any]] = None) -> dict[str, MCPTool]:
        """The tools from other MCP servers, as listed for this caller's token. Servers that
        couldn't be reached are added to ``unavailable``."""
        if not self._remotes:
            return {}
        from .remote import RemoteError, definition_problem, tool_name

        local = self.tools_local

        async def one(remote: Any) -> tuple[Any, Optional[list[dict[str, Any]]]]:
            try:
                token = await remote.resolve_token(req)
                return remote, await remote.list_tools(token)
            except RemoteError as exc:
                if unavailable is not None and not exc.refused:
                    unavailable.append(remote)
                log_event("mcp.remote_unavailable", level=30, server=remote.name, error=str(exc))
            except Exception as exc:  # a token function that fails shouldn't break the app's own tools
                log_event("mcp.remote_unavailable", level=30, server=remote.name, error=f"{type(exc).__name__}: {exc}")
            return remote, None

        found: dict[str, MCPTool] = {}
        for remote, listed in await asyncio.gather(*(one(r) for r in self._remotes)):
            for definition in listed or []:
                upstream = definition["name"]
                if not remote.wanted(upstream):
                    continue
                problem = definition_problem(definition)
                if problem is not None:
                    self._log_remote_skip(remote, upstream, problem)
                    continue
                name = tool_name(remote, upstream)
                if remote.check_pin(definition) is not None:
                    continue  # logged as mcp.remote_tool_changed
                read_only = remote.is_read_only(definition)
                reason = None
                if not read_only and not self.allow_writes:
                    reason = "it isn't marked read-only; vouch for it with read_only=[...] or pass allow_writes=True"
                elif name in local or name in found:
                    reason = "another tool has that name; set prefix="
                if reason:
                    self._log_remote_skip(remote, upstream, reason)
                    continue
                found[name] = MCPTool(
                    name=name,
                    method="POST",
                    path=remote.url,
                    route_name=f"remote:{remote.name}",
                    title=definition.get("title"),
                    description=str(definition.get("description") or upstream),
                    input_schema=definition.get("inputSchema") or {"type": "object"},
                    output_schema=definition.get("outputSchema"),
                    path_params=(),
                    query_params=(),
                    body_key=None,
                    read_only=read_only,
                    destructive=False,
                    remote=remote,
                    remote_name=upstream,
                    upstream=definition,
                )
        return found

    def _log_remote_skip(self, remote: Any, upstream: str, reason: str) -> None:
        key = f"{remote.name}:{upstream}"
        if key not in self._remote_skips_logged:
            self._remote_skips_logged.add(key)
            log_event("mcp.remote_tool_skipped", level=30, server=remote.name, tool=upstream if _encodes(upstream) else ascii(upstream), reason=reason)

    async def _call_remote(self, tool: MCPTool, arguments: dict[str, Any], req: Request, principal: Any, state: CallState) -> dict[str, Any]:
        from .remote import RemoteError

        remote = tool.remote
        log_event("mcp.tool_call", tool=tool.name, route=tool.route_name)
        try:
            token = await remote.resolve_token(req)
            forward = None
            if state.emit is not None and state.progress_token is not None:
                loop = asyncio.get_running_loop()

                def forward(params: dict[str, Any]) -> None:  # runs in the thread reading the reply
                    loop.call_soon_threadsafe(_relay_progress, state, params)

            async with asyncio.timeout(remote.timeout):
                result = await remote.call_tool(tool.remote_name, arguments, token, on_progress=forward)
        except TimeoutError:
            self._audit(req, principal, tool, arguments, status=504, outcome="failure")
            return _tool_error(f"The {remote.name} server took longer than {remote.timeout:g} seconds, so the call was stopped.")
        except RemoteError as exc:
            self._audit(req, principal, tool, arguments, status=502, outcome="failure")
            message = str(exc)
            return _tool_error(message[:1].upper() + message[1:] + ".")
        except BaseException as exc:
            cancelled = _ends_request(exc)
            self._audit(req, principal, tool, arguments, status=499 if cancelled else 500, outcome="failure")
            if cancelled:
                raise
            _log_failure(exc, f"The {tool.name} tool")
            return _tool_error(f"The call to the {remote.name} server failed.")
        failed = bool(result.get("isError"))
        self._audit(req, principal, tool, arguments, status=200, outcome="failure" if failed else "success")
        if len(json.dumps(result)) > self.max_result:
            texts = [str(c.get("text", "")) for c in result.get("content") or [] if isinstance(c, dict) and c.get("type") == "text"]
            text = "\n".join(texts)[: self.max_result]
            # as in _result(): a cut reply can't hold what an output schema promises
            return {"content": [{"type": "text", "text": text + f"\n[Cut at {self.max_result} bytes: the full reply was larger.]"}], "isError": failed or tool.output_schema is not None}
        return {k: v for k, v in result.items() if k in ("content", "structuredContent", "isError", "_meta")}

    @property
    def _hidden_prefix(self) -> str:
        return f"{self.path.rstrip('/')}/_cheema/"

    @property
    def tools(self) -> dict[str, MCPTool]:
        """The app's own tools, built from its routes the first time they are needed. Tools from
        other MCP servers (``add_remote()``) are listed for each caller as they ask."""
        return self.tools_local

    @property
    def tools_local(self) -> dict[str, MCPTool]:
        """The tools this app defines itself, without those from other MCP servers."""
        if self._tools is None:
            self._tools = self._build_tools()
        return self._tools

    @property
    def resources(self) -> list[MCPResource]:
        """The resources and resource templates, built the first time they are needed."""
        if self._resources is None:
            self._resources = self._build_resources()
        return self._resources

    @property
    def prompts(self) -> dict[str, MCPPrompt]:
        """The prompts by name."""
        return {pr.name: pr for pr in sorted(self._prompt_list, key=lambda pr: pr.name)}

    def _options_for(self, route: Any) -> Optional[_ExposeOptions]:
        handler = route.handler
        options = self._marked.get(handler)
        if options is None:
            options = self._mark_of(handler, _MARK)
        return options if isinstance(options, _ExposeOptions) else None

    def _build_tools(self) -> dict[str, MCPTool]:
        from ..openapi import _openapi_path, build_openapi

        routes = self._public_routes()
        known = {r.name for r in routes} | {r.operation_id for r in routes}
        for label, names in (("include", self.include), ("exclude", self.exclude)):
            unknown = sorted(set(names) - known)
            if unknown:
                raise ValueError(f"add_mcp({label}=...) names routes that don't exist: {', '.join(unknown)}")
        unmatched = [pattern for pattern in self.include_paths if not any(_path_matches(r.path, pattern) for r in routes)]
        if unmatched:
            raise ValueError(f"add_mcp(include_paths=...) patterns match no route: {', '.join(unmatched)}")
        excluded = set(self.exclude)
        doc = self.app.openapi()
        documented: dict[tuple[str, str], Any] = {}
        for r in self.app._routes:
            if r.include_in_schema and not r.internal:
                documented.setdefault((r.method.upper(), _openapi_path(r.path)), r)
        tools: dict[str, MCPTool] = {}
        for route in routes:
            if route.name in excluded or route.operation_id in excluded:
                continue
            options = self._options_for(route)
            explicit = options is not None or route.name in self.include or route.operation_id in self.include
            by_tag = bool(self.include_tags) and bool(set(route.tags or ()) & set(self.include_tags))
            by_path = any(_path_matches(route.path, pattern) for pattern in self.include_paths)
            if not (explicit or by_tag or by_path):
                continue
            method = route.method.upper()
            if not route.include_in_schema and not explicit:
                if not route.name.startswith("cheema_mcp"):
                    log_event("mcp.route_skipped", level=30, route=route.name, method=method, reason="include_in_schema=False keeps it out; a tag or pattern doesn't change that")
                continue
            if method not in _READ_METHODS:
                if self.allow_writes and options is not None:
                    pass
                elif explicit:
                    how = "mark it with @mcp.expose()" if self.allow_writes else "pass allow_writes=True to add_mcp() and mark it with @mcp.expose()"
                    raise ValueError(f"route {route.name!r} is {method}; to make a write route an MCP tool, {how}")
                else:
                    log_event("mcp.route_skipped", level=30, route=route.name, method=method, reason="write routes need allow_writes=True and @mcp.expose()")
                    continue
            if method == "HEAD" and any(r.method.upper() == "GET" and r.path == route.path for r in routes):
                continue
            shown = doc
            if documented.get((method, _openapi_path(route.path)), route) is not route and self.app.openapi_schema is None:
                # Of ``/users/{id:int}`` and ``/users/{id}`` the document only has the first.
                shown = build_openapi(_OnlyRoute(self.app, route))
            tool = self._tool_for(route, options or _ExposeOptions(), shown)
            if tool.name in tools:
                raise ValueError(f"two routes give the MCP tool name {tool.name!r}; set name= on @mcp.expose() for one of them")
            tools[tool.name] = tool
        from .ops import command_tool

        extra = [self._custom_tool(func, options, hidden, read_only=read_only, destructive=destructive) for func, options, read_only, destructive, hidden in self._custom_tools]
        extra.extend(self._extra_tools)
        extra.extend(command_tool(self, *entry) for entry in self._command_tools)
        for tool in extra:
            if tool.name in tools:
                raise ValueError(f"two MCP tools are named {tool.name!r}; set name= on one of them")
            condition = self._tool_conditions.get(tool.name)
            if condition is not None and not condition():
                continue
            tools[tool.name] = tool
        return dict(sorted(tools.items()))

    def _public_routes(self) -> list[Any]:
        hidden = self._hidden_prefix
        sign_in = f"{self.path.rstrip('/')}/oauth/" if self.oauth is not None else hidden
        return [r for r in self.app._routes if not r.internal and r.method.upper() != "WS" and r.path != self.path and not r.path.startswith((hidden, sign_in))]

    def _custom_tool(self, func: Callable[..., Any], options: _ExposeOptions, hidden: str, *, read_only: bool, destructive: bool) -> MCPTool:
        from ..app import Cheema

        if not read_only and not self.allow_writes:
            raise ValueError(f"tool {options.name!r} has read_only=False; pass allow_writes=True to add_mcp() to offer it")
        sketch = Cheema()
        sketch.route("POST", "/tool", name=options.name or func.__name__)(func)
        route = next(r for r in sketch._routes if r.path == "/tool")
        tool = self._tool_for(route, options, sketch.openapi())
        tool.method = "POST"
        tool.path = hidden
        tool.route_name = hidden
        tool.route = None  # the one above is a sketch; the app's own is found by its path
        tool.read_only = read_only
        tool.destructive = destructive
        return tool

    def _build_resources(self) -> list[MCPResource]:
        from ..openapi import _openapi_path

        found: list[MCPResource] = list(self._custom_resources)
        slug = re.sub(r"[^a-z0-9+.-]+", "-", str(self.name).lower()).strip("-.+") or "app"
        if not slug[0].isalpha():
            slug = "app-" + slug
        for route in self._public_routes():
            options = self._resource_marked.get(route.handler) or self._mark_of(route.handler, _RESOURCE_MARK)
            if not isinstance(options, _ResourceOptions):
                continue
            if route.method.upper() != "GET":
                raise ValueError(f"route {route.name!r} is {route.method}; only GET routes can be MCP resources")
            path = _openapi_path(route.path)
            uri = options.uri or f"{slug}://{path.lstrip('/')}"
            variables = template_variables(uri)
            if set(variables) != set(route.path_param_names):
                raise ValueError(f"resource {uri!r} must use exactly the path parameters of route {route.name!r}: {', '.join(sorted(route.path_param_names)) or 'none'}")
            description = options.description or route.description or inspect.getdoc(route.handler) or route.summary
            found.append(MCPResource(uri=uri, name=options.name or route.name, title=options.title or route.summary, description=description, mime_type=options.mime_type, method="GET", path=route.path, variables=variables, via_query=False, route=route))
        seen: set[str] = set()
        for res in found:
            if res.uri in seen:
                raise ValueError(f"two MCP resources use the URI {res.uri!r}")
            seen.add(res.uri)
        return sorted(found, key=lambda r: r.uri)

    def _tool_for(self, route: Any, options: _ExposeOptions, doc: dict[str, Any]) -> MCPTool:
        from ..openapi import _openapi_path

        if not route.include_in_schema:
            raise ValueError(f"route {route.name!r} has include_in_schema=False, so it can't be an MCP tool")
        name = options.name or route.operation_id or route.name
        if not _TOOL_NAME.match(name):
            raise ValueError(f"MCP tool name {name!r} must be 1-128 letters, digits, '_', '-' or '.'")
        operation = doc.get("paths", {}).get(_openapi_path(route.path), {}).get(route.method.lower())
        if operation is None:
            raise ValueError(f"route {route.name!r} isn't in the OpenAPI document, so it can't be an MCP tool")
        docstring = inspect.getdoc(route.handler) or None
        title = options.title or operation.get("summary")
        description = options.description or operation.get("description") or docstring or operation.get("summary")
        if not description:
            raise ValueError(f"route {route.name!r} needs a description to be an MCP tool: add a docstring, summary= or description=")

        components = doc.get("components", {})
        properties: dict[str, Any] = {}
        required: list[str] = []
        path_params: list[str] = []
        query_params: list[str] = []
        for param in operation.get("parameters", []):
            param = _resolve_ref(param, components)
            where = param.get("in")
            pname = param.get("name")
            if where in _SKIP_HEADERS_FOR_TOOLS:
                if param.get("required"):
                    raise ValueError(f"route {route.name!r} needs the {where} {pname!r}, which MCP tools can't send")
                continue
            schema = dict(param.get("schema") or {})
            if param.get("description") and "description" not in schema:
                schema["description"] = param["description"]
            properties[pname] = schema
            if where == "path":
                path_params.append(pname)
                required.append(pname)
            else:
                query_params.append(pname)
                if param.get("required"):
                    required.append(pname)
        for pname, converter in (pair for seg in route.path.split("/") for pair in _segment_params(seg)):
            if pname and pname not in path_params:  # the handler reads it from request.path_params
                properties.setdefault(pname, dict(_PARAM_SCHEMAS.get(converter, {"type": "string"})))
                path_params.append(pname)
                required.append(pname)
        body_key: Optional[str] = None
        request_body = operation.get("requestBody")
        if request_body:
            content = request_body.get("content", {})
            if "application/json" not in content:
                raise ValueError(f"route {route.name!r} takes a non-JSON body, which MCP tools can't send")
            body_key = "body" if "body" not in properties else "request_body"
            properties[body_key] = content["application/json"].get("schema", {})
            if request_body.get("required"):
                required.append(body_key)

        input_schema: dict[str, Any] = {"type": "object", "properties": properties}
        if required:
            input_schema["required"] = required
        input_schema = _json_schema(input_schema, components)

        output_schema = None
        success = [] if route.method.upper() == "HEAD" else [code for code in operation.get("responses", {}) if str(code).startswith("2")]
        if success:
            response = operation["responses"][success[0]]
            schema = response.get("content", {}).get("application/json", {}).get("schema")
            # list[Out], dict[str, Out] and the like are filtered but not validated, so a client
            # that checks replies against a schema could refuse a good one.
            described = any(str(code) == success[0] and isinstance(r, dict) and "content" in r for code, r in (route.responses or {}).items())
            unchecked = route.response_model is not None and route.validate_response_fn is None and not described and not route.openapi_extra
            if schema is not None and not unchecked and _resolve_ref(schema, components).get("type") == "object":
                output_schema = _allow_null_properties(_json_schema(schema, components))
                if route.reply_trim is not None:
                    trim = route.reply_trim
                    _drop_trimmed(output_schema, trim.include, trim.exclude, trim.unset, trim.none)
        route_scopes: list[str] = []
        for requirement in operation.get("security", []) or []:
            if isinstance(requirement, dict):
                for names in requirement.values():
                    route_scopes.extend(n for n in names or [] if n not in route_scopes)
        return MCPTool(
            name=name,
            method=route.method.upper(),
            path=route.path,
            route_name=route.name,
            title=title,
            description=description,
            input_schema=input_schema,
            output_schema=output_schema,
            path_params=tuple(path_params),
            query_params=tuple(query_params),
            body_key=body_key,
            scopes=tuple(route_scopes),
            reports=any(call is mcp_progress for call in _route_calls(route)),
            route=route,
        )

    # -- the endpoint ----------------------------------------------------------------------
    def install(self) -> None:
        server = self
        self._set_endpoint_timeout()

        # With auth=, signing in comes first: a refusal by one of the app's own dependencies
        # wouldn't tell the client where it can sign in. They run right after it.
        app_dependencies = list(self.app._dependencies) if self.auth is not None else []

        async def mcp_endpoint(req: Request, raw: bytes = Body(default=b"", media_type="application/octet-stream")):
            return await server.handle(req, raw, dependencies=app_dependencies)

        async def mcp_other(req: Request):
            return JSONResponse(p.error_body(None, p.INVALID_REQUEST, "Method Not Allowed: the MCP endpoint takes POST"), status=405, headers=[(b"allow", b"POST")], encoders={})

        # The endpoint checks its own auth= (production mode reports it when there is none);
        # GET and DELETE only answer 405.
        for handler in (mcp_endpoint, mcp_other):
            _mark_gate(handler, "mcp")
        saved = self.app._dependencies
        try:
            if app_dependencies:
                self.app._dependencies = []
            self.app.post(self.path, name="cheema_mcp", include_in_schema=False)(mcp_endpoint)
        finally:
            self.app._dependencies = saved
        self.app.get(self.path, name="cheema_mcp_get", include_in_schema=False)(mcp_other)
        self.app.delete(self.path, name="cheema_mcp_delete", include_in_schema=False)(mcp_other)

        if self.auth is not None:
            assert self.resource_url is not None

            async def protected_resource_metadata(req: Request):
                return JSONResponse(server.protected_resource_metadata(), encoders={})

            _mark_gate(protected_resource_metadata, "public")

            suffix = urlsplit(self.resource_url).path.rstrip("/")
            meta_paths = [f"/.well-known/oauth-protected-resource{suffix}"]
            if suffix:
                meta_paths.append("/.well-known/oauth-protected-resource")
            taken = {r.path for r in self.app._routes if r.method.upper() == "GET"}
            # A client reads this to find out how to sign in, so app-wide dependencies stay off it.
            self.app._dependencies = []
            try:
                for i, meta_path in enumerate(meta_paths):
                    if meta_path in taken:
                        continue
                    self.app.get(meta_path, name=f"cheema_mcp_resource_metadata_{len(self.app._mcp_servers)}_{i}", include_in_schema=False)(protected_resource_metadata)
            finally:
                self.app._dependencies = saved
            if getattr(self.auth, _FIXED_TOKEN, False):
                log_event("mcp.fixed_token_auth", level=30, message="the MCP endpoint uses a fixed token; use it only for tests and local work", path=self.path)

        async def _check_tools():
            _ = self.tools
            _ = self.resources

        self.app.startup(_check_tools)
        if self.oauth is not None:
            self.oauth.install(self)

    async def handle(self, req: Request, raw: bytes, *, dependencies: Iterable[Depends] = ()) -> Response:
        headers = {k.lower(): v for k, v in req.headers.items()}
        origin = headers.get("origin")
        if origin is not None and origin.rstrip("/").lower() not in self.allowed_origins:
            log_event("mcp.origin_refused", level=30, origin=origin)
            return JSONResponse(p.error_body(None, p.INVALID_REQUEST, "Origin not allowed"), status=403, encoders={})
        principal: Any = None
        if self.auth is not None:
            try:
                principal = await self._authenticate(req)
            except _AuthChallenge as challenge:
                return self._challenge_response(challenge, req)
        if not dependencies:
            return await self._handle_message(req, raw, headers, principal)
        specs = [ParamSpec(f"dep_{i}", "dep", None, dep, dep) for i, dep in enumerate(dependencies)]
        _, cleanups = await resolve_dependencies(
            specs, req=req, receive=req.scope["cheema.receive"], path_param_names=set(), validate_body_fn=None,
            body_param_name=None, body_param_names=None, dep_cache={}, dependency_overrides=self.app.dependency_overrides,
        )
        failed: Optional[BaseException] = None
        try:
            return await self._handle_message(req, raw, headers, principal)
        except BaseException as exc:
            failed = exc
            raise
        finally:
            await run_cleanups(cleanups, failed)

    async def _handle_message(self, req: Request, raw: bytes, headers: dict[str, str], principal: Any) -> Response:
        try:
            message = json.loads(raw.decode("utf-8")) if raw else None
        except (ValueError, RecursionError):  # ValueError: not UTF-8, not JSON, or a number too long
            return JSONResponse(p.error_body(None, p.PARSE_ERROR, "Parse error: the body isn't JSON"), status=400, encoders={})
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return JSONResponse(p.error_body(None, p.INVALID_REQUEST, "Invalid request: send one JSON-RPC 2.0 object"), status=400, encoders={})
        method = message.get("method")
        request_id = message.get("id")
        if isinstance(request_id, str) and not _encodes(request_id):
            return JSONResponse(p.error_body(None, p.INVALID_REQUEST, "Invalid request: the id isn't valid Unicode text"), status=400, encoders={})
        if method is None and ("result" in message or "error" in message) and self._accept_answer(req, principal, message):
            return Response(status=202)
        if not isinstance(method, str):
            return JSONResponse(p.error_body(request_id, p.INVALID_REQUEST, "Invalid request: no method"), status=400, encoders={})
        if "id" not in message:
            return Response(status=202)  # a notification, such as notifications/initialized
        params = message.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return JSONResponse(p.error_body(request_id, p.INVALID_PARAMS, "params must be an object"), status=400, encoders={})

        version = p.requested_version(message)
        modern = version is not None
        try:
            if modern:
                p.check_modern_headers(message, headers, str(version))
            elif method != "initialize":
                header_version = headers.get("mcp-protocol-version")
                if header_version is not None and header_version not in p.HANDSHAKE_VERSIONS and method != "server/discover":
                    raise p.ProtocolError(
                        p.UNSUPPORTED_PROTOCOL_VERSION,
                        f"Unsupported protocol version: {header_version}",
                        data={"requested": header_version, "supported": list(p.SUPPORTED_VERSIONS)},
                    )
            state = self._call_state(params, req, headers, modern=modern, principal=principal) if method == "tools/call" else None
        except p.ProtocolError as exc:
            return _reply(p.error_body(request_id, exc.code, exc.message, exc.data), status=exc.status)
        except _InvalidParams as exc:
            return _reply(p.error_body(request_id, p.INVALID_PARAMS, str(exc)))

        work = functools.partial(self._dispatch, method, params, req, modern=modern, principal=principal, state=state)
        if state is not None and "text/event-stream" in headers.get("accept", "") and (state.progress_token is not None or (state.can_ask and not modern)):
            return await self._stream_call(request_id, work, state, req, principal, modern=modern)
        response, _ = await self._answer(request_id, method, work, req, modern=modern)
        if method == "initialize" and self._client_can_answer(params.get("capabilities")) and self._asks():
            # The older protocol says what a client can do only here; the session id carries it.
            response.headers = [*list(response.headers or []), (b"mcp-session-id", (_ELICIT_SESSION + secrets.token_urlsafe(18)).encode("ascii"))]
        return response

    async def _answer(self, request_id: Any, method: str, work: Callable[[], Any], req: Request, *, modern: bool) -> tuple[Response, dict[str, Any]]:
        """Run one request and give its HTTP response and the JSON-RPC message inside it."""
        try:
            result = await work()
        except _AuthChallenge as challenge:
            return self._challenge_response(challenge, req), p.error_body(request_id, p.INVALID_REQUEST, challenge.message)
        except p.ProtocolError as exc:
            body = p.error_body(request_id, exc.code, exc.message, exc.data)
            return _reply(body, status=exc.status), body
        except _MethodNotFound:
            body = p.error_body(request_id, p.METHOD_NOT_FOUND, f"Method not found: {method}")
            return _reply(body, status=404 if modern else 200), body
        except _InvalidParams as exc:
            body = p.error_body(request_id, p.INVALID_PARAMS, str(exc))
            return _reply(body), body
        except BaseException as exc:
            if _ends_request(exc):
                raise
            _log_failure(exc, f"MCP {method}")
            body = p.error_body(request_id, p.INTERNAL_ERROR, "Internal error")
            return _reply(body, status=500), body
        if modern or method == "server/discover":
            result.setdefault("resultType", "complete")
            meta = result.setdefault("_meta", {})
            meta[p.META_SERVER_INFO] = self._server_info()
        body = p.result_body(request_id, result)
        return _reply(body), body

    # -- progress and questions -------------------------------------------------------------
    @staticmethod
    def _client_can_answer(capabilities: Any) -> bool:
        """True when a client's capabilities include form elicitation."""
        if not isinstance(capabilities, dict):
            return False
        elicitation = capabilities.get("elicitation")
        return isinstance(elicitation, dict) and (not elicitation or "form" in elicitation)

    def _asks(self) -> bool:
        """True when some route takes ``Depends(mcp_elicit)``."""
        return any(call is mcp_elicit for route in self.app._routes for call in _route_calls(route))

    def _caller(self, req: Request, principal: Any) -> str:
        """Who is calling, to tie a question and its answer to the same user."""
        headers = {k.lower(): v for k, v in req.headers.items()}
        if isinstance(principal, dict) and principal.get("sub") is not None:
            who: list[Any] = [principal.get("iss"), principal.get("sub")]
        else:
            who = [headers.get("authorization")]
        who.extend(headers.get(name) for name in self.forward_headers)
        return hashlib.sha256(json.dumps(who, default=str).encode("utf-8")).hexdigest()

    def _call_state(self, params: dict[str, Any], req: Request, headers: dict[str, str], *, modern: bool, principal: Any) -> CallState:
        meta = params.get("_meta")
        meta = meta if isinstance(meta, dict) else {}
        token = meta.get("progressToken")
        if not isinstance(token, (str, int)) or isinstance(token, bool):
            token = None
        if not modern:
            can_ask = headers.get("mcp-session-id", "").startswith(_ELICIT_SESSION) and "text/event-stream" in headers.get("accept", "")
            return CallState(progress_token=token, can_ask=can_ask)
        can_ask = self._client_can_answer(meta.get("io.modelcontextprotocol/clientCapabilities"))
        sealed = params.get("requestState")
        if sealed is None:
            return CallState(progress_token=token, can_ask=can_ask)
        data = open_state(self._state_key, sealed)
        if data is None or data.get("t") != params.get("name") or data.get("a") != _arguments_digest(params) or not hmac.compare_digest(str(data.get("w")), self._caller(req, principal)):
            raise _InvalidParams("requestState is not valid for this call (it may have expired); call the tool again")
        responses = params.get("inputResponses")
        # Also without new responses: answers it already carries could run the action again.
        if data.get("n") or isinstance(responses, dict) and responses:
            self._use_once(str(sealed))
        return CallState(progress_token=token, can_ask=can_ask, answers=data.get("n"), asked=data.get("q"), responses=responses if isinstance(responses, dict) else None)

    def _use_once(self, sealed: str) -> None:
        """One answer runs one call: a repeat of the same requestState is refused (by this
        process; each worker keeps its own list)."""
        now = time.time()
        # Kept in the order they were added, which is the order they expire in.
        while self._answered and next(iter(self._answered.values())) <= now:
            del self._answered[next(iter(self._answered))]
        key = hashlib.sha256(sealed.encode("utf-8")).hexdigest()
        if key in self._answered:
            raise _InvalidParams("this answer was already used; call the tool again")
        self._answered[key] = now + self.elicitation_timeout

    def _input_required(self, state: CallState, params: dict[str, Any], req: Request, principal: Any) -> dict[str, Any]:
        assert state.pending is not None
        key, digest, question = state.pending
        sealed = seal_state(
            self._state_key,
            {"t": params.get("name"), "a": _arguments_digest(params), "w": self._caller(req, principal), "n": state.answers, "q": {key: digest}},
            ttl=self.elicitation_timeout,
        )
        return {"resultType": "input_required", "inputRequests": {key: {"method": "elicitation/create", "params": question}}, "requestState": sealed}

    def _accept_answer(self, req: Request, principal: Any, message: dict[str, Any]) -> bool:
        """Hand a client's reply to the call that is waiting for it (older protocol)."""
        request_id = message.get("id")
        waiting = self._waiting.get(request_id) if isinstance(request_id, str) else None
        if waiting is None:
            return False
        future, caller = waiting
        if not hmac.compare_digest(caller, self._caller(req, principal)):
            return False
        if not future.done():
            future.set_result(message)
        return True

    def abandon_questions(self) -> None:
        """Stop waiting for answers, such as when the client has gone."""
        for future, _ in list(self._waiting.values()):
            if not future.done():
                future.set_result(None)

    async def _ask_over_stream(self, state: CallState, req: Request, principal: Any, waiting: list[str]) -> Optional[str]:
        """Put the pending question to an older-protocol client and keep its answer. Returns why
        it couldn't, or ``None`` when the route can run again."""
        assert state.pending is not None and state.emit is not None
        key, digest, question = state.pending
        if "gone" in waiting:
            return "The client disconnected before it could be asked."
        if "admitted" not in waiting:
            # Each waiting call holds a request slot, and its answer needs a free one to arrive.
            # A call is let in at its first question, so a user's answer is never wasted on
            # a refusal at the second.
            limit = min(_MAX_WAITING, max(1, getattr(self.app, "_max_concurrency", _MAX_WAITING * 4) // 4))
            if self._asking >= limit:
                return "Too many questions are waiting for an answer; try again shortly."
            self._asking += 1
            waiting.append("admitted")
        request_id = "cheema-ask-" + secrets.token_urlsafe(18)
        future: "asyncio.Future[Any]" = asyncio.get_running_loop().create_future()
        self._waiting[request_id] = (future, self._caller(req, principal))
        waiting.append(request_id)
        try:
            state.emit({"jsonrpc": "2.0", "id": request_id, "method": "elicitation/create", "params": question})
            reply = await asyncio.wait_for(future, timeout=self.elicitation_timeout)
        except asyncio.TimeoutError:
            return f"No answer arrived within {self.elicitation_timeout:g} seconds, so nothing was done."
        finally:
            self._waiting.pop(request_id, None)
            waiting.remove(request_id)
        if reply is None:
            return "The client left before answering, so nothing was done."
        if "error" in reply or not state.answer(key, digest, reply.get("result")):
            return "The client couldn't get an answer from the user, so nothing was done."
        return None

    async def _stream_call(self, request_id: Any, work: Callable[[], Any], state: CallState, req: Request, principal: Any, *, modern: bool) -> Response:
        """Run a tool call that may send messages before its result. The reply is plain JSON,
        exactly as usual, unless the tool reports progress or asks something first; then it is a
        stream of server-sent events that ends with the result."""
        loop = asyncio.get_running_loop()
        queue: "asyncio.Queue[tuple[str, Any, Any]]" = asyncio.Queue()
        waiting: list[str] = []

        def put(item: tuple[str, Any, Any]) -> None:
            # through the loop, from any thread, so messages and the result keep their order
            loop.call_soon_threadsafe(queue.put_nowait, item)

        state.emit = lambda message: put(("message", message, None))
        state.queued = queue.qsize

        async def rounds() -> dict[str, Any]:
            while True:
                result = await work()
                if modern or result.get("resultType") != "input_required":
                    return result
                refusal = await self._ask_over_stream(state, req, principal, waiting)
                if refusal is not None:
                    return _tool_error(refusal)

        async def run() -> None:
            try:
                response, body = await self._answer(request_id, "tools/call", rounds, req, modern=modern)
            finally:
                if "admitted" in waiting:
                    waiting.remove("admitted")
                    self._asking -= 1
            state.emit = None
            put(("done", response, body))

        task = loop.create_task(run())
        try:
            first = await queue.get()
        except BaseException:
            task.cancel()
            raise
        if first[0] == "done":
            return first[1]
        receive = req.scope.get("cheema.receive")
        # an in-process client has to hold back "disconnect" until the stream has ended
        req.scope["cheema.wait_for_disconnect"] = True

        async def events():
            gone = asyncio.ensure_future(_until_disconnect(receive)) if receive is not None else None
            get: Optional["asyncio.Task[Any]"] = None
            item = first

            def left() -> bool:
                return gone is not None and gone.done() and gone.exception() is None

            try:
                while True:
                    kind, value, body = item
                    if kind == "done":
                        if "error" in body and value.status in (401, 403):
                            # too late for an HTTP challenge: say it as the tool's error
                            body = p.result_body(request_id, _tool_error(body["error"]["message"]))
                        yield _sse(body)
                        return
                    yield _sse(value)
                    get = loop.create_task(queue.get())
                    # the client may also have left while the last event was being sent, so
                    # that is checked before waiting and before taking the next message
                    while not left():
                        watch = {get} if gone is None or gone.done() else {get, gone}
                        done, _ = await asyncio.wait(watch, timeout=_KEEPALIVE_SECONDS, return_when=asyncio.FIRST_COMPLETED)
                        if get in done:
                            break
                        if not done:
                            yield b": ping\n\n"
                    if left():
                        if not modern:
                            # the older protocol doesn't treat this as a cancel: let the
                            # call finish, but don't wait for answers that can't come
                            future = next((self._waiting[w] for w in waiting if w in self._waiting), None)
                            waiting.insert(0, "gone")
                            if future is not None and not future[0].done():
                                future[0].set_result(None)
                            await asyncio.shield(task)
                        return
                    item = get.result()
            finally:
                for extra in (get, gone):
                    if extra is not None and not extra.done():
                        extra.cancel()
                if not task.done():
                    task.cancel()  # the client closed the stream: stop the tool

        return _EventStream(events(), headers=[(b"cache-control", b"no-cache, no-transform"), (b"x-accel-buffering", b"no")], media_type="text/event-stream")

    def _server_info(self) -> dict[str, Any]:
        return {"name": self.name, "version": str(self.version)}

    def _capabilities(self) -> dict[str, Any]:
        caps: dict[str, Any] = {"tools": {"listChanged": False}}
        if self.resources:
            caps["resources"] = {"listChanged": False}
        if self._prompt_list:
            caps["prompts"] = {"listChanged": False}
        return caps

    async def _dispatch(self, method: str, params: dict[str, Any], req: Request, *, modern: bool, principal: Any = None, state: Optional[CallState] = None) -> dict[str, Any]:
        if method == "server/discover":
            result: dict[str, Any] = {
                "supportedVersions": list(p.SUPPORTED_VERSIONS),
                "capabilities": self._capabilities(),
                "ttlMs": _LIST_TTL_MS,
                "cacheScope": "public",
            }
            if self.instructions:
                result["instructions"] = self.instructions
            return result
        if method == "initialize":
            result = {
                "protocolVersion": p.negotiate_handshake_version(params.get("protocolVersion")),
                "capabilities": self._capabilities(),
                "serverInfo": self._server_info(),
            }
            if self.instructions:
                result["instructions"] = self.instructions
            return result
        if method == "ping" and not modern:
            return {}
        if method == "tools/list":
            tools = {**self.tools, **await self._remote_tools_for(req)}
            result = {"tools": [tools[name].definition() for name in sorted(tools)]}
            if modern:
                result["ttlMs"] = _LIST_TTL_MS
                # with other servers' tools, the list can depend on who asks
                result["cacheScope"] = "private" if self._remotes else "public"
            return result
        if method == "tools/call":
            name = params.get("name")
            remote_tools = None
            if self._remotes and isinstance(name, str) and name not in self.tools:
                unavailable: list[Any] = []
                remote_tools = await self._remote_tools_for(req, unavailable)
                missing = next((r for r in unavailable if name.startswith(r.prefix)), None)
                if missing is not None and name not in remote_tools:
                    return _tool_error(f"The {missing.name} MCP server can't be reached right now, so {name!r} can't be called. Try again shortly.")
            return await self.call_tool(params, req, principal=principal, remote_tools=remote_tools, state=state)
        if method in ("resources/list", "resources/templates/list") and self.resources:
            templates = method == "resources/templates/list"
            key = "resourceTemplates" if templates else "resources"
            result = {key: [r.definition() for r in self.resources if r.is_template == templates]}
            if modern:
                result["ttlMs"] = _LIST_TTL_MS
                result["cacheScope"] = "public"
            return result
        if method == "resources/read" and self.resources:
            result = await self.read_resource(params, req, principal=principal)
            if modern:
                result["ttlMs"] = 0
                result["cacheScope"] = "private"
            return result
        if method == "prompts/list" and self._prompt_list:
            result = {"prompts": [pr.definition() for pr in self.prompts.values()]}
            if modern:
                result["ttlMs"] = _LIST_TTL_MS
                result["cacheScope"] = "public"
            return result
        if method == "prompts/get" and self._prompt_list:
            prompt_name = params.get("name")
            prompt = self.prompts.get(prompt_name) if isinstance(prompt_name, str) else None
            if prompt is None:
                raise _InvalidParams(f"Unknown prompt: {params.get('name')}")
            arguments = params.get("arguments") or {}
            if not isinstance(arguments, dict):
                raise _InvalidParams("arguments must be an object")
            try:
                async with asyncio.timeout(self.timeout):
                    messages = await prompt.render(arguments)
            except ValueError as exc:
                raise _InvalidParams(str(exc)) from None
            except TimeoutError:
                raise p.ProtocolError(p.INTERNAL_ERROR, f"The {prompt.name} prompt took longer than {self.timeout:g} seconds", status=200) from None
            result = {"messages": messages}
            if prompt.description:
                result["description"] = prompt.description
            return result
        raise _MethodNotFound(method)

    async def read_resource(self, params: dict[str, Any], req: Request, *, principal: Any = None) -> dict[str, Any]:
        """Answer ``resources/read``: find the resource for the URI and read it through the app."""
        uri = params.get("uri")
        if not isinstance(uri, str):
            raise _InvalidParams("uri must be a string")
        if len(uri) > _MAX_URI:
            raise _InvalidParams(f"uri is longer than {_MAX_URI} characters")
        for resource in self.resources:
            values = resource.match(uri)
            if values is not None:
                break
        else:
            raise _InvalidParams(f"Resource not found: {uri}")
        target = MCPTool(
            name=f"resource:{resource.name}",
            method=resource.method,
            path=resource.path,
            route_name=resource.name,
            title=None,
            description="",
            input_schema={},
            output_schema=None,
            path_params=() if resource.via_query else resource.variables,
            query_params=resource.variables if resource.via_query else (),
            body_key=None,
            route=resource.route,
        )
        state = CallState()
        audit = getattr(self.app, "_audit", None)

        def record(status: int) -> None:
            if audit is not None:
                audit.record_nowait("mcp.resource_read", actor=principal, target=uri, outcome=_outcome(status), request=req, details={"status": status})

        status, body, size = 500, b"", 0
        headers: dict[str, str] = {}
        try:
            async with asyncio.timeout(self.timeout):
                status, headers, body, size = await self._send(target, values, req, state)
        except _BadValue:
            raise _InvalidParams(f"Resource not found: {uri}") from None
        except TimeoutError:
            record(504)
            raise p.ProtocolError(p.INTERNAL_ERROR, f"Reading {uri} took longer than {self.timeout:g} seconds", status=200) from None
        except InputNeeded:
            pass
        except BaseException as exc:
            cancelled = _ends_request(exc)
            record(499 if cancelled else 500)
            if cancelled:
                raise
            _log_failure(exc, f"Reading the {resource.name} resource")
            raise p.ProtocolError(p.INTERNAL_ERROR, f"Reading {uri} failed before the reply was complete", status=200) from None
        if state.stopped:
            raise p.ProtocolError(p.INTERNAL_ERROR, f"Reading {uri} needs an answer from the user, which only a tool call can ask for", status=200)
        record(status)
        if self.auth is not None and status == 401:
            raise _AuthChallenge(401, self.scopes, "invalid_token", "The route refused the token")
        if status == 404:
            raise _InvalidParams(f"Resource not found: {uri}")
        if 300 <= status < 400:
            raise p.ProtocolError(p.INTERNAL_ERROR, f"Reading {uri} failed with HTTP {status}: it redirects to {headers.get('location', 'nowhere')}", status=200)
        if status >= 400:
            raise p.ProtocolError(p.INTERNAL_ERROR, f"Reading {uri} failed with HTTP {status}: {body[:500].decode('utf-8', 'replace')}", status=200)
        mime = headers.get("content-type", resource.mime_type).split(";")[0].strip() or resource.mime_type
        item: dict[str, Any] = {"uri": uri, "mimeType": mime}
        if mime.startswith("text/") or "json" in mime or "xml" in mime:
            item["text"] = body.decode("utf-8", "replace")
        else:
            import base64

            item["blob"] = base64.b64encode(body).decode("ascii")
        meta: dict[str, Any] = {}
        if size > self.max_result:
            meta["cheema/truncatedAtBytes"] = self.max_result
        if headers.get(ROWS_CUT_HEADER):
            meta["cheema/rowLimit"] = int(headers[ROWS_CUT_HEADER])
        if meta:
            item["_meta"] = meta
        return {"contents": [item]}

    # -- auth ------------------------------------------------------------------------------
    def protected_resource_metadata(self) -> dict[str, Any]:
        """The OAuth protected resource metadata (RFC 9728) for this endpoint."""
        meta: dict[str, Any] = {"resource": self.resource_url, "bearer_methods_supported": ["header"]}
        if self.authorization_servers:
            meta["authorization_servers"] = list(self.authorization_servers)
        if self.scopes:
            meta["scopes_supported"] = list(self.scopes)
        meta["resource_name"] = self.name
        return meta

    def _metadata_url(self, root: str = "") -> str:
        """Where the protected resource metadata is served. In a mounted app that is under ``root``."""
        assert self.resource_url is not None
        parts = urlsplit(self.resource_url)
        prefix = root.rstrip("/") if parts.path.startswith(root.rstrip("/") + "/") else ""
        return f"{parts.scheme}://{parts.netloc}{prefix}/.well-known/oauth-protected-resource{parts.path.rstrip('/')}"

    async def _authenticate(self, req: Request) -> Any:
        assert self.auth is not None
        has_token = bool(req.headers.get("authorization"))
        try:
            principal = await ask_gate(self.auth, req, on_loop=True)
        except HTTPError as exc:
            if exc.status == 403:
                raise _AuthChallenge(403, self.scopes, "insufficient_scope", exc.message or "Forbidden") from None
            raise _AuthChallenge(401, self.scopes, "invalid_token" if has_token else None, "Unauthorized") from None
        if principal is None or principal is False or isinstance(principal, Response):
            raise _AuthChallenge(401, self.scopes, "invalid_token" if has_token else None, "Unauthorized")
        if isinstance(principal, dict) and not getattr(self.auth, _FIXED_TOKEN, False) and self.audience is not False:
            expected = str(self.audience or self.resource_url).rstrip("/")
            aud = principal.get("aud")
            values = aud if isinstance(aud, list) else [aud]
            if expected not in {str(v).rstrip("/") for v in values if v is not None}:
                log_event("mcp.audience_refused", level=30, expected=expected)
                raise _AuthChallenge(401, self.scopes, "invalid_token", "The token was not issued for this MCP endpoint")
        return principal

    def _challenge_response(self, challenge: "_AuthChallenge", req: Request) -> Response:
        parts = [f'resource_metadata="{self._metadata_url(str(req.scope.get("root_path") or ""))}"']
        if challenge.scopes:
            parts.append(f'scope="{" ".join(challenge.scopes)}"')
        if challenge.error:
            parts.append(f'error="{challenge.error}"')
        header = "Bearer " + ", ".join(parts)
        body = p.error_body(None, p.INVALID_REQUEST, challenge.message)
        return JSONResponse(body, status=challenge.status, headers=[(b"www-authenticate", header.encode("latin-1", "replace"))], encoders={})

    # -- tool calls ------------------------------------------------------------------------
    async def call_tool(self, params: dict[str, Any], req: Request, *, principal: Any = None, remote_tools: Optional[dict[str, MCPTool]] = None, state: Optional[CallState] = None) -> dict[str, Any]:
        name = params.get("name")
        tool = (self.tools.get(name) or (remote_tools or {}).get(name)) if isinstance(name, str) else None
        if tool is None:
            raise _InvalidParams(f"Unknown tool: {name}")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise _InvalidParams("arguments must be an object")
        if state is None:
            state = CallState()
        state.start_run()
        if tool.remote is not None:
            return await self._call_remote(tool, arguments, req, principal, state)
        allowed = set(tool.path_params) | set(tool.query_params) | ({tool.body_key} if tool.body_key else set())
        if tool.arguments_as_body:
            allowed = set(tool.input_schema.get("properties", {}))
            absent = [n for n in tool.input_schema.get("required", []) if arguments.get(n) is None]
            if absent:
                return _tool_error(f"Missing required arguments: {', '.join(absent)}.")
        unknown = sorted(set(arguments) - allowed)
        if unknown:
            return _tool_error(f"Unknown arguments: {', '.join(unknown)}. This tool takes: {', '.join(sorted(allowed)) or 'no arguments'}.")
        if tool.body_key and tool.body_key in tool.input_schema.get("required", []) and arguments.get(tool.body_key) is None:
            return _tool_error(f"Missing required arguments: {tool.body_key}.")
        missing = [n for n in tool.path_params if arguments.get(n) is None]
        if missing:
            return _tool_error(f"Missing required arguments: {', '.join(missing)}.")

        log_event("mcp.tool_call", tool=tool.name, route=tool.route_name)
        status, body, size = 500, b"", 0
        resp_headers: dict[str, str] = {}
        try:
            async with asyncio.timeout(self.timeout):
                status, resp_headers, body, size = await self._send(tool, arguments, req, state)
        except _BadValue as exc:
            self._audit(req, principal, tool, arguments, status=404, outcome="failure", state=state)
            return _tool_error(f"HTTP 404: {exc}")
        except TimeoutError:
            log_event("mcp.tool_timeout", level=30, tool=tool.name, timeout=self.timeout)
            self._audit(req, principal, tool, arguments, status=504, outcome="failure", state=state)
            return _tool_error(f"The tool took longer than {self.timeout:g} seconds and was stopped.")
        except InputNeeded:
            pass  # asked while its reply was being sent; the question is in state
        except BaseException as exc:
            cancelled = _ends_request(exc)
            self._audit(req, principal, tool, arguments, status=499 if cancelled else 500, outcome="failure", state=state)
            if cancelled:
                raise
            _log_failure(exc, f"The {tool.name} tool")
            return _tool_error("HTTP 500: the route failed before its reply was complete.")
        if state.refused is not None:
            self._audit(req, principal, tool, arguments, status=409, outcome="denied", state=state)
            return _tool_error(state.refused)
        if state.pending is not None:
            audit = getattr(self.app, "_audit", None)
            if audit is not None:  # the call itself is recorded once it has run
                audit.record_nowait("mcp.question", actor=principal, target=tool.name, outcome="success", request=req, details={"question": state.pending[2]["message"]})
            return self._input_required(state, params, req, principal)
        self._audit(req, principal, tool, arguments, status=status, outcome=_outcome(status), state=state)
        if tool.own_auth and status in (401, 403):
            # the route checks a credential of its own (such as the actuator's token), not the MCP token
            body = body + b"\n[The route needs its own credential; send it with forward_headers on add_mcp().]"
        elif self.auth is not None and status == 401:
            raise _AuthChallenge(401, self.scopes, "invalid_token", "The route refused the token")
        if self.auth is not None and status == 403 and tool.scopes and not tool.own_auth and not _has_scopes(principal, tool.scopes):
            raise _AuthChallenge(403, tool.scopes, "insufficient_scope", f"The {tool.name} tool needs these scopes: {' '.join(tool.scopes)}")
        return self._result(status, resp_headers, body, size, typed=tool.output_schema is not None)

    def _audit(self, req: Request, principal: Any, tool: MCPTool, arguments: dict[str, Any], *, status: int, outcome: str, state: Optional[CallState] = None) -> None:
        audit = getattr(self.app, "_audit", None)
        if audit is None:
            return
        details: dict[str, Any] = {"route": tool.route_name, "method": tool.method, "status": status, "arguments": dict(arguments)}
        if state is not None and state.answers:
            details["answers"] = [state.answers[key]["a"] for key in sorted(state.answers)]
        audit.record_nowait(
            "mcp.tool_call",
            actor=principal,
            target=tool.name,
            outcome=outcome,
            request=req,
            details=details,
        )

    def _build_path(self, tool: MCPTool, arguments: dict[str, Any]) -> tuple[str, str, dict[str, str]]:
        """The path as a server gives it to the app, the same percent-encoded, and the route's path values."""
        path, sent = [], []
        values: dict[str, str] = {}
        for seg in tool.path.split("/"):
            plain = quoted = ""
            for part in _segment_parts(seg):
                if isinstance(part, str):
                    plain += part
                    quoted += quote(part, safe=_PATH_SAFE)
                    continue
                pname, converter = part
                value = _plain(arguments[pname])
                if converter == "path":
                    value = "/".join(piece for piece in value.split("/") if piece)  # as the router reads it
                elif "/" in value:
                    # A server decodes %2F before the app matches the path, so no request can have this value either.
                    raise _BadValue(f"{pname} can't hold a '/'")
                if not value or not _is_valid_converter_value(converter, value):
                    raise _BadValue(f"{pname} can't be empty" if not value else f"{pname} must be a valid {converter}")
                values[pname] = value
                plain += value
                try:
                    quoted += quote(value, safe="/" if converter == "path" else "")
                except UnicodeEncodeError:
                    raise _BadValue(f"{pname} holds text that isn't valid Unicode") from None
            path.append(plain)
            sent.append(quoted)
        return "/".join(path), "/".join(sent), values

    async def _send(self, tool: MCPTool, arguments: dict[str, Any], req: Request, state: CallState) -> tuple[int, dict[str, str], bytes, int]:
        """Run the tool's route: the reply's status, headers, body (cut at ``max_result``) and full size."""
        path, raw_path, path_values = self._build_path(tool, arguments)
        query: list[tuple[str, str]] = []
        for qname in tool.query_params:
            value = arguments.get(qname)
            if value is None:
                continue
            if isinstance(value, (list, tuple)):
                query.extend((qname, _plain(v)) for v in value)
            else:
                query.append((qname, _plain(value)))
        body = b""
        headers: list[tuple[bytes, bytes]] = [(b"accept", b"application/json"), (b"user-agent", b"cheema-mcp")]
        payload: Any = arguments if tool.arguments_as_body else (arguments.get(tool.body_key) if tool.body_key else None)
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers.append((b"content-type", b"application/json"))
            headers.append((b"content-length", str(len(body)).encode("ascii")))
        try:
            query_string = urlencode(query).encode("ascii")
        except UnicodeEncodeError:
            raise _BadValue("an argument holds text that isn't valid Unicode") from None
        outer = req.scope
        root = outer.get("root_path", "")
        # Some servers keep the root path in front of the path; the call then looks like its own request.
        prefix = root if root and outer.get("path") == root + self.path else ""
        passed = {b"authorization", b"host", *(h.encode("latin-1") for h in self.forward_headers)}
        for key, value in outer.get("headers", []):
            if key.lower() in passed:
                headers.append((key.lower(), value))
        scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": outer.get("http_version", "1.1"),
            "method": tool.method,
            "scheme": outer.get("scheme", "http"),
            "path": prefix + path,
            "raw_path": (quote(prefix, safe=_PATH_SAFE) + raw_path).encode("ascii"),
            "query_string": query_string,
            "root_path": root,
            "headers": headers,
            "client": outer.get("client"),
            "server": outer.get("server"),
            "extensions": {},
            # A function offered only here, or a route that reports progress, gets the endpoint's
            # timeout. Any other route keeps the app's own limit, as over plain HTTP.
            SCOPE_KEY: {"tool": tool.name, "state": state, "timeout": self.timeout if tool.route is None or tool.reports else None},
        }
        # Reasons for the response caches to leave the call alone. They know a signed-in request by
        # its headers, and this one may hold none of those the caller sent. Nor can they keep the
        # replies of two callers apart by such a header. (``accept-encoding`` only says how it is sent.)
        given = {k.decode("latin-1").lower(): (k, v) for k, v in outer.get("headers", [])}
        scope[SCOPE_KEY]["signed_in"] = self.auth is not None or "cheema.mount_auth" in outer or not given.keys().isdisjoint(api_key_headers() | {"cookie"})
        kept = {k.decode("latin-1") for k, _ in headers} | {"accept-encoding"}
        scope[SCOPE_KEY]["left_out"] = {name: pair for name, pair in given.items() if name not in kept}
        if tool.route is not None:
            scope[SCOPE_KEY]["route"] = (self.app, path, Match(handler=tool.route, params=path_values))
            # And its path may be the address of something else: ``/users/export`` for the user "export".
            scope[SCOPE_KEY]["borrowed_path"] = not self._owns_path(tool, path)
        if "state" in outer:
            scope["state"] = _copied_state(outer["state"])
        if "cheema.mount_auth" in outer:  # who the gate of the mount this app is behind let in
            scope["cheema.mount_auth"] = outer["cheema.mount_auth"]
        done = asyncio.Event()
        sent_body = False

        async def receive():
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": body, "more_body": False}
            await done.wait()
            return {"type": "http.disconnect"}

        status = 500
        resp_headers: dict[str, str] = {}
        chunks: list[bytes] = []
        size = 0

        async def send(message: dict[str, Any]):
            nonlocal status, size
            if message["type"] == "http.response.start":
                status = int(message["status"])
                for k, v in message.get("headers", []):
                    resp_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
            elif message["type"] == "http.response.body":
                chunk = message.get("body", b"")
                if size < self.max_result:
                    chunks.append(chunk[: self.max_result - size])
                size += len(chunk)
                if not message.get("more_body", False):
                    done.set()

        try:
            await self.app(scope, receive, send)
        finally:
            done.set()
        if tool.method == "HEAD":
            chunks, size = [], 0
        return status, resp_headers, b"".join(chunks), size

    def _owns_path(self, tool: MCPTool, path: str) -> bool:
        """Whether a plain request for ``path`` would reach the tool's route too."""
        found = self.app.router.match(tool.method, path)
        prefixes = [m.prefix for m in self.app._static_mounts] + [prefix for prefix, _ in self.app._subapps]
        return found is not None and found.handler is tool.route and not any(path == p or path.startswith(p + "/") for p in prefixes)

    def _result(self, status: int, headers: dict[str, str], body: bytes, size: int, *, typed: bool = False) -> dict[str, Any]:
        content_type = headers.get("content-type", "")
        is_json = "json" in content_type
        truncated = size > self.max_result
        text: str
        data: Any = None
        if 300 <= status < 400 and headers.get("location"):
            text = f"the route redirects to {headers['location']}, which a tool call doesn't follow."
        elif not body:
            text = "No content." if status < 300 else f"HTTP {status} with an empty body."
        elif is_json or content_type.startswith("text/") or not content_type:
            text = body.decode("utf-8", errors="replace")
            if is_json and not truncated:
                try:
                    data = json.loads(text, parse_constant=lambda _: None)  # clients can't read NaN
                except (ValueError, RecursionError):
                    data = None
        else:
            text = f"The route returned {size} bytes of {content_type}, which isn't shown here."
            truncated = False
        if truncated:
            text += f"\n[Cut at {self.max_result} bytes: the full reply was larger.]"
        if status >= 300:
            return _tool_error(f"HTTP {status}: {text}")
        if truncated and typed:
            # Clients refuse a success without the data the tool's output schema promises, and
            # then show nothing; an error they pass on.
            return _tool_error(text)
        result: dict[str, Any] = {"content": [{"type": "text", "text": text}], "isError": False}
        if isinstance(data, dict):
            result["structuredContent"] = data
        return result


class _OnlyRoute:
    """An app as ``build_openapi()`` reads it, with a single route."""

    def __init__(self, app: Any, route: Any):
        self._app = app
        self._routes = [route]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._app, name)


class _EventStream(StreamingResponse):
    """A stream whose generator is always closed, so a client that leaves stops the tool."""

    async def send(self, send):
        try:
            await super().send(send)
        finally:
            await self.content.aclose()


def _encodes(text: str) -> bool:
    """False for text with half a surrogate pair (``"\\ud83d"``), which JSON can hold and UTF-8 can't."""
    try:
        text.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def _reply(body: dict[str, Any], status: int = 200) -> Response:
    """A JSON-RPC message as the reply, with ``?`` for text that UTF-8 can't hold."""
    reply = JSONResponse(body, status=status, encoders={})
    if b"\\ud" in reply.body:  # an escaped half (some clients refuse it), or just a backslash in a text
        return JSONResponse(_clean(body), status=status, encoders={})
    return reply


def _clean(message: Any) -> Any:
    return json.loads(json.dumps(message, ensure_ascii=False).encode("utf-8", "replace"))


def _sse(message: dict[str, Any]) -> bytes:
    text = json.dumps(message, separators=(",", ":"))
    if "\\ud" in text:  # an emoji, or half of one
        text = json.dumps(_clean(message), separators=(",", ":"))
    return b"event: message\ndata: " + text.encode("utf-8") + b"\n\n"


async def _until_disconnect(receive: Callable[[], Any]) -> None:
    while True:
        message = await receive()
        if message.get("type") == "http.disconnect":
            return
        await asyncio.sleep(0.1)


def _copied_state(state: Any) -> Any:
    """``request.state`` for a call of its own, so what the call sets there stays with it."""
    if isinstance(state, State):
        copied = State()
        copied.__dict__["_store"] = dict(state.__dict__["_store"])
        return copied
    return copy.copy(state)


def _arguments_digest(params: dict[str, Any]) -> str:
    text = json.dumps(params.get("arguments") or {}, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _relay_progress(state: CallState, params: dict[str, Any]) -> None:
    try:
        state.report(params.get("progress"), params.get("total"), params.get("message"))  # type: ignore[arg-type]
    except ValueError:
        pass  # another server's notification with no usable number


class _MethodNotFound(Exception):
    pass


async def _only_from_mcp(req: Request) -> None:
    """Guard on the routes behind ``@mcp.tool()`` and ``@mcp.resource()``: only tool calls reach them."""
    if "cheema.mcp_call" not in req.scope:
        raise HTTPError(404, "Not Found")


_mark_gate(_only_from_mcp, "mcp")


class _AuthChallenge(Exception):
    def __init__(self, status: int, scopes: Iterable[str], error: Optional[str], message: str):
        super().__init__(message)
        self.status = status
        self.scopes = tuple(scopes)
        self.error = error
        self.message = message


def fixed_token_auth(token: str, *, subject: str = "fixed-token", scopes: Iterable[str] = ()) -> Callable[..., Any]:
    """An ``auth`` for ``add_mcp()`` that accepts one fixed bearer token, for tests and local work.

    The endpoint logs a warning at startup when it uses one. Routes still run their own
    dependencies, so a route behind ``jwt_auth`` still needs a JWT.
    """
    import hmac

    if not token or len(token) < 16:
        raise ValueError("fixed_token_auth needs a token of at least 16 characters")
    expected = f"Bearer {token}".encode("utf-8")
    principal = {"sub": subject, "scope": " ".join(scopes)}

    async def check(req: Request) -> Any:
        given = req.headers.get("authorization", "").encode("utf-8")
        if not given:
            raise HTTPError(401, "Missing Authorization header")
        if not hmac.compare_digest(given, expected):
            raise HTTPError(401, "Invalid token")
        return dict(principal)

    setattr(check, _FIXED_TOKEN, True)
    return check


class _InvalidParams(Exception):
    pass


class _BadValue(Exception):
    """An argument that no request to the route could carry."""


def _names(value: Iterable[str]) -> tuple[str, ...]:
    """An option that takes several names, where a plain string is one of them."""
    if isinstance(value, str):
        return (value,) if value else ()
    return tuple(value)


def _path_matches(route_path: str, pattern: str) -> bool:
    """Match a route path against a pattern such as ``/reports/*``; ``{order_id:int}`` reads as ``{order_id}``."""
    from ..openapi import _openapi_path

    return fnmatch.fnmatchcase(_openapi_path(route_path), pattern)


def _outcome(status: int) -> str:
    return "success" if status < 300 else ("denied" if status in (401, 403) else "failure")


def _has_scopes(principal: Any, scopes: Iterable[str]) -> bool:
    """True when the caller's claims show that they hold all of ``scopes``."""
    held: set[str] = set()
    if isinstance(principal, dict):
        for claim in ("scope", "scopes", "scp"):
            value = principal.get(claim)
            held.update(value.split() if isinstance(value, str) else (str(v) for v in value) if isinstance(value, (list, tuple, set, frozenset)) else ())
    return held.issuperset(scopes)


def _ends_request(exc: BaseException) -> bool:
    """True when ``exc`` ends this request itself (the client left, the server stops). Anything
    else, such as ``SystemExit`` from a tool, is only that tool's failure."""
    if isinstance(exc, asyncio.CancelledError):
        task = asyncio.current_task()
        return task is None or task.cancelling() > 0
    return isinstance(exc, (KeyboardInterrupt, GeneratorExit))


def _log_failure(exc: BaseException, what: str) -> None:
    error_logger.error("%s failed with %s", what, type(exc).__name__, exc_info=(type(exc), exc, exc.__traceback__))


def _tool_error(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _plain(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return str(value)


def _resolve_ref(obj: Any, components: dict[str, Any]) -> Any:
    """Follow one ``#/components/...`` reference."""
    seen = 0
    while isinstance(obj, dict) and isinstance(obj.get("$ref"), str) and obj["$ref"].startswith("#/components/"):
        _, _, section, key = obj["$ref"].split("/", 3)
        obj = components.get(section, {}).get(key, {})
        seen += 1
        if seen > 32:
            break
    return obj


# Keywords whose value maps names to schemas, and ones whose value is plain data. A field of a
# model may itself be called "properties" or "nullable".
_NAMED_SCHEMAS = frozenset({"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"})
_PLAIN_DATA = frozenset({"default", "example", "examples", "enum", "const", "required"})


def _map_schemas(node: Any, visit: Callable[[Any], Any]) -> Any:
    """A copy of a schema with ``visit`` applied to each schema inside it."""
    if isinstance(node, list):
        return [visit(item) for item in node]
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {}
    for key, value in node.items():
        if key in _PLAIN_DATA:
            out[key] = value
        elif key in _NAMED_SCHEMAS and isinstance(value, dict):
            out[key] = {name: visit(item) for name, item in value.items()}
        else:
            out[key] = visit(value)
    return out


def _json_schema(schema: dict[str, Any], components: dict[str, Any]) -> dict[str, Any]:
    """An OpenAPI schema as plain JSON Schema: references move to ``$defs`` and ``nullable`` becomes a type."""
    from ..openapi import number_bounds

    schemas = components.get("schemas", {})
    used: dict[str, Any] = {}

    def convert(node: Any) -> Any:
        out = _map_schemas(node, convert)
        if not isinstance(node, dict):
            return out
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
            ref_name = ref.rsplit("/", 1)[1]
            out["$ref"] = f"#/$defs/{ref_name}"
            if ref_name not in used:
                used[ref_name] = None
                used[ref_name] = convert(schemas.get(ref_name, {}))
        out.pop("nullable", None)
        number_bounds(out)
        return _nullable(out) if node.get("nullable") is True else out

    top = schema
    if isinstance(top, dict) and isinstance(top.get("$ref"), str) and top["$ref"].startswith("#/components/schemas/"):
        top = schemas.get(top["$ref"].rsplit("/", 1)[1], {})
    result = convert(top)
    if used:
        result["$defs"] = dict(sorted(used.items()))
    return result


def _allow_null_properties(schema: dict[str, Any]) -> dict[str, Any]:
    """Let every object property be ``null`` in an output schema.

    Responses write unset optional fields as ``null``, but model schemas don't always say
    so; clients that check ``structuredContent`` against the schema would then reject a
    good reply.
    """

    def loosen(node: Any) -> Any:
        out = _map_schemas(node, loosen)
        if isinstance(out, dict) and isinstance(out.get("properties"), dict):
            out["properties"] = {name: _nullable(prop) for name, prop in out["properties"].items()}
        return out

    return loosen(schema)


def _drop_trimmed(schema: dict[str, Any], include: Any, exclude: Any, unset: bool, none: bool) -> None:
    """Don't require fields that ``response_model_include``, ``exclude`` and the like leave out of the reply."""
    if unset or none:  # these two apply at every depth
        for node in (schema, *schema.get("$defs", {}).values()):
            _drop_required(node)
    elif isinstance(schema.get("required"), list):
        kept = [name for name in schema["required"] if (include is None or name in include) and (exclude is None or name not in exclude)]
        if kept:
            schema["required"] = kept
        else:
            del schema["required"]


def _drop_required(node: Any) -> Any:
    if isinstance(node, dict):
        node.pop("required", None)
    return _map_schemas(node, _drop_required)


def _nullable(prop: Any) -> Any:
    if not isinstance(prop, dict):
        return prop
    kind = prop.get("type")
    if "const" in prop or "$ref" in prop or "anyOf" in prop or "oneOf" in prop or "allOf" in prop:
        if kind is None or "const" in prop:
            return prop if prop.get("const", ...) is None else {"anyOf": [prop, {"type": "null"}]}
    out = dict(prop)
    if isinstance(kind, str) and kind != "null":
        out["type"] = [kind, "null"]
    elif isinstance(kind, list) and "null" not in kind:
        out["type"] = [*kind, "null"]
    values = prop.get("enum")
    if isinstance(values, list) and None not in values:
        out["enum"] = [*values, None]
    return out
