"""An MCP endpoint that serves chosen routes as agent tools.

``app.add_mcp("/mcp")`` returns an ``MCPServer``. Routes join with ``@mcp.expose()`` or by
tag or name; nothing is exposed by default and only GET and HEAD routes can be tools.
Every tool call is sent through the app as an ordinary HTTP request, so middleware, the
route's dependencies (auth, scopes, roles), validation and rate limits all apply.
"""

from __future__ import annotations

import asyncio
import copy
import fnmatch
import inspect
import json
import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional
from urllib.parse import quote, urlencode

from ..deps import Body
from ..logs import log_event
from ..request import Request
from ..response import JSONResponse, Response
from ..routing import _parse_param_segment
from . import protocol as p

_TOOL_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_READ_METHODS = {"GET", "HEAD"}
_SKIP_HEADERS_FOR_TOOLS = {"header", "cookie"}
_MARK = "__cheema_mcp_expose__"
_LIST_TTL_MS = 300_000


@dataclass(frozen=True)
class _ExposeOptions:
    name: Optional[str] = None
    title: Optional[str] = None
    description: Optional[str] = None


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

    def definition(self) -> dict[str, Any]:
        tool: dict[str, Any] = {"name": self.name, "description": self.description, "inputSchema": self.input_schema}
        if self.title:
            tool["title"] = self.title
        if self.output_schema is not None:
            tool["outputSchema"] = self.output_schema
        tool["annotations"] = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True}
        return tool


