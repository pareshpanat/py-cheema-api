from __future__ import annotations

import asyncio
import copy
import functools
import inspect
import json
import math
import os
import re
import sys
import time
import traceback
import types
import warnings
from collections import abc, deque
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, is_dataclass, replace
from datetime import date, datetime, timezone
from email.utils import format_datetime
from html import escape
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Awaitable,
    Callable,
    Mapping,
    Optional,
    TypedDict,
    Union,
    cast,
    get_args,
    get_origin,
)
from urllib.parse import parse_qsl, quote, urlencode

from . import guidance
from .annotations import (
    has_later_names,
    is_unresolved,
    later_fields,
    namespace_size,
    resolve_name,
    resolved_return,
    signature,
)
from .authz import _principal
from .cache import (
    CacheBackend,
    MemoryCache,
    RouteCache,
    default_cache,
    etag_matches,
    make_etag,
)
from .coerce import is_body_type, strip_type
from .data import (
    CSVResponse,
    JSONArrayResponse,
    NDJSONResponse,
    is_table,
    pick_format,
    table_columns,
    table_response,
)
from .databases.base import check_database
from .deps import (
    DependencyGroup,
    Depends,
    ParamSpec,
    _collect,
    _raise_collected,
    build_dependency_graph,
    check_content_type,
    close_dependencies,
    compile_route_plan,
    format_dependency_graph,
    iter_dependency_markers,
    prepare_annotations,
    query_value,
    resolve_dependencies,
    run_cleanups,
)
from .errors import HTTPError, NoMatchFound, error_headers
from .events.bus import Event, EventBus
from .extensions import setup_extension
from .gates import ask_gate, check_gate
from .logs import (
    _NO_NAME,
    LoggingMiddleware,
    _redact_text,
    configure_logging,
    error_logger,
    install_log_redaction,
    log_event,
    one_line,
)
from .middleware import MiddlewareStack
from .models import (
    _CHECK_ANNOTATED,
    _REPLY,
    _TEXT_BODY,
    FieldInfo,
    Model,
    compile_model_validator,
    compile_type_validator,
)
from .mounts import PATH_ROOT, SENT_ROOT, MountedLifespan, is_starlette_app, public_path
from .openapi import build_openapi
from .problem import ProblemDetailsResponse, problem_from_error
from .production import (
    InsecureSettingsError,
    SecurityFinding,
    SecurityPolicy,
    _mark_gate,
    _reaches_a_handler,
    apply_production_defaults,
    is_production,
    security_findings,
)
from .pydantic_compat import (
    dump_pydantic_model,
    is_pydantic_model_class,
    is_pydantic_model_instance,
    validate_pydantic_model,
)
from .request import Request, State, WebSocket
from .resilience import holds_slot
from .response import (
    APP_ENCODERS,
    ClientWatch,
    EventSourceResponse,
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    SSEEvent,
    StreamingResponse,
    TextResponse,
    _find_encoder,
    close_content,
    stream_until_disconnect,
)
from .response_filter import (
    _FilteredTable,
    compile_response_filter,
    compile_validated_filter,
    field_aliases,
    wraps_model,
)
from .routing import (
    Match,
    Router,
    _is_valid_converter_value,
    _segment_params,
    _segment_parts,
)
from .security import api_key_headers
from .utils import call_callable, is_async_callable, run_sync

if TYPE_CHECKING:
    from typing import Unpack

Handler = Callable[..., Awaitable[Any]]
_PATH_SAFE = "/:@!$&'()*+,;=-._~"  # what a URL path may hold as it is
_STATE_MISSING = object()


class RouteOptions(TypedDict, total=False):
    """Keyword arguments accepted by the route decorators (``get``, ``post``, ``patch`` ...)."""
    name: Optional[str]
    operation_id: Optional[str]
    response_model: Optional[Any]
    status_code: Optional[int]
    include_in_schema: bool
    internal: bool
    tags: Optional[list[str]]
    summary: Optional[str]
    description: Optional[str]
    responses: Optional[dict[Any, Any]]
    security: Optional[list[dict[str, list[str]]]]
    deprecated: bool
    callbacks: Optional[dict[str, Any]]
    webhooks: Optional[dict[str, Any]]
    examples: Optional[dict[str, Any]]
    response_description: Optional[str]
    openapi_extra: Optional[dict[str, Any]]
    dependencies: Optional[list[Any]]
    response_class: Optional[type]
    cache: Any
    max_body_bytes: Optional[int]
    max_file_size: Optional[int]
    response_model_include: Optional[Any]
    response_model_exclude: Optional[Any]
    response_model_exclude_unset: bool
    response_model_exclude_none: bool

@dataclass(slots=True)
class RouteDef:
    method: str
    path: str
    handler: Handler
    name: Optional[str] = None
    operation_id: Optional[str] = None
    response_model: Optional[Any] = None
    status_code: Optional[int] = None
    include_in_schema: bool = True
    internal: bool = False
    tags: Optional[list[str]] = None
    summary: Optional[str] = None
    description: Optional[str] = None
    responses: Optional[dict[Any, Any]] = None
    security: Optional[list[dict[str, list[str]]]] = None
    deprecated: bool = False
    callbacks: Optional[dict[str, Any]] = None
    webhooks: Optional[dict[str, Any]] = None
    examples: Optional[dict[str, Any]] = None
    response_description: Optional[str] = None
    openapi_extra: Optional[dict[str, Any]] = None
    subprotocols: Optional[list[str]] = None
    dependencies: Optional[list[Depends]] = None
    response_class: Optional[type] = None
    cache: Optional[RouteCache] = None
    # Route arguments that APIRouter passes on unchanged.
    options: Optional[dict[str, Any]] = None

@dataclass(slots=True)
class Route:
    method: str
    path: str
    handler: Handler
    name: str
    operation_id: str
    param_specs: list[ParamSpec]
    sig: inspect.Signature
    path_param_names: set[str]
    request_body_model: Optional[type[Model]] = None
    request_body_type: Optional[Any] = None
    request_body_param_name: Optional[str] = None
    request_body_param_names: set[str] | None = None
    validate_body_fn: Optional[Callable] = None
    response_model: Optional[Any] = None
    status_code: Optional[int] = None
    validate_response_fn: Optional[Callable] = None
    response_filter_fn: Optional[Callable] = None
    response_model_derived: bool = False
    include_in_schema: bool = True
    internal: bool = False
    tags: list[str] | None = None
    summary: Optional[str] = None
    description: Optional[str] = None
    responses: dict[Any, Any] | None = None
    security: list[dict[str, list[str]]] | None = None
    security_schemes: dict[str, dict[str, Any]] | None = None
    deprecated: bool = False
    callbacks: dict[str, Any] | None = None
    webhooks: dict[str, Any] | None = None
    examples: dict[str, Any] | None = None
    response_description: Optional[str] = None
    openapi_extra: dict[str, Any] | None = None
    subprotocols: list[str] | None = None
    dependencies: list[Depends] | None = None
    response_class: Optional[type] = None
    app_response_class: bool = False  # ``response_class`` is the app's default, not the route's own
    response_headers: list[tuple[bytes, bytes]] | None = None
    cache: Optional[RouteCache] = None
    max_body_bytes: Optional[int] = None
    max_file_size: Optional[int] = None
    reply_trim: Optional[_ReplyTrim] = None
    stream_item: Any = None
    async_handler: Optional[Handler] = None  # ``handler`` if it is async, so requests don't inspect it again


# The parts of a Route worked out from types, which change once a later name can be looked up.
_RESPONSE_ROUTE_FIELDS = ("response_model", "validate_response_fn", "response_filter_fn", "response_model_derived", "stream_item", "reply_trim")
_TYPED_ROUTE_FIELDS = (
    "param_specs", "sig", "request_body_model", "request_body_type", "request_body_param_name",
    "request_body_param_names", "validate_body_fn", *_RESPONSE_ROUTE_FIELDS,
)

@dataclass(slots=True)
class _Unsettled:
    """A route that named something not defined yet when it was declared."""
    route: Route
    build: Callable[[Any, Any], tuple[Route, list[str]]]
    fn: Handler
    localns: Any
    seen: Optional[int] = None  # how many names its module had at the last failed look

@dataclass(slots=True)
class StateResourceDef:
    name: str
    factory: Callable[..., Any]
    cleanup: Optional[Callable[..., Any]] = None

@dataclass(slots=True)
class StaticMount:
    prefix: str
    root: str
    spa_fallback: bool = False
    index_file: str = "index.html"
    name: Optional[str] = None

def _database_info(db: Any) -> dict[str, Any]:
    info = getattr(db, "info", None)
    if callable(info):
        try:
            return dict(info())
        except Exception:  # pragma: no cover - a custom backend's info() failing must not break the status route
            pass
    return {"backend": type(db).__name__}


def _row_class(response_class: Optional[type]) -> bool:
    return response_class is not None and issubclass(response_class, (CSVResponse, NDJSONResponse, JSONArrayResponse))


def _filter_response(shape: Callable[[Any], Any], result: Any, response_class: Optional[type]) -> Any:
    """Apply a ``response_model`` filter to what a handler returned."""
    if isinstance(result, Response):
        return result
    streams_rows = _row_class(response_class)
    if is_table(result):
        return result if response_class is not None and not streams_rows else shape(result)
    if inspect.isgenerator(result) or inspect.isasyncgen(result):
        if response_class is not None and issubclass(response_class, EventSourceResponse):
            return shape.events(result)
        if streams_rows or response_class is None:
            # A plain generator reply runs in a thread, so a slow one doesn't stop the server.
            return shape.rows(_off_loop(result) if response_class is None and inspect.isgenerator(result) else result)
    return shape(result)


def _same_envelope(result: Any, reply: Any, response_class: Optional[type]) -> Any:
    """``reply``, made from ``result`` by a filter, without changing which kind of reply the client gets."""
    if reply is result or response_class is not None or not isinstance(reply, (dict, list)):
        return reply
    # _to_response sends anything that isn't a JSON value as {"ok": true, "result": ...}.
    plain = result is None or isinstance(result, (dict, list, int, float, str)) or is_pydantic_model_instance(result)
    return reply if plain else {"ok": True, "result": reply}


def _finite_or_none(value: float) -> Optional[float]:
    return value if math.isfinite(value) else None


def _named_type(tp: Any) -> Any:
    """``Item`` for ``type X = Item``. An alias of ``Annotated[...]`` stays as it is."""
    found = tp
    while type(found).__name__ == "TypeAliasType":
        found = found.__value__
    return tp if get_origin(found) is Annotated else found


def _body_validator(ann: Any) -> Callable[..., Any]:
    """Checks a body parameter: ``Annotated[Item, "doc"]`` and ``type X = Item`` as ``Item`` itself is."""
    info = None
    while True:
        if type(ann).__name__ == "TypeAliasType":
            ann = ann.__value__
        elif get_origin(ann) is Annotated:
            ann, *meta = get_args(ann)
            info = info or next((m for m in meta if isinstance(m, FieldInfo)), None)
        else:
            break
    if any(type(a).__name__ == "TypeAliasType" for a in get_args(ann)) and get_origin(ann) in (Union, types.UnionType):  # ``Alias | None``
        ann = Union[tuple(_named_type(a) for a in get_args(ann))]
    if isinstance(ann, type) and issubclass(ann, Model):
        return compile_model_validator(ann)
    return compile_type_validator(ann if info is None else Annotated[ann, info])


def _default_value(candidate: ParamSpec) -> Any:
    """What a body parameter that wasn't sent gets: its default, and a copy of a list or dict."""
    if candidate.copy_default is not None:
        return candidate.copy_default()
    return candidate.param.default if candidate.param is not None else candidate.default


def _object_validator(validator: Callable[..., Any]) -> Callable[..., Any]:
    def check(value: Any, *, loc_prefix: tuple[Any, ...] = ("body",)):
        if not isinstance(value, dict):
            raise HTTPError(422, "Validation Error", {"errors": [{"loc": list(loc_prefix), "msg": "Input should be an object", "type": "type_error.object"}]})
        return validator(value, loc_prefix=loc_prefix)

    return check


# How long an exception handler may take, if ``request_timeout`` is less.
_ERROR_HANDLER_TIMEOUT = 30.0
# How long a stream runs before the app looks whether its client is still there.
_LOOK_AFTER = 0.25
# From what size on the app watches whether the client of a file is still there.
_BIG_FILE = 1_000_000
# How many streams may run on after their clients have left, if ``max_concurrency`` is less.
_MIN_ABANDONED = 100
# How long one may that keeps a database connection.
_KEEPS_CONNECTION = 10.0


class _Abandoned:
    """A stream that runs on after its client has left."""

    __slots__ = ("loop", "route", "stop", "timer")

    def __init__(self, loop: asyncio.AbstractEventLoop, route: Any, stop: Callable[[], None]):
        self.loop = loop
        self.route = route
        self.stop = stop
        self.timer: Optional[asyncio.TimerHandle] = None


class _Slot:
    """One of the app's ``max_concurrency`` request slots, given back once."""

    __slots__ = ("_sem",)

    def __init__(self, sem: asyncio.Semaphore):
        self._sem: Optional[asyncio.Semaphore] = sem

    def release(self) -> None:
        sem, self._sem = self._sem, None
        if sem is not None:
            sem.release()


def _pace(running: Any, plain: bool) -> Callable[[], Any]:
    """What a stream without a client waits on after each chunk. Nothing slows its sending any more,
    so content that never waits would take all the time there is: together they get about a quarter.
    Content that waits for something leaves the others their time, and isn't slowed. ``plain`` is
    content that isn't async, which never lets anyone in."""
    loop = asyncio.get_running_loop()
    since = time.perf_counter()
    owed = 0.0
    turn = waited = 0  # equal once the loop has gone round twice: more than a sleep(0) in the content

    def seen(number: int) -> None:
        nonlocal waited
        waited = number

    async def pace() -> None:
        nonlocal since, owed, turn
        took = time.perf_counter() - since
        owed = owed + 3 * took * max(len(running), 1) if plain or waited != turn else 0.0
        if owed > 0.005:
            pause, owed = owed, 0.0
            await asyncio.sleep(pause)
        else:
            await asyncio.sleep(0)
        since = time.perf_counter()
        turn += 1
        loop.call_soon(loop.call_soon, seen, turn)

    return pace


def _stream_item(annotation: Any) -> Any:
    """``Item`` from ``AsyncIterator[Item]`` and the like, else ``None``."""
    if get_origin(annotation) in (abc.Iterator, abc.Iterable, abc.Generator, abc.AsyncIterator, abc.AsyncIterable, abc.AsyncGenerator):
        args = get_args(annotation)
        return args[0] if args else None
    return None


def _close_after(step: "asyncio.Future[Any]", source: Any) -> None:
    if not step.cancelled():
        step.exception()  # nobody is waiting for it any more
    source.close()


async def _off_loop(source: Any):
    """Iterate a generator; a plain one runs its steps in a thread."""
    if inspect.isasyncgen(source):
        try:
            async for item in source:
                yield item
        finally:
            await source.aclose()
        return
    done = object()
    step: Optional["asyncio.Future[Any]"] = None
    try:
        while True:
            step = asyncio.ensure_future(run_sync(next, source, done))
            item = await asyncio.shield(step)
            if item is done:
                break
            yield item
    finally:
        # A request can be cancelled while the thread is still in the generator, which can't be
        # closed until that step returns.
        if step is None or step.done():
            source.close()
        else:
            step.add_done_callback(functools.partial(_close_after, source=source))


def _unknown_value(value: Any, encoders: dict, seen: Optional[set[int]] = None) -> Any:
    """The first value that could only be sent as ``<object at 0x...>``, or ``None``."""
    if value is None or isinstance(value, (str, int, float, bool, bytes, bytearray, Response)):
        return None
    if any(isinstance(value, tp) for tp in encoders):
        return None
    seen = set() if seen is None else seen
    if id(value) in seen:
        return None
    seen.add(id(value))
    if isinstance(value, dict):
        items: Any = value.values()
    elif isinstance(value, (list, tuple, set)):
        items = value
    else:
        if inspect.isroutine(value) or inspect.iscoroutine(value):
            return value
        cls = type(value)
        if cls.__str__ is object.__str__ and cls.__repr__ is object.__repr__ and not is_table(value) and not (inspect.isgenerator(value) or inspect.isasyncgen(value)):
            return value
        return None
    for item in items:
        found = _unknown_value(item, encoders, seen)
        if found is not None:
            return found
    return None


@dataclass(frozen=True, slots=True)
class _ReplyTrim:
    """``response_model_include``, ``exclude``, ``exclude_unset`` and ``exclude_none`` of a route."""
    include: Optional[frozenset]
    exclude: Optional[frozenset]
    unset: bool
    none: bool
    aliases: dict[str, frozenset[str]]  # every key of a field that has an alias
    encoders: dict[type, Callable[[Any], Any]]


def _reply_trim(model: Any, include: Any, exclude: Any, unset: bool, none: bool, encoders: dict) -> Optional[_ReplyTrim]:
    if include is None and exclude is None and not unset and not none:
        return None
    top, every = field_aliases(model) if model is not None else ({}, {})

    def keys(names: Any) -> Optional[frozenset]:
        # A reply may hold a field under its name or its alias, and either may be given here.
        return None if names is None else frozenset(k for name in names for k in top.get(name, (name,)))

    return _ReplyTrim(keys(include), keys(exclude), bool(unset), bool(none), every, encoders)


def _trim_reply(returned: Any, reply: Any, trim: _ReplyTrim, top: bool = True) -> Any:
    """Apply a route's trim options to one reply, or to one row of a stream.

    ``include`` and ``exclude`` name top-level fields; the other two apply at every depth.
    """
    if not isinstance(reply, dict):
        if is_pydantic_model_instance(reply) or (is_dataclass(reply) and not isinstance(reply, type)):
            encoder = _find_encoder(reply, trim.encoders)
            reply = encoder(reply) if encoder is not None else dump_pydantic_model(reply) if is_pydantic_model_instance(reply) else asdict(reply)
        if isinstance(reply, (list, tuple, set, frozenset, deque)):
            sources = returned if isinstance(returned, (list, tuple, set, frozenset, deque)) and len(returned) == len(reply) else reply
            return [_trim_reply(a, b, trim, top) for a, b in zip(sources, reply)]
        if not isinstance(reply, dict):
            return reply
    include, exclude = (trim.include, trim.exclude) if top else (None, None)
    present = None
    if trim.unset:
        if is_pydantic_model_instance(returned):
            present = returned.model_fields_set
        elif isinstance(returned, dict):
            present = returned
    out = {}
    for key, value in reply.items():
        if (include is not None and key not in include) or (exclude is not None and key in exclude):
            continue
        name = key
        if present is not None and key not in present:
            # The handler may have set it under its alias.
            name = next((k for k in trim.aliases.get(key, ()) if k in present), None)
            if name is None:
                continue
        if trim.none and value is None:
            continue
        if (trim.unset or trim.none) and not isinstance(value, (str, int, float, bytes, type(None))):
            source = returned.get(name, value) if isinstance(returned, dict) else getattr(returned, str(name), value)
            value = _trim_reply(source, value, trim, False)
        out[key] = value
    return out


def _trim_result(returned: Any, reply: Any, trim: _ReplyTrim, response_class: Optional[type]) -> Any:
    """``_trim_reply`` for whatever a handler gave: a table or a generator is trimmed row by row."""
    streams_rows = _row_class(response_class)
    if is_table(reply):
        columns = table_columns(reply)
        if columns is None or (response_class is not None and not streams_rows):
            return reply
        kept = [c for c in columns if (trim.include is None or c in trim.include) and (trim.exclude is None or c not in trim.exclude)]
        return _FilteredTable(reply, columns, kept, lambda row: _trim_reply(row, row, trim))
    if not (inspect.isgenerator(reply) or inspect.isasyncgen(reply)):
        return _trim_reply(returned, reply, trim)
    events = response_class is not None and issubclass(response_class, EventSourceResponse)
    if response_class is not None and not events and not streams_rows:
        return reply

    if response_class is not None and issubclass(response_class, CSVResponse):
        # The first row names the columns: one that is empty there would be lost for every row.
        trim = replace(trim, unset=False, none=False)

    def one(row: Any) -> Any:
        if isinstance(row, SSEEvent):  # a dataclass too, so this comes first
            return replace(row, data=one(row.data))
        return _trim_reply(row, row, trim)

    if inspect.isgenerator(reply) and response_class is not None:
        return (one(row) for row in reply)

    async def rows():
        async for row in _off_loop(reply):
            yield one(row)

    return rows()


_OWN_CLASSES = frozenset({Response, JSONResponse, TextResponse, HTMLResponse, RedirectResponse, FileResponse, StreamingResponse, EventSourceResponse})


def _own_response(response: Response) -> Response:
    """A copy for one request: a handler may return the same object each time, and the cookies,
    headers and tasks that a request adds must not reach the next visitor."""
    try:
        if type(response) in _OWN_CLASSES:  # the same as copy.copy(), in a quarter of the time
            own = object.__new__(type(response))
            own.__dict__.update(response.__dict__)
        else:
            own = copy.copy(response)
        headers = response.headers
        own.headers = headers[:] if type(headers) is list else copy.copy(headers)
    except Exception:  # a class of the app's own that can't be copied
        return response
    return own


def _default_class_for(response_class: Any, result: Any) -> Optional[type]:
    """``default_response_class``, or ``None`` for a result it can't send and the app can without it."""
    if inspect.isgenerator(result) or inspect.isasyncgen(result):
        return None if getattr(response_class, "send", None) is Response.send else response_class
    if response_class.__init__ in _ONE_VALUE_INITS and (isinstance(result, (bytes, bytearray, memoryview)) or is_table(result)):
        return None
    return response_class


# A class with a constructor of its own may know what to do with bytes or a table.
_ONE_VALUE_INITS = (JSONResponse.__init__, TextResponse.__init__, HTMLResponse.__init__)


@functools.lru_cache(maxsize=256)
def _response_class_options(response_class: type) -> tuple[bool, int]:
    """Whether a class takes the app's ``encoders``, and the status it has when the route sets none."""
    try:
        params = signature(response_class).parameters
    except (TypeError, ValueError):
        params = {}
    encoders, status = params.get("encoders"), params.get("status")
    own_status = 200
    if issubclass(response_class, RedirectResponse):
        own_status = status.default if status is not None and isinstance(status.default, int) else 307
    # An ``encoders`` with a default of its own is the class's choice.
    return encoders is not None and encoders.default is None, own_status


