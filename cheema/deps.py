from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import inspect
import logging
import math
import re
import threading
import types
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import (
    Annotated,
    Any,
    Callable,
    Dict,
    Literal,
    Optional,
    Union,
    get_args,
    get_origin,
)
from uuid import UUID

from .annotations import class_annotations, is_unresolved, resolved_signature
from .coerce import (
    convert_values,
    is_body_type,
    is_model_type,
    model_values,
    strip_type,
)
from .errors import HTTPError
from .models import (
    _TEXT_BODY,
    _exact,
    compile_model_validator,
    compile_type_validator,
    default_copier,
)
from .pydantic_compat import is_pydantic_model_class, is_pydantic_validation_error
from .request import Request, UploadFile, WebSocket
from .response import BackgroundTasks, MutableHeaders, Response
from .utils import call_callable, run_sync

logger = logging.getLogger("cheema")

# Requests with a method outside this set have no body to read a parameter from.
_BODY_METHODS = ("POST", "PUT", "PATCH", "DELETE")


def _param_error(source: str, name: str, msg: str, typ: str, ctx: Optional[dict[str, Any]] = None, input_value: Any = None):
    err = {"loc": [source, name], "msg": msg, "type": typ}
    if ctx:
        err["ctx"] = ctx
    if input_value is not None:
        if isinstance(input_value, float) and not math.isfinite(input_value):
            input_value = str(input_value)  # NaN and Infinity aren't valid JSON
        elif isinstance(input_value, (set, frozenset)):
            input_value = list(input_value)
        err["input"] = input_value
    raise HTTPError(422, "Validation Error", {"errors": [err]})

@dataclass(frozen=True, slots=True)
class Depends:
    """Declare a dependency.

    ``call`` may be left out when the dependency is a class used as the parameter's
    type, e.g. ``db: Annotated[Database, Depends()]`` or ``db: Database = Depends()``.
    """
    call: Optional[Callable[..., Any]] = None
    cache: bool = True
    scopes: Optional[list[str]] = None

@dataclass(frozen=True, slots=True)
class DependencyGroup:
    dependencies: tuple["Depends", ...]

def Security(call: Callable[..., Any], *, scopes: Optional[list[str]] = None, cache: bool = True):
    return Depends(call=call, cache=cache, scopes=list(scopes or []))

def ClassDepends(cls: type, *, cache: bool = True):
    return Depends(call=cls, cache=cache)

def dependency_group(*items: Any):
    deps: list[Depends] = []
    for item in items:
        if isinstance(item, Depends):
            deps.append(item)
            continue
        if isinstance(item, DependencyGroup):
            deps.extend(item.dependencies)
            continue
        if callable(item):
            deps.append(Depends(item))
            continue
        raise TypeError("dependency_group accepts Depends, DependencyGroup, or callables")
    return DependencyGroup(tuple(deps))

_UNSET = object()

@dataclass(frozen=True, slots=True)
class Param:
    source: str
    alias: Optional[str] = None
    required: bool = True
    default: Any = None
    media_type: Optional[str] = None
    embed: Optional[bool] = None
    description: Optional[str] = None
    example: Any = None
    examples: Optional[dict[str, Any]] = None
    deprecated: bool = False
    schema: Optional[dict[str, Any]] = None
    gt: Optional[float] = None
    ge: Optional[float] = None
    lt: Optional[float] = None
    le: Optional[float] = None
    min_length: Optional[int] = None
    max_length: Optional[int] = None
    pattern: Optional[str] = None

    @property
    def has_constraints(self) -> bool:
        return any(v is not None for v in (self.gt, self.ge, self.lt, self.le, self.min_length, self.max_length, self.pattern))

def _resolve_required(required: Optional[bool], default: Any):
    return (default is _UNSET) if required is None else required

def Query(*, alias: Optional[str] = None, required: Optional[bool] = None, default: Any = _UNSET, description: Optional[str] = None, example: Any = None, examples: Optional[dict[str, Any]] = None, deprecated: bool = False, schema: Optional[dict[str, Any]] = None, gt: Optional[float] = None, ge: Optional[float] = None, lt: Optional[float] = None, le: Optional[float] = None, min_length: Optional[int] = None, max_length: Optional[int] = None, pattern: Optional[str] = None):
    return Param(source="query", alias=alias, required=_resolve_required(required, default), default=None if default is _UNSET else default, description=description, example=example, examples=examples, deprecated=deprecated, schema=schema, gt=gt, ge=ge, lt=lt, le=le, min_length=min_length, max_length=max_length, pattern=pattern)

def Path(*, alias: Optional[str] = None, description: Optional[str] = None, example: Any = None, examples: Optional[dict[str, Any]] = None, deprecated: bool = False, schema: Optional[dict[str, Any]] = None, gt: Optional[float] = None, ge: Optional[float] = None, lt: Optional[float] = None, le: Optional[float] = None, min_length: Optional[int] = None, max_length: Optional[int] = None, pattern: Optional[str] = None):
    """A path parameter, e.g. ``item_id: Annotated[int, Path(ge=1)]``. Path parameters are always required."""
    return Param(source="path", alias=alias, required=True, default=None, description=description, example=example, examples=examples, deprecated=deprecated, schema=schema, gt=gt, ge=ge, lt=lt, le=le, min_length=min_length, max_length=max_length, pattern=pattern)

def Header(*, alias: Optional[str] = None, required: Optional[bool] = None, default: Any = _UNSET, description: Optional[str] = None, example: Any = None, examples: Optional[dict[str, Any]] = None, deprecated: bool = False, schema: Optional[dict[str, Any]] = None, gt: Optional[float] = None, ge: Optional[float] = None, lt: Optional[float] = None, le: Optional[float] = None, min_length: Optional[int] = None, max_length: Optional[int] = None, pattern: Optional[str] = None):
    return Param(source="header", alias=alias, required=_resolve_required(required, default), default=None if default is _UNSET else default, description=description, example=example, examples=examples, deprecated=deprecated, schema=schema, gt=gt, ge=ge, lt=lt, le=le, min_length=min_length, max_length=max_length, pattern=pattern)