class MCPServer:
    """The endpoint returned by ``app.add_mcp()``.

    ``include`` names routes (by route name or operation id), ``include_tags`` names tags and
    ``include_paths`` gives path patterns (``"/reports/*"``) whose GET and HEAD routes become
    tools; ``exclude`` keeps routes out even when a tag or pattern includes them. ``@mcp.expose()`` marks single routes. Requests that carry an ``Origin``
    header are refused unless the origin is in ``allowed_origins``. A tool's reply is cut at
    ``max_result`` bytes and a call is stopped after ``timeout`` seconds.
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
    ):
        if not path.startswith("/"):
            raise ValueError("the MCP path must start with '/'")
        if max_result < 1024:
            raise ValueError("max_result must be at least 1024 bytes")
        if timeout <= 0:
            raise ValueError("timeout must be greater than 0")
        self.app = app
        self.path = path.rstrip("/") or "/"
        self.name = name or getattr(app, "_title", "py-cheema-api")
        self.version = version or getattr(app, "_version", "0.1.0")
        self.instructions = instructions
        self.include = tuple(include)
        self.include_tags = tuple(include_tags)
        self.include_paths = tuple(include_paths)
        self.exclude = tuple(exclude)
        self.allowed_origins = {o.rstrip("/").lower() for o in allowed_origins}
        self.max_result = int(max_result)
        self.timeout = float(timeout)
        self._marked: dict[Any, _ExposeOptions] = {}
        self._tools: Optional[dict[str, MCPTool]] = None

    # -- choosing routes -----------------------------------------------------------------
    def expose(self, fn: Optional[Callable[..., Any]] = None, *, name: Optional[str] = None, title: Optional[str] = None, description: Optional[str] = None):
        """Make a route an MCP tool. Works above or below the route decorator.

        ``name`` defaults to the route's operation id, ``title`` to its summary and
        ``description`` to its description or docstring.
        """
        options = _ExposeOptions(name=name, title=title, description=description)

        def deco(func: Callable[..., Any]):
            self._marked[func] = options
            try:
                setattr(func, _MARK, options)
            except (AttributeError, TypeError):
                pass
            self._tools = None
            return func

        return deco(fn) if fn is not None else deco

    @property
    def tools(self) -> dict[str, MCPTool]:
        """The tools, built from the app's routes the first time they are needed."""
        if self._tools is None:
            self._tools = self._build_tools()
        return self._tools

    def _options_for(self, route: Any) -> Optional[_ExposeOptions]:
        handler = route.handler
        options = self._marked.get(handler)
        if options is None:
            options = getattr(handler, _MARK, None)
        return options if isinstance(options, _ExposeOptions) else None

    def _build_tools(self) -> dict[str, MCPTool]:
        routes = [r for r in self.app._routes if not r.internal and r.method.upper() != "WS" and r.path != self.path]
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
            if method not in _READ_METHODS:
                if explicit:
                    raise ValueError(f"route {route.name!r} is {method}; only GET and HEAD routes can be MCP tools")
                log_event("mcp.route_skipped", level=30, route=route.name, method=method, reason="only GET and HEAD routes can be tools")
                continue
            if method == "HEAD" and any(r.method.upper() == "GET" and r.path == route.path for r in routes):
                continue
            tool = self._tool_for(route, options or _ExposeOptions(), doc)
            if tool.name in tools:
                raise ValueError(f"two routes give the MCP tool name {tool.name!r}; set name= on @mcp.expose() for one of them")
            tools[tool.name] = tool
        return dict(sorted(tools.items()))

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
        success = [code for code in operation.get("responses", {}) if str(code).startswith("2")]
        if success:
            response = operation["responses"][success[0]]
            schema = response.get("content", {}).get("application/json", {}).get("schema")
            if schema is not None and _resolve_ref(schema, components).get("type") == "object":
                output_schema = _allow_null_properties(_json_schema(schema, components))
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
        )

    # -- the endpoint ----------------------------------------------------------------------
    def install(self) -> None:
        server = self

        async def mcp_endpoint(req: Request, raw: bytes = Body(default=b"", media_type="application/octet-stream")):
            return await server.handle(req, raw)

        async def mcp_other(req: Request):
            return JSONResponse(p.error_body(None, p.INVALID_REQUEST, "Method Not Allowed: the MCP endpoint takes POST"), status=405, headers=[(b"allow", b"POST")])

        self.app.post(self.path, name="cheema_mcp", include_in_schema=False)(mcp_endpoint)
        self.app.get(self.path, name="cheema_mcp_get", include_in_schema=False)(mcp_other)
        self.app.delete(self.path, name="cheema_mcp_delete", include_in_schema=False)(mcp_other)

        async def _check_tools():
            _ = self.tools

        self.app.startup(_check_tools)

    async def handle(self, req: Request, raw: bytes) -> Response:
        headers = {k.lower(): v for k, v in req.headers.items()}
        origin = headers.get("origin")
        if origin is not None and origin.rstrip("/").lower() not in self.allowed_origins:
            log_event("mcp.origin_refused", level=30, origin=origin)
            return JSONResponse(p.error_body(None, p.INVALID_REQUEST, "Origin not allowed"), status=403)
        try:
            message = json.loads(raw.decode("utf-8")) if raw else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JSONResponse(p.error_body(None, p.PARSE_ERROR, "Parse error: the body isn't JSON"), status=400)
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return JSONResponse(p.error_body(None, p.INVALID_REQUEST, "Invalid request: send one JSON-RPC 2.0 object"), status=400)
        method = message.get("method")
        request_id = message.get("id")
        if not isinstance(method, str):
            return JSONResponse(p.error_body(request_id, p.INVALID_REQUEST, "Invalid request: no method"), status=400)
        if "id" not in message:
            return Response(status=202)  # a notification, such as notifications/initialized
        params = message.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return JSONResponse(p.error_body(request_id, p.INVALID_PARAMS, "params must be an object"), status=400)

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
            result = await self._dispatch(method, params, req, modern=modern)
        except p.ProtocolError as exc:
            return JSONResponse(p.error_body(request_id, exc.code, exc.message, exc.data), status=exc.status)
        except _MethodNotFound:
            return JSONResponse(p.error_body(request_id, p.METHOD_NOT_FOUND, f"Method not found: {method}"), status=404 if modern else 200)
        except _InvalidParams as exc:
            return JSONResponse(p.error_body(request_id, p.INVALID_PARAMS, str(exc)), status=200)
        if modern or method == "server/discover":
            result.setdefault("resultType", "complete")
            meta = result.setdefault("_meta", {})
            meta[p.META_SERVER_INFO] = self._server_info()
        return JSONResponse(p.result_body(request_id, result))

    def _server_info(self) -> dict[str, Any]:
        return {"name": self.name, "version": str(self.version)}

    def _capabilities(self) -> dict[str, Any]:
        return {"tools": {"listChanged": False}}

    async def _dispatch(self, method: str, params: dict[str, Any], req: Request, *, modern: bool) -> dict[str, Any]:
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
            result = {"tools": [tool.definition() for tool in self.tools.values()]}
            if modern:
                result["ttlMs"] = _LIST_TTL_MS
                result["cacheScope"] = "public"
            return result
        if method == "tools/call":
            return await self.call_tool(params, req)
        raise _MethodNotFound(method)

    # -- tool calls ------------------------------------------------------------------------
    async def call_tool(self, params: dict[str, Any], req: Request) -> dict[str, Any]:
        name = params.get("name")
        tool = self.tools.get(name) if isinstance(name, str) else None
        if tool is None:
            raise _InvalidParams(f"Unknown tool: {name}")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise _InvalidParams("arguments must be an object")
        allowed = set(tool.path_params) | set(tool.query_params) | ({tool.body_key} if tool.body_key else set())
        unknown = sorted(set(arguments) - allowed)
        if unknown:
            return _tool_error(f"Unknown arguments: {', '.join(unknown)}. This tool takes: {', '.join(sorted(allowed)) or 'no arguments'}.")
        missing = [n for n in tool.path_params if arguments.get(n) is None]
        if missing:
            return _tool_error(f"Missing required arguments: {', '.join(missing)}.")

        log_event("mcp.tool_call", tool=tool.name, route=tool.route_name)
        try:
            status, resp_headers, body, truncated = await asyncio.wait_for(self._send(tool, arguments, req), timeout=self.timeout)
        except asyncio.TimeoutError:
            log_event("mcp.tool_timeout", level=30, tool=tool.name, timeout=self.timeout)
            return _tool_error(f"The tool took longer than {self.timeout:g} seconds and was stopped.")
        return self._result(status, resp_headers, body, truncated)

    def _build_path(self, tool: MCPTool, arguments: dict[str, Any]) -> str:
        out = []
        for seg in tool.path.split("/"):
            if seg.startswith("{") and seg.endswith("}"):
                pname, converter = _parse_param_segment(seg)
                value = _plain(arguments[pname])
                out.append(quote(value, safe="/" if converter == "path" else ""))
            else:
                out.append(seg)
        return "/".join(out)

    async def _send(self, tool: MCPTool, arguments: dict[str, Any], req: Request) -> tuple[int, dict[str, str], bytes, bool]:
        path = self._build_path(tool, arguments)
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
        if tool.body_key and arguments.get(tool.body_key) is not None:
            body = json.dumps(arguments[tool.body_key]).encode("utf-8")
            headers.append((b"content-type", b"application/json"))
            headers.append((b"content-length", str(len(body)).encode("ascii")))
        outer = req.scope
        for key, value in outer.get("headers", []):
            if key.lower() in (b"authorization", b"host"):
                headers.append((key.lower(), value))
        scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": outer.get("http_version", "1.1"),
            "method": tool.method,
            "scheme": outer.get("scheme", "http"),
            "path": path,
            "raw_path": path.encode("utf-8"),
            "query_string": urlencode(query).encode("ascii"),
            "root_path": outer.get("root_path", ""),
            "headers": headers,
            "client": outer.get("client"),
            "server": outer.get("server"),
            "extensions": {},
            "cheema.mcp_call": {"tool": tool.name},
        }
        if "state" in outer:
            scope["state"] = copy.copy(outer["state"])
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
        truncated = False

        async def send(message: dict[str, Any]):
            nonlocal status, size, truncated
            if message["type"] == "http.response.start":
                status = int(message["status"])
                for k, v in message.get("headers", []):
                    resp_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
            elif message["type"] == "http.response.body":
                chunk = message.get("body", b"")
                if size < self.max_result:
                    keep = chunk[: self.max_result - size]
                    chunks.append(keep)
                    if len(keep) < len(chunk):
                        truncated = True
                elif chunk:
                    truncated = True
                size += len(chunk)
                if not message.get("more_body", False):
                    done.set()

        try:
            await self.app(scope, receive, send)
        finally:
            done.set()
        if tool.method == "HEAD":
            chunks = []
        return status, resp_headers, b"".join(chunks), truncated

    def _result(self, status: int, headers: dict[str, str], body: bytes, truncated: bool) -> dict[str, Any]:
        content_type = headers.get("content-type", "")
        is_json = "json" in content_type
        text: str
        data: Any = None
        if not body:
            text = "No content." if status < 400 else f"HTTP {status} with an empty body."
        elif is_json or content_type.startswith("text/") or not content_type:
            text = body.decode("utf-8", errors="replace")
            if is_json and not truncated:
                try:
                    data = json.loads(text)
                except json.JSONDecodeError:
                    data = None
        else:
            text = f"The route returned {len(body)} bytes of {content_type}, which isn't shown here."
        if truncated:
            text += f"\n[Cut at {self.max_result} bytes: the full reply was larger.]"
        if status >= 400:
            return _tool_error(f"HTTP {status}: {text}")
        result: dict[str, Any] = {"content": [{"type": "text", "text": text}], "isError": False}
        if isinstance(data, dict):
            result["structuredContent"] = data
        return result