def _head_only(response: Response) -> Response:
    """The status and headers of a GET reply, for a HEAD request."""
    if isinstance(response, FileResponse):
        if type(response).send is not FileResponse.send:  # a subclass that sends its own way
            return response
        if response.status not in (204, 304) and not any(k.lower() == b"content-length" for k, _ in response.headers or []):
            response._set_base_headers()
        return Response(status=response.status, headers=list(response.headers or []), body=b"", background=response.background)
    headers = list(response.headers or [])
    if type(response).send is Response.send and response.status not in (204, 304) and not any(k.lower() == b"content-length" for k, _ in headers):
        headers.append((b"content-length", str(len(bytes(response.body))).encode("ascii")))
    return Response(status=response.status, headers=headers, body=b"", background=response.background)


def _private_state(scope: Any) -> tuple:
    """What a handler may change that makes its reply one visitor's own: the session and the tasks to run."""
    shared = scope.get("cheema.session_state") or {}
    changed = tuple(bool(scope.get(f"cheema.session_{what}") or shared.get(what)) for what in ("dirty", "clear", "rotate"))
    noted = (shared.get("changes"), shared.get("csrf_read"))
    # Something ahead of the handler may have changed the session already, so its content counts too.
    session = dict(scope.get("cheema.session") or {}) if any(changed) else None
    tasks = scope.get("cheema.background")
    return changed, noted, session, len(tasks.tasks) if tasks is not None else 0


# What needs no quoting in a route cache key, which is most of it.
_PLAIN_HOST = re.compile(r"[a-z0-9.:_\[\]-]*")
_PLAIN_VARY = re.compile(r"[^%&|?]*", re.DOTALL)


def _chain_background(first: Any, tasks: Any) -> Any:
    if first is None:
        return tasks

    async def both():
        value = first()
        if inspect.isawaitable(value):
            await value
        await tasks()

    return both


class APIRouter:
    def __init__(self, *, prefix: str = "", tags: Optional[list[str]] = None, dependencies: Optional[list[Any]] = None):
        if prefix and not prefix.startswith("/"):
            raise ValueError("prefix must start with /")
        self.prefix = prefix.rstrip("/") if prefix not in ("", "/") else ""
        self.tags = list(tags or [])
        self.dependencies = _normalize_dependencies(dependencies)
        self._routes: list[RouteDef] = []

    def route(self, method: str, path: str, *, name: Optional[str] = None, operation_id: Optional[str] = None, response_model: Optional[Any] = None, status_code: Optional[int] = None, include_in_schema: bool = True, internal: bool = False, tags: Optional[list[str]] = None, summary: Optional[str] = None, description: Optional[str] = None, responses: Optional[dict[Any, Any]] = None, security: Optional[list[dict[str, list[str]]]] = None, deprecated: bool = False, callbacks: Optional[dict[str, Any]] = None, webhooks: Optional[dict[str, Any]] = None, examples: Optional[dict[str, Any]] = None, response_description: Optional[str] = None, openapi_extra: Optional[dict[str, Any]] = None, dependencies: Optional[list[Any]] = None, response_class: Optional[type] = None, cache: Any = None, **options: Any):
        def deco(fn: Handler):
            merged_tags = list(dict.fromkeys([*self.tags, *(tags or [])]))
            merged_dependencies = [*self.dependencies, *_normalize_dependencies(dependencies)]
            # include_router() runs elsewhere, so resolve while these names are in scope.
            localns = sys._getframe(1).f_locals
            returns = resolved_return(fn, localns)
            prepare_annotations(localns, calls=[fn, *(d.call for d in merged_dependencies)], types_=[response_model, returns if wraps_model(returns) else None])
            self._routes.append(RouteDef(method=method.upper(), path=path, handler=fn, name=name, operation_id=operation_id, response_model=response_model, status_code=status_code, include_in_schema=include_in_schema, internal=internal, tags=merged_tags or None, summary=summary, description=description, responses=responses, security=security, deprecated=deprecated, callbacks=callbacks, webhooks=webhooks, examples=examples, response_description=response_description, openapi_extra=openapi_extra, dependencies=merged_dependencies or None, response_class=response_class, cache=cache, options=options or None))
            return fn
        return deco

    def get(self, path: str, *, name: Optional[str] = None, operation_id: Optional[str] = None, response_model: Optional[Any] = None, status_code: Optional[int] = None, include_in_schema: bool = True, internal: bool = False, tags: Optional[list[str]] = None, summary: Optional[str] = None, description: Optional[str] = None, responses: Optional[dict[Any, Any]] = None, security: Optional[list[dict[str, list[str]]]] = None, deprecated: bool = False, callbacks: Optional[dict[str, Any]] = None, webhooks: Optional[dict[str, Any]] = None, examples: Optional[dict[str, Any]] = None, response_description: Optional[str] = None, openapi_extra: Optional[dict[str, Any]] = None, dependencies: Optional[list[Any]] = None, response_class: Optional[type] = None, cache: Any = None, **options: Any):
        return self.route("GET", path, name=name, operation_id=operation_id, response_model=response_model, status_code=status_code, include_in_schema=include_in_schema, internal=internal, tags=tags, summary=summary, description=description, responses=responses, security=security, deprecated=deprecated, callbacks=callbacks, webhooks=webhooks, examples=examples, response_description=response_description, openapi_extra=openapi_extra, dependencies=dependencies, response_class=response_class, cache=cache, **options)

    def post(self, path: str, *, name: Optional[str] = None, operation_id: Optional[str] = None, response_model: Optional[Any] = None, status_code: Optional[int] = None, include_in_schema: bool = True, internal: bool = False, tags: Optional[list[str]] = None, summary: Optional[str] = None, description: Optional[str] = None, responses: Optional[dict[Any, Any]] = None, security: Optional[list[dict[str, list[str]]]] = None, deprecated: bool = False, callbacks: Optional[dict[str, Any]] = None, webhooks: Optional[dict[str, Any]] = None, examples: Optional[dict[str, Any]] = None, response_description: Optional[str] = None, openapi_extra: Optional[dict[str, Any]] = None, dependencies: Optional[list[Any]] = None, response_class: Optional[type] = None, cache: Any = None, **options: Any):
        return self.route("POST", path, name=name, operation_id=operation_id, response_model=response_model, status_code=status_code, include_in_schema=include_in_schema, internal=internal, tags=tags, summary=summary, description=description, responses=responses, security=security, deprecated=deprecated, callbacks=callbacks, webhooks=webhooks, examples=examples, response_description=response_description, openapi_extra=openapi_extra, dependencies=dependencies, response_class=response_class, cache=cache, **options)

    def put(self, path: str, *, name: Optional[str] = None, operation_id: Optional[str] = None, response_model: Optional[Any] = None, status_code: Optional[int] = None, include_in_schema: bool = True, internal: bool = False, tags: Optional[list[str]] = None, summary: Optional[str] = None, description: Optional[str] = None, responses: Optional[dict[Any, Any]] = None, security: Optional[list[dict[str, list[str]]]] = None, deprecated: bool = False, callbacks: Optional[dict[str, Any]] = None, webhooks: Optional[dict[str, Any]] = None, examples: Optional[dict[str, Any]] = None, response_description: Optional[str] = None, openapi_extra: Optional[dict[str, Any]] = None, dependencies: Optional[list[Any]] = None, response_class: Optional[type] = None, cache: Any = None, **options: Any):
        return self.route("PUT", path, name=name, operation_id=operation_id, response_model=response_model, status_code=status_code, include_in_schema=include_in_schema, internal=internal, tags=tags, summary=summary, description=description, responses=responses, security=security, deprecated=deprecated, callbacks=callbacks, webhooks=webhooks, examples=examples, response_description=response_description, openapi_extra=openapi_extra, dependencies=dependencies, response_class=response_class, cache=cache, **options)

    def delete(self, path: str, *, name: Optional[str] = None, operation_id: Optional[str] = None, response_model: Optional[Any] = None, status_code: Optional[int] = None, include_in_schema: bool = True, internal: bool = False, tags: Optional[list[str]] = None, summary: Optional[str] = None, description: Optional[str] = None, responses: Optional[dict[Any, Any]] = None, security: Optional[list[dict[str, list[str]]]] = None, deprecated: bool = False, callbacks: Optional[dict[str, Any]] = None, webhooks: Optional[dict[str, Any]] = None, examples: Optional[dict[str, Any]] = None, response_description: Optional[str] = None, openapi_extra: Optional[dict[str, Any]] = None, dependencies: Optional[list[Any]] = None, response_class: Optional[type] = None, cache: Any = None, **options: Any):
        return self.route("DELETE", path, name=name, operation_id=operation_id, response_model=response_model, status_code=status_code, include_in_schema=include_in_schema, internal=internal, tags=tags, summary=summary, description=description, responses=responses, security=security, deprecated=deprecated, callbacks=callbacks, webhooks=webhooks, examples=examples, response_description=response_description, openapi_extra=openapi_extra, dependencies=dependencies, response_class=response_class, cache=cache, **options)

    def patch(self, path: str, **kwargs: Unpack[RouteOptions]):
        return self.route("PATCH", path, **kwargs)

    def head(self, path: str, **kwargs: Unpack[RouteOptions]):
        return self.route("HEAD", path, **kwargs)

    def options(self, path: str, **kwargs: Unpack[RouteOptions]):
        return self.route("OPTIONS", path, **kwargs)

    def add_api_route(self, path: str, endpoint: Handler, *, methods: list[str], **kwargs: Unpack[RouteOptions]):
        for method in methods:
            self.route(method, path, **kwargs)(endpoint)
        return endpoint

    def websocket(self, path: str, *, name: Optional[str] = None, operation_id: Optional[str] = None, include_in_schema: bool = True, tags: Optional[list[str]] = None, summary: Optional[str] = None, description: Optional[str] = None, deprecated: bool = False, examples: Optional[dict[str, Any]] = None, openapi_extra: Optional[dict[str, Any]] = None, subprotocols: Optional[list[str]] = None, dependencies: Optional[list[Any]] = None):
        def deco(fn: Handler):
            merged_tags = list(dict.fromkeys([*self.tags, *(tags or [])]))
            merged_dependencies = [*self.dependencies, *_normalize_dependencies(dependencies)]
            prepare_annotations(sys._getframe(1).f_locals, calls=[fn, *(d.call for d in merged_dependencies)])
            self._routes.append(RouteDef(method="WS", path=path, handler=fn, name=name, operation_id=operation_id, include_in_schema=include_in_schema, tags=merged_tags or None, summary=summary, description=description, deprecated=deprecated, examples=examples, openapi_extra=openapi_extra, subprotocols=subprotocols, dependencies=merged_dependencies or None))
            return fn
        return deco

    def include_router(self, router: "APIRouter", *, prefix: str = "", tags: Optional[list[str]] = None, dependencies: Optional[list[Any]] = None, name_prefix: str = ""):
        """Add another router's routes to this one, under ``prefix``."""
        if prefix and not prefix.startswith("/"):
            raise ValueError("prefix must start with /")
        base = prefix.rstrip("/")
        extra_dependencies = _normalize_dependencies(dependencies)
        for rd in list(router._routes):
            name = f"{name_prefix}{rd.name or rd.handler.__name__}" if name_prefix else rd.name
            self._routes.append(replace(
                rd,
                path=f"{base}{router.prefix}{rd.path}" or "/",
                name=name,
                tags=list(dict.fromkeys([*self.tags, *(tags or []), *(rd.tags or [])])) or None,
                dependencies=[*self.dependencies, *extra_dependencies, *(rd.dependencies or [])] or None,
            ))


# The docs pages load these exact files from the CDN. The integrity hashes make the browser
# refuse a file that differs from the published package, so a changed or hijacked CDN file
# can't run script on the docs page. Update the version and hash together.
DEFAULT_SWAGGER_JS_URL = "https://unpkg.com/swagger-ui-dist@5.36.0/swagger-ui-bundle.js"
DEFAULT_SWAGGER_CSS_URL = "https://unpkg.com/swagger-ui-dist@5.36.0/swagger-ui.css"
DEFAULT_REDOC_JS_URL = "https://unpkg.com/redoc@2.5.4/bundles/redoc.standalone.js"
_DOCS_ASSET_INTEGRITY = {
    DEFAULT_SWAGGER_JS_URL: "sha384-fUpRgC19yPykTqzdrUbdAg8NTiu16NEKf9U12J+IJWCg8/1mEI8f2+PEIz60Wyd+",
    DEFAULT_SWAGGER_CSS_URL: "sha384-z/AtSaOHGn5MJ5auAHXUypohywlIWLBZo1jeGmhdpVIbCnFhxAH92cwdV41oyINc",
    DEFAULT_REDOC_JS_URL: "sha384-w447zOpYfw/1Tv/5AK9NfHTlQIqE3RVR6KY62jCyy9zNDgO64cMwGGP1Fj0zJVf5",
}


def _sri_attrs(url: str) -> str:
    digest = _DOCS_ASSET_INTEGRITY.get(url)
    return f' integrity="{digest}" crossorigin="anonymous"' if digest else ""


def _describe_later(what: str, ann: Any) -> str:
    """How a warning names what can't be looked up: the fields, when the type itself is known."""
    fields = later_fields(ann)
    return f"type of {', '.join(fields)} (used by the {what})" if fields else f"{what} {ann!r}"


def _wraps_an_app(mw: Any) -> bool:
    """True for an ASGI middleware, ``mw(app)``, which can't take ``(request, call_next)``."""
    if isinstance(mw, type):
        return False
    try:
        sig = inspect.signature(mw)
    except (TypeError, ValueError):
        return False
    try:
        sig.bind(None, None)
        return False
    except TypeError:
        pass
    try:
        sig.bind(None)
    except TypeError:
        return False
    return True