def Cookie(*, alias: Optional[str] = None, required: Optional[bool] = None, default: Any = _UNSET, description: Optional[str] = None, example: Any = None, examples: Optional[dict[str, Any]] = None, deprecated: bool = False, schema: Optional[dict[str, Any]] = None, gt: Optional[float] = None, ge: Optional[float] = None, lt: Optional[float] = None, le: Optional[float] = None, min_length: Optional[int] = None, max_length: Optional[int] = None, pattern: Optional[str] = None):
    return Param(source="cookie", alias=alias, required=_resolve_required(required, default), default=None if default is _UNSET else default, description=description, example=example, examples=examples, deprecated=deprecated, schema=schema, gt=gt, ge=ge, lt=lt, le=le, min_length=min_length, max_length=max_length, pattern=pattern)

def Form(*, alias: Optional[str] = None, required: Optional[bool] = None, default: Any = _UNSET, description: Optional[str] = None, example: Any = None, examples: Optional[dict[str, Any]] = None, deprecated: bool = False, schema: Optional[dict[str, Any]] = None, gt: Optional[float] = None, ge: Optional[float] = None, lt: Optional[float] = None, le: Optional[float] = None, min_length: Optional[int] = None, max_length: Optional[int] = None, pattern: Optional[str] = None):
    return Param(source="form", alias=alias, required=_resolve_required(required, default), default=None if default is _UNSET else default, description=description, example=example, examples=examples, deprecated=deprecated, schema=schema, gt=gt, ge=ge, lt=lt, le=le, min_length=min_length, max_length=max_length, pattern=pattern)

def File(*, alias: Optional[str] = None, required: Optional[bool] = None, default: Any = _UNSET, description: Optional[str] = None, example: Any = None, examples: Optional[dict[str, Any]] = None, deprecated: bool = False, schema: Optional[dict[str, Any]] = None):
    return Param(source="file", alias=alias, required=_resolve_required(required, default), default=None if default is _UNSET else default, description=description, example=example, examples=examples, deprecated=deprecated, schema=schema)

def Host(*, alias: Optional[str] = None, required: Optional[bool] = None, default: Any = _UNSET, description: Optional[str] = None, example: Any = None, examples: Optional[dict[str, Any]] = None, deprecated: bool = False, schema: Optional[dict[str, Any]] = None, gt: Optional[float] = None, ge: Optional[float] = None, lt: Optional[float] = None, le: Optional[float] = None, min_length: Optional[int] = None, max_length: Optional[int] = None, pattern: Optional[str] = None):
    return Param(source="host", alias=alias, required=_resolve_required(required, default), default=None if default is _UNSET else default, description=description, example=example, examples=examples, deprecated=deprecated, schema=schema, gt=gt, ge=ge, lt=lt, le=le, min_length=min_length, max_length=max_length, pattern=pattern)

def Body(*, alias: Optional[str] = None, required: Optional[bool] = None, default: Any = _UNSET, media_type: Optional[str] = None, embed: Optional[bool] = None, description: Optional[str] = None, example: Any = None, examples: Optional[dict[str, Any]] = None, schema: Optional[dict[str, Any]] = None, gt: Optional[float] = None, ge: Optional[float] = None, lt: Optional[float] = None, le: Optional[float] = None, min_length: Optional[int] = None, max_length: Optional[int] = None, pattern: Optional[str] = None):
    return Param(source="body", alias=alias, required=_resolve_required(required, default), default=None if default is _UNSET else default, media_type=media_type, embed=embed, description=description, example=example, examples=examples, schema=schema, gt=gt, ge=ge, lt=lt, le=le, min_length=min_length, max_length=max_length, pattern=pattern)

@dataclass(slots=True)
class ParamSpec:
    name: str
    kind: str
    annotation: Any
    default: Any
    dep: Optional[Depends]=None
    param: Optional[Param]=None
    check: Optional[Callable[[Any], None]]=None
    #: What text from the request is turned into, and what makes this request's own default.
    text_type: Any = dataclasses.field(init=False, default=None)
    copy_default: Optional[Callable[[], Any]] = dataclasses.field(init=False, default=None)

    def __post_init__(self):
        self.text_type = _without_annotated(self.annotation)
        default = self.param.default if self.param is not None else self.default
        # ``_clients={}`` is how a function keeps something between calls: that one has to stay.
        if default is not inspect._empty and self.kind in ("param", "auto") and not self.name.startswith("_"):
            self.copy_default = default_copier(default)

def unwrap_optional(tp):
    o=get_origin(tp)
    if o in (Union, types.UnionType):
        args=[a for a in get_args(tp) if a is not type(None)]
        return args[0] if args else tp
    return tp

# The annotations most parameters have; asking ``typing`` about them on every request costs time.
_SCALARS = (str, int, float, bool)

def _is_list_annotation(ann: Any):
    if ann in _SCALARS:
        return False
    return get_origin(unwrap_optional(ann)) is list

def _list_inner_type(ann: Any):
    args = get_args(unwrap_optional(ann))
    return args[0] if args else str

def _without_annotated(ann: Any, _aliases: tuple[int, ...] = ()) -> Any:
    """``ann`` without the notes in ``Annotated[int, "a note"]``, also inside a list or ``| None``."""
    while True:
        if type(ann).__name__ == "TypeAliasType":
            if id(ann) in _aliases:  # one that names itself
                return ann
            _aliases = (*_aliases, id(ann))
            ann = ann.__value__
        elif get_origin(ann) is Annotated:
            ann = get_args(ann)[0]
        else:
            break
    origin = get_origin(ann)
    if origin in (Union, types.UnionType, list, set, frozenset, tuple):
        args = get_args(ann)
        bare = tuple(_without_annotated(a, _aliases) for a in args)
        if any(a is not b for a, b in zip(args, bare)):
            return Union[bare] if origin in (Union, types.UnionType) else origin[bare]
    return ann

def _as_header_key(name: str):
    return name.lower().replace("_", "-")

def _strip_annotated(tp: Any) -> Any:
    return get_args(tp)[0] if get_origin(tp) is Annotated else tp

def _dependency_target(annotation: Any) -> Any:
    """The class that ``Depends()`` without a callable stands for."""
    target = unwrap_optional(_strip_annotated(annotation))
    if target is inspect._empty or not callable(target):
        raise TypeError("Depends() without a callable needs a class as the parameter type")
    return target