class _MethodNotFound(Exception):
    pass


class _InvalidParams(Exception):
    pass


def _path_matches(route_path: str, pattern: str) -> bool:
    """Match a route path against a pattern such as ``/reports/*``; ``{order_id:int}`` reads as ``{order_id}``."""
    from ..openapi import _openapi_path

    return fnmatch.fnmatchcase(_openapi_path(route_path), pattern)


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


def _json_schema(schema: dict[str, Any], components: dict[str, Any]) -> dict[str, Any]:
    """An OpenAPI schema as plain JSON Schema: references move to ``$defs`` and ``nullable`` becomes a type."""
    schemas = components.get("schemas", {})
    used: dict[str, Any] = {}

    def convert(node: Any) -> Any:
        if isinstance(node, list):
            return [convert(item) for item in node]
        if not isinstance(node, dict):
            return node
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str) and value.startswith("#/components/schemas/"):
                ref_name = value.rsplit("/", 1)[1]
                out["$ref"] = f"#/$defs/{ref_name}"
                if ref_name not in used:
                    used[ref_name] = None
                    used[ref_name] = convert(schemas.get(ref_name, {}))
            elif key == "nullable":
                continue
            else:
                out[key] = convert(value)
        if node.get("nullable") is True:
            if isinstance(out.get("type"), str):
                out["type"] = [out["type"], "null"]
            elif "$ref" in out or "allOf" in out or "oneOf" in out or "anyOf" in out:
                out = {"anyOf": [out, {"type": "null"}]}
        return out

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
        if isinstance(node, list):
            return [loosen(item) for item in node]
        if not isinstance(node, dict):
            return node
        out = {key: loosen(value) for key, value in node.items()}
        props = out.get("properties")
        if isinstance(props, dict):
            out["properties"] = {name: _nullable(prop) for name, prop in props.items()}
        return out

    result = loosen(schema)
    if isinstance(result.get("$defs"), dict):
        result["$defs"] = {name: loosen(value) for name, value in result["$defs"].items()}
    return result


def _nullable(prop: Any) -> Any:
    if not isinstance(prop, dict):
        return prop
    kind = prop.get("type")
    if isinstance(kind, str):
        return {**prop, "type": [kind, "null"]} if kind != "null" else prop
    if isinstance(kind, list):
        return prop if "null" in kind else {**prop, "type": [*kind, "null"]}
    if "$ref" in prop or "anyOf" in prop or "oneOf" in prop or "allOf" in prop:
        return {"anyOf": [prop, {"type": "null"}]}
    return prop