class Cheema:
    def __init__(self, *, request_timeout:float=10.0, max_body_bytes:int=1_000_000, max_concurrency:int=200, title:str="py-cheema-api", version:str="0.1.0", multipart_max_fields:int=1000, multipart_max_file_size:int=10_000_000, multipart_spool_threshold:int=1_000_000, multipart_max_part_size:int=10_000_000, redirect_slashes: bool = True, redirect_status_code: int = 307, openapi_url: Optional[str] = "/openapi.json", docs_url: Optional[str] = "/docs", redoc_url: Optional[str] = "/redoc", swagger_js_url: str = DEFAULT_SWAGGER_JS_URL, swagger_css_url: str = DEFAULT_SWAGGER_CSS_URL, redoc_js_url: str = DEFAULT_REDOC_JS_URL, docs_auth: Optional[Callable[..., Any]] = None, operation_id_strategy: str = "function", operation_id_generator: Optional[Callable[..., str]] = None, shutdown_drain_timeout: float = 10.0, dependencies: Optional[list[Any]] = None, problem_details: bool = False, lifespan: Optional[Callable[["Cheema"], Any]] = None, description: Optional[str] = None, summary: Optional[str] = None, terms_of_service: Optional[str] = None, contact: Optional[dict[str, Any]] = None, license_info: Optional[dict[str, Any]] = None, openapi_tags: Optional[list[dict[str, Any]]] = None, servers: Optional[list[dict[str, Any]]] = None, log_format: Optional[str] = None, log_level: int | str = "INFO", access_log: Optional[bool] = None, cache: Optional[CacheBackend] = None, banner: Any = None, production: Optional[bool] = None, security: Optional[SecurityPolicy] = None, redact_secrets: bool = False, filter_response_containers: bool = True, response_model_from_annotation: bool = False, typed_params: bool = False, dependency_cleanup: bool = False, stop_streams_on_disconnect: Optional[bool] = None, resolve_later_response_models: bool = True, validate_dependency_bodies: bool = False, validate_annotated: bool = False, self_healing_errors: bool = False, reject_unknown_results: bool = False, strict_json: bool = False, method_not_allowed: bool = False, require_content_type: bool = False, openapi_version: str = "3.0.3", default_response_class: Optional[type] = None, utf8_filenames: bool = False, abandoned_stream_timeout: Optional[float] = 300.0):
        self.router=Router()
        # list[Out], Out | None and other shapes around a model send only the model's fields.
        self.filter_response_containers = bool(filter_response_containers)
        # Treat a handler's ``-> Out`` annotation as response_model=Out when none is given.
        self.response_model_from_annotation = bool(response_model_from_annotation)
        # Stricter behaviour that could change how a working app answers, so each is opt-in.
        self.typed_params = bool(typed_params)
        self.dependency_cleanup = bool(dependency_cleanup)
        #: ``response_model`` given as a name, or naming a class defined later, filters replies too.
        self.resolve_later_response_models = bool(resolve_later_response_models)
        self._unsettled: list[_Unsettled] = []
        #: ``True``: a streaming reply stops as soon as its client leaves. ``None``: it may run on for
        #: ``abandoned_stream_timeout`` seconds, without its request slot. ``False``: it runs on, in its slot.
        self.stop_streams_on_disconnect = None if stop_streams_on_disconnect is None else bool(stop_streams_on_disconnect)
        self.abandoned_stream_timeout = abandoned_stream_timeout
        self._abandoned: dict[Any, _Abandoned] = {}  # streams that run on without a client, oldest first
        self.validate_dependency_bodies = bool(validate_dependency_bodies)
        self.validate_annotated = bool(validate_annotated)
        self.self_healing_errors = bool(self_healing_errors)
        self.reject_unknown_results = bool(reject_unknown_results)
        self.strict_json = bool(strict_json)
        self.method_not_allowed = bool(method_not_allowed)
        self.require_content_type = bool(require_content_type)
        if openapi_version not in ("3.0.3", "3.1.0"):
            raise ValueError('openapi_version must be "3.0.3" or "3.1.0"')
        self.openapi_version = openapi_version
        self.default_response_class = default_response_class
        self.utf8_filenames = bool(utf8_filenames)
        self.middleware=MiddlewareStack()
        self.request_timeout=request_timeout
        # Paths that may run longer than request_timeout, such as the MCP endpoint when its tools
        # are allowed more time: {path: seconds}.
        self._path_timeouts: dict[str, float] = {}
        self.max_body_bytes=max_body_bytes
        self._sem=asyncio.Semaphore(max_concurrency)
        self._max_concurrency = int(max_concurrency)
        self._routes=[]
        self._route_keys_cache: set[tuple[str, str]] = set()
        self._route_keys_size = 0
        self._route_by_handler={}
        self._openapi_cache=None
        self._title=title
        self._version=version
        self._startup_handlers: list[Callable[..., Any]] = []
        self._mcp_servers: list[Any] = []
        self._shutdown_handlers: list[Callable[..., Any]] = []
        self._exception_handlers: dict[type[BaseException], Callable[..., Any]] = {}
        self.dependency_overrides: dict[Callable[..., Any], Callable[..., Any]] = {}
        self._json_encoders: dict[type, Callable[[Any], Any]] = {}
        if strict_json:
            self._json_encoders[float] = _finite_or_none
        self._multipart_limits = {
            "max_fields": int(multipart_max_fields),
            "max_file_size": int(multipart_max_file_size),
            "spool_threshold": int(multipart_spool_threshold),
            "max_part_size": int(multipart_max_part_size),
        }
        self._static_mounts: list[StaticMount] = []
        self._warned_upload_limit = False
        self._warned_streams: set[Any] = set()  # routes of which a stream was stopped
        self._subapps: list[tuple[str, Any]] = []
        self._host_mounts: list[tuple[str, Any]] = []
        self.redirect_slashes = bool(redirect_slashes)
        self.redirect_status_code = int(redirect_status_code)
        self._openapi_url = openapi_url
        self._docs_url = docs_url
        self._redoc_url = redoc_url
        self._swagger_js_url = swagger_js_url
        self._swagger_css_url = swagger_css_url
        self._redoc_js_url = redoc_js_url
        check_gate(docs_auth, "docs_auth=")
        self._docs_auth = docs_auth
        self._operation_id_strategy = operation_id_strategy
        self._operation_id_generator = operation_id_generator
        self._shutdown_drain_timeout = float(shutdown_drain_timeout)
        self.state = State()
        self._inflight_http = 0
        self._drain_event = asyncio.Event()
        self._drain_event.set()
        self._started_at = time.time()
        self._http_handler = self.middleware.build_http(self._final_handler)
        self._asgi_app = self.middleware.build_asgi(self._dispatch_asgi)
        self._openapi_transform: Optional[Callable[[dict[str, Any]], Optional[dict[str, Any]]]] = None
        self._openapi_vendor_extensions: dict[str, Any] = {}
        self._openapi_servers: list[dict[str, Any]] = [dict(x) for x in (servers or [])]
        self.description = description
        self.summary = summary
        self.terms_of_service = terms_of_service
        self.contact = dict(contact) if contact else None
        self.license_info = dict(license_info) if license_info else None
        self.openapi_tags = [dict(t) for t in openapi_tags] if openapi_tags else None
        self.openapi_schema: Optional[dict[str, Any]] = None
        self._openapi_security_requirements: list[dict[str, list[str]]] = []
        self._openapi_reuse_parameters: bool = False
        self._dependencies = _normalize_dependencies(dependencies)
        self._extensions: dict[str, Any] = {}
        self._auth_providers: dict[str, Any] = {}
        self._telemetry_exporters: dict[str, Any] = {}
        self._cache_backends: dict[str, Any] = {}
        self._extension_hooks: list[Callable[..., Any]] = []
        self._state_resources: list[StateResourceDef] = []
        self._databases: dict[str, Any] = {}
        self._event_bus = EventBus()
        self._broadcasts: dict[str, Any] = {}
        self._job_queues: dict[str, Any] = {}
        self._job_queue_workers: dict[str, Any] = {}
        self._brokers: dict[str, Any] = {}
        self._broker_consume: dict[str, bool] = {}
        self._schedulers: dict[str, Any] = {}
        self._scheduler_run: dict[str, bool] = {}
        self._state_resource_values: list[tuple[StateResourceDef, Any]] = []
        self._problem_details = bool(problem_details)
        self._route_name_index: Optional[dict[str, Route]] = None
        self._mount_names: dict[str, tuple[str, Any]] = {}
        self._api_versions: dict[str, dict[str, Any]] = {}
        self._lifespan = lifespan
        self._lifespan_exit: Optional[Callable[[], Awaitable[Any]]] = None
        self._lifespan_state_keys: list[str] = []
        # Keyed by the mount ("path", prefix) or ("host", pattern), so one app mounted twice
        # can have different options at each place.
        self._mount_full_path: dict[tuple[str, str], bool] = {}
        self._mount_auth: dict[tuple[str, str], Callable[..., Any]] = {}
        self._mount_lifespans: dict[int, MountedLifespan] = {}
        self._mount_lifespan_order: list[MountedLifespan] = []
        self._started_mounts: list[MountedLifespan] = []
        self._startup_steps: list[dict[str, Any]] = []
        self._startup_began_at: Optional[float] = None
        self._ready_at: Optional[float] = None
        self._liveness = "CORRECT"
        self._config: Any = None
        self._settings_defs: dict[Any, tuple[str, bool]] = {}
        self._settings_values: dict[Any, Any] = {}
        self._readiness = "ACCEPTING_TRAFFIC"
        self.banner: Any = banner
        self._banner_shown = False
        self._after_startup: list[tuple[Callable[..., Any], bool]] = []
        self._after_startup_tasks: list[asyncio.Task] = []
        self._run_after_startup = True
        self._commands: dict[str, Any] = {}
        self._features: Any = None
        self._audit: Any = None
        self._translations: Any = None
        self._migrations: Any = None
        self._migrate_at_startup = False
        self.cache: CacheBackend = cache if cache is not None else default_cache
        # Production mode: None means "decide from CHEEMA_ENV and the active profiles".
        self._production: Optional[bool] = None if production is None else bool(production)
        self._security_policy: SecurityPolicy = security if security is not None else SecurityPolicy()
        self._security_checked = False
        self._security_refusal: Optional[InsecureSettingsError] = None
        self._actuators: list[Any] = []
        # Where parent apps mount this one: (parent, key in its _mount_auth).
        self._mounted_at: list[tuple[Cheema, tuple[str, str]]] = []
        self._root_routes: dict[str, tuple[int, Router]] = {}
        self._self_hosted_assets: set[str] = set()
        # Hide tokens, keys, passwords and card numbers in logs and HTTPError replies (opt-in).
        self._redact_secrets = bool(redact_secrets)
        self.log_format = log_format
        if log_format:
            configure_logging(log_format, level=log_level, service=title, version=version)
            self.use_asgi(LoggingMiddleware(access_log=True if access_log is None else bool(access_log)))
        elif access_log:
            self.use_asgi(LoggingMiddleware(access_log=True))
        self._install_openapi_and_docs()
        if self._redact_secrets:
            install_log_redaction()

    @classmethod
    def from_settings(cls, settings: Any):
        if hasattr(settings, "to_cheema_kwargs"):
            kwargs = settings.to_cheema_kwargs()
            return cls(**kwargs)
        raise TypeError("settings must provide to_cheema_kwargs()")

    @classmethod
    def from_config(cls, config: Any = None, *, section: str = "cheema", **load_kwargs: Any):
        """Build an app from the ``[cheema]`` table of a config (``load_config(**load_kwargs)`` when ``None``).

        The table takes ``CheemaSettings`` fields (``title``, ``version``, ``request_timeout``,
        ``log_format``...); unknown keys are an error. The config becomes ``app.config``.
        """
        from .appconfig import bind_settings, load_config
        from .config import CheemaSettings

        if config is None:
            config = load_config(**load_kwargs)
        settings = bind_settings(CheemaSettings, config.get(section, {}) if section else {}, prefix=section, strict=True)
        app = cls.from_settings(settings)
        app.add_config(config)
        return app

    @classmethod
    def from_env(cls, *, prefix: str = "CHEEMA_"):
        from .config import CheemaSettings
        return cls.from_settings(CheemaSettings.from_env(prefix=prefix))

    def _rebuild_execution_chains(self):
        self._http_handler = self.middleware.build_http(self._final_handler)
        self._asgi_app = self.middleware.build_asgi(self._dispatch_asgi)

    def _install_openapi_and_docs(self):
        if self._openapi_url:
            @self.get(self._openapi_url, internal=True, include_in_schema=False)
            async def _openapi(req: Request):
                refused = await self._authorize_docs(req)
                if refused is not None:
                    return refused
                return self.openapi()

        if self._docs_url:
            @self.get(self._docs_url, internal=True, include_in_schema=False)
            async def _docs(req: Request):
                refused = await self._authorize_docs(req)
                if refused is not None:
                    return refused
                spec_url = json.dumps(self._spec_url(req)).replace("<", "\\u003c")
                html=f'''<!doctype html><html><head><meta charset="utf-8"/><title>{escape(self._title)} - Docs</title>
<link rel="stylesheet" href="{escape(self._asset_url(req, self._swagger_css_url))}"{_sri_attrs(self._swagger_css_url)}/></head>
<body><div id="swagger-ui"></div>
<script src="{escape(self._asset_url(req, self._swagger_js_url))}"{_sri_attrs(self._swagger_js_url)}></script>
<script>window.onload=()=>{{SwaggerUIBundle({{url:{spec_url},dom_id:"#swagger-ui"}});}};</script>
</body></html>'''
                return HTMLResponse(html)

        if self._redoc_url:
            @self.get(self._redoc_url, internal=True, include_in_schema=False)
            async def _redoc(req: Request):
                refused = await self._authorize_docs(req)
                if refused is not None:
                    return refused
                html=f'''<!doctype html><html><head><meta charset="utf-8"/><title>{escape(self._title)} - ReDoc</title></head>
<body><redoc spec-url="{escape(self._spec_url(req))}"></redoc><script src="{escape(self._asset_url(req, self._redoc_js_url))}"{_sri_attrs(self._redoc_js_url)}></script></body></html>'''
                return HTMLResponse(html)

    def _spec_url(self, req: Request) -> str:
        """Where the docs page loads the schema from, behind a proxy path too."""
        url = self._openapi_url or "/openapi.json"
        return public_path(req.scope, url) if url.startswith("/") else url

    def _asset_url(self, req: Request, url: str) -> str:
        """A file the docs page loads. One that ``enable_docs_self_host()`` serves is in this app, so it
        needs the proxy path or mount prefix; a URL you gave yourself stays as it is."""
        return public_path(req.scope, url) if url in self._self_hosted_assets else url

    async def _authorize_docs(self, req: Request) -> Optional[Response]:
        """``None`` lets the request through; a ``Response`` (from ``docs_auth``) is sent instead."""
        if self._docs_auth is None:
            return None
        result = await ask_gate(self._docs_auth, req, on_loop=True)
        if result is False:
            raise HTTPError(401, "Unauthorized docs access")
        return result if isinstance(result, Response) else None

    def set_docs_auth(self, fn: Optional[Callable[..., Any]]):
        check_gate(fn, "docs_auth=")
        self._docs_auth = fn
        return fn

    def docs_auth(self, fn: Callable[..., Any]):
        return self.set_docs_auth(fn)

    def set_operation_id_generator(self, fn: Optional[Callable[..., str]], *, strategy: Optional[str] = None):
        self._operation_id_generator = fn
        if strategy is not None:
            self._operation_id_strategy = strategy
        self._openapi_cache = None
        return fn

    def _default_operation_id(self, method: str, path: str, fn_name: str):
        if self._operation_id_strategy == "method_path":
            safe = path.strip("/").replace("/", "_").replace("{", "").replace("}", "").replace(":", "_")
            safe = safe or "root"
            return f"{method.lower()}_{safe}"
        return fn_name

    def _make_operation_id(self, method: str, path: str, fn: Handler, explicit: Optional[str]):
        if explicit:
            return explicit
        if self._operation_id_generator is not None:
            try:
                return str(self._operation_id_generator(method=method, path=path, handler=fn))
            except TypeError:
                return str(self._operation_id_generator(method, path, fn))
        return self._default_operation_id(method, path, getattr(fn, "__name__", "operation"))

    def _settle_routes(self) -> None:
        """Finish the routes that named something defined further down.

        Runs before the app first answers or describes itself, when the module has been read.
        """
        waiting: list[_Unsettled] = []
        pending, self._unsettled = self._unsettled, []
        for item in pending:
            size = namespace_size(item.fn)
            if size == item.seen:  # nothing has been defined since the last look
                waiting.append(item)
                continue
            try:
                built, later = item.build(item.fn, item.localns)
            except Exception:
                error_logger.exception("Route %s %s could not be finished; it works as it was declared", item.route.method, item.route.path)
                continue
            for name in _TYPED_ROUTE_FIELDS:
                if name in _RESPONSE_ROUTE_FIELDS and not self.resolve_later_response_models:
                    continue
                setattr(item.route, name, getattr(built, name))
            self._openapi_cache = None
            if later:
                if item.seen is None:
                    self._warn_later(item, later)
                item.seen = size
                waiting.append(item)
        self._unsettled = waiting + self._unsettled

    def _warn_later(self, item: "_Unsettled", later: list[str]) -> None:
        warnings.warn(
            f"{getattr(item.fn, '__qualname__', item.fn)}: cannot resolve the {', '.join(later)}; "
            "what it names will not be validated or filtered. Import the type at runtime (not only under TYPE_CHECKING), "
            "and define it at module level.",
            stacklevel=2,
        )

    def openapi(self) -> dict[str, Any]:
        """The OpenAPI document served at ``openapi_url``, built once and cached.

        Use it to export the schema (``cheema openapi main:app``) or in tests. To
        customise the document, set ``app.openapi_schema`` or use ``openapi_transform``.
        """
        if self.openapi_schema is not None:
            return self.openapi_schema
        if self._unsettled:
            self._settle_routes()
        if self._openapi_cache is None:
            self._openapi_cache = self._build_openapi_document()
        return self._openapi_cache

    @property
    def title(self) -> str:
        return self._title

    @property
    def version(self) -> str:
        return self._version

    def _openapi_info(self) -> dict[str, Any]:
        info: dict[str, Any] = {"title": self._title, "version": self._version}
        if self.summary:
            # OpenAPI 3.0.3 has no info.summary (3.1 does), so it goes in an extension.
            info["x-summary"] = self.summary
        if self.description:
            info["description"] = self.description
        if self.terms_of_service:
            info["termsOfService"] = self.terms_of_service
        if self.contact:
            info["contact"] = dict(self.contact)
        if self.license_info:
            info["license"] = dict(self.license_info)
        return info

    def _build_openapi_document(self):
        doc = build_openapi(self, title=self._title, version=self._version)
        doc["info"] = self._openapi_info()
        if self.openapi_tags:
            doc["tags"] = [dict(t) for t in self.openapi_tags]
        if self._openapi_servers:
            doc["servers"] = list(self._openapi_servers)
        if self._openapi_security_requirements:
            doc["security"] = list(self._openapi_security_requirements)
        for name, value in self._openapi_vendor_extensions.items():
            doc[name] = value
        if self._openapi_transform is not None:
            transformed = self._openapi_transform(doc)
            if transformed is not None:
                doc = transformed
        return doc

    def set_openapi_transform(self, fn: Optional[Callable[[dict[str, Any]], Optional[dict[str, Any]]]]):
        self._openapi_transform = fn
        self._openapi_cache = None
        return fn

    def openapi_transform(self, fn: Callable[[dict[str, Any]], Optional[dict[str, Any]]]):
        return self.set_openapi_transform(fn)

    def set_openapi_extension(self, name: str, value: Any):
        if not name.startswith("x-"):
            raise ValueError("OpenAPI extension keys must start with 'x-'")
        self._openapi_vendor_extensions[name] = value
        self._openapi_cache = None

    def remove_openapi_extension(self, name: str):
        self._openapi_vendor_extensions.pop(name, None)
        self._openapi_cache = None

    def set_openapi_servers(self, servers: list[dict[str, Any]]):
        self._openapi_servers = [dict(x) for x in servers]
        self._openapi_cache = None

    def add_openapi_server(self, url: str, *, description: Optional[str] = None, variables: Optional[dict[str, Any]] = None):
        item: dict[str, Any] = {"url": str(url)}
        if description is not None:
            item["description"] = str(description)
        if variables is not None:
            item["variables"] = dict(variables)
        self._openapi_servers.append(item)
        self._openapi_cache = None

    def clear_openapi_servers(self):
        self._openapi_servers = []
        self._openapi_cache = None

    def set_openapi_security(self, requirements: list[dict[str, list[str]]]):
        self._openapi_security_requirements = [{str(k): [str(s) for s in v] for k, v in r.items()} for r in requirements]
        self._openapi_cache = None

    def add_openapi_security_requirement(self, requirement: dict[str, list[str]]):
        self._openapi_security_requirements.append({str(k): [str(s) for s in v] for k, v in requirement.items()})
        self._openapi_cache = None

    def clear_openapi_security(self):
        self._openapi_security_requirements = []
        self._openapi_cache = None

    def set_openapi_reuse_parameters(self, enabled: bool = True):
        self._openapi_reuse_parameters = bool(enabled)
        self._openapi_cache = None

    def enable_docs_self_host(self, assets_dir: str, *, prefix: str = "/_cheema_docs_assets"):
        root = os.path.realpath(assets_dir)
        if not os.path.isdir(root):
            raise ValueError("assets_dir must exist and be a directory")
        pfx = prefix.rstrip("/") if prefix not in ("", "/") else "/_cheema_docs_assets"
        self.mount_static(pfx, root)
        self._swagger_js_url = f"{pfx}/swagger-ui-bundle.js"
        self._swagger_css_url = f"{pfx}/swagger-ui.css"
        self._redoc_js_url = f"{pfx}/redoc.standalone.js"
        self._self_hosted_assets = {self._swagger_js_url, self._swagger_css_url, self._redoc_js_url}
        self._openapi_cache = None

    def route(self, method:str, path:str, *, name:Optional[str]=None, operation_id: Optional[str] = None, response_model:Optional[Any]=None, status_code: Optional[int] = None, include_in_schema: bool = True, internal:bool=False, tags: Optional[list[str]] = None, summary: Optional[str] = None, description: Optional[str] = None, responses: Optional[dict[Any, Any]] = None, security: Optional[list[dict[str, list[str]]]] = None, deprecated: bool = False, callbacks: Optional[dict[str, Any]] = None, webhooks: Optional[dict[str, Any]] = None, examples: Optional[dict[str, Any]] = None, response_description: Optional[str] = None, openapi_extra: Optional[dict[str, Any]] = None, dependencies: Optional[list[Any]] = None, response_class: Optional[type] = None, cache: Any = None, max_body_bytes: Optional[int] = None, max_file_size: Optional[int] = None, response_model_include: Optional[Any] = None, response_model_exclude: Optional[Any] = None, response_model_exclude_unset: bool = False, response_model_exclude_none: bool = False):
        method=method.upper()
        route_cache = RouteCache.coerce(cache)
        if route_cache is not None and method not in ("GET", "HEAD"):
            raise ValueError(f"cache= works on GET and HEAD routes, not {method}")
        def build(fn: Handler, localns: Any) -> tuple[Route, list[str]]:
            """The route for ``fn``, and what it names that isn't defined yet."""
            explicit_dependencies = [*self._dependencies, *_normalize_dependencies(dependencies)]
            model, derived = response_model, False
            later: list[str] = []
            if model is None and self.response_model_from_annotation:
                returns = resolved_return(fn, localns)
                if has_later_names(returns):
                    later.append(_describe_later("return annotation", returns))
                if not is_unresolved(returns) and wraps_model(returns):
                    model, derived = returns, True
            elif model is not None and self.resolve_later_response_models:
                if is_unresolved(model):
                    model = resolve_name(model, fn, localns)
                if has_later_names(model):
                    later.append(_describe_later("response_model", model))
            prepare_annotations(localns, calls=[fn, *(d.call for d in explicit_dependencies)], types_=[model])
            specs,sig=compile_route_plan(fn, request_type=Request)
            later.extend(_describe_later(f"parameter {p.name!r}", p.annotation) for p in specs if p.kind in ("auto", "param") and has_later_names(p.annotation))
            if explicit_dependencies:
                specs = [*_dependency_specs(explicit_dependencies), *specs]
            path_params=_path_param_names(path)
            # A dict, or a list or union of models, can only come from a body.
            complex_body = {
                p.name for p in specs
                if method in ("POST", "PUT", "PATCH", "DELETE") and p.kind == "auto" and p.default is inspect._empty
                and p.name not in path_params and p.annotation is not inspect._empty and is_body_type(p.annotation)
            }
            body_model = None
            request_body_type = None
            body_param_name = None
            body_param_names: set[str] | None = None
            validate_body_fn = None
            body_candidates=[p for p in specs if _is_body_candidate(p) or p.name in complex_body]
            if body_candidates:
                compiled_body = []
                for candidate in body_candidates:
                    ann = candidate.annotation
                    validator = _body_validator(ann)
                    if candidate.name in complex_body:
                        base = strip_type(ann)
                        if base is dict or get_origin(base) is dict:
                            validator = _object_validator(validator)
                    alias = None
                    embed = None
                    media_type = None
                    if candidate.kind == "param" and candidate.param is not None:
                        alias = candidate.param.alias
                        embed = candidate.param.embed
                        media_type = candidate.param.media_type
                    required = (candidate.default is inspect._empty) if candidate.kind == "auto" else bool(candidate.param.required if candidate.param is not None else True)
                    compiled_body.append((candidate.name, alias, ann, validator, required, embed, media_type))
                if len(compiled_body) == 1:
                    _single = compiled_body[0]
                    request_body_type = _single[2]
                    body_param_name = _single[0]
                    if isinstance(request_body_type, type) and issubclass(request_body_type, Model):
                        body_model = request_body_type

                body_param_names = {x[0] for x in compiled_body}
                body_specs = {p.name: p for p in body_candidates}
                # Before 1.3.0 these were read from the query string; a request that still sends one there gets that.
                query_compatible = {p.name for p in body_candidates if p.name in complex_body and not _is_body_candidate(p)}
                async def _vb(req:Request, receive):
                    primary_media = None
                    if len(compiled_body) == 1 and compiled_body[0][6]:
                        primary_media = compiled_body[0][6]
                    out = {}
                    in_body = compiled_body
                    if query_compatible:
                        query = req.query_params_multi
                        for name in query_compatible:
                            if name in query:
                                ann = next(entry[2] for entry in compiled_body if entry[0] == name)
                                out[name] = query_value(query[name], ann)
                        in_body = [entry for entry in compiled_body if entry[0] not in out]
                        if not in_body:
                            return out
                    if self.require_content_type:
                        declared = {entry[6] for entry in in_body if entry[6]}  # several parameters may name one type
                        await check_content_type(req, receive, declared.pop() if len(declared) == 1 else None)
                    raw = await req.parse_payload(receive, media_type=primary_media)
                    if raw is None and not any(entry[4] for entry in in_body) and not await req.body(receive):
                        return {**out, **{entry[0]: _default_value(body_specs[entry[0]]) for entry in in_body}}
                    multi = len(in_body) > 1
                    errors: list = []
                    for name, alias, ann, validator, required, embed, _media_type in in_body:
                        key = alias or name
                        use_embed = embed if embed is not None else multi
                        if use_embed:
                            if not isinstance(raw, dict):
                                raise HTTPError(422, "Validation Error", {"errors": [{"loc": ["body"], "msg": "Input should be an object", "type": "type_error.object"}]})
                            if key not in raw:
                                if required:
                                    errors.append({"loc": ["body", key], "msg": "Field required", "type": "value_error.missing"})
                                else:
                                    out[name] = _default_value(body_specs[name])
                                continue
                            value = raw.get(key)
                            loc_prefix = ("body", key)
                        else:
                            value = raw
                            loc_prefix = ("body",)
                        try:
                            out[name] = validator(value, loc_prefix=loc_prefix)
                        except HTTPError as exc:
                            _collect(errors, exc)
                    if errors:
                        _raise_collected(errors)
                    return out

                validate_body_fn=_vb
            validate_resp=None
            response_filter=None
            generates = inspect.isgeneratorfunction(fn) or inspect.isasyncgenfunction(fn)
            stream_item = None
            if generates:
                if model is not None and isinstance(model, type) and (issubclass(model, Model) or is_pydantic_model_class(model)):
                    stream_item = model
                else:
                    stream_item = _stream_item(model if model is not None else resolved_return(fn, localns))
            if generates and stream_item is model and model is not None:
                # Each item of the stream has the shape of response_model.
                response_filter = compile_response_filter(list[model], self._json_encoders)
            elif model is not None and isinstance(model,type) and issubclass(model,Model):
                rv=compile_model_validator(model)
                drop_undeclared = compile_validated_filter(model, self._json_encoders) if self.filter_response_containers else None
                def _vr(obj:Any):
                    if obj is None or not isinstance(obj,dict):
                        raise HTTPError(500,"Response must be a JSON object for response_model")
                    token = _REPLY.set(True)
                    try:
                        reply = rv(obj)
                    finally:
                        _REPLY.reset(token)
                    return reply if drop_undeclared is None else drop_undeclared(reply)
                validate_resp=_vr
            elif model is not None and is_pydantic_model_class(model):
                def _vr_pyd(obj: Any):
                    parsed = validate_pydantic_model(model, obj, loc_prefix=("response",))
                    if type(parsed) is not model:
                        # An instance of a subclass is accepted as it is: send only the declared fields.
                        return model.__pydantic_serializer__.to_python(parsed, mode="json")
                    return dump_pydantic_model(parsed)
                validate_resp = _vr_pyd
            elif model is not None and (self.filter_response_containers or derived):
                response_filter = compile_response_filter(model, self._json_encoders)
            reply_trim = _reply_trim(model, response_model_include, response_model_exclude, response_model_exclude_unset, response_model_exclude_none, self._json_encoders)
            inferred_security, security_schemes = _extract_security(specs)
            effective_security = security if security is not None else inferred_security
            r = Route(
                method=method,
                path=path,
                handler=fn,
                name=name or fn.__name__,
                operation_id=self._make_operation_id(method, path, fn, operation_id),
                param_specs=specs,
                sig=sig,
                path_param_names=path_params,
                request_body_model=body_model,
                request_body_type=request_body_type,
                request_body_param_name=body_param_name,
                request_body_param_names=body_param_names,
                validate_body_fn=validate_body_fn,
                response_model=model,
                status_code=status_code,
                validate_response_fn=validate_resp,
                response_filter_fn=response_filter,
                response_model_derived=derived,
                include_in_schema=include_in_schema,
                internal=internal,
                tags=tags,
                summary=summary,
                description=description,
                responses=responses,
                security=effective_security,
                security_schemes=security_schemes,
                deprecated=deprecated,
                callbacks=callbacks,
                webhooks=webhooks,
                examples=examples,
                response_description=response_description,
                openapi_extra=openapi_extra,
                subprotocols=None,
                dependencies=explicit_dependencies or None,
                response_class=response_class if internal or response_class is not None else self.default_response_class,
                app_response_class=not internal and response_class is None and self.default_response_class is not None,
                cache=route_cache,
                max_body_bytes=max_body_bytes,
                max_file_size=max_file_size,
                reply_trim=reply_trim,
                stream_item=stream_item,
                async_handler=fn if is_async_callable(fn) else None,
            )
            return r, later

        def deco(fn:Handler):
            localns = sys._getframe(1).f_locals
            r, later = build(fn, localns)
            self.router.add(method, path, r)
            self._routes.append(r)
            self._route_by_handler[fn] = r
            self._route_name_index = None
            self._openapi_cache = None
            if later:
                self._unsettled.append(_Unsettled(r, build, fn, localns))
            return fn
        return deco


    def get(self, path:str, **kwargs: Unpack[RouteOptions]):
        return self.route("GET", path, **kwargs)

    def post(self, path:str, **kwargs: Unpack[RouteOptions]):
        return self.route("POST", path, **kwargs)

    def put(self, path:str, **kwargs: Unpack[RouteOptions]):
        return self.route("PUT", path, **kwargs)

    def delete(self, path:str, **kwargs: Unpack[RouteOptions]):
        return self.route("DELETE", path, **kwargs)

    def patch(self, path:str, **kwargs: Unpack[RouteOptions]):
        return self.route("PATCH", path, **kwargs)

    def head(self, path:str, **kwargs: Unpack[RouteOptions]):
        return self.route("HEAD", path, **kwargs)

    def options(self, path:str, **kwargs: Unpack[RouteOptions]):
        return self.route("OPTIONS", path, **kwargs)

    def add_api_route(self, path: str, endpoint: Handler, *, methods: list[str], **kwargs: Unpack[RouteOptions]):
        for method in methods:
            self.route(method, path, **kwargs)(endpoint)
        return endpoint

    def websocket(self, path: str, *, name: Optional[str]=None, operation_id: Optional[str] = None, include_in_schema: bool = True, tags: Optional[list[str]] = None, summary: Optional[str] = None, description: Optional[str] = None, deprecated: bool = False, examples: Optional[dict[str, Any]] = None, openapi_extra: Optional[dict[str, Any]] = None, subprotocols: Optional[list[str]] = None, dependencies: Optional[list[Any]] = None):
        def deco(fn: Handler):
            explicit_dependencies = [*self._dependencies, *_normalize_dependencies(dependencies)]
            localns = sys._getframe(1).f_locals

            def plan(fn: Handler, localns: Any):
                prepare_annotations(localns, calls=[fn, *(d.call for d in explicit_dependencies)])
                specs, sig = compile_route_plan(fn, request_type=WebSocket)
                later = [_describe_later(f"parameter {p.name!r}", p.annotation) for p in specs if p.kind in ("auto", "param") and has_later_names(p.annotation)]
                if explicit_dependencies:
                    specs = [*_dependency_specs(explicit_dependencies), *specs]
                return specs, sig, later

            specs, sig, later = plan(fn, localns)
            path_params=_path_param_names(path)
            inferred_security, security_schemes = _extract_security(specs)
            r = Route(
                method="WS",
                path=path,
                handler=fn,
                name=name or fn.__name__,
                operation_id=self._make_operation_id("WS", path, fn, operation_id),
                param_specs=specs,
                sig=sig,
                path_param_names=path_params,
                request_body_model=None,
                request_body_type=None,
                request_body_param_name=None,
                request_body_param_names=None,
                validate_body_fn=None,
                response_model=None,
                status_code=None,
                validate_response_fn=None,
                include_in_schema=include_in_schema,
                internal=False,
                tags=tags,
                summary=summary,
                description=description,
                responses=None,
                security=inferred_security,
                security_schemes=security_schemes,
                deprecated=deprecated,
                callbacks=None,
                webhooks=None,
                examples=examples,
                response_description=None,
                openapi_extra=openapi_extra,
                subprotocols=subprotocols,
                dependencies=explicit_dependencies or None,
            )
            self.router.add("WS", path, r)
            self._routes.append(r)
            self._route_by_handler[fn] = r
            self._route_name_index = None
            self._openapi_cache = None
            if later:
                def build(fn: Handler, localns: Any) -> tuple[Route, list[str]]:
                    specs, sig, still = plan(fn, localns)
                    return replace(r, param_specs=specs, sig=sig), still

                self._unsettled.append(_Unsettled(r, build, fn, localns))
            return fn
        return deco

    def use(self, mw):
        """Add ``mw``, a ``middleware(request, call_next)``.

        An ASGI middleware, ``mw(app)``, such as ``GZipMiddleware()`` is added as
        :meth:`use_asgi` would.
        """
        if _wraps_an_app(mw):
            return self.use_asgi(mw)
        self.middleware.add(mw)
        self._rebuild_execution_chains()
        return mw

    def use_asgi(self, mw):
        self.middleware.add_asgi(mw)
        self._rebuild_execution_chains()
        return mw

    def log_event(self, name: str = _NO_NAME, /, *, level: int = 20, message: Optional[str] = None, **fields: Any) -> None:
        """Write a named application event (``order.created``) on the ``cheema.events`` logger.

        See :func:`cheema.logs.log_event`. The line carries the request and trace IDs when
        written during a request.
        """
        if name is _NO_NAME:  # given as name=, which is then among the fields
            log_event(level=level, message=message, **fields)
        else:
            log_event(name, level=level, message=message, **fields)

    def json_encoder(self, tp: type, fn: Callable[[Any], Any]):
        self._json_encoders[tp] = fn
        return fn

    def mount_static(self, prefix: str, directory: str, *, spa_fallback: bool = False, index_file: str = "index.html", name: Optional[str] = None):
        if not prefix.startswith("/"):
            raise ValueError("static prefix must start with /")
        self._static_mounts.append(StaticMount(prefix=prefix.rstrip("/"), root=os.path.realpath(directory), spa_fallback=spa_fallback, index_file=index_file, name=name))

    def mount(self, prefix: str, app: Any, *, name: Optional[str] = None, lifespan: Optional[bool] = None, full_path: Optional[bool] = None, auth: Optional[Callable[..., Any]] = None):
        """Serve another ASGI app under ``prefix``.

        ``lifespan`` forwards this app's startup and shutdown to the mounted app, so a
        mounted NiceGUI, other Starlette-based or Cheema app runs its own startup code. The default,
        ``None``, forwards it to Cheema apps and apps built on Starlette only; pass
        ``True`` for any other ASGI app that handles the lifespan scope. ``full_path``
        chooses how the prefix is passed on: ``True`` keeps it in ``scope["path"]`` and sets
        ``scope["root_path"]`` (what Starlette-based apps expect), ``False`` strips it from
        ``path`` (what Cheema apps expect). The default, ``None``, picks ``True`` for apps
        built on Starlette and ``False`` for everything else.

        ``auth`` gates every HTTP request and WebSocket connection to the mounted app.
        It is called with the ``Request`` (sync or async) before the app sees it, and it
        runs after Cheema's ASGI middleware, so ``request.session`` is there when
        ``SessionMiddleware`` is installed. Raise ``HTTPError`` or return ``False`` to
        refuse (401), or return a ``Response`` such as a redirect to a login page. Any
        other return value lets the request through and is put in
        ``scope["cheema.mount_auth"]`` for the mounted app. A refused WebSocket is closed
        with code 1008. ``login_required()`` builds one from the session.
        """
        if not prefix.startswith("/"):
            raise ValueError("mount prefix must start with /")
        check_gate(auth, "mount(auth=)")
        key = ("path", prefix.rstrip("/"))
        # The first app mounted at a prefix is the one that answers, so its kind stays.
        if full_path is not None or key not in self._mount_full_path:
            self._mount_full_path[key] = is_starlette_app(app) if full_path is None else bool(full_path)
        self._gate_mount(key, app, auth, answers=all(used != key[1] for used, _ in self._subapps))
        self._subapps.append((key[1], app))
        if self._forwards_lifespan(app, lifespan):
            self._register_mount_lifespan(app)
        if name:
            self._mount_names[name] = (prefix.rstrip("/"), app)

    def _gate_mount(self, key: tuple[str, str], app: Any, auth: Optional[Callable[..., Any]], *, answers: bool) -> None:
        if auth is not None:  # a later mount without one leaves the gate of the app that answers
            self._mount_auth[key] = auth
        if answers and isinstance(app, Cheema):
            app._mounted_at.append((self, key))

    @property
    def _gated_by_parent(self) -> bool:
        """Whether every mount of this app has ``auth=``, which then gates every route here."""
        return bool(self._mounted_at) and all(key in parent._mount_auth for parent, key in self._mounted_at)

    @staticmethod
    def _forwards_lifespan(app: Any, lifespan: Optional[bool]) -> bool:
        if lifespan is not None:
            return bool(lifespan)
        return isinstance(app, Cheema) or is_starlette_app(app)

    def _register_mount_lifespan(self, app: Any):
        if app is self or id(app) in self._mount_lifespans:
            return
        handle = MountedLifespan(app)
        self._mount_lifespans[id(app)] = handle
        self._mount_lifespan_order.append(handle)

    def _route_index(self) -> dict[str, Route]:
        index = self._route_name_index
        if index is None:
            index = {}
            for r in self._routes:
                index.setdefault(r.name, r)
            self._route_name_index = index
        return index

    def url_path_for(self, name: str, /, **path_params: Any) -> str:
        """Build the path of a named route, static mount or mounted app.

        ``name`` is a route name (``name=`` on the decorator, or the function name),
        the ``name=`` of a ``mount_static()`` (pass ``path=``), or
        ``"<mount name>:<route name>"`` for an app mounted with ``mount(..., name=...)``.
        The mount name alone, with an optional ``path=``, gives a path inside that app.
        Raises ``NoMatchFound`` when nothing matches the name and params.
        """
        route = self._route_index().get(name)
        if route is not None:
            return _expand_route_path(name, route.path, path_params)
        for mount in self._static_mounts:
            if mount.name is not None and mount.name == name:
                if set(path_params) != {"path"}:
                    raise NoMatchFound(name, path_params, "static mounts take exactly one param, path=")
                rel = str(path_params["path"]).lstrip("/")
                return f"{mount.prefix}/{quote(rel, safe='/')}"
        mounted_app = self._mount_names.get(name)
        if mounted_app is not None and set(path_params) <= {"path"}:
            rel = str(path_params.get("path", "/")).lstrip("/")
            return f"{mounted_app[0]}/{quote(rel, safe='/')}"
        if ":" in name:
            namespace, rest = name.split(":", 1)
            mounted = self._mount_names.get(namespace)
            if mounted is not None and hasattr(mounted[1], "url_path_for"):
                return mounted[0] + mounted[1].url_path_for(rest, **path_params)
        raise NoMatchFound(name, path_params)

    def url_for(self, name: str, /, **path_params: Any) -> str:
        """Alias of ``url_path_for()``. Use ``request.url_for()`` for an absolute URL."""
        return self.url_path_for(name, **path_params)

    def include_version(self, version: str, router: APIRouter, *, prefix: Optional[str] = None, deprecated: Any = False, sunset: Any = None, link: Optional[str] = None, tags: Optional[list[str]] = None, dependencies: Optional[list[Any]] = None):
        """Serve ``router`` under one API version, e.g. ``/v1``, alongside other versions.

        Route names become ``"<version>:<name>"`` for ``url_for()`` and operation ids get a
        ``<version>_`` prefix so versions don't collide in OpenAPI. Mark an old version with
        ``deprecated=`` (``True`` or the deprecation date), ``sunset=`` (removal date) and
        ``link=`` (migration docs); dates add RFC 9745 ``Deprecation`` and RFC 8594 ``Sunset``
        headers to that version's responses.
        """
        version = str(version).strip()
        if not version or "/" in version or ":" in version:
            raise ValueError("version must be a non-empty string without '/' or ':'")
        pfx = f"/{version}" if prefix is None else prefix
        if pfx and not pfx.startswith("/"):
            raise ValueError("version prefix must start with /")
        is_deprecated = bool(deprecated) or isinstance(deprecated, (date, datetime))
        headers = _version_headers(deprecated, sunset, link)
        start = len(self._routes)
        self.include_router(router, prefix=pfx, tags=tags, dependencies=dependencies, name_prefix=f"{version}:")
        op_prefix = re.sub(r"[^0-9A-Za-z_]+", "_", version)
        for r in self._routes[start:]:
            r.operation_id = f"{op_prefix}_{r.operation_id}"
            if is_deprecated:
                r.deprecated = True
            if headers:
                r.response_headers = [*(r.response_headers or []), *headers]
        self._api_versions[version] = {
            "version": version,
            "prefix": pfx.rstrip("/") if pfx not in ("", "/") else "",
            "deprecated": is_deprecated,
            "sunset": _http_date(sunset) if sunset is not None else None,
            "link": link,
        }
        self._route_name_index = None
        self._openapi_cache = None
        return router

    @property
    def api_versions(self) -> dict[str, dict[str, Any]]:
        return {k: dict(v) for k, v in self._api_versions.items()}

    def mount_host(self, host_pattern: str, app: Any, *, lifespan: Optional[bool] = None, auth: Optional[Callable[..., Any]] = None):
        """Serve another ASGI app for requests whose host matches ``host_pattern``.

        ``auth`` works as it does for ``mount()``.
        """
        check_gate(auth, "mount_host(auth=)")
        key = ("host", host_pattern.lower())
        self._gate_mount(key, app, auth, answers=all(used != key[1] for used, _ in self._host_mounts))
        self._host_mounts.append((key[1], app))
        if self._forwards_lifespan(app, lifespan):
            self._register_mount_lifespan(app)

    def include_router(self, router: APIRouter, *, prefix: str = "", tags: Optional[list[str]] = None, dependencies: Optional[list[Any]] = None, name_prefix: str = ""):
        base_prefix = prefix.rstrip("/") if prefix not in ("", "/") else ""
        extra_tags = list(tags or [])
        include_dependencies = _normalize_dependencies(dependencies)
        for rd in router._routes:
            route_path = f"{router.prefix}{rd.path}"
            path = f"{base_prefix}{route_path}" or "/"
            merged_tags = list(dict.fromkeys([*(rd.tags or []), *extra_tags])) or None
            merged_dependencies = [*list(rd.dependencies or []), *include_dependencies]
            route_name = f"{name_prefix}{rd.name or rd.handler.__name__}" if name_prefix else rd.name
            if rd.method == "WS":
                self.websocket(path, name=route_name, operation_id=rd.operation_id, include_in_schema=rd.include_in_schema, tags=merged_tags, summary=rd.summary, description=rd.description, deprecated=rd.deprecated, examples=rd.examples, openapi_extra=rd.openapi_extra, subprotocols=rd.subprotocols, dependencies=merged_dependencies)(rd.handler)
                continue
            self.route(rd.method, path, name=route_name, operation_id=rd.operation_id, response_model=rd.response_model, status_code=rd.status_code, include_in_schema=rd.include_in_schema, internal=rd.internal, tags=merged_tags, summary=rd.summary, description=rd.description, responses=rd.responses, security=rd.security, deprecated=rd.deprecated, callbacks=rd.callbacks, webhooks=rd.webhooks, examples=rd.examples, response_description=rd.response_description, openapi_extra=rd.openapi_extra, dependencies=merged_dependencies, response_class=rd.response_class, cache=rd.cache, **(rd.options or {}))(rd.handler)

    def on_event(self, event: str):
        if event not in ("startup", "shutdown"):
            raise ValueError("event must be 'startup' or 'shutdown'")
        target = self._startup_handlers if event == "startup" else self._shutdown_handlers
        def deco(fn: Callable[..., Any]):
            target.append(fn)
            return fn
        return deco

    def startup(self, fn: Callable[..., Any]):
        self._startup_handlers.append(fn)
        return fn

    def after_startup(self, fn: Optional[Callable[..., Any]] = None, *, background: bool = False):
        """Run ``fn`` once the app has fully started: after startup handlers, mounted apps,
        job workers, brokers and schedulers. ``fn`` may take the app as its one argument.

        By default the app waits for it, and an error fails startup. With
        ``background=True`` it runs as a task while the app serves requests; an error is
        logged as ``app.after_startup_failed`` and an unfinished task is cancelled at
        shutdown. ``cheema cmd`` doesn't run these hooks.
        """
        def deco(func: Callable[..., Any]):
            self._after_startup.append((func, bool(background)))
            return func
        return deco(fn) if fn is not None else deco

    def command(self, name: Optional[str] = None, *, help: Optional[str] = None, startup: bool = True):
        """Add a command to ``cheema cmd``: ``cheema cmd seed-users --count 10``.

        The command line comes from the function's parameters: those without a default
        are positional arguments, those with one are ``--options`` (``--flag/--no-flag``
        for ``bool``), converted with the annotation (``int``, ``float``, ``str``,
        ``pathlib.Path``, ``list[...]``). A parameter named ``app`` gets the app. The
        command name defaults to the function name with ``_`` as ``-``; ``help`` defaults
        to the docstring. With ``startup`` (the default) the app starts first, so databases
        and state resources are ready, without job workers, brokers, schedulers or
        ``after_startup`` hooks, and stops after. An ``int`` result is the exit code;
        any other result is printed (as JSON when it's a dict or list).
        """
        from .commands import CLICommand

        def deco(fn: Callable[..., Any]):
            cmd = CLICommand.from_function(fn, name=name, help=help, startup=startup)
            if cmd.name in self._commands and self._commands[cmd.name].fn is not fn:
                raise ValueError(f"a command named {cmd.name!r} already exists")
            self._commands[cmd.name] = cmd
            return fn
        if callable(name):
            fn, name = name, None
            return deco(fn)
        return deco

    @property
    def commands(self) -> dict[str, Any]:
        """Commands added with ``@app.command()``, by name."""
        return dict(self._commands)

    @property
    def features(self) -> Any:
        """The app's ``FeatureFlags``, reading the ``[features]`` table of ``app.config``."""
        if self._features is None:
            from .features import FeatureFlags

            self._features = FeatureFlags(config=lambda: self._config)
        return self._features

    def use_features(self, flags: Any) -> Any:
        """Use your own ``FeatureFlags`` as ``app.features``, and return it."""
        self._features = flags
        return flags

    @property
    def audit(self) -> Any:
        """The app's ``AuditLog``. Made on first use, keeping events in memory and the log;
        once it exists, failed role checks are recorded too."""
        if self._audit is None:
            from .audit import AuditLog

            self._audit = AuditLog()
        return self._audit

    def use_audit(self, log: Any = None, **kwargs: Any) -> Any:
        """Use ``log`` (or a new ``AuditLog(**kwargs)``) as ``app.audit``, and return it."""
        if log is None:
            from .audit import AuditLog

            log = AuditLog(**kwargs)
        elif kwargs:
            raise TypeError("pass an AuditLog or its options, not both")
        self._audit = log
        return log

    @property
    def translations(self) -> Any:
        """The ``Translations`` given to ``add_translations()``, or ``None``."""
        return self._translations

    def add_translations(self, translations: Any = "locales", **kwargs: Any) -> Any:
        """Load translations (a folder, or a ``Translations``) for ``use_translator()`` and templates."""
        from .i18n import Translations

        if not isinstance(translations, Translations):
            translations = Translations(translations, **kwargs)
        elif kwargs:
            raise TypeError("pass a Translations or its options, not both")
        self._translations = translations
        return translations

    @property
    def migrations(self) -> Any:
        """The ``Migrations`` given to ``add_migrations()``, or ``None``."""
        return self._migrations

    def add_migrations(self, migrations: Any = "migrations", *, run_at_startup: bool = False, **kwargs: Any) -> Any:
        """Use versioned SQL migrations (a folder, or a ``Migrations``) for ``cheema migrate``.

        With ``run_at_startup=True`` pending migrations run once the databases are open, before
        anything else starts. ``database=`` names the database (``"main"`` by default).
        """
        from .migrations import Migrations

        if not isinstance(migrations, Migrations):
            migrations = Migrations(migrations, **kwargs)
        elif kwargs:
            raise TypeError("pass a Migrations or its options, not both")
        migrations.bind(self)
        migrations.discover()
        if self._migrations is not None and self._migrations is not migrations:
            log_event("migrations.replaced", level=30, message="add_migrations() was called twice: only the last folder is used", directory=self._migrations.directory, replaced_by=migrations.directory)
        self._migrations = migrations
        self._migrate_at_startup = bool(run_at_startup)
        return migrations

    async def _run_startup_migrations(self) -> None:
        if self._migrations is not None and self._migrate_at_startup:
            applied = await self._migrations.migrate()
            if applied:
                log_event("migrations.startup", applied=applied)

    def shutdown(self, fn: Callable[..., Any]):
        self._shutdown_handlers.append(fn)
        return fn

    def exception_handler(self, exc_type: "type[BaseException] | int"):
        def deco(fn: Callable[..., Any]):
            self._exception_handlers[exc_type] = fn
            return fn
        return deco

    @contextmanager
    def override_dependency(self, original: Callable[..., Any], override: Callable[..., Any]):
        prev = self.dependency_overrides.get(original, None)
        had_prev = original in self.dependency_overrides
        self.dependency_overrides[original] = override
        try:
            yield
        finally:
            if had_prev:
                self.dependency_overrides[original] = prev  # type: ignore[assignment]
            else:
                self.dependency_overrides.pop(original, None)

    def clear_dependency_overrides(self):
        self.dependency_overrides.clear()

    @contextmanager
    def override_dependencies(self, overrides: dict[Callable[..., Any], Callable[..., Any]]):
        prev = dict(self.dependency_overrides)
        self.dependency_overrides.update(overrides)
        try:
            yield
        finally:
            self.dependency_overrides = prev

    @contextmanager
    def override_scope(self, name: str = "scope"):
        prev = dict(self.dependency_overrides)
        try:
            yield {"name": name, "overrides": self.dependency_overrides}
        finally:
            self.dependency_overrides = prev

    def add_state_resource(self, name: str, factory: Callable[..., Any], *, cleanup: Optional[Callable[..., Any]] = None):
        if not name or not isinstance(name, str):
            raise ValueError("resource name must be a non-empty string")
        self._state_resources = [r for r in self._state_resources if r.name != name]
        self._state_resources.append(StateResourceDef(name=name, factory=factory, cleanup=cleanup))

    def remove_state_resource(self, name: str):
        self._state_resources = [r for r in self._state_resources if r.name != name]

    def add_status_route(self, path: str = "/admin/status", *, name: str = "status", include_in_schema: bool = False, auth: Optional[Callable[..., Any]] = None, extra: Optional[Callable[[], Any]] = None):
        check_gate(auth, "add_status_route(auth=)")

        async def _status(req: Request):
            if auth is not None:
                result = await ask_gate(auth, req, on_loop=True)
                if result is False:
                    raise HTTPError(401, "Unauthorized status access")
                if isinstance(result, Response):
                    return result
            return await self._status_payload(extra)

        if auth is not None:
            _mark_gate(_status, "status")
        self.get(path, name=name, include_in_schema=include_in_schema, tags=["ops"], response_class=JSONResponse)(_status)

    async def _status_payload(self, extra: Optional[Callable[[], Any]] = None) -> dict[str, Any]:
        """What the status route (and the actuator's ``status`` endpoint) report."""
        routes = [
            {"method": r.method, "path": r.path, "name": r.name, "tags": r.tags}
            for r in self._routes
        ]
        payload: dict[str, Any] = {
            "title": self._title,
            "version": self._version,
            "uptime_seconds": round(time.time() - self._started_at, 3),
            "inflight_requests": self._inflight_http,
            "route_count": len(routes),
            "routes": routes,
            "middleware": {
                "http": [type(mw).__name__ for mw in self.middleware._http_mws],
                "asgi": [type(mw).__name__ for mw in self.middleware._asgi_mws],
            },
        }
        if self._databases:
            payload["databases"] = {name: _database_info(db) for name, db in self._databases.items()}
        if self._event_bus.info()["listeners"]:
            payload["events"] = self._event_bus.info()
        if self._broadcasts:
            payload["broadcasts"] = {name: b.info() for name, b in self._broadcasts.items()}
        if self._job_queues:
            payload["job_queues"] = {name: await q.stats() for name, q in self._job_queues.items()}
        if self._brokers:
            payload["brokers"] = {name: b.info() for name, b in self._brokers.items()}
        if self._schedulers:
            payload["schedulers"] = {name: s.info() for name, s in self._schedulers.items()}
        from .resilience import bulkheads, circuit_breakers

        breakers = circuit_breakers()
        if breakers:
            payload["circuit_breakers"] = {name: b.info() for name, b in breakers.items()}
        heads = bulkheads()
        if heads:
            payload["bulkheads"] = {name: h.info() for name, h in heads.items()}
        if extra is not None:
            extra_value = extra()
            if inspect.isawaitable(extra_value):
                extra_value = await extra_value
            payload["extra"] = extra_value
        return payload

    # -- config and settings --------------------------------------------------------------------
    @property
    def config(self) -> Any:
        """The ``Config`` given to ``add_config()`` or ``from_config()``, or ``None``."""
        return self._config

    def add_config(self, config: Any = None, **load_kwargs: Any):
        """Use ``config`` (or ``load_config(**load_kwargs)``) as ``app.config``, and return it."""
        if config is None:
            from .appconfig import load_config

            config = load_config(**load_kwargs)
        self._config = config
        self._settings_values.clear()
        return config

    def add_settings(self, cls: Any, prefix: str = "", *, strict: bool = False):
        """Bind ``cls`` (a dataclass or pydantic model) to the config section at ``prefix``.

        Every class added this way is checked when the app starts, and startup fails with a
        ``ConfigError`` that lists each missing or invalid value. Handlers get the instance
        with ``use_settings(cls)``; code gets it with ``app.get_settings(cls)``. Returns ``cls``.
        """
        self._settings_defs[cls] = (prefix, bool(strict))
        self._settings_values.pop(cls, None)
        return cls

    def get_settings(self, cls: Any) -> Any:
        """The bound instance of a class added with ``add_settings()``."""
        if cls in self._settings_values:
            return self._settings_values[cls]
        if cls not in self._settings_defs:
            raise KeyError(f"{getattr(cls, '__name__', cls)} wasn't added with app.add_settings()")
        from .appconfig import Config

        prefix, strict = self._settings_defs[cls]
        config = self._config if self._config is not None else Config()
        value = config.bind(cls, prefix, strict=strict)
        self._settings_values[cls] = value
        return value

    async def _bind_all_settings(self):
        if not self._settings_defs:
            return
        from .appconfig import ConfigError

        errors: list[str] = []
        for cls in self._settings_defs:
            self._settings_values.pop(cls, None)
            try:
                self.get_settings(cls)
            except ConfigError as exc:
                errors.extend(exc.errors)
        if errors:
            raise ConfigError(errors)

    # -- availability and actuator --------------------------------------------------------------
    @property
    def availability(self) -> dict[str, str]:
        """``{"liveness": "CORRECT" | "BROKEN", "readiness": "ACCEPTING_TRAFFIC" | "REFUSING_TRAFFIC"}``.

        Readiness turns to ``REFUSING_TRAFFIC`` when shutdown begins; change either with
        ``set_availability()``. The actuator's liveness and readiness health groups report them.
        """
        return {"liveness": self._liveness, "readiness": self._readiness}

    def set_availability(self, *, liveness: Optional[str] = None, readiness: Optional[str] = None) -> None:
        """Mark the app broken (liveness) or out of rotation (readiness), or back again."""
        if liveness is not None:
            value = str(liveness).upper()
            if value not in ("CORRECT", "BROKEN"):
                raise ValueError("liveness must be 'CORRECT' or 'BROKEN'")
            self._liveness = value
        if readiness is not None:
            value = str(readiness).upper()
            if value not in ("ACCEPTING_TRAFFIC", "REFUSING_TRAFFIC"):
                raise ValueError("readiness must be 'ACCEPTING_TRAFFIC' or 'REFUSING_TRAFFIC'")
            self._readiness = value

    @property
    def startup_info(self) -> dict[str, Any]:
        """When startup began and finished, and how long each startup step took."""
        began = self._startup_began_at
        ready = self._ready_at
        return {
            "started_at": began,
            "ready_at": ready,
            "startup_seconds": round(ready - began, 6) if began is not None and ready is not None else None,
            "steps": [dict(step) for step in self._startup_steps],
        }

    def add_actuator(
        self,
        path: str = "/actuator",
        *,
        include: Any = ("health",),
        auth: Optional[Callable[..., Any]] = None,
        public: Any = ("health", "info"),
        show_details: str = "when_authorized",
        info: Any = None,
        health_checks: Optional[dict[str, Callable[[], Any]]] = None,
        health_timeout: float = 2.0,
        disk_space_path: str = ".",
        disk_space_threshold: int = 10 * 1024 * 1024,
        env_mask: Any = (),
        port: Optional[int] = None,
        host: str = "127.0.0.1",
        name: str = "actuator",
        admin_refresh: float = 5.0,
        admin_health_ttl: float = 10.0,
    ):
        """Ops endpoints under ``path``.

        ``include`` picks the endpoints (``"*"`` for all): ``health``, ``info``, ``metrics``,
        ``prometheus``, ``loggers``, ``env``, ``threaddump``, ``mappings``, ``startup``, ``scheduledtasks``, ``circuitbreakers``,
        ``features``, ``status`` and ``admin`` (a dashboard page at ``path/admin``
        that refreshes every ``admin_refresh`` seconds while open and caches health checks
        for ``admin_health_ttl`` seconds). Only ``health`` is on by default. Endpoints outside ``public`` need
        ``auth``, called with the ``Request`` like the status route's gate; ``loggers``,
        ``env``, ``threaddump``, ``features`` and ``admin`` are never public. Health details are shown per
        ``show_details`` (``"when_authorized"``, ``"always"`` or ``"never"``). ``health_checks`` run
        side by side, each within ``health_timeout`` seconds, and plain functions in a thread of
        their own. ``port`` serves the endpoints on their own port (bound to ``host``) instead of
        the app's: ``auth`` still sees this app as ``req.app``, but no session.
        Returns the ``Actuator``. See ``docs/actuator.md``.
        """
        from .actuator import Actuator

        actuator = Actuator(
            self,
            path,
            include=include,
            auth=auth,
            public=public,
            show_details=show_details,
            info=info,
            health_checks=health_checks,
            health_timeout=health_timeout,
            disk_space_path=disk_space_path,
            disk_space_threshold=disk_space_threshold,
            env_mask=env_mask,
            port=port,
            host=host,
            name=name,
            admin_refresh=admin_refresh,
            admin_health_ttl=admin_health_ttl,
        )
        actuator.install()
        self._actuators.append(actuator)
        return actuator

    def add_mcp(
        self,
        path: str = "/mcp",
        *,
        name: Optional[str] = None,
        version: Optional[str] = None,
        instructions: Optional[str] = None,
        include: Any = (),
        include_tags: Any = (),
        include_paths: Any = (),
        exclude: Any = (),
        allowed_origins: Any = (),
        max_result: int = 256_000,
        timeout: float = 30.0,
        auth: Optional[Callable[..., Any]] = None,
        resource_url: Optional[str] = None,
        authorization_servers: Any = (),
        scopes: Any = (),
        audience: Any = None,
        allow_writes: bool = False,
        forward_headers: Any = (),
        oauth: Any = None,
        elicitation_timeout: float = 300.0,
        state_secret: Optional[str] = None,
    ):
        """Serve chosen routes as Model Context Protocol tools at ``path``.

        Nothing is exposed until routes join: ``@mcp.expose()`` on a route, ``include`` (route
        names or operation ids), ``include_tags`` or ``include_paths`` (patterns such as
        ``"/reports/*"``); ``exclude`` keeps routes out. Only GET and
        HEAD routes can be tools unless ``allow_writes`` is set. Each call runs as an ordinary request through the app with
        the caller's ``Authorization`` header, so the route's own auth, scopes, roles,
        validation and rate limits apply. ``name`` and ``version`` default to the app's title
        and version. Requests with an ``Origin`` header are refused unless it is in
        ``allowed_origins``. Replies are cut at ``max_result`` bytes and calls stop after
        ``timeout`` seconds. With ``auth`` (such as ``jwt_auth(...)``) the endpoint itself needs a
        token: it serves OAuth protected resource metadata for ``resource_url`` naming
        ``authorization_servers`` and ``scopes``, answers 401 and 403 with ``WWW-Authenticate``
        challenges and checks a JWT's audience against ``resource_url`` (or ``audience``;
        ``False`` skips it). ``allow_writes=True`` lets routes marked ``@mcp.expose()`` be POST,
        PUT, PATCH or DELETE tools. ``forward_headers`` names extra request headers sent on to
        the route. ``oauth=OAuthSignIn(...)`` adds a sign-in server so agents' users sign in with
        the app's own accounts. A tool that asks its user something waits
        ``elicitation_timeout`` seconds for the answer; give every worker the same
        ``state_secret``. Returns the ``MCPServer``. See ``docs/mcp.md``.
        """
        from .mcp import MCPServer

        server = MCPServer(
            self,
            path,
            name=name,
            version=version,
            instructions=instructions,
            include=include,
            include_tags=include_tags,
            include_paths=include_paths,
            exclude=exclude,
            allowed_origins=allowed_origins,
            max_result=max_result,
            timeout=timeout,
            auth=auth,
            resource_url=resource_url,
            authorization_servers=authorization_servers,
            scopes=scopes,
            audience=audience,
            allow_writes=allow_writes,
            forward_headers=forward_headers,
            oauth=oauth,
            elicitation_timeout=elicitation_timeout,
            state_secret=state_secret,
        )
        server.install()
        self._mcp_servers.append(server)
        return server

    # -- databases ----------------------------------------------------------------------------
    def add_database(self, database: Any, *, name: Optional[str] = None, readiness: bool = True):
        """Open ``database`` at startup and close it at shutdown.

        ``name`` defaults to ``database.name`` ("main" for SQL backends). Routes get a connection with
        ``use_database(name)``; ``app.databases[name]`` is the backend itself. ``readiness=False``
        leaves it out of ``check_databases()`` and the readiness route.
        """
        db_name = str(name or getattr(database, "name", None) or "main")
        for attr in ("connect", "close", "acquire", "ping"):
            if not callable(getattr(database, attr, None)):
                raise TypeError(f"database backend is missing {attr}()")
        if getattr(database, "name", None) != db_name:
            try:
                database.name = db_name
            except AttributeError:
                pass
        if self._databases.get(db_name, database) is not database:
            log_event("db.replaced", level=30, message=f"two databases are named {db_name!r}: only the last one is used; give one a name=", database=db_name)
        database._cheema_readiness = bool(readiness)
        self._databases[db_name] = database

        async def _open(_app):
            await database.connect()
            log_event("db.connected", database=db_name, backend=getattr(database, "kind", type(database).__name__))
            return database

        async def _close(db, _app):
            await db.close()

        self.add_state_resource(f"database:{db_name}", _open, cleanup=_close)
        return database

    @property
    def databases(self) -> dict[str, Any]:
        """Databases added with ``add_database()``, by name."""
        return dict(self._databases)

    async def check_databases(self, *, timeout: float = 2.0) -> dict[str, dict[str, Any]]:
        """Ping every database added with ``readiness=True``, all at once, each within ``timeout`` seconds."""
        names = [n for n, db in self._databases.items() if getattr(db, "_cheema_readiness", True)]
        results = await asyncio.gather(*(check_database(self._databases[n], timeout=timeout) for n in names))
        return dict(zip(names, results))

    # -- events, broadcast and job queues -----------------------------------------------------
    @property
    def events(self) -> EventBus:
        """The app's in-process event bus (see ``on()`` and ``emit()``)."""
        return self._event_bus

    def on(self, pattern: str, fn: Optional[Callable[..., Any]] = None):
        """Listen for app events: ``@app.on("order.created")`` or ``@app.on("order.*")``.

        The listener gets the ``Event`` if its first parameter is named ``event`` (or annotated
        ``Event``), and the event's data otherwise. Sync listeners run in the thread pool.
        """
        return self._event_bus.on(pattern, fn)

    async def emit(self, name: str, data: Any = None, *, wait: bool = False) -> Event:
        """Send an app event to its listeners, in the background unless ``wait=True``."""
        return await self._event_bus.emit(name, data, wait=wait)

    def _warn_name_taken(self, what: str, known: dict[str, Any], name: str, new: Any, loss: str) -> None:
        if known.get(name, new) is not new:
            warnings.warn(f"a {what} named {name!r} was already added; the new one takes its place and the first {loss}. Give each a name of its own with name=.", stacklevel=3)

    def add_broadcast(self, broadcast: Any, *, name: str = "main"):
        """Connect ``broadcast`` at startup and disconnect it at shutdown. ``app.broadcasts[name]`` returns it.

        Add databases it reuses (``RedisBroadcast(database=...)``) before it.
        """

        async def _open(_app):
            await broadcast.connect()
            log_event("broadcast.connected", broadcast=name, backend=getattr(broadcast, "kind", type(broadcast).__name__))
            return broadcast

        async def _close(b, _app):
            await b.disconnect()

        self._warn_name_taken("broadcast", self._broadcasts, name, broadcast, "is never connected")
        self._broadcasts[name] = broadcast
        self.add_state_resource(f"broadcast:{name}", _open, cleanup=_close)
        return broadcast

    @property
    def broadcasts(self) -> dict[str, Any]:
        return dict(self._broadcasts)

    def add_job_queue(self, queue: Any, *, workers: bool | int = True):
        """Open ``queue``'s store at startup and run its workers once the app has started.

        ``workers=True`` runs ``queue.workers`` workers in this process, a number runs that many, and
        ``False`` runs none, for API processes when ``cheema worker`` runs the jobs. Add databases the
        store reuses (``RedisJobStore(database=...)``) before it.
        """
        name = str(getattr(queue, "name", None) or "jobs")
        self._warn_name_taken("job queue", self._job_queues, name, queue, "gets no workers")
        self._job_queues[name] = queue
        self._job_queue_workers[name] = workers

        async def _open(_app):
            await queue.connect()
            return queue

        async def _close(q, _app):
            await q.close()

        self.add_state_resource(f"job_queue:{name}", _open, cleanup=_close)
        return queue

    @property
    def job_queues(self) -> dict[str, Any]:
        return dict(self._job_queues)

    def _job_worker_count(self, name: str, queue: Any) -> int:
        choice = self._job_queue_workers.get(name, True)
        if choice is True:
            return int(getattr(queue, "workers", 1))
        if choice is False or choice is None:
            return 0
        return max(0, int(choice))

    def add_broker(self, broker: Any, *, consume: bool = True):
        """Connect ``broker`` at startup and close it at shutdown. ``app.brokers[name]`` returns it.

        With ``consume=True`` its subscribers run once the app has started and stop before shutdown;
        ``False`` only publishes from this process, for API processes when ``cheema worker`` consumes.
        """
        name = str(getattr(broker, "name", None) or getattr(broker, "kind", None) or "broker")
        self._warn_name_taken("broker", self._brokers, name, broker, "is never connected and its subscribers never run")
        self._brokers[name] = broker
        self._broker_consume[name] = bool(consume)

        async def _open(_app):
            await broker.connect()
            declare = getattr(broker, "_declare_all", None)
            if declare is not None and not self._broker_consume.get(name, True):
                await declare()
            log_event("broker.connected", broker=name, backend=getattr(broker, "kind", type(broker).__name__))
            return broker

        async def _close(b, _app):
            await b.close()

        self.add_state_resource(f"broker:{name}", _open, cleanup=_close)
        return broker

    @property
    def brokers(self) -> dict[str, Any]:
        return dict(self._brokers)

    def add_scheduler(self, scheduler: Any = None, *, run: bool = True):
        """Add a ``Scheduler`` (a new one when you pass none) and return it. Its lock connects at
        startup, its jobs start once the app has started, and they stop before shutdown.

        ``run=False`` only registers it, for API processes when ``cheema worker`` runs the jobs.
        ``app.every()`` and ``app.cron()`` add jobs to the first scheduler added.
        """
        if scheduler is None:
            from .scheduler import Scheduler

            scheduler = Scheduler()
        name = str(getattr(scheduler, "name", None) or "scheduler")
        if name in self._schedulers and self._schedulers[name] is not scheduler:
            raise ValueError(f"a scheduler named {name!r} is already added; give the new one another name")
        if name in self._schedulers:
            self._scheduler_run[name] = bool(run)
            return scheduler
        self._schedulers[name] = scheduler
        self._scheduler_run[name] = bool(run)

        async def _open(_app):
            await scheduler.connect()
            return scheduler

        async def _close(s, _app):
            await s.close()

        self.add_state_resource(f"scheduler:{name}", _open, cleanup=_close)
        return scheduler

    @property
    def schedulers(self) -> dict[str, Any]:
        return dict(self._schedulers)

    def _default_scheduler(self) -> Any:
        if self._schedulers:
            return next(iter(self._schedulers.values()))
        return self.add_scheduler()

    def every(self, seconds: Optional[float] = None, **options: Any):
        """Decorator: run a function every interval on the app's scheduler. Takes the options of
        ``Scheduler.every``: ``minutes=``, ``hours=``, ``days=``, ``timeout=``, ``jitter=`` and more."""
        return self._default_scheduler().every(seconds, **options)

    def cron(self, expression: str, **options: Any):
        """Decorator: run a function on a cron line on the app's scheduler (``timezone=`` defaults to UTC)."""
        return self._default_scheduler().cron(expression, **options)

    async def _start_job_workers(self) -> None:
        for name, queue in self._job_queues.items():
            count = self._job_worker_count(name, queue)
            if count:
                await queue.start(count)
        for name, broker in self._brokers.items():
            if self._broker_consume.get(name, True):
                await broker.start()
        for name, scheduler in self._schedulers.items():
            if self._scheduler_run.get(name, True):
                await scheduler.start()

    async def _stop_job_workers(self) -> None:
        first: Exception | None = None
        for scheduler in self._schedulers.values():
            try:
                await scheduler.stop()
            except Exception as exc:
                first = first or exc
        for broker in self._brokers.values():
            try:
                await broker.stop()
            except Exception as exc:
                first = first or exc
        for queue in self._job_queues.values():
            try:
                await queue.stop()
            except Exception as exc:
                first = first or exc
        if first is not None:
            raise first

    def add_readiness_route(self, path: str = "/ready", *, name: str = "readiness", include_in_schema: bool = False, timeout: float = 2.0, extra_checks: Optional[dict[str, Callable[[], Any]]] = None):
        """A route that answers 200 when every database (and each extra check) is up, and 503 when one is not.

        A check is down when it returns ``False``, or a dict with ``"ok": False`` or ``"status": "DOWN"``,
        raises, or takes longer than ``timeout`` seconds. Plain functions run in a thread of their own.
        """
        from .actuator import _HealthChecks

        checks = dict(extra_checks or {})
        runner = _HealthChecks()

        async def _ready():
            results: dict[str, Any] = {"databases": await self.check_databases(timeout=timeout)}
            ok = all(r["ok"] for r in results["databases"].values())
            if checks:
                results["checks"] = {}
                for check_name, (passed, _value) in (await runner.run(checks, timeout)).items():
                    results["checks"][check_name] = {"ok": passed}
                    ok = ok and passed
            results["status"] = "ok" if ok else "unavailable"
            return JSONResponse(results, status=200 if ok else 503, headers=[(b"cache-control", b"no-store")], encoders={})

        # A readiness probe answers load balancers, so it is open; it shows only up or down.
        _mark_gate(_ready, "public")
        self.get(path, name=name, include_in_schema=include_in_schema, tags=["ops"])(_ready)

    def state_dependency(self, name: str, *, default: Any = _STATE_MISSING, required: bool = True):
        async def _dep(req: Request):
            marker = object()
            value = req.app.state.get(name, marker)
            if value is marker:
                if default is not _STATE_MISSING:
                    return default
                if required:
                    raise HTTPError(500, "Missing app state", {"name": name})
                return None
            return value

        return Depends(_dep)

    def dependency_graph(self, handler: Callable[..., Any]):
        return build_dependency_graph(handler)

    def dependency_graph_for_route(self, method: str, path: str):
        m = str(method).upper()
        for route in self._routes:
            if route.method == m and route.path == path:
                own = [s.dep for s in route.param_specs if s.kind == "dep" and s.dep is not None and s.name not in route.sig.parameters]
                return build_dependency_graph(route.handler, dependencies=own)
        raise KeyError(f"Route not found: {method} {path}")

    def format_dependency_graph(self, handler: Callable[..., Any]):
        return format_dependency_graph(build_dependency_graph(handler))

    def use_extension(self, extension: Any, *, name: Optional[str] = None):
        resolved_name = name or getattr(extension, "name", None) or getattr(extension, "__name__", None) or f"ext_{len(self._extensions)+1}"
        setup_extension(extension, self)
        self._extensions[str(resolved_name)] = extension
        return extension

    def get_extension(self, name: str):
        return self._extensions.get(name)

    def register_auth_provider(self, name: str, provider: Any):
        self._auth_providers[name] = provider
        return provider

    def get_auth_provider(self, name: str):
        return self._auth_providers.get(name)

    def register_telemetry_exporter(self, name: str, exporter: Any):
        self._telemetry_exporters[name] = exporter
        return exporter

    def get_telemetry_exporter(self, name: str):
        return self._telemetry_exporters.get(name)

    def register_cache_backend(self, name: str, backend: Any):
        self._cache_backends[name] = backend
        return backend

    def get_cache_backend(self, name: str):
        return self._cache_backends.get(name)

    async def _run_event_handlers(self, handlers: list[Callable[..., Any]]):
        for fn in handlers:
            await call_callable(fn)

    async def _enter_lifespan(self):
        if self._lifespan is None:
            return
        ctx = self._lifespan(self)
        if hasattr(ctx, "__aenter__"):
            value = await ctx.__aenter__()

            async def _exit():
                await ctx.__aexit__(None, None, None)
        elif hasattr(ctx, "__enter__"):
            value = ctx.__enter__()

            async def _exit():
                ctx.__exit__(None, None, None)
        elif inspect.isasyncgen(ctx):
            value = await anext(ctx)

            async def _exit():
                try:
                    await anext(ctx)
                except StopAsyncIteration:
                    return
                raise RuntimeError("lifespan generator must yield only once")
        elif inspect.isgenerator(ctx):
            value = next(ctx)

            async def _exit():
                try:
                    next(ctx)
                except StopIteration:
                    return
                raise RuntimeError("lifespan generator must yield only once")
        else:
            raise TypeError("lifespan must return an async context manager (use @asynccontextmanager), or be a generator that yields once")
        self._lifespan_exit = _exit
        if value is not None:
            if not isinstance(value, Mapping):
                await self._exit_lifespan()
                raise TypeError("lifespan may yield a dict of state values, or nothing")
            for key, item in value.items():
                setattr(self.state, str(key), item)
                self._lifespan_state_keys.append(str(key))

    async def _exit_lifespan(self):
        exit_fn, self._lifespan_exit = self._lifespan_exit, None
        try:
            if exit_fn is not None:
                await exit_fn()
        finally:
            for key in self._lifespan_state_keys:
                try:
                    delattr(self.state, key)
                except Exception:
                    pass
            self._lifespan_state_keys = []

    async def _startup_mounts(self):
        self._started_mounts = []
        for handle in self._mount_lifespan_order:
            await handle.startup()
            if handle.supported:
                self._started_mounts.append(handle)

    async def _shutdown_mounts(self):
        first_exc: Exception | None = None
        for handle in reversed(self._started_mounts):
            try:
                await handle.shutdown()
            except Exception as exc:
                if first_exc is None:
                    first_exc = exc
        self._started_mounts = []
        if first_exc is not None:
            raise first_exc

    async def _run_startup(self):
        """State resources, then ``lifespan=``, then ``on_event("startup")`` handlers, then mounted apps, then job workers and broker consumers."""
        self._startup_began_at = time.time()
        self._startup_steps = []
        self._ready_at = None

        async def timed(step: str, fn: Callable[[], Awaitable[Any]]):
            began = time.perf_counter()
            try:
                await fn()
            finally:
                self._startup_steps.append({"step": step, "seconds": round(time.perf_counter() - began, 6)})

        await timed("settings", self._bind_all_settings)
        if self._redact_secrets:
            install_log_redaction()  # handlers the server set up after the app was built
        if not self._security_checked:
            if self.production:
                await timed("security", self._security_startup)
            else:
                self._security_checked = True
        await timed("state_resources", self._startup_state_resources)
        try:
            if self._migrations is not None and self._migrate_at_startup:
                await timed("migrations", self._run_startup_migrations)
            await timed("lifespan", self._enter_lifespan)
            handlers_ran = False
            try:
                await timed("startup_handlers", lambda: self._run_event_handlers(self._startup_handlers))
                handlers_ran = True
                await timed("mounts", self._startup_mounts)
                await timed("job_workers", self._start_job_workers)
                if self._after_startup and self._run_after_startup:
                    await timed("after_startup", self._run_after_startup_hooks)
                self._ready_at = time.time()
                self._readiness = "ACCEPTING_TRAFFIC"
                self._show_banner()
            except BaseException:
                await self._cancel_after_startup_tasks()
                try:
                    await self._stop_job_workers()
                except Exception:
                    pass
                try:
                    await self._shutdown_mounts()
                finally:
                    try:
                        if handlers_ran:
                            for fn in self._shutdown_handlers:
                                try:
                                    await call_callable(fn)
                                except Exception:
                                    pass  # the error that stopped the startup is the one to show
                    finally:
                        await self._exit_lifespan()
                raise
        except BaseException:
            try:
                await self._shutdown_state_resources()
            except Exception:
                pass
            raise

    async def _run_shutdown(self):
        """The reverse of startup. Every step runs; the first error is raised at the end."""
        primary_exc: Exception | None = None
        for step in (self._cancel_after_startup_tasks, self._stop_job_workers, self._drain_events, self._shutdown_mounts, lambda: self._run_event_handlers(self._shutdown_handlers), self._exit_lifespan, self._shutdown_state_resources):
            try:
                await step()
            except Exception as exc:
                if primary_exc is None:
                    primary_exc = exc
        if primary_exc is not None:
            raise primary_exc

    async def _run_after_startup_hooks(self) -> None:
        for fn, background in list(self._after_startup):
            if background:
                task = asyncio.ensure_future(self._background_after_startup(fn))
                self._after_startup_tasks.append(task)
            else:
                await self._invoke_resource_factory(fn)

    async def _background_after_startup(self, fn: Callable[..., Any]) -> None:
        try:
            await self._invoke_resource_factory(fn)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log_event("app.after_startup_failed", level=40, hook=getattr(fn, "__qualname__", repr(fn)), error_kind=type(exc).__name__, error_message=str(exc)[:200])

    async def _cancel_after_startup_tasks(self) -> None:
        tasks, self._after_startup_tasks = self._after_startup_tasks, []
        for task in tasks:
            if not task.done():
                task.cancel()
        for task in tasks:
            try:
                await task
            except BaseException:
                pass

    def _show_banner(self) -> None:
        from .banner import render_banner, should_show_banner

        if self._banner_shown or not should_show_banner(self):
            return
        self._banner_shown = True
        text = render_banner(self)
        if text:
            try:
                sys.stderr.write(text if text.endswith("\n") else text + "\n")
                sys.stderr.flush()
            except Exception:
                pass

    async def _drain_events(self) -> None:
        if not await self._event_bus.drain(timeout=max(0.0, self._shutdown_drain_timeout)):
            log_event("event.drain_timeout", level=30, pending=self._event_bus.pending)

    async def _invoke_resource_factory(self, fn: Callable[..., Any]):
        try:
            takes_app = len(signature(fn).parameters) > 0
        except (TypeError, ValueError):  # a builtin that can't be looked at
            takes_app = True
        return await (call_callable(fn, self) if takes_app else call_callable(fn))

    async def _invoke_resource_cleanup(self, fn: Callable[..., Any], value: Any):
        try:
            sig = signature(fn)
            sig.bind(value, self)
            # ``Pool.close(self, timeout=5.0)`` has an option there, which isn't a place for the app.
            second = list(sig.parameters.values())[1:2]
            takes_app = any(p.default is p.empty or (p.default is None and "timeout" not in p.name) for p in second)
        except (TypeError, ValueError):
            takes_app = False
        return await (call_callable(fn, value, self) if takes_app else call_callable(fn, value))

    async def _startup_state_resources(self):
        self._state_resource_values = []
        try:
            for res in self._state_resources:
                value = await self._invoke_resource_factory(res.factory)
                setattr(self.state, res.name, value)
                self._state_resource_values.append((res, value))
        except Exception:
            await self._shutdown_state_resources()
            raise

    async def _shutdown_state_resources(self):
        first_exc: Exception | None = None
        for res, value in reversed(self._state_resource_values):
            try:
                if res.cleanup is not None:
                    await self._invoke_resource_cleanup(res.cleanup, value)
            except Exception as exc:  # pragma: no cover - best effort cleanup
                if first_exc is None:
                    first_exc = exc
            try:
                delattr(self.state, res.name)
            except Exception:
                pass
        self._state_resource_values = []
        if first_exc is not None:
            raise first_exc

    def _retry_guidance(self, req: Request, exc: HTTPError) -> Optional[list[Any]]:
        """The error's own ``retry_guidance``, else the hints worked out for it when they are on."""
        given = getattr(exc, "retry_guidance", None)
        if given is not None or not self.self_healing_errors:
            return given or None
        if req.scope.get("cheema.reply_refused"):  # the handler's answer was wrong, not the request
            return None
        if isinstance(exc.detail, dict) and "retry_guidance" in exc.detail:  # the app wrote its own
            return None
        try:
            # The route that ran. The path isn't matched again: an agent's tool call is pinned to one.
            found = guidance.build(req._route, exc, self, req.headers)
        except Exception:  # a hint must never turn a 4xx into a 500
            error_logger.warning("Could not work out retry guidance for %s %s", req.method, req.path, exc_info=True)
            return None
        if found:
            log_event("errors.retry_guidance", level=10, status=exc.status, hints=len(found))
        return found or None

    async def _handle_exception(self, req: Request, exc: Exception) -> Response:
        hints = None
        if isinstance(exc, HTTPError):
            hints = self._retry_guidance(req, exc)
            if hints:
                req.scope["cheema.retry_guidance"] = hints  # for a custom exception handler
            # exception_handler(404): a handler for one status code.
            by_status = self._exception_handlers.get(exc.status)
            if by_status is not None:
                value = await call_callable(by_status, req, exc)
                return self._to_response(value, req=req, status_code_override=exc.status)
        for exc_type in type(exc).mro():
            fn = self._exception_handlers.get(exc_type)
            if fn is None:
                continue
            value = await call_callable(fn, req, exc)
            return self._to_response(value, req=req)
        if isinstance(exc, HTTPError):
            return self._http_error_reply(req, exc, hints)
        status, message = 500, "Internal Server Error"
        if isinstance(exc, TimeoutError):
            status, message = 408, "Request Timeout"
        if status == 500 or not req.scope.get("cheema.timed_out"):  # the app's own timeout is an error too
            self._log_unhandled(req, exc)
        by_status = self._exception_handlers.get(status)
        if by_status is not None:
            value = await call_callable(by_status, req, exc)
            return self._to_response(value, req=req, status_code_override=status)
        return self._error_response(status, message, req.path)

    def _http_error_reply(self, req: Request, exc: HTTPError, hints: Optional[list[Any]] = None) -> Response:
        if hints is None:
            hints = self._retry_guidance(req, exc)
        extra = error_headers(exc)
        message, detail = exc.message, exc.detail
        if self._redact_secrets:
            from .llm import redact_value

            message, detail = redact_value(message), redact_value(detail)
            hints = redact_value(hints) if hints else None
        if self._problem_details:
            payload = problem_from_error(exc.status, message, detail, instance=req.path, problem_type=getattr(exc, "problem_type", None))
            if hints:
                payload["retry_guidance"] = hints
            return ProblemDetailsResponse.from_payload(payload, headers=extra, encoders=self._json_encoders)
        body = {"error":message,"detail":detail}
        if hints:
            if detail is None or isinstance(detail, dict):
                body["detail"] = {**(detail or {}), "retry_guidance": hints}
            else:
                body["retry_guidance"] = hints
        return JSONResponse(body, status=exc.status, headers=extra, encoders=self._json_encoders)

    def _log_unhandled(self, req: Request | WebSocket, exc: BaseException) -> None:
        if error_logger.isEnabledFor(40):
            method = req.scope.get("method") or "WS"
            error_logger.error("Unhandled %s in %s %s", type(exc).__name__, method, one_line(req.path), exc_info=(type(exc), exc, exc.__traceback__), extra={"route": req.scope.get("cheema.route")})
            if req.scope.get("cheema.show_error") and not _reaches_a_handler(error_logger):
                # Nobody would see what is wrong with an ``auth=`` gate or an exception handler.
                text = "".join(traceback.format_exception(exc))
                with suppress(Exception):  # a closed or missing stderr
                    sys.stderr.write(_redact_text(text) if self._redact_secrets else text)

    async def _error_reply(self, req: Request, exc: Exception) -> Response:
        """The reply to an error, also when the exception handler for it never ends: it would keep
        its request slot, and enough such errors would take them all."""
        limit = self.request_timeout
        clock = asyncio.timeout(max(limit, _ERROR_HANDLER_TIMEOUT) if limit is not None and limit > 0 else None)
        try:
            async with clock:
                return await self._handled_error(req, exc)
        except TimeoutError as raised:
            if not clock.expired():
                raise
            self._log_unhandled(req, raised)
            return self._error_response(500, "Internal Server Error", req.path)

    async def _handled_error(self, req: Request, exc: Exception) -> Response:
        """The reply to an error. One that an exception handler raises itself is answered too."""
        try:
            return await self._handle_exception(req, exc)
        except Exception as raised:
            error = raised
        try:
            if isinstance(error, HTTPError):
                if isinstance(exc, HTTPError):  # its handler passed the error on, or chose another
                    return self._http_error_reply(req, error)
                return await self._handle_exception(req, error)
        except Exception as raised:
            error = raised
            if isinstance(error, HTTPError):
                return self._http_error_reply(req, error)
        req.scope["cheema.show_error"] = True
        self._log_unhandled(req, error)
        return self._error_response(500, "Internal Server Error", req.path)

    async def _refuse(self, req: Request, status: int, message: str) -> Response:
        """An error the app itself answers with, through ``exception_handler(status)`` when there is one."""
        if status in self._exception_handlers:
            return await self._handle_exception(req, HTTPError(status, message))
        return self._error_response(status, message, req.path)

    def _error_response(self, status: int, message: str, path: Optional[str] = None) -> Response:
        if self._problem_details:
            return ProblemDetailsResponse.from_payload(problem_from_error(status, message, instance=path), encoders=self._json_encoders)
        return JSONResponse({"error": message}, status=status, encoders=self._json_encoders)

    def _route_keys(self) -> set[tuple[str, str]]:
        # Routes are only ever appended, so the count says when the set is stale.
        if self._route_keys_size != len(self._routes):
            self._route_keys_cache = {(r.method, r.path) for r in self._routes}
            self._route_keys_size = len(self._routes)
        return self._route_keys_cache

    def _has_own_route(self, method: str, path: str, alt: Optional[str]) -> bool:
        """Whether the app declares a route here. The built-in docs pages don't count, so a
        static mount that covered them before 1.3.0 still does, and the schema stays unpublished."""
        for candidate in (path, alt):
            match = self.router.match(method, candidate) if candidate is not None else None
            if match is not None and not match.handler.internal:
                return True
        return False

    def _slash_redirect(self, req: Request, path: str) -> Response:
        location = quote(public_path(req.scope, path), safe=_PATH_SAFE)
        query = req.scope.get("query_string", b"")
        if query:
            location += "?" + query.decode("latin1")
        return Response(status=self.redirect_status_code, headers=[(b"location", location.encode("latin1")), (b"content-length", b"0")], body=b"")

    def _agent_match(self, scope) -> Optional[Match]:
        """The route an agent's tool call was made for. Its path isn't matched again: an argument
        such as ``export`` must not turn ``/users/{id}`` into ``/users/export``."""
        call = scope.get("cheema.mcp_call")  # set only by the app's own MCP endpoint
        pinned = call.get("route") if call else None
        if pinned is None:
            return None
        app, path, match = pinned
        # Only for the request as it was sent, not one a handler makes from a copy of the scope.
        if app is not self or scope.get("method") != match.handler.method or scope.get("path") not in (path, scope.get("root_path", "") + path):
            return None
        return match

    async def _handle(self, req:Request, receive, send)->Response:
        method = req.method
        agent_match = self._agent_match(req.scope)
        alt = _alternate_slash_path(req.path) if self.redirect_slashes and agent_match is None else None
        # A GET route also answers HEAD, unless HEAD has its own route.
        if method == "HEAD" and self.router.match("HEAD", req.path) is None and (alt is None or self.router.match("HEAD", alt) is None):
            method = "GET"
        reads, file_methods = True, []
        if self._static_mounts and agent_match is None:
            # Files win over routes; the fallback page and "no such file" don't.
            reads = req.method in ("GET", "HEAD")
            static = self._serve_static(req.path, req, misses=False)
            if static is None and reads and not self._has_own_route(method, req.path, alt):
                static = self._serve_static(req.path, req)
            if static is not None and not reads and self.method_not_allowed and isinstance(static[1], Response):
                static, file_methods = None, ["GET", "HEAD"]
            if static is not None:
                mount, static_res = static
                # The pattern, not the path: each path asked for would be a route of its own in metrics.
                req.scope["cheema.route"] = mount.prefix + "/{path}"
                if isinstance(static_res, Response):
                    return static_res
                return await self._refuse(req, static_res, "Forbidden" if static_res == 403 else "Not Found")
        if self.redirect_slashes and req.path != "/":
            if alt:
                keys = self._route_keys()
                has_exact = (method, req.path) in keys
                has_alt = (method, alt) in keys
                if has_alt and not has_exact:
                    return self._slash_redirect(req, alt)
        m=agent_match or self.router.match(method, req.path)
        if m is None:
            if self.redirect_slashes:
                if alt:
                    target_exists = self.router.match(method, alt) is not None or (reads and self._serve_static(alt, req) is not None)
                    if target_exists:
                        return self._slash_redirect(req, alt)
            req.scope["cheema.route"] = "__unmatched__"
            if self.method_not_allowed:
                allowed = list(dict.fromkeys([*self.router.methods(req.path), *file_methods]))
                if allowed:
                    if "GET" in allowed and "HEAD" not in allowed:
                        allowed.append("HEAD")
                    error = HTTPError(405, "Method Not Allowed", headers={"allow": ", ".join(sorted(allowed))})
                    response = await self._handle_exception(req, error)
                    if not any(k.lower() == b"allow" for k, _ in response.headers or []):
                        response.headers = [*list(response.headers or []), (b"allow", ", ".join(sorted(allowed)).encode("latin1"))]
                    return response
            return await self._refuse(req, 404, "Not Found")
        req.path_params=m.params
        route=m.handler
        if route is not None and not route.path_param_names and req.path != route.path:
            req.scope["cheema.route"] = "__unmatched__"
            return await self._refuse(req, 404, "Not Found")
        req.scope["cheema.route"] = route.path if route is not None else req.path
        if self.self_healing_errors:
            req._route = route  # what a retry hint describes
        cache_state = None
        response_class: Optional[type] = None
        total = 0
        if method != req.method:
            req.scope["cheema.head_only"] = True
        max_body_bytes = self.max_body_bytes
        if route is not None:
            if route.max_body_bytes is not None:
                max_body_bytes = req.scope["cheema.max_body_bytes"] = route.max_body_bytes
            if route.max_file_size is not None:
                size = int(route.max_file_size)
                req.multipart_limits = {**(req.multipart_limits or {}), "max_file_size": size, "max_part_size": size}
                # A file that size has to fit in the body, with the multipart lines around it,
                # unless the route names its own body limit.
                if route.max_body_bytes is None and (self._request_header(req, b"content-type") or "").lower().startswith("multipart/form-data"):
                    max_body_bytes = req.scope["cheema.max_body_bytes"] = max(max_body_bytes, size + 64 * 1024)

        async def guarded_receive():
            nonlocal total
            scope = req.scope
            while True:
                watch = scope.get("cheema.client_watch")
                if watch is not None:  # a stream's watch is reading what the server has, and keeps the body for us
                    event = await watch.receive()
                else:
                    scope["cheema.reading"] = True  # no watch may start now: it would take what we wait for
                    try:
                        event = await receive()
                    finally:
                        scope["cheema.reading"] = False
                if event.get("type")=="http.request":
                    b = event.get("body", b"")
                    total += len(b)
                    if total > max_body_bytes:
                        self._warn_upload_limit(req, max_body_bytes)
                        raise HTTPError(413,"Payload Too Large",{"max_body_bytes":max_body_bytes})
                return event

        # Dependencies that need the raw body (such as verify_webhook) read it through this.
        req.scope["cheema.receive"] = guarded_receive
        if route is None:
            res = await call_callable(m.handler, req)
        else:
            dep_cache={}
            kwargs, cleanups=await resolve_dependencies(route.param_specs, req=req, receive=guarded_receive, path_param_names=route.path_param_names, validate_body_fn=route.validate_body_fn, body_param_name=route.request_body_param_name, body_param_names=route.request_body_param_names, dep_cache=dep_cache, dependency_overrides=self.dependency_overrides)
            cache_hit = None
            try:
                if route.cache is not None:
                    # Dependencies (auth checks, parameter validation) have run; only the handler is skipped.
                    cache_hit, cache_state = await self._route_cache_lookup(route.cache, req)
                    if cache_hit is not None:
                        # Headers, cookies and background tasks of dependencies still apply to a cached answer.
                        hit_sub = req.scope.get("cheema.response")
                        if hit_sub is not None and hit_sub.headers:
                            cache_hit.headers = [*list(cache_hit.headers or []), *list(hit_sub.headers)]
                        cache_hit.background = req.scope.get("cheema.background")
                        return cache_hit
                call_kwargs = {k: v for k, v in kwargs.items() if k in route.sig.parameters}
                if cache_state is not None:
                    sub_response = req.scope.get("cheema.response")
                    before_handler = list(sub_response.headers or []) if sub_response is not None else []
                    private_before = _private_state(req.scope)
                if route.handler is route.async_handler:  # unless the handler was swapped since
                    res = await route.handler(**call_kwargs)
                else:
                    res = await call_callable(route.handler, **call_kwargs)
                if cache_state is not None:
                    sub_response = req.scope.get("cheema.response")
                    if sub_response is not None:
                        # What the handler itself put on ``response``: stored with the reply.
                        added = list(sub_response.headers or [])
                        for pair in before_handler:
                            if pair in added:
                                added.remove(pair)
                        req.scope["cheema.handler_headers"] = added
                    if _private_state(req.scope) != private_before:
                        # Its session cookie or background tasks belong to this one request.
                        cache_state = None
                returned = res
                response_class = route.response_class
                if route.app_response_class:
                    response_class = _default_class_for(response_class, res)
                # A dependency that is finishing can see what is sent, such as a stream still to be read.
                req.scope["cheema.handler_result"] = res
                if route.validate_response_fn is not None:
                    if not isinstance(res, Response):
                        try:
                            res=route.validate_response_fn(res)
                        except HTTPError:
                            req.scope["cheema.reply_refused"] = True
                            raise
                    elif not route.response_model_derived:
                        raise HTTPError(500,"response_model cannot be used with raw Response objects")
                elif route.response_filter_fn is not None:
                    res = _filter_response(route.response_filter_fn, res, response_class)
                if route.reply_trim is not None and not isinstance(res, Response):
                    res = _trim_result(returned, res, route.reply_trim, response_class)
                if res is not returned and route.validate_response_fn is None:
                    res = _same_envelope(returned, res, response_class)
            except BaseException as exc:
                # Without dependency_cleanup, generator dependencies are closed, not thrown into;
                # this lets them see the error.
                req.scope["cheema.handler_error"] = exc
                if self.dependency_cleanup:
                    pending, cleanups = cleanups, []
                    await run_cleanups(pending, exc)
                raise
            finally:
                if not self.dependency_cleanup:
                    if cleanups:
                        pending, cleanups = cleanups, []
                        await close_dependencies(pending, req.scope.get("cheema.handler_error"))
                elif cache_hit is not None:
                    await run_cleanups(cleanups)
        try:
            resp = self._finish_response(req, route, res, response_class)
            if cache_state is not None:
                resp = await self._route_cache_store(route.cache, req, resp, cache_state)
        except BaseException as exc:
            await run_cleanups(cleanups, exc)
            raise
        tasks = req.scope.get("cheema.background")
        if tasks is not None and tasks.tasks:
            resp.background = _chain_background(resp.background, tasks)
        if cleanups:  # only left when dependency_cleanup is on
            if type(resp).send is Response.send:
                await run_cleanups(cleanups)
            else:  # a streamed body may still be reading from a dependency
                req.scope["cheema.deferred_cleanups"] = cleanups
        return resp

    def _finish_response(self, req: Request, route: Optional[Route], res: Any, response_class: Optional[type] = None) -> Response:
        resp = self._to_response(res, req=req, status_code_override=route.status_code if route is not None else None, response_class_override=response_class)
        if route is not None and route.response_headers:
            resp.headers = [*list(resp.headers or []), *route.response_headers]
        sub = req.scope.get("cheema.response")
        if sub is not None:
            # A handler or dependency declared `response: Response` to set headers, cookies or the status.
            if sub.status is not None and not isinstance(res, Response):
                resp.status = int(sub.status)
            if sub.headers:
                resp.headers = [*list(resp.headers or []), *list(sub.headers)]
        if resp.status in (204, 304) and (res is None or resp.body or type(resp).send is not Response.send):
            # These statuses have no body: sending one is a protocol error that the server refuses.
            headers = [(k, v) for k, v in resp.headers or [] if k.lower() not in (b"content-type", b"content-length")]
            return Response(status=resp.status, headers=headers, body=b"", background=resp.background)
        return resp

    def _warn_upload_limit(self, req: Request, limit: int) -> None:
        """Say why an upload that fits the multipart limits was refused."""
        if self._warned_upload_limit or not req.headers.get("content-type", "").startswith("multipart/"):
            return
        if limit < self._multipart_limits["max_file_size"]:
            self._warned_upload_limit = True
            error_logger.warning(
                "An upload was refused with 413: max_body_bytes (%d) is lower than multipart_max_file_size (%d). "
                "Raise max_body_bytes on Cheema(), or on the upload route.", limit, self._multipart_limits["max_file_size"],
            )

    # --- Per-route response caching -------------------------------------------------------

    @staticmethod
    def _request_header(req: Request, name: bytes) -> Optional[str]:
        for k, v in req.scope.get("headers") or []:
            if k.lower() == name:
                return v.decode("latin1")
        return None

    @staticmethod
    def _route_cache_base_key(rc: RouteCache, req: Request) -> str:
        if rc.key is not None:
            return "cheema:route:" + str(rc.key(req))
        query = req.scope.get("query_string", b"").decode("latin1")
        if query:
            # By name only: the order of a repeated parameter's values can matter to the handler.
            query = urlencode(sorted(parse_qsl(query, keep_blank_values=True), key=lambda pair: pair[0]))
        full_path = (req.scope.get("root_path", "") or "") + req.path
        # A "/" in the host would let it pass for the start of another host's path.
        hosts = [v.decode("latin1").lower() for k, v in req.scope.get("headers") or [] if k.lower() == b"host"]
        host = ",".join(h if _PLAIN_HOST.fullmatch(h) else quote(h, safe=":[]") for h in hosts)
        return f"cheema:route:{req.method}:{host}{full_path}?{query}"

    def _route_cache_vary_key(self, base: str, names: tuple[str, ...], req: Request) -> str:
        if not names:
            return base
        # Every copy of a repeated header, since the handler may read another one than we do.
        parts = []
        for name in names:
            wanted = name.encode("latin1")
            copies = [v.decode("latin1") for k, v in req.scope.get("headers") or [] if k.lower() == wanted]
            parts += [f"{name}={v if _PLAIN_VARY.fullmatch(v) else quote(v, safe='')}" for v in copies] or [name]
        return base + "|" + "&".join(parts)

    async def _route_cache_lookup(self, rc: RouteCache, req: Request):
        if req.method not in ("GET", "HEAD"):
            return None, None
        agent_call = req.scope.get("cheema.mcp_call") or {}
        if agent_call.get("borrowed_path"):  # the reply belongs to another address
            return None, None
        if rc.skip_authorized and (
            agent_call.get("signed_in")
            or self._request_header(req, b"authorization") is not None
            or self._request_header(req, b"cookie") is not None
            # An API key header too, unless ``vary`` already keeps one key's replies from another's.
            or any(self._request_header(req, h.encode("latin1")) is not None for h in api_key_headers() if h not in rc.vary)
        ):
            return None, None
        backend = rc.backend if rc.backend is not None else self.cache
        base = self._route_cache_base_key(rc, req)
        if agent_call and rc.key is not None:  # does the key come from a header that a tool call doesn't pass on?
            asked = Request({**req.scope, "headers": [*req.scope["headers"], *agent_call["left_out"].values()]})
            if self._route_cache_base_key(rc, asked) != base:
                return None, None
        names = await backend.get("cheema:vary:" + base)
        names = tuple(names) if names else rc.vary
        if agent_call and not agent_call["left_out"].keys().isdisjoint(names):
            return None, None
        entry = await backend.get(self._route_cache_vary_key(base, names, req))
        if entry is None:
            return None, (backend, base, backend._begin_load() if isinstance(backend, MemoryCache) else None)
        status, headers, body, etag = entry
        if etag is not None and 200 <= int(status) < 300 and etag_matches(self._request_header(req, b"if-none-match"), etag):
            kept = [(k, v) for k, v in headers if k.lower() in (b"etag", b"cache-control", b"vary", b"content-location", b"expires", b"last-modified")]
            return Response(status=304, headers=kept, body=b""), None
        return Response(status=status, headers=list(headers), body=body), None

    async def _route_cache_store(self, rc: RouteCache, req: Request, resp: Response, state):
        backend, base, load = state
        if type(resp).send is not Response.send or resp.background is not None:
            return resp
        if int(resp.status) not in rc.statuses:
            return resp
        try:
            headers = [
                (k.encode("latin1") if isinstance(k, str) else bytes(k), v.encode("latin1") if isinstance(v, str) else bytes(v))
                for k, v in (resp.headers or [])
            ]
            # Headers that dependencies added are per request: keep them out of the stored entry,
            # since they are added again on each hit.
            sub = req.scope.get("cheema.response")
            dependency_headers = list((sub.headers or []) if sub is not None else [])
            for pair in req.scope.get("cheema.handler_headers") or []:
                if pair in dependency_headers:
                    dependency_headers.remove(pair)
            per_request = [
                (k.encode("latin1") if isinstance(k, str) else bytes(k), v.encode("latin1") if isinstance(v, str) else bytes(v))
                for k, v in dependency_headers
            ]
            # Privacy is judged on everything the reply carries, before any of it is set aside.
            all_headers = list(headers)
            for pair in per_request:
                if pair in headers:
                    headers.remove(pair)
        except (TypeError, ValueError, UnicodeEncodeError):
            return resp
        csrf_token = req.scope.get("cheema.csrf_token")
        if csrf_token and (str(csrf_token).encode("utf-8", "replace") in bytes(resp.body) or any(str(csrf_token).encode("utf-8", "replace") in v for _k, v in all_headers)):
            return resp  # a form with this visitor's token is no use to the next one
        vary_names = list(rc.vary)
        sent_vary: set[str] = set()
        for k, v in all_headers:
            lk = k.lower()
            if lk == b"set-cookie":
                return resp
            if lk == b"cache-control":
                directives = v.decode("latin1").lower()
                if "no-store" in directives or "private" in directives:
                    return resp
            if lk == b"vary":
                for name in v.decode("latin1").split(","):
                    name = name.strip().lower()
                    if name == "*":
                        return resp
                    sent_vary.add(name)
                    if name and name not in vary_names:
                        vary_names.append(name)
        agent_call = req.scope.get("cheema.mcp_call")
        if agent_call and not agent_call["left_out"].keys().isdisjoint(vary_names):
            return resp
        missing_vary = [name for name in rc.vary if name not in sent_vary]
        if missing_vary:
            headers.append((b"vary", ", ".join(missing_vary).encode("latin1")))
        body = bytes(resp.body)
        etag = None
        if rc.etag:
            existing = [v for k, v in headers if k.lower() == b"etag"]
            if existing:
                etag = existing[-1].decode("latin1")
            else:
                etag = make_etag(body)
                headers.append((b"etag", etag.encode("latin1")))
        cache_control = rc.cache_control_value()
        if cache_control and not any(k.lower() == b"cache-control" for k, _ in headers):
            headers.append((b"cache-control", cache_control.encode("latin1")))
        names = tuple(vary_names)
        tags = rc.tags_for(req)
        entry_key = self._route_cache_vary_key(base, names, req)
        if load is None or not load.outdated(entry_key, tags):  # else it was cleared while the handler ran
            if names != rc.vary:
                await backend.set("cheema:vary:" + base, list(names), ttl=rc.ttl)
            await backend.set(entry_key, (int(resp.status), headers, body, etag), ttl=rc.ttl, tags=tags or None)
        resp.headers = [*headers, *per_request]
        if etag is not None and 200 <= int(resp.status) < 300 and etag_matches(self._request_header(req, b"if-none-match"), etag):
            kept = [(k, v) for k, v in headers if k.lower() in (b"etag", b"cache-control", b"vary", b"content-location", b"expires", b"last-modified")]
            return Response(status=304, headers=[*kept, *per_request], body=b"")
        return resp

    def _serve_static(self, path: str, req: Request, *, misses: bool = True) -> Optional[tuple[StaticMount, Response | int]]:
        """The static mount that answers ``path``, with the file or the status to refuse with."""
        for mount in self._static_mounts:
            prefix, root = mount.prefix, mount.root
            if path == prefix or path.startswith(prefix + "/"):
                rel = path[len(prefix):].lstrip("/")
                if "\x00" in rel:  # no file has such a name, and the file system raises on it
                    if not misses:
                        continue
                    return mount, 404
                target = os.path.realpath(os.path.join(root, rel))
                if not _within_root(target, root):
                    return mount, 403
                if not os.path.isfile(target):
                    if not misses:
                        continue
                    last_segment = rel.rsplit("/", 1)[-1]
                    if not mount.spa_fallback or "." in last_segment:
                        return mount, 404
                    target = os.path.realpath(os.path.join(root, mount.index_file))
                    if not _within_root(target, root) or not os.path.isfile(target):
                        return mount, 404
                fr = FileResponse(target)
                fr.prepare_for_request(req.headers, method=req.method)
                return mount, fr
        return None

    def _to_response(self, result:Any, req: Optional[Request]=None, status_code_override: Optional[int]=None, response_class_override: Optional[type]=None)->Response:
        if isinstance(result, Response):
            result = _own_response(result)
            if isinstance(result, FileResponse) and req is not None:
                result.prepare_for_request(req.headers, method=req.method)
            return result
        status = int(status_code_override) if status_code_override is not None else 200
        if response_class_override is None and not self.reject_unknown_results:
            # The common replies, ahead of the checks for the rarer ones.
            if isinstance(result, (dict, list)):
                return JSONResponse(result, status=status, encoders=self._json_encoders)
            if type(result) is str:
                return TextResponse(result, status=status)
        if self.reject_unknown_results:
            unknown = _unknown_value(result, self._json_encoders)
            if unknown is not None:
                raise TypeError(f"can't send a {type(unknown).__name__}: return a dict, list, model or Response")
        if is_pydantic_model_instance(result):
            result = dump_pydantic_model(result)
        if response_class_override is None:
            if isinstance(result, (bytes, bytearray, memoryview)):
                return Response(status=status, headers=[(b"content-type", b"application/octet-stream")], body=bytes(result))
            if inspect.isgenerator(result) or inspect.isasyncgen(result):
                return NDJSONResponse(_off_loop(result), status=status, encoders=self._json_encoders, batch_size=1)  # send each as it is made
        if response_class_override is not None:
            if response_class_override is JSONResponse:
                return JSONResponse(result, status=status, encoders=self._json_encoders)
            takes_encoders, own_status = _response_class_options(response_class_override)
            if status_code_override is None:
                status = own_status
            if takes_encoders and self._json_encoders:
                resp = response_class_override(result, status=status, encoders=self._json_encoders)
            else:
                resp = response_class_override(result, status=status)
            if isinstance(resp, CSVResponse):
                resp._own_encoders = None  # the app's, which CSV dates and numbers don't follow
            if isinstance(resp, FileResponse) and req is not None:
                resp.prepare_for_request(req.headers, method=req.method)
            return resp
        if isinstance(result, (dict,list,int,float,bool)) or result is None:
            return JSONResponse(result, status=status, encoders=self._json_encoders)
        if isinstance(result, str):
            return TextResponse(result, status=status)
        if is_table(result):
            return self._table_to_response(result, req, status)
        return JSONResponse({"ok":True,"result":result}, status=status, encoders=self._json_encoders)

    def _table_to_response(self, table: Any, req: Optional[Request], status: int) -> Response:
        """Stream a DataFrame, Arrow table, DuckDB relation or cursor in the format the
        ``Accept`` header asks for (JSON, CSV or NDJSON), JSON when it names none of them."""
        fmt = pick_format(req, query_param=None) or "json"
        resp = table_response(req, table, format=fmt, status=status, encoders=self._json_encoders)
        if isinstance(resp, CSVResponse):
            resp._own_encoders = None  # the app's, which CSV dates and numbers don't follow
        return resp

    async def __call__(self, scope, receive, send):
        if self._unsettled:
            self._settle_routes()
        scope["cheema.problem_details"] = self._problem_details
        if not self._security_checked and scope.get("type") in ("http", "websocket"):
            if self.production:
                # The server skipped the lifespan startup (or it never ran): check before serving.
                try:
                    await self._security_startup()
                except InsecureSettingsError as exc:
                    self._security_refusal = exc
                    # Logging may not be set up, and nothing else would show why every request fails.
                    error_logger.error("%s (answering 503 to every request)", exc)
                    try:
                        sys.stderr.write(f"cheema: {exc}\ncheema: answering 503 to every request until this is fixed\n")
                        sys.stderr.flush()
                    except Exception:  # pragma: no cover - a closed stderr
                        pass
            else:
                self._security_checked = True
        if scope.get("type") not in ("http", "websocket"):
            await self._asgi_app(scope, receive, send)
            return
        if self._security_refusal is not None:
            await self._send_refusal(scope, send)
            return
        if scope.get("root_path"):
            scope = self._without_root_path(scope)
        nested = "cheema.mcp_call" in scope
        principal = _principal.get()
        if not nested and "cheema.entered" not in scope:
            # Servers can start a request in the context of the one before it on the connection.
            scope["cheema.entered"] = True
            if principal is not None:
                _principal.set(None)
        encoders, outer_encoders = self._json_encoders or None, APP_ENCODERS.get()
        if encoders is not outer_encoders:
            APP_ENCODERS.set(encoders)
        # Set for this app alone: a mounted or nested app without the option keeps its own behaviour.
        outer_checks, outer_text = _CHECK_ANNOTATED.get(), _TEXT_BODY.get()
        if self.validate_annotated or outer_checks:
            _CHECK_ANNOTATED.set(self.validate_annotated)
            _TEXT_BODY.set(False)  # an earlier request on the connection may have sent a form
        try:
            await self._asgi_app(scope, receive, send)
        finally:
            if self.validate_annotated or outer_checks:
                _CHECK_ANNOTATED.set(outer_checks)
                _TEXT_BODY.set(outer_text)
            if encoders is not outer_encoders:
                APP_ENCODERS.set(outer_encoders)
            if nested and principal is not None:  # with none, the audit log names the user of the tool call
                _principal.set(principal)

    def _without_root_path(self, scope):
        """The scope with ``root_path`` taken off the front of ``path``, where ASGI servers and
        Starlette-based apps put it. Everything in the app works on the path that is left."""
        root = str(scope["root_path"])
        if scope.get(PATH_ROOT) == root or "cheema.mcp_call" in scope:
            return scope  # taken off already
        path = scope.get("path", "")
        bare = root.rstrip("/")
        if root != bare and path.startswith(root + "/"):  # the server put "/api/" in front of "/items"
            head = root
        elif bare and (path == bare or path.startswith(bare + "/")):
            head = bare
        else:
            return scope  # an older server, or a test, that leaves it out
        rest = path[len(head):] or "/"
        # A route that spells the root path out is matched as sent, and only so: a second address,
        # "/api/api/x", would be one that the proxy's own rules for "/api/x" don't cover.
        if bare and (self._spells_out(bare, path, scope) or self._spells_out(bare, rest, scope)):
            return scope
        out = dict(scope)
        out["path"] = rest
        out["root_path"] = out[PATH_ROOT] = out[SENT_ROOT] = bare
        raw = scope.get("raw_path")
        if raw is not None:
            raw_head = quote(head, safe=_PATH_SAFE + "%").encode("ascii")
            cut = raw.startswith(raw_head + b"/") or raw == raw_head
            out["raw_path"] = (raw[len(raw_head):] or b"/") if cut else quote(rest, safe=_PATH_SAFE).encode("ascii")
        return out

    def _spells_out(self, root: str, path: str, scope: dict) -> bool:
        """Whether something added to this app has ``root`` written in its own path and answers ``path``.

        Apps did that when the root path wasn't taken off for them, and they must keep working.
        """
        def under(prefix: str) -> bool:
            return prefix == root or prefix.startswith(root + "/")

        known = self._root_routes.get(root)
        if known is None or known[0] != len(self._routes):
            router = Router()
            for r in self._routes:
                if under(r.path):
                    router.add(r.method, r.path, r)
            if len(self._root_routes) >= 16:
                self._root_routes.clear()
            known = self._root_routes[root] = (len(self._routes), router)
        if known[1]._trees:
            for candidate in (path, _alternate_slash_path(path) if self.redirect_slashes else None):
                if candidate is not None and any(known[1].match(method, candidate) for method in known[1]._trees):
                    return True
        prefixes = [m.prefix for m in self._static_mounts] + [prefix for prefix, _ in self._subapps]
        if any(under(p) and (path == p or path.startswith(p + "/")) for p in prefixes):
            return True
        if any(getattr(mw, "endpoint", None) == path for mw in self.middleware._asgi_mws):  # such as the metrics page
            return True
        host = _scope_host(scope) if self._host_mounts else ""
        inner = [app for pattern, app in self._host_mounts if _host_matches(pattern, host)]
        inner += [app for prefix, app in self._subapps if not prefix]
        return any(app is not self and isinstance(app, Cheema) and app._spells_out(root, path, scope) for app in inner)

    async def _security_startup(self) -> None:
        self._security_checked = True
        apply_production_defaults(self)

    async def _send_refusal(self, scope, send) -> None:
        if scope.get("type") == "websocket":
            await send({"type": "websocket.close", "code": 1011})
            return
        body = b'{"detail":"Service Unavailable"}'
        await send({"type": "http.response.start", "status": 503, "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})

    @property
    def production(self) -> bool:
        """Whether production mode is on: ``Cheema(production=...)``, else ``CHEEMA_ENV`` or a ``prod`` profile."""
        return is_production(self)

    def security_report(self, policy: Optional[SecurityPolicy] = None) -> list[SecurityFinding]:
        """What production mode would refuse (``level="error"``) or warn about for this app, whatever mode it runs in."""
        if self._unsettled:
            self._settle_routes()
        return security_findings(self, policy or self._security_policy)

    async def _drain_inflight_requests(self):
        if self._inflight_http <= 0:
            return
        timeout_seconds = max(0.0, self._shutdown_drain_timeout)
        if timeout_seconds == 0:
            return
        try:
            await asyncio.wait_for(self._drain_event.wait(), timeout=timeout_seconds)
        except TimeoutError:
            return

    async def _dispatch_asgi(self, scope, receive, send):
        scope["app"] = self
        scope_type = scope.get("type")
        if scope_type == "lifespan":
            while True:
                msg = await receive()
                msg_type = msg.get("type")
                if msg_type == "lifespan.startup":
                    try:
                        await self._run_startup()
                        log_event("app.startup", title=self._title, version=self._version)
                        await send({"type": "lifespan.startup.complete"})
                    except Exception as exc:
                        log_event("app.startup_failed", level=40, title=self._title, error_kind=type(exc).__name__, error_message=str(exc))
                        await send({"type": "lifespan.startup.failed", "message": str(exc)})
                        return  # the server stops after a failed startup; no shutdown follows
                elif msg_type == "lifespan.shutdown":
                    self._readiness = "REFUSING_TRAFFIC"
                    try:
                        await self._drain_inflight_requests()
                        await self._run_shutdown()
                        log_event("app.shutdown", title=self._title, version=self._version)
                        await send({"type": "lifespan.shutdown.complete"})
                    except Exception as exc:
                        await send({"type": "lifespan.shutdown.failed", "message": str(exc)})
                    return
            return
        mounted = self._select_mounted_app(scope)
        if mounted is not None and self._agent_match(scope) is None:
            app, child_scope, mount_key = mounted
            # What logs and metrics show as the route: the mounted app's own one where it gives it.
            prefix = mount_key[1] if mount_key[0] == "path" else ""
            scope["cheema.route"] = prefix + "/{path}"
            gate = self._mount_auth.get(mount_key)
            if gate is not None:
                allowed, result = await self._check_mount_auth(gate, scope, receive, send)
                if not allowed:
                    return
                child_scope["cheema.mount_auth"] = result
            try:
                await app(child_scope, receive, send)
            finally:
                route = child_scope.get("cheema.route") if isinstance(app, Cheema) else None
                if route is not None:
                    scope["cheema.route"] = route if route == "__unmatched__" else prefix + route
            return
        if scope_type=="websocket":
            await self._handle_websocket(scope, receive, send)
            return
        if scope_type!="http":
            return
        req=Request(scope, multipart_limits=self._multipart_limits)
        self._inflight_http += 1
        self._drain_event.clear()
        try:
            # A tool call from the MCP endpoint already holds a slot; taking a second could stall it.
            slot = None if "cheema.mcp_call" in scope else _Slot(self._sem)
            if slot is not None:
                await self._sem.acquire()
            try:
                failed: Optional[BaseException] = None
                clock = None
                try:
                    try:
                        limit = self.request_timeout
                        if self._path_timeouts:
                            longer = self._path_timeouts.get(scope.get("path", ""))
                            if longer is not None and limit is not None and limit > 0:  # 0 or None: no limit at all
                                limit = max(limit, longer)
                        agent_call = scope.get("cheema.mcp_call")  # set only by the app's own MCP endpoint
                        if agent_call and agent_call.get("timeout") and limit is not None and limit > 0:
                            limit = max(limit, agent_call["timeout"])
                        if limit is None or limit <= 0:
                            resp=await self._http_handler(req, receive, send)
                        else:
                            async with asyncio.timeout(limit) as clock:  # without the cost of a wrapping context manager
                                resp=await self._http_handler(req, receive, send)
                    except Exception as exc:
                        if clock is not None and clock.expired():
                            scope["cheema.timed_out"] = True
                        resp=await self._error_reply(req, exc)
                    except BaseException:
                        # An agent's tool call stopped to ask its user something; the MCP endpoint
                        # reads the question and ignores this reply.
                        call = scope.get("cheema.mcp_call")
                        state = call.get("state") if isinstance(call, dict) else None
                        if state is None or not state.stopped:
                            raise
                        resp = Response(status=409, headers=[(b"content-length", b"0")], body=b"")
                    if scope.get("cheema.head_only") or (isinstance(resp, FileResponse) and req.method == "HEAD"):
                        resp = _head_only(resp)
                    if isinstance(resp, StreamingResponse):
                        await self._send_stream(resp, req, receive, send, slot)
                    elif type(resp) is FileResponse and resp.file_size > _BIG_FILE:
                        # Nobody gets the rest once the client has left, and reading it takes time from others.
                        await self._send_abandonable(resp, req, receive, send, slot, at_once=True)
                    else:
                        await resp.send(send)
                except BaseException as exc:
                    failed = exc
                    raise
                finally:
                    deferred = scope.pop("cheema.deferred_cleanups", None)
                    if deferred:
                        await run_cleanups(deferred, failed)
                    # It holds on to the request, and so would keep its uploaded files on disk until the next garbage collection.
                    scope.pop("cheema.receive", None)
                    scope.pop("cheema.client_watch", None)
            finally:
                if slot is not None:
                    slot.release()
        finally:
            # Also for a request cancelled while it waits for a slot: shutdown must not wait for it.
            self._inflight_http -= 1
            if self._inflight_http <= 0:
                self._drain_event.set()

    async def _send_stream(self, resp: StreamingResponse, req: Request, receive, send, slot: Optional["_Slot"]) -> None:
        """Send a streaming reply, and see to it when its client leaves.

        It is stopped at once if the reply or the app says so, or if it holds something that others
        wait for. Else it may run on, but without its request slot and not for good: clients that
        open endless streams and leave would otherwise take every slot."""
        wanted = resp.stop_on_disconnect
        whole = type(resp).send is StreamingResponse.send  # not a subclass that sends its own way
        if wanted is None and whole:
            rows = getattr(getattr(resp, "_rows", None), "source", None)  # what a CSV or NDJSON reply reads
            if req.scope.get("cheema.reply_holds_connection") or any(holds_slot(s) for s in (resp.content, rows, req.scope.get("cheema.handler_result"))):
                wanted = True
        if wanted is None:
            wanted = self.stop_streams_on_disconnect
        runs_on = wanted is None or (wanted and not whole)
        # A quiet event stream sends only pings, so nothing else would ever end it once its client
        # has gone. It is also ended, quiet that long, once the server is told to stop.
        pings = 0.0
        if whole and resp.stop_on_disconnect is not False and isinstance(resp, EventSourceResponse) and hasattr(resp.content, "__aiter__"):
            pings = max(float(resp.ping_interval or 0), 0.0)
        if runs_on and not pings:
            await self._send_abandonable(resp, req, receive, send, slot)
        elif whole and (wanted or pings):
            watch = self._watch_client(req, receive)
            entry = object()
            try:
                await stream_until_disconnect(
                    resp, send, watch, quiet=0.0 if wanted else pings, linger=pings,
                    abandoned=(lambda stop: self._abandon(entry, resp, req, slot, stop)) if runs_on else None,
                )
            finally:
                self._not_abandoned(entry)
        else:
            await resp.send(send)

    def _watch_client(self, req: Request, receive) -> ClientWatch:
        watch = ClientWatch(req, receive, req.scope.get("cheema.max_body_bytes", self.max_body_bytes))
        req.scope["cheema.client_watch"] = watch
        req.scope["cheema.wait_for_disconnect"] = True  # for the test client, as a server behaves
        return watch

    async def _send_abandonable(self, resp: Response, req: Request, receive, send, slot: Optional["_Slot"], *, at_once: bool = False) -> None:
        """Send ``resp`` and watch its client, which the reply may outlive for a while unless ``at_once``."""
        loop = asyncio.get_running_loop()
        whole = isinstance(resp, StreamingResponse) and type(resp).send is StreamingResponse.send
        watch: Optional[ClientWatch] = None
        sent = cut = False

        async def last_seen(message):
            # What follows isn't the stream: a middleware's work after the last message, or the
            # background task that a subclass runs in send(). A server says "disconnect" then too.
            nonlocal sent
            if message.get("type") == "http.response.body" and not message.get("more_body"):
                sent = True
                self._not_abandoned(entry)
            await send(message)

        def stop() -> None:
            if not sent:
                clock.reschedule(loop.time())

        def left(task: "asyncio.Task[None]") -> None:
            if task.cancelled() or task.exception() is not None or sent:
                return
            # A middleware that hands on a body it has read may say "disconnect" straight after it,
            # with the client still there. A file isn't cut off for that.
            if at_once and watch is not None and watch.waited:
                stop()
            else:
                self._abandon(entry, resp, req, slot, stop)

        def look() -> None:
            nonlocal watch
            watch = self._watch_client(req, receive)
            watch.start().add_done_callback(left)

        entry = object()
        # Most streams have ended by then, and cost no more than this timer.
        timer = loop.call_later(_LOOK_AFTER, look)
        clock = asyncio.timeout(None)
        try:
            async with clock:
                if whole:
                    await cast(StreamingResponse, resp)._stream(send)
                else:
                    await resp.send(last_seen)
                sent = True
        except TimeoutError:
            if not clock.expired():
                raise
            cut = True
            await close_content(getattr(resp, "content", None))
        finally:
            timer.cancel()
            self._not_abandoned(entry)
            if watch is not None:
                await watch.stop()
        if whole or cut:
            await resp._run_background()

    def _abandon(self, entry: Any, resp: Any, req: Request, slot: Optional["_Slot"], stop: Callable[[], None]) -> None:
        """The client of ``resp`` has left: give its slot back, and let it run on for a while."""
        if slot is not None:
            slot.release()
        loop = asyncio.get_running_loop()
        self._abandoned[entry] = run = _Abandoned(loop, req.scope.get("cheema.route"), stop)
        resp._pace = _pace(self._abandoned, not hasattr(getattr(resp, "content", None), "__aiter__"))
        limit = self.abandoned_stream_timeout
        if limit is not None and limit > 0:
            if req.scope.get("cheema.reply_keeps_connection"):  # others may be waiting for it
                limit = min(limit, _KEEPS_CONNECTION)
            run.timer = loop.call_later(limit, self._stop_abandoned, entry, f"its client left {limit:g} seconds ago")
        if len(self._abandoned) > max(self._max_concurrency, _MIN_ABANDONED):
            self._stop_abandoned(next(iter(self._abandoned)), "too many streams run on without a client")

    def _stop_abandoned(self, entry: Any, why: str) -> None:
        run = self._not_abandoned(entry)
        if run is None:
            return
        if run.route not in self._warned_streams:
            self._warned_streams.add(run.route)
            log_event("stream.stopped", level=30, route=run.route, reason=why)
        with suppress(RuntimeError):  # its event loop, if not this one, is closed
            run.loop.call_soon_threadsafe(run.stop)

    def _not_abandoned(self, entry: Any) -> Optional[_Abandoned]:
        run = self._abandoned.pop(entry, None)
        if run is not None and run.timer is not None:
            run.timer.cancel()
        return run

    async def _final_handler(self, req:Request, receive, send)->Response:
        return await self._handle(req, receive, send)

    async def _handle_websocket(self, scope, receive, send):
        ws = WebSocket(scope, receive, send)
        m = self.router.match("WS", ws.path)
        if m is None:
            ws.scope["cheema.route"] = "__unmatched__"
            await ws.close(1000)
            return
        ws.path_params = m.params
        route = m.handler
        ws.scope["cheema.route"] = route.path if route is not None else ws.path
        if route is None:
            await call_callable(m.handler, ws)
            if not ws.closed:
                await ws.close(1000)
            return
        dep_cache = {}
        try:
            kwargs, cleanups = await resolve_dependencies(route.param_specs, req=ws, receive=receive, path_param_names=route.path_param_names, validate_body_fn=None, body_param_name=None, body_param_names=None, dep_cache=dep_cache, dependency_overrides=self.dependency_overrides)
        except HTTPError as exc:  # refused before the handshake, as when the handler raises it
            ws.scope["cheema.handler_error"] = exc
            await ws.close(1008)
            return
        finished = False
        try:
            call_kwargs = {k: v for k, v in kwargs.items() if k in route.sig.parameters}
            await call_callable(route.handler, **call_kwargs)
            finished = True
        except HTTPError as exc:
            ws.scope["cheema.handler_error"] = exc
            await ws.close(1008)
        except Exception as exc:
            ws.scope["cheema.handler_error"] = exc
            finished = _client_left(ws, exc)
            if not finished:
                self._log_unhandled(ws, exc)
            await ws.close(1011)
        finally:
            try:
                if self.dependency_cleanup:
                    await run_cleanups(cleanups, ws.scope.get("cheema.handler_error"))
                else:
                    await close_dependencies(cleanups, ws.scope.get("cheema.handler_error"))
            finally:
                tasks = ws.scope.get("cheema.background")
                if finished and tasks is not None and tasks.tasks:
                    # The client has left, or is told so first: a task may take long.
                    try:
                        if not ws.closed:
                            await ws.close(1000)
                    finally:
                        await tasks()
        if not ws.closed:
            await ws.close(1000)

    async def _check_mount_auth(self, gate: Callable[..., Any], scope, receive, send) -> tuple[bool, Any]:
        kind = scope.get("type")
        if kind not in ("http", "websocket"):
            return True, None
        req = Request(scope, multipart_limits=self._multipart_limits)
        result: Any = False
        error: Optional[Exception] = None
        try:
            result = await ask_gate(gate, req)
        except Exception as exc:
            if kind != "http" and not isinstance(exc, HTTPError):
                raise
            scope["cheema.show_error"] = True
            error = exc
        if error is None and result is not False and not isinstance(result, Response):
            return True, result
        if kind == "websocket":
            message = await receive()
            if message.get("type") == "websocket.connect":
                await send({"type": "websocket.close", "code": 1008})
            return False, None
        if isinstance(result, Response):
            resp = self._to_response(result, req=req)
        elif error is not None or 401 in self._exception_handlers:
            resp = await self._error_reply(req, error or HTTPError(401, "Unauthorized"))
        else:
            resp = self._error_response(401, "Unauthorized", req.path)
        await resp.send(send)
        return False, None

    def _select_mounted_app(self, scope):
        host = _scope_host(scope) if self._host_mounts else ""
        for pattern, app in self._host_mounts:
            if _host_matches(pattern, host):
                child_scope = dict(scope)
                if not isinstance(app, Cheema):
                    _restore_root_path(child_scope)
                handle = self._mount_lifespans.get(id(app))
                if handle is not None and handle.state:
                    child_scope["state"] = dict(handle.state)
                return app, child_scope, ("host", pattern)
        path = scope.get("path", "")
        for prefix, app in self._subapps:
            if path == prefix or path.startswith(prefix + "/"):
                child_scope = dict(scope)
                root_path = scope.get("root_path", "")
                if self._mount_full_path.get(("path", prefix)):
                    _restore_root_path(child_scope)
                    child_scope["path"] = root_path + path
                    child_scope["root_path"] = root_path + prefix
                elif not prefix and not isinstance(app, Cheema):
                    _restore_root_path(child_scope)
                else:
                    child_scope["path"] = path[len(prefix):] or "/"
                    child_scope["root_path"] = child_scope[PATH_ROOT] = root_path + prefix
                handle = self._mount_lifespans.get(id(app))
                if handle is not None and handle.state:
                    child_scope["state"] = dict(handle.state)
                return app, child_scope, ("path", prefix)
        return None

def _extract_security(specs: list[ParamSpec]):
    requirements: list[dict[str, list[str]]] = []
    schemes: dict[str, dict[str, Any]] = {}
    seen_calls: set[Callable[..., Any]] = set()

    found: dict[Callable[..., Any], dict[str, list[str]]] = {}

    def collect_from_call(dep: Callable[..., Any], scope_override: Optional[list[str]] = None):
        if dep in seen_calls:
            # Used again, with other scopes: the route needs them all.
            for needed in found.get(dep, {}).values():
                needed.extend(s for s in scope_override or () if s not in needed)
            return
        seen_calls.add(dep)
        req = getattr(dep, "__cheema_security_requirement__", None)
        sch = getattr(dep, "__cheema_security_scheme__", None)
        if isinstance(req, dict):
            r = {}
            for name, scopes in req.items():
                r[name] = list(scope_override if scope_override is not None else scopes)
            requirements.append(r)
            found[dep] = r
        if isinstance(sch, tuple) and len(sch) == 2:
            name, scheme = sch
            if isinstance(name, str) and isinstance(scheme, dict):
                schemes[name] = scheme
        for _p, default in iter_dependency_markers(dep):
            collect_from_call(default.call, default.scopes)

    for spec in specs:
        if spec.kind != "dep" or spec.dep is None:
            continue
        collect_from_call(spec.dep.call, spec.dep.scopes)
    return (requirements or None), (schemes or None)

def _is_typed_dict_cls(tp: Any):
    return isinstance(tp, type) and issubclass(tp, dict) and hasattr(tp, "__annotations__") and (hasattr(tp, "__required_keys__") or hasattr(tp, "__optional_keys__"))

def _is_body_candidate(spec: ParamSpec):
    if spec.annotation is inspect._empty:
        return False
    if spec.kind == "param":
        return spec.param is not None and spec.param.source == "body"
    if spec.kind != "auto":
        return False
    ann = spec.annotation
    if isinstance(ann, type):
        if issubclass(ann, Model):
            return True
        if is_pydantic_model_class(ann):
            return True
        if is_dataclass(ann):
            return True
        if _is_typed_dict_cls(ann):
            return True
    return False

def _scope_host(scope: dict) -> str:
    for k, v in scope.get("headers", []):
        if k.decode("latin1").lower() == "host":
            host = v.decode("latin1").strip().lower()
            # An IPv6 address holds colons itself: "[::1]:8000".
            return host.partition("]")[0] + "]" if host.startswith("[") else host.split(":", 1)[0].strip()
    return ""

def _restore_root_path(scope: dict) -> None:
    """Put the root path back in front of ``path``, for a mounted app that takes what the server sent."""
    scope.pop(PATH_ROOT, None)
    sent = scope.pop(SENT_ROOT, None)
    if sent is None:
        return
    if scope.get("root_path") == sent:
        scope["path"] = sent + scope.get("path", "")
    if scope.get("raw_path") is not None:
        scope["raw_path"] = quote(sent, safe=_PATH_SAFE + "%").encode("ascii") + scope["raw_path"]


def _client_left(ws: WebSocket, exc: Exception) -> bool:
    """Whether a WebSocket handler stopped because the connection ended, which is no error."""
    if type(exc).__name__ == "ClientDisconnected":  # what uvicorn raises from a send
        return True
    if not ws.closed:
        return False
    if isinstance(exc, (ConnectionError, TimeoutError)):  # receive_with_idle_timeout() closes and raises
        return True
    return isinstance(exc, RuntimeError) and ("WebSocket disconnected" in str(exc) or "websocket.close" in str(exc))


def _host_matches(pattern: str, host: str) -> bool:
    if not pattern:
        return False
    if pattern.startswith("*."):
        suffix = pattern[1:].lower()
        return host.endswith(suffix)
    return host == pattern.lower()

def _path_param_names(path: str):
    return {name for seg in path.split("/") for name, _converter in _segment_params(seg) if name}

def _within_root(target: str, root: str) -> bool:
    """True when ``target`` is ``root`` or inside it. A plain ``startswith`` would also
    accept a sibling such as ``/srv/web.env`` for the root ``/srv/web``."""
    return target == root or target.startswith(root.rstrip(os.sep) + os.sep)


def _alternate_slash_path(path: str):
    if path == "/":
        return None
    if path.endswith("/"):
        alt = path[:-1]
        return alt or "/"
    return path + "/"


def _normalize_dependencies(dependencies: Optional[list[Any]]) -> list[Depends]:
    out: list[Depends] = []
    for dep in dependencies or []:
        if get_origin(dep) is Annotated:
            # A reusable alias such as CurrentUser = Annotated[User, Depends(get_user)].
            marker = next((m for m in reversed(get_args(dep)[1:]) if isinstance(m, Depends)), None)
            if marker is None:
                raise TypeError("an Annotated entry in dependencies must contain Depends(...)")
            dep = marker if marker.call is not None else Depends(get_args(dep)[0], cache=marker.cache, scopes=marker.scopes)
        if isinstance(dep, Depends):
            if dep.call is None:
                raise TypeError("Depends() in dependencies needs a callable")
            out.append(dep)
        elif isinstance(dep, DependencyGroup):
            out.extend(list(dep.dependencies))
        elif callable(dep):
            out.append(Depends(dep))
        else:
            raise TypeError("dependencies entries must be Depends(...) or callables")
    return out


def _dependency_specs(dependencies: list[Depends]) -> list[ParamSpec]:
    out: list[ParamSpec] = []
    for idx, dep in enumerate(dependencies):
        out.append(ParamSpec(name=f"__dep_{idx}", kind="dep", annotation=inspect._empty, default=inspect._empty, dep=dep))
    return out


def _expand_route_path(name: str, template: str, path_params: dict[str, Any]) -> str:
    out: list[str] = []
    used: set[str] = set()
    for seg in template.split("/"):
        built = ""
        for part in _segment_parts(seg):
            if isinstance(part, str):
                built += part
                continue
            pname, converter = part
            if pname not in path_params:
                raise NoMatchFound(name, path_params, f"missing path param {pname!r}")
            value = path_params[pname]
            text = str(value).lower() if isinstance(value, bool) else str(value)
            if not _is_valid_converter_value(converter, text):
                raise NoMatchFound(name, path_params, f"{pname}={value!r} does not fit the {converter!r} converter")
            built += quote(text, safe="/" if converter == "path" else "")
            used.add(pname)
        out.append(built)
    extra = set(path_params) - used
    if extra:
        raise NoMatchFound(name, path_params, "unexpected path params " + ", ".join(sorted(extra)))
    return "/".join(out) or "/"


def _as_utc_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    raise TypeError("expected a date or datetime")


def _http_date(value: Any) -> str:
    if isinstance(value, str):
        return value
    return format_datetime(_as_utc_datetime(value), usegmt=True)


def _version_headers(deprecated: Any, sunset: Any, link: Optional[str]) -> list[tuple[bytes, bytes]]:
    headers: list[tuple[bytes, bytes]] = []
    if isinstance(deprecated, (date, datetime)):
        stamp = int(_as_utc_datetime(deprecated).timestamp())
        headers.append((b"deprecation", f"@{stamp}".encode("ascii")))
    if sunset is not None:
        headers.append((b"sunset", _http_date(sunset).encode("latin1")))
    if link:
        rel = "deprecation" if (deprecated or isinstance(deprecated, (date, datetime))) else "sunset"
        headers.append((b"link", f'<{link}>; rel="{rel}"; type="text/html"'.encode("latin1")))
    return headers