def normalize_parameter(annotation: Any, default: Any) -> tuple[Any, Any]:
    """Move a ``Query()``/``Depends()``-style marker out of ``Annotated[...]`` metadata.

    ``x: Annotated[int, Query(ge=1)] = 5`` becomes ``(int, Query(ge=1, default=5))``, so the
    rest of the planner only has to handle the older ``x: int = Query(...)`` style. Done
    once per route at registration (and cached for dependencies), never per request.
    """
    while True:  # ``type X = Annotated[...]``, also inside another Annotated
        if type(annotation).__name__ == "TypeAliasType":
            annotation = annotation.__value__
        elif get_origin(annotation) is Annotated and type(get_args(annotation)[0]).__name__ == "TypeAliasType":
            base, *meta = get_args(annotation)
            annotation = Annotated[(base.__value__, *meta)]
        else:
            break
    if get_origin(annotation) is Annotated:
        args = get_args(annotation)
        base, meta = args[0], args[1:]
        marker = next((m for m in reversed(meta) if isinstance(m, (Param, Depends))), None)
        if marker is not None:
            rest = tuple(m for m in meta if m is not marker)
            if isinstance(marker, Param) and marker.source != "body":
                annotation = base  # scalar sources cast from strings; constraints live on the marker
            else:
                annotation = Annotated[(base, *rest)] if rest else base
            if not isinstance(default, (Param, Depends)):
                if isinstance(marker, Param) and default is not inspect._empty:
                    marker = dataclasses.replace(marker, required=False, default=default)
                default = marker
    if isinstance(default, Depends) and default.call is None:
        default = dataclasses.replace(default, call=_dependency_target(annotation))
    return annotation, default

def iter_dependency_markers(fn: Any):
    """Yield the ``Depends`` declared by the parameters of ``fn``, in either style."""
    try:
        params = resolved_signature(fn).parameters.values()
    except (TypeError, ValueError):
        return
    for p in params:
        try:
            _ann, default = normalize_parameter(p.annotation, p.default)
        except TypeError:
            continue
        if isinstance(default, Depends):
            yield p, default

def compile_constraints(param: Param, name: str, annotation: Any = inspect._empty) -> Optional[Callable[[Any], None]]:
    """Build the check for ``gt``/``ge``/``lt``/``le``/``min_length``/``max_length``/``pattern``.

    Returns ``None`` when the marker declares no constraints, so unconstrained parameters
    cost nothing per request. Length limits apply to a list itself; number limits and the
    pattern apply to each item.
    """
    if not param.has_constraints:
        return None
    source = "header" if param.source == "host" else param.source
    alias = "host" if param.source == "host" else (param.alias or name)
    limits = (param.gt, param.ge, param.lt, param.le)
    # A Decimal limit as the plain number it stands for: NaN can't be compared with a Decimal.
    gt, ge, lt, le = (limit if not isinstance(limit, Decimal) else int(limit) if limit.is_finite() and limit == int(limit) else float(limit) for limit in limits)
    min_length, max_length = param.min_length, param.max_length
    regex = re.compile(param.pattern) if param.pattern is not None else None
    exact = tuple(_exact(limit) for limit in limits)
    # Without ``typed_params`` these arrive as text, and their limits still count.
    number_as_text = any(limit is not None for limit in limits) and _is_text_number(annotation)

    def check_length(value: Any):
        n = len(value)
        if min_length is not None and n < min_length:
            _param_error(source, alias, "Too short", "value_error.min_length", {"min_length": min_length}, input_value=value)
        if max_length is not None and n > max_length:
            _param_error(source, alias, "Too long", "value_error.max_length", {"max_length": max_length}, input_value=value)

    def check_range(value: Any, shown: Any, gt: Any, ge: Any, lt: Any, le: Any):
        if gt is not None and not value > gt:
            _param_error(source, alias, "Value too small", "value_error.number.not_gt", {"gt": param.gt}, input_value=shown)
        if ge is not None and not value >= ge:
            _param_error(source, alias, "Value too small", "value_error.number.not_ge", {"ge": param.ge}, input_value=shown)
        if lt is not None and not value < lt:
            _param_error(source, alias, "Value too large", "value_error.number.not_lt", {"lt": param.lt}, input_value=shown)
        if le is not None and not value <= le:
            _param_error(source, alias, "Value too large", "value_error.number.not_le", {"le": param.le}, input_value=shown)

    def check_decimal(value: Decimal, shown: Any):
        if value.is_nan():
            check_range(math.nan, str(shown), gt, ge, lt, le)
        else:
            check_range(value, shown, *exact)

    def check_item(value: Any):
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            check_range(value, value, gt, ge, lt, le)
        elif isinstance(value, Decimal):
            check_decimal(value, value)
        elif isinstance(value, str):
            if regex is not None and regex.search(value) is None:
                _param_error(source, alias, "String does not match pattern", "value_error.string.pattern", {"pattern": regex.pattern}, input_value=value)
            if number_as_text and (value or param.required):  # an HTML form sends ``?max=`` for a field left empty
                try:
                    number = Decimal(value)
                except InvalidOperation:
                    _param_error(source, alias, "Invalid parameter type", f"type_error.{source}", {"expected": str(annotation)}, input_value=value)
                check_decimal(number, value)

    def own_default(value: Any) -> bool:
        return not param.required and value == param.default

    def check(value: Any):
        if isinstance(value, (list, tuple, set, frozenset)):
            if isinstance(value, (set, frozenset)) and own_default(value):
                return
            check_length(value)
            if number_as_text and own_default(value):
                return
            for item in value:
                check_item(item)
            return
        if isinstance(value, (str, bytes)):
            check_length(value)
            if number_as_text and own_default(value):
                return
        check_item(value)

    return check

def _is_text_number(annotation: Any) -> bool:
    """A ``Decimal`` or an enum of numbers, or several of them."""
    ann = strip_type(annotation)
    if get_origin(ann) in (list, set, frozenset, tuple) and get_args(ann):
        ann = strip_type(get_args(ann)[0])
    return ann is Decimal or _is_subclass(ann, (Enum,)) and issubclass(ann, (int, float, Decimal))

def _is_subclass(annotation: Any, bases: tuple[Any, ...]) -> bool:
    return isinstance(annotation, type) and issubclass(annotation, bases)

def _plan_parameter(name: str, annotation: Any, default: Any, *, request_types: tuple[Any, ...]) -> ParamSpec:
    if annotation in request_types or (isinstance(annotation, str) and annotation in {t.__name__ for t in request_types}) or _is_subclass(annotation, request_types):
        return ParamSpec(name, "request", annotation, default)
    annotation, default = normalize_parameter(annotation, default)
    if get_origin(annotation) is Annotated:  # ``Annotated[Request, "a note"]``
        bare = _strip_annotated(annotation)
        if bare is BackgroundTasks or bare is Response:
            annotation = bare
        elif bare in request_types or _is_subclass(bare, request_types):
            return ParamSpec(name, "request", bare, default)
    if annotation is BackgroundTasks:
        return ParamSpec(name, "background", annotation, default)
    if annotation is Response:
        return ParamSpec(name, "response", annotation, default)
    if isinstance(default, Depends):
        return ParamSpec(name, "dep", annotation, default, default)
    if isinstance(default, Param):
        return ParamSpec(name, "param", annotation, default, param=default, check=compile_constraints(default, name, annotation))
    return ParamSpec(name, "auto", annotation, default)

def get_sub_response(req: Any) -> Response:
    """The ``Response`` injected into handlers and dependencies that declare ``response: Response``."""
    scope = req.scope
    sub = scope.get("cheema.response")
    if sub is None:
        sub = Response(status=None, headers=MutableHeaders())  # type: ignore[arg-type]
        scope["cheema.response"] = sub
    return sub

def prepare_annotations(localns, *, calls=(), types_=()):
    """Resolve annotations while the registering scope's local names are known.

    Walks dependencies and nested models, so that names local to a function
    (an app factory, a test) are resolved now and cached for later requests.
    """
    seen: set[int] = set()

    def walk_type(tp: Any):
        if id(tp) in seen:
            return
        seen.add(id(tp))
        if isinstance(tp, type):
            if tp.__module__ in ("builtins", "typing"):
                return
            for base in tp.__mro__[:-1]:
                if base.__module__ in ("builtins", "typing"):
                    continue
                for ann in class_annotations(base, localns).values():
                    walk_type(ann)
            return
        for arg in get_args(tp):
            walk_type(arg)

    def walk_call(fn: Any):
        if id(fn) in seen:
            return
        seen.add(id(fn))
        try:
            params = resolved_signature(fn, localns).parameters.values()
        except (TypeError, ValueError):
            return
        for p in params:
            try:
                ann, default = normalize_parameter(p.annotation, p.default)
            except TypeError:
                continue
            if isinstance(default, Depends):
                walk_call(default.call)
            else:
                walk_type(ann)

    for fn in calls:
        walk_call(fn)
    for tp in types_:
        walk_type(tp)

def compile_route_plan(handler: Callable, *, request_type):
    sig = resolved_signature(handler)
    specs = [_plan_parameter(name, p.annotation, p.default, request_types=(request_type,)) for name, p in sig.parameters.items()]
    return specs, sig

def _cast_single(raw: str, ann):
    if ann is inspect._empty or ann is None:
        return raw
    accepts_text = get_origin(ann) in (Union, types.UnionType) and str in get_args(ann)
    ann = unwrap_optional(ann)
    try:
        if ann is str:
            return raw
        if ann is int:
            return int(raw)
        if ann is float:
            return float(raw)
        if ann is bool:
            v = raw.lower().strip()
            if v in ("true","1","yes","y","on"):
                return True
            if v in ("false","0","no","n","off"):
                return False
            raise ValueError()
    except Exception:
        if accepts_text:  # ``int | str``: text that isn't a number is still a str
            return raw
        raise ValueError(f"invalid value '{raw}' for {ann}")
    return raw

def cast_scalar(raw, ann):
    if _is_list_annotation(ann):
        values = raw if isinstance(raw, list) else ([raw] if raw is not None else [])
        inner = _list_inner_type(ann)
        return [_cast_single(v, inner) for v in values]
    if isinstance(raw, list):
        if not raw:
            return None
        raw = raw[0]
    return _cast_single(raw, ann)

def _as_request(req: Any, annotation: Any) -> Any:
    """The request as the subclass a parameter asks for."""
    cls = type(req)
    if not isinstance(annotation, type) or annotation is cls or not issubclass(annotation, cls):
        return req
    copy = annotation.__new__(annotation)
    for f in dataclasses.fields(cls):
        setattr(copy, f.name, getattr(req, f.name))
    return copy

def get_background(req: Any) -> BackgroundTasks:
    """The ``BackgroundTasks`` shared by the handler and dependencies of one request."""
    tasks = req.scope.get("cheema.background")
    if tasks is None:
        tasks = req.scope["cheema.background"] = BackgroundTasks()
    return tasks

def _cast(values: list[str], ann: Any, typed: bool, *, last: bool = False) -> Any:
    if typed:
        return convert_values(values, ann, last=last)
    return cast_scalar(values if _is_list_annotation(ann) else values[-1 if last else 0], ann)

def query_value(values: list[str], ann: Any) -> Any:
    """A query value as it was passed before 1.3.0 read this parameter from the body."""
    ann = _without_annotated(ann)
    return cast_scalar(values if _is_list_annotation(ann) else values[0], ann)

def _takes_file(ann: Any, typed: bool) -> bool:
    """Whether a ``Form()`` parameter may be given an uploaded file: one for text or a number can't be."""
    ann = strip_type(ann)
    if get_origin(ann) in (list, set, frozenset, tuple) and get_args(ann):
        ann = strip_type(get_args(ann)[0])
    if get_origin(ann) in (Union, types.UnionType):
        return any(_takes_file(a, typed) for a in get_args(ann) if a is not type(None))
    if ann is bytes:
        return not typed
    return not (_is_subclass(ann, (*_SCALARS, Decimal, datetime, date, time, UUID, Enum)) or get_origin(ann) is Literal)

def host_name(value: str) -> str:
    """The host of a ``Host`` header without its port: ``[::1]`` for ``[::1]:8000``."""
    value = value.strip()
    if value.startswith("["):
        return value.split("]", 1)[0] + "]"
    return value.split(":", 1)[0].strip()

def _validate_body_value(ann: Any, value: Any) -> Any:
    base = strip_type(ann)
    if (base is dict or get_origin(base) is dict) and not isinstance(value, dict):
        raise HTTPError(422, "Validation Error", {"errors": [{"loc": ["body"], "msg": "Input should be an object", "type": "type_error.object"}]})
    if isinstance(base, type) and is_model_type(base):
        validator = compile_model_validator(base) if hasattr(base, "schema") and not hasattr(base, "model_validate") else compile_type_validator(base)
    else:
        validator = compile_type_validator(ann)
    return validator(value, loc_prefix=("body",))

async def check_content_type(req: Any, receive: Any, media_type: Optional[str] = None) -> None:
    """With ``require_content_type``, refuse a body whose Content-Type isn't what the route reads."""
    if not getattr(req.scope.get("app"), "require_content_type", False):
        return
    if not await req.body(receive):
        return
    expected = (media_type or "application/json").split(";", 1)[0].strip().lower()
    if expected == "application/octet-stream":  # raw bytes, such as the MCP endpoint: any type will do
        return
    sent = req.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if sent == expected or (expected == "application/json" and sent.endswith("+json")):
        return
    raise HTTPError(415, "Unsupported Media Type", {"expected": expected})

async def _read_param_value(spec: ParamSpec, *, req: Request, receive, path: Dict[str, str], query_multi: Dict[str, list[str]], headers_multi: Dict[str, list[str]], cookies: Dict[str, str], path_param_names: set[str], validate_body_fn, body_param_name: Optional[str], body_param_names: Optional[set[str]], body_cache_ref):
    name = spec.name
    ann = spec.text_type
    default = spec.default
    if spec.kind == "param" and spec.param is not None:
        source = spec.param.source
        alias = spec.param.alias or name
        required = spec.param.required
        fallback_default = spec.param.default
    else:
        source = "path" if name in path_param_names else ("body" if (validate_body_fn and ((body_param_name == name) or (body_param_names is not None and name in body_param_names))) else "query")
        alias = name
        required = default is inspect._empty
        fallback_default = None if default is inspect._empty else default
    if spec.copy_default is not None:
        fallback_default = spec.copy_default()
    if headers_multi is None and source in ("header", "host"):
        headers_multi = req.headers_multi
    elif cookies is None and source == "cookie":
        cookies = req.cookies
    app = req.scope.get("app")
    typed = bool(getattr(app, "typed_params", False))
    # Only with a marker such as ``Query()``: an unmarked model keeps its meaning from before 1.3.0.
    if spec.kind == "param" and source in ("query", "header", "cookie", "form"):
        model = strip_type(ann)
        if is_model_type(model):
            if source == "query":
                sent = query_multi
            elif source == "header":
                sent = headers_multi
            elif source == "cookie":
                sent = {k: [v] for k, v in cookies.items()}
            else:
                sent = await req.form_multi(receive)
            data = model_values(model, sent, header=source == "header")
            if not data and not required:
                return fallback_default
            return compile_type_validator(model)(data, loc_prefix=(source,))
    if source == "path":
        if alias not in path:
            _param_error("path", alias, "Field required", "value_error.missing")
        try:
            return _cast([path[alias]], ann, typed) if typed else cast_scalar(path[alias], ann)
        except ValueError:
            _param_error("path", alias, "Invalid parameter type", "type_error.path", {"expected": str(ann)}, input_value=path.get(alias))
    if source == "query":
        vals = query_multi.get(alias)
        if vals is None:
            if required:
                _param_error("query", alias, "Field required", "value_error.missing")
            return fallback_default
        try:
            if typed:
                return convert_values(vals, ann)
            return cast_scalar(vals if _is_list_annotation(ann) else vals[0], ann)
        except ValueError:
            _param_error("query", alias, "Invalid parameter type", "type_error.query", {"expected": str(ann)}, input_value=vals if _is_list_annotation(ann) else vals[0])
    if source == "header":
        key = _as_header_key(alias)
        vals = headers_multi.get(key)
        if vals is None and key != alias and spec.param is not None and spec.param.alias:
            vals = headers_multi.get(alias.lower())  # a header really named with ``_``
        if vals is None:
            if required:
                _param_error("header", alias, "Field required", "value_error.missing")
            return fallback_default
        try:
            return _cast(vals, ann, typed, last=True)
        except ValueError:
            _param_error("header", alias, "Invalid parameter type", "type_error.header", {"expected": str(ann)}, input_value=vals if _is_list_annotation(ann) else vals[-1])
    if source == "cookie":
        val = cookies.get(alias)
        if val is None:
            if required:
                _param_error("cookie", alias, "Field required", "value_error.missing")
            return fallback_default
        try:
            return _cast([val], ann, typed)
        except ValueError:
            _param_error("cookie", alias, "Invalid parameter type", "type_error.cookie", {"expected": str(ann)}, input_value=val)
    if source == "host":
        vals = headers_multi.get("host")
        if vals is None or not vals:
            if required:
                _param_error("header", "host", "Field required", "value_error.missing")
            return fallback_default
        host = host_name(vals[-1])
        try:
            return _cast([host], ann, typed)
        except ValueError:
            _param_error("header", "host", "Invalid parameter type", "type_error.header", {"expected": str(ann)}, input_value=host)
    if source in ("form", "file"):
        form_multi = await req.form_multi(receive)
        vals = form_multi.get(alias)
        if vals is None:
            if required:
                _param_error(source, alias, "Field required", "value_error.missing")
            return fallback_default
        if source == "file":
            # With typed_params, ``bytes = File()`` gets the content instead of the UploadFile.
            item = strip_type(ann)
            as_bytes = typed and (item is bytes or (get_origin(item) is list and get_args(item)[:1] == (bytes,)))
            if _is_list_annotation(ann):
                files = [v for v in vals if isinstance(v, UploadFile)]
                return [await f.read() for f in files] if as_bytes else files
            file_value = next((v for v in vals if isinstance(v, UploadFile)), None)
            if file_value is None:
                _param_error("file", alias, "Expected uploaded file", "type_error.file")
            return await file_value.read() if as_bytes else file_value
        if any(isinstance(v, UploadFile) for v in vals) and not _takes_file(ann, typed):
            _param_error("form", alias, "Expected text, not an uploaded file", "type_error.form", {"expected": str(ann)})
        try:
            return _cast(vals, ann, typed)
        except ValueError:
            _param_error("form", alias, "Invalid parameter type", "type_error.form", {"expected": str(ann)}, input_value=vals if _is_list_annotation(ann) else vals[0])
    if source == "body":
        if body_cache_ref["value"] is None:
            if validate_body_fn:
                body_cache_ref["value"] = await validate_body_fn(req, receive)
            else:
                media_type = spec.param.media_type if (spec.kind == "param" and spec.param is not None) else None
                body_cache_ref["value"] = await req.parse_payload(receive, media_type=media_type)
                body_cache_ref["text"] = _TEXT_BODY.get()
        body = body_cache_ref["value"]
        if body is None:
            if required:
                _param_error("body", alias, "Body required", "value_error.missing")
            return fallback_default
        if isinstance(body, dict):
            if name in body:
                return body[name]
            if alias in body:
                return body[alias]
            if validate_body_fn:  # a handler's body parameters, and this one was left out
                return fallback_default
            if spec.kind == "param" and spec.param is not None:
                if required and spec.param.embed:
                    _param_error("body", alias, "Field required", "value_error.missing")
                # The whole object can be what a dict or a model wants, but never a number or text.
                if not required and (spec.param.embed or _is_subclass(strip_type(ann), (*_SCALARS, Decimal))):
                    return fallback_default
            return body.get(name, body)
        return body
    raise HTTPError(500, "Unsupported parameter source", {"source": source})

_CALL_PLANS: dict[Any, list[ParamSpec]] = {}
_CALL_PLANS_LIMIT = 4096

def callable_plan(fn: Callable[..., Any]) -> list[ParamSpec]:
    """The parameter plan of a dependency, built once and cached like route plans."""
    try:
        return _CALL_PLANS[fn]
    except KeyError:
        cacheable = True
    except TypeError:  # unhashable callable
        cacheable = False
    sig = resolved_signature(fn)
    plan = [_plan_parameter(name, p.annotation, p.default, request_types=(Request, WebSocket)) for name, p in sig.parameters.items()]
    if cacheable and not any(is_unresolved(p.annotation) for p in sig.parameters.values()):
        if len(_CALL_PLANS) >= _CALL_PLANS_LIMIT:
            _CALL_PLANS.clear()
        _CALL_PLANS[fn] = plan
    return plan

def _collect(errors: list, exc: HTTPError) -> None:
    """Keep the errors of a failed parameter, so that every bad input is reported at once."""
    detail = exc.detail
    if exc.status != 422 or not isinstance(detail, dict) or not isinstance(detail.get("errors"), list):
        raise exc
    errors.extend(detail["errors"])

def _raise_collected(errors: list) -> None:
    if errors:
        raise HTTPError(422, "Validation Error", {"errors": errors})

async def _finish_in_thread(fn: Callable[..., Any], *args: Any) -> Any:
    """Run ``fn`` in a thread, also when the request is cancelled before a thread is free."""
    context = contextvars.copy_context()
    return await asyncio.shield(asyncio.get_running_loop().run_in_executor(None, context.run, fn, *args))

class _Cleanup:
    """Finishes a dependency after the request, when ``dependency_cleanup`` is on."""

    def __init__(self, target: Any, *, is_async: bool, context: bool = False):
        self.target = target
        self.is_async = is_async
        self.context = context

    async def __call__(self, exc: Optional[BaseException] = None) -> None:
        if self.context:
            info = (None, None, None) if exc is None else (type(exc), exc, exc.__traceback__)
            if self.is_async:
                await self.target.__aexit__(*info)
            else:
                await _finish_in_thread(self.target.__exit__, *info)
            return
        try:
            finished = await (self._step_async(exc) if self.is_async else _finish_in_thread(self._step, exc))
        except BaseException as raised:
            if raised is exc:
                return  # it saw the error and let it pass; the caller raises it
            raise
        if not finished:
            if self.is_async:
                await self.target.aclose()
            else:
                await _finish_in_thread(self.target.close)
            if exc is None:
                raise RuntimeError("Dependency generator yielded more than once")

    async def _step_async(self, exc: Optional[BaseException]) -> bool:
        try:
            if exc is None:
                await anext(self.target)
            else:
                await self.target.athrow(exc)
        except StopAsyncIteration:
            return True
        return False

    def _step(self, exc: Optional[BaseException]) -> bool:
        # StopIteration can't cross a thread's future, so report it as a value.
        try:
            if exc is None:
                next(self.target)
            else:
                self.target.throw(exc)
        except StopIteration:
            return True
        return False

async def run_cleanups(cleanups: list, exc: Optional[BaseException] = None) -> None:
    """Finish dependencies, newest first. ``exc`` is the error the request failed with.

    An error raised by one is handed to the ones before it and raised at the end.
    """
    pending = exc
    for cb in reversed(cleanups):
        try:
            if isinstance(cb, _Cleanup):
                await cb(pending)
            else:
                await call_callable(cb)
        except BaseException as raised:
            pending = raised
    if pending is not None and pending is not exc:
        raise pending

async def close_dependencies(cleanups: list, failed: Optional[BaseException] = None) -> None:
    """Close generator dependencies, newest first: all of them, even when one fails.

    The first error is raised at the end, unless the request already failed with ``failed``,
    which the caller is raising. Then it is logged.
    """
    first: Optional[BaseException] = None
    for cb in reversed(cleanups):
        try:
            await call_callable(cb)
        except BaseException as raised:
            if first is None:
                first = raised
            elif isinstance(raised, Exception):
                logger.error("A dependency failed while closing", exc_info=raised)
    if first is None:
        return
    if failed is None or not isinstance(first, Exception):
        raise first
    logger.error("A dependency failed while closing", exc_info=first)

async def _open_in_thread(start: Callable[[], Any], stop: Callable[[], Any], cleanups: list) -> Any:
    """Open a dependency in a thread. ``stop`` closes it if the request is cancelled meanwhile.

    The thread can't be interrupted, so it then closes what it has opened itself.
    """
    lock = threading.Lock()
    opened = cancelled = False

    def run():
        nonlocal opened
        value = start()
        with lock:
            opened = True
            late = cancelled
        if late:
            try:
                stop()
            except Exception as exc:
                logger.error("A dependency failed while closing", exc_info=exc)
        return value

    try:
        return await run_sync(run)
    except asyncio.CancelledError:
        with lock:
            cancelled = True
            late = opened
        if late:  # it finished just before: close it with the other dependencies
            async def close():
                await _finish_in_thread(stop)
            cleanups.append(close)
        raise

class DepCache(dict):
    """What dependencies gave, and apart from that what those with ``cache=False`` gave."""

    def __init__(self) -> None:
        self.uncached: list[tuple[Any, Any]] = []


async def resolve_dependencies(specs, *, req, receive, path_param_names:set[str], validate_body_fn, body_param_name: Optional[str], body_param_names: Optional[set[str]], dep_cache:Dict[Callable,Any], dependency_overrides: Optional[dict[Callable[..., Any], Callable[..., Any]]] = None):
    out={}
    query_multi=req.query_params_multi  # even with no parameters: too many query fields is a 413
    if not specs:
        return out, []
    # Headers and cookies are read when a parameter asks for them; dependencies get them up front.
    needs_all = any(s.kind == "dep" for s in specs)
    headers_multi = req.headers_multi if needs_all else None
    cookies = req.cookies if needs_all else None
    path=req.path_params or {}
    body_cache_ref = {"value": None}
    cleanups: list[Callable[[], Any]] = []
    overrides = dependency_overrides or {}
    errors: list = []
    body_failed = False

    async def resolve_dep_call(dep: Depends):
        fn = dep.call
        fn = overrides.get(fn, fn)
        if dep.cache and fn in dep_cache:
            _enforce_scopes(dep, dep_cache[fn])
            return dep_cache[fn]
        val = await resolve_callable(fn, req=req, query_multi=query_multi, headers_multi=headers_multi, cookies=cookies, path=path, receive=receive, path_param_names=path_param_names, dep_cache=dep_cache, cleanups=cleanups, dependency_overrides=overrides)
        _enforce_scopes(dep, val)
        if dep.cache:
            dep_cache[fn] = val
        elif dep_cache.__class__ is DepCache:
            dep_cache.uncached.append((fn, val))
        return val

    try:
        for s in specs:
            if s.kind=="request":
                out[s.name] = _as_request(req, s.annotation)
                continue
            if s.kind=="dep":
                if errors:  # no dependency runs for a request already known to be bad
                    _raise_collected(errors)
                out[s.name] = await resolve_dep_call(s.dep)
                continue
            if s.kind=="response":
                out[s.name] = get_sub_response(req)
                continue
            if s.kind=="background":
                out[s.name] = get_background(req)
                continue
            from_body = bool(validate_body_fn and body_param_names is not None and s.name in body_param_names)
            if from_body and body_failed:
                continue  # the body is validated as a whole, and its errors are already listed
            try:
                value = await _read_param_value(s, req=req, receive=receive, path=path, query_multi=query_multi, headers_multi=headers_multi, cookies=cookies, path_param_names=path_param_names, validate_body_fn=validate_body_fn, body_param_name=body_param_name, body_param_names=body_param_names, body_cache_ref=body_cache_ref)
                if s.check is not None and value is not None:
                    s.check(value)
            except HTTPError as exc:
                body_failed = body_failed or from_body
                _collect(errors, exc)
                continue
            out[s.name] = value
        if errors:
            _raise_collected(errors)
    except BaseException as exc:
        # Generator dependencies are closed, not thrown into: this is how one that holds a
        # transaction learns that the request failed.
        req.scope["cheema.handler_error"] = exc
        if getattr(req.scope.get("app"), "dependency_cleanup", False):
            await run_cleanups(cleanups, exc)
        else:
            await close_dependencies(cleanups, exc)
        raise
    return out, cleanups

async def resolve_callable(fn: Callable[..., Any], *, req, query_multi: Dict[str, list[str]], headers_multi: Dict[str, list[str]], cookies: Dict[str, str], path: Dict[str, str], receive, path_param_names: set[str], dep_cache: Dict[Callable, Any], cleanups: list[Callable[[], Any]], dependency_overrides: Optional[dict[Callable[..., Any], Callable[..., Any]]] = None):
    overrides = dependency_overrides or {}  # for what ``fn`` depends on: the caller has looked up ``fn``
    kwargs: dict[str, Any] = {}
    body_cache_ref = {"value": None}
    app = req.scope.get("app")
    validate_bodies = bool(getattr(app, "validate_dependency_bodies", False))
    errors: list = []
    for spec in callable_plan(fn):
        name = spec.name
        if spec.kind == "request":
            kwargs[name] = _as_request(req, spec.annotation)
            continue
        if spec.kind == "response":
            kwargs[name] = get_sub_response(req)
            continue
        if spec.kind == "background":
            kwargs[name] = get_background(req)
            continue
        if spec.kind == "dep":
            _raise_collected(errors)
            default = spec.dep
            dep_fn = overrides.get(default.call, default.call)
            if default.cache and dep_fn in dep_cache:
                _enforce_scopes(default, dep_cache[dep_fn])
                kwargs[name] = dep_cache[dep_fn]
                continue
            dep_val = await resolve_callable(dep_fn, req=req, query_multi=query_multi, headers_multi=headers_multi, cookies=cookies, path=path, receive=receive, path_param_names=path_param_names, dep_cache=dep_cache, cleanups=cleanups, dependency_overrides=overrides)
            _enforce_scopes(default, dep_val)
            if default.cache:
                dep_cache[dep_fn] = dep_val
            elif dep_cache.__class__ is DepCache:
                dep_cache.uncached.append((dep_fn, dep_val))
            kwargs[name] = dep_val
            continue
        try:
            # A model in a dependency comes from the body, as it does in a handler.
            model_body = (
                spec.kind == "auto" and spec.default is inspect._empty and name not in path_param_names
                and req.scope.get("method") in _BODY_METHODS and is_body_type(spec.annotation)
                and name not in query_multi
            )
            if model_body:
                await check_content_type(req, receive)
                body = await req.parse_payload(receive)
                if body is None:
                    _param_error("body", name, "Body required", "value_error.missing")
                wrapped = isinstance(body, dict) and isinstance(body.get(name), (dict, list))
                value = _validate_body_value(spec.annotation, body[name] if wrapped else body)
            else:
                value = await _read_param_value(spec, req=req, receive=receive, path=path, query_multi=query_multi, headers_multi=headers_multi, cookies=cookies, path_param_names=path_param_names, validate_body_fn=None, body_param_name=None, body_param_names=None, body_cache_ref=body_cache_ref)
                if validate_bodies and spec.kind == "param" and spec.param is not None and spec.param.source == "body" and spec.annotation is not inspect._empty and value is not None:
                    _TEXT_BODY.set(body_cache_ref.get("text", False))  # a dependency in between may have read it as raw bytes
                    value = _validate_body_value(spec.annotation, value)
            if spec.check is not None and value is not None:
                spec.check(value)
        except HTTPError as exc:
            _collect(errors, exc)
            continue
        kwargs[name] = value
    _raise_collected(errors)

    if is_pydantic_model_class(fn):
        result = await _make_pydantic(fn, kwargs, path_param_names)
    else:
        result = await call_callable(fn, **kwargs)
    full = bool(getattr(app, "dependency_cleanup", False))
    if inspect.isasyncgen(result):
        try:
            value = await anext(result)
        except StopAsyncIteration:
            raise HTTPError(500, "Dependency generator did not yield a value")
        async def _close_generator(gen=result):
            await gen.aclose()
        cleanups.append(_Cleanup(result, is_async=True) if full else _close_generator)
        return value
    if inspect.isgenerator(result):
        value = await _open_in_thread(lambda: next(result, _UNSET), result.close, cleanups)
        if value is _UNSET:
            raise HTTPError(500, "Dependency generator did not yield a value")
        async def _close_sync_generator(gen=result):
            await _finish_in_thread(gen.close)
        cleanups.append(_Cleanup(result, is_async=False) if full else _close_sync_generator)
        return value
    # Only what @contextmanager made: connections and files have __enter__ too, and are left alone.
    if full and isinstance(result, contextlib._AsyncGeneratorContextManager):
        value = await result.__aenter__()
        cleanups.append(_Cleanup(result, is_async=True, context=True))
        return value
    if full and isinstance(result, contextlib._GeneratorContextManager):
        value = await _open_in_thread(result.__enter__, result.gen.close, cleanups)
        cleanups.append(_Cleanup(result, is_async=False, context=True))
        return value
    return result

async def _make_pydantic(cls: Any, values: dict[str, Any], path_param_names: set[str]) -> Any:
    """A pydantic model used as a dependency. What the client got wrong is a 422."""
    sources = {}
    for spec in callable_plan(cls):
        if spec.kind in ("param", "auto"):
            sources[spec.name] = spec.param.source if spec.param is not None else "path" if spec.name in path_param_names else "query"
            # The signature stands in a marker for ``default_factory``. Left out, pydantic calls it.
            if type(spec.default).__name__ == "_HAS_DEFAULT_FACTORY_CLASS" and values.get(spec.name) is spec.default:
                del values[spec.name]
    try:
        return await call_callable(cls, **values)
    except Exception as exc:
        if not is_pydantic_validation_error(exc):
            raise
        errors = []
        for err in exc.errors(include_url=False):  # type: ignore[attr-defined]
            loc = list(err.get("loc") or ())
            source = sources.get(loc[0]) if loc else "query"
            if source is None:  # not something the client sends
                raise
            errors.append({"loc": [source, *loc], "msg": str(err.get("msg")), "type": str(err.get("type"))})
        raise HTTPError(422, "Validation Error", {"errors": errors})

def _extract_scopes_from_claims(value: Any):
    """What ``scope`` (text) or ``scopes`` (several) hold: keys of a token, or attributes of a user object."""
    def get(name: str) -> Any:
        return value.get(name) if isinstance(value, dict) else getattr(value, name, None)

    raw = get("scope")
    if isinstance(raw, str):
        return {s for s in raw.split() if s}
    raw2 = get("scopes")
    if isinstance(raw2, (list, tuple, set, frozenset)):
        # A scope may be an Enum member, whose text is "Scope.READ".
        return {str(s) for s in raw2} | {str(s.value) for s in raw2 if isinstance(s, Enum)}
    return set()

class _CheckedByCaller(Depends):
    """The user of ``require_scopes``, which checks the scopes itself, with its claim and ``any_of``."""

    __slots__ = ()


def _enforce_scopes(dep: Depends, value: Any):
    if isinstance(dep, _CheckedByCaller):
        return
    wanted = set(dep.scopes or [])
    if not wanted:
        return
    have = _extract_scopes_from_claims(value)
    missing = sorted(wanted - have)
    if missing:
        raise HTTPError(403, "Insufficient scope", {"required": sorted(wanted), "missing": missing})


def build_dependency_graph(call: Callable[..., Any], *, max_depth: int = 32, dependencies: Any = ()):
    """What ``call`` depends on. ``dependencies`` are others that run before it, such as a route's own."""
    path: list[int] = []
    shown: dict[int, bool] = {}

    def add(node: dict[str, Any], dep: Depends, depth: int):
        child = walk(dep.call, depth)  # type: ignore[arg-type]
        child["scopes"] = list(dep.scopes or [])
        child["cache"] = bool(dep.cache)
        node["deps"].append(child)

    def walk(fn: Callable[..., Any], depth: int):
        if depth > max_depth:
            return {"name": getattr(fn, "__name__", repr(fn)), "kind": "callable", "truncated": True, "deps": []}
        if id(fn) in path:
            return {"name": getattr(fn, "__name__", repr(fn)), "kind": "callable", "cycle": True, "deps": []}
        if shown.get(id(fn)):  # its own dependencies are listed where it came first
            return {"name": getattr(fn, "__name__", repr(fn)), "kind": "callable", "repeated": True, "deps": []}
        path.append(id(fn))
        try:
            return describe(fn, depth)
        finally:
            path.pop()

    def describe(fn: Callable[..., Any], depth: int):
        try:
            sig = resolved_signature(fn)
            params = sig.parameters
        except (TypeError, ValueError):
            params = {}
        node = {
            "name": getattr(fn, "__name__", repr(fn)),
            "kind": "callable",
            "deps": [],
            "params": [],
        }
        for dep in dependencies if depth == 0 else ():
            add(node, dep, depth + 1)
        for p in params.values():
            try:
                _ann, default = normalize_parameter(p.annotation, p.default)
            except TypeError:
                default = p.default
            if isinstance(default, Depends):
                add(node, default, depth + 1)
            else:
                node["params"].append({
                    "name": p.name,
                    "annotation": str(p.annotation),
                    "kind": p.kind.name.lower(),
                    "has_default": default is not inspect._empty,
                })
        shown[id(fn)] = bool(node["deps"])
        return node

    return walk(call, 0)


def format_dependency_graph(graph: dict[str, Any]):
    lines: list[str] = []

    def render_name(node: dict[str, Any]):
        name = node.get("name", "<callable>")
        flags = []
        if node.get("cycle"):
            flags.append("cycle")
        if node.get("repeated"):
            flags.append("shown above")
        if node.get("truncated"):
            flags.append("truncated")
        if node.get("scopes"):
            flags.append(f"scopes={node.get('scopes')}")
        if "cache" in node:
            flags.append(f"cache={node.get('cache')}")
        return f"{name}" + (f" ({', '.join(flags)})" if flags else "")

    def walk(node: dict[str, Any], prefix: str = "", is_last: bool = True, is_root: bool = False):
        if is_root:
            lines.append(render_name(node))
        else:
            branch = "`-- " if is_last else "|-- "
            lines.append(prefix + branch + render_name(node))
        deps = node.get("deps", []) or []
        child_prefix = prefix + ("    " if is_last else "|   ")
        for idx, child in enumerate(deps):
            walk(child, child_prefix, idx == len(deps) - 1, is_root=False)

    walk(graph, is_root=True)
    return "\n".join(lines)
