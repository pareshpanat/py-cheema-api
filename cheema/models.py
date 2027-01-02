from __future__ import annotations

import copy
import math
import re
import types
import typing
from collections import abc, deque
from collections.abc import Iterable
from contextvars import ContextVar
from dataclasses import MISSING, dataclass, is_dataclass
from dataclasses import fields as dataclass_fields
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import (
    Annotated,
    Any,
    Callable,
    ClassVar,
    Dict,
    Literal,
    NotRequired,
    Optional,
    Required,
    Union,
    get_args,
    get_origin,
)
from uuid import UUID

from .annotations import (
    class_annotations,
    inherited_annotations,
    is_unresolved,
    names_state,
    signature,
)
from .errors import HTTPError
from .pydantic_compat import (
    is_pydantic_model_class,
    is_pydantic_model_instance,
    pydantic_model_json_schema,
    validate_pydantic_model,
)

_MISSING = object()


class _ValidatedModel(dict):
    """Validated Model data: dict-compatible, plus item.field attribute access."""

    __slots__ = ()

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None


@dataclass(frozen=True, slots=True)
class FieldInfo:
    min_len: Optional[int] = None
    max_len: Optional[int] = None
    ge: Optional[float] = None
    le: Optional[float] = None
    gt: Optional[float] = None
    lt: Optional[float] = None
    multiple_of: Optional[float] = None
    min_items: Optional[int] = None
    max_items: Optional[int] = None
    regex: Optional[str] = None
    discriminator: Optional[str] = None
    alias: Optional[str] = None


def field(*, min_len=None, max_len=None, ge=None, le=None, gt=None, lt=None, multiple_of=None, min_items=None, max_items=None, regex=None, discriminator=None, alias=None) -> Any:
    return FieldInfo(min_len=min_len, max_len=max_len, ge=ge, le=le, gt=gt, lt=lt, multiple_of=multiple_of, min_items=min_items, max_items=max_items, regex=regex, discriminator=discriminator, alias=alias)


def field_validator(*field_names: str, mode: str = "after"):
    mode = mode.lower().strip()
    if mode not in ("before", "after"):
        raise ValueError("field_validator mode must be 'before' or 'after'")

    def deco(fn):
        # ``@classmethod`` below this decorator: the mark has to be on the function inside it.
        getattr(fn, "__func__", fn).__cheema_field_validator__ = {"fields": tuple(field_names), "mode": mode}
        return fn

    return deco


def model_validator(*, mode: str = "after"):
    mode = mode.lower().strip()
    if mode not in ("before", "after"):
        raise ValueError("model_validator mode must be 'before' or 'after'")

    def deco(fn):
        getattr(fn, "__func__", fn).__cheema_model_validator__ = {"mode": mode}
        return fn

    return deco


class Model:
    @classmethod
    def schema(cls) -> Dict[str, Any]:
        return model_to_json_schema(cls)


def _validation_error(loc: list[Any], msg: str, typ: str, ctx: Optional[dict[str, Any]] = None):
    error = {"loc": list(loc), "msg": msg, "type": typ}
    if ctx:
        error["ctx"] = ctx
    raise HTTPError(422, "Validation Error", {"errors": [error]})


def _with_prefixed_loc(exc: HTTPError, prefix: list[Any]):
    if exc.status != 422:
        raise exc
    detail = exc.detail
    if isinstance(detail, dict) and isinstance(detail.get("errors"), list):
        patched = []
        for err in detail["errors"]:
            if isinstance(err, dict):
                loc = err.get("loc", [])
                if not isinstance(loc, list):
                    loc = [loc]
                patched.append({**err, "loc": [*prefix, *loc]})
            else:
                patched.append({"loc": list(prefix), "msg": str(err), "type": "value_error"})
        raise HTTPError(422, "Validation Error", {"errors": patched})
    _validation_error(prefix, exc.message, "value_error", {"detail": detail})


def _union_args(tp):
    origin = get_origin(tp)
    if origin in (Union, types.UnionType):
        return get_args(tp)
    return ()


def _split_annotated(tp):
    if get_origin(tp) is Annotated:
        args = get_args(tp)
        base = args[0]
        meta = args[1:]
        fi = next((m for m in meta if isinstance(m, FieldInfo)), None)
        return base, fi
    return tp, None


def is_optional(tp) -> bool:
    return type(None) in _union_args(tp)


def unwrap_optional(tp):
    args = [a for a in _union_args(tp) if a is not type(None)]
    if args:
        if len(args) == 1:
            return args[0]
        return Union[tuple(args)]
    return tp


def _model_config(model_cls: type[Model]) -> dict[str, Any]:
    cfg = getattr(model_cls, "model_config", {})
    return cfg if isinstance(cfg, dict) else {}


def _get_populate_by_name(model_cls: type[Model]) -> bool:
    return bool(_model_config(model_cls).get("populate_by_name", True))


def _get_schema_by_alias(model_cls: type[Model]) -> bool:
    return bool(_model_config(model_cls).get("schema_by_alias", False))


# Set while a single ``response_model`` validates a reply.
_REPLY: ContextVar[bool] = ContextVar("cheema_reply_validation", default=False)
# Set for each request to an app made with ``validate_annotated=True``.
_CHECK_ANNOTATED: ContextVar[bool] = ContextVar("cheema_check_annotated", default=False)
# Set while a union of several types is tried: which member takes a value decides what the
# handler gets, so wrapped members are left to match as they always have.
_IN_UNION: ContextVar[bool] = ContextVar("cheema_in_union", default=False)
# Set by ``Request.parse_payload`` for a body that isn't JSON: a form, text or raw bytes.
_TEXT_BODY: ContextVar[bool] = ContextVar("cheema_text_body", default=False)
_TEXT_SOURCES = frozenset({"query", "header", "cookie", "form", "path", "file"})

# The types that hold one plain value.
_PLAIN_TYPES = (str, int, float, bool, bytes, Decimal, datetime, date, time, UUID)


def _is_plain(tp: Any, depth: int = 0) -> bool:
    """A plain value, or a list, dict or ``| None`` of one: no model, dataclass, upload or union."""
    if depth > 8:
        return False
    tp = _split_annotated(tp)[0]
    if isinstance(tp, type):
        if tp in _TYPE_VALIDATORS:
            return False
        return tp in _PLAIN_TYPES or tp in (list, dict) or issubclass(tp, Enum)
    origin = get_origin(tp)
    args = get_args(tp)
    if origin is Literal:
        return True
    if origin is list:
        return not args or _is_plain(args[0], depth + 1)
    if origin is dict:
        return len(args) != 2 or _is_plain(args[1], depth + 1)
    members = [a for a in _union_args(tp) if a is not type(None)]
    return len(members) == 1 and _is_plain(members[0], depth + 1)


# What ``_plain_inside`` found for each ``Annotated`` type, so that a long list looks it up once.
_PLAIN_INSIDE: dict[Any, Optional[tuple[Any, Optional[FieldInfo]]]] = {}


def _plain_inside(tp: Any) -> Optional[tuple[Any, Optional[FieldInfo]]]:
    """``(type, constraints)`` of an ``Annotated`` plain value, else ``None``."""
    try:
        return _PLAIN_INSIDE[tp]
    except KeyError:
        keep = len(_PLAIN_INSIDE) < 4096
    except TypeError:  # it holds something unhashable
        keep = False
    inner, fi = _split_annotated(tp)
    counted = fi is not None and not (fi.min_items is None and fi.max_items is None)
    # Of a bare list or dict only the length can be checked.
    out = (inner, fi) if _is_plain(inner) and (counted or unwrap_optional(inner) not in (list, dict)) else None
    if keep:
        _PLAIN_INSIDE[tp] = out
    return out


def _unqualified(tp: Any) -> Any:
    """A typed dict key's type without ``Required`` or ``NotRequired``, on either side of ``Annotated``."""
    if get_origin(tp) in (Required, NotRequired):
        return get_args(tp)[0]
    if get_origin(tp) is Annotated:
        inner = get_args(tp)[0]
        if get_origin(inner) in (Required, NotRequired):
            return Annotated[(get_args(inner)[0], *tp.__metadata__)]
    return tp


def _key_type(hint: Any) -> Any:
    """What ``validate_annotated=True`` checks a typed dict key against.

    ``NotRequired[Annotated[...]]`` counts as ``Annotated[...]``. A ``NotRequired`` list or dict
    is left as it is: checking it would mean building it anew, which can change what arrives.
    """
    bare = _unqualified(hint)
    if bare is hint:
        return hint
    members = [a for a in _union_args(bare) if a is not type(None)]
    leaf = members[0] if len(members) == 1 else bare
    return bare if get_origin(leaf) is Annotated and _is_plain(leaf) else hint


def unchecked_annotated(tp: Any, memo: Optional[dict[type, bool]] = None) -> bool:
    """Whether ``validate_annotated=True`` checks something in a body of this type that isn't checked without it.

    ``memo`` keeps what was found per class, for a caller that asks about many types.
    """
    memo = {} if memo is None else memo
    seen: set[type] = set()
    while get_origin(tp) is Annotated or type(tp).__name__ == "TypeAliasType":  # a body's own limits always count
        tp = tp.__value__ if type(tp).__name__ == "TypeAliasType" else get_args(tp)[0]
    found = _unchecked_in(tp, seen, memo)
    if not found:  # everything reachable was looked at
        memo.update(dict.fromkeys(seen, False))
    return found


def _unchecked_in(tp: Any, seen: set[type], memo: dict[type, bool]) -> bool:
    if get_origin(tp) is Annotated:
        return _plain_inside(tp) is not None
    union = _union_args(tp)
    if union:
        members = [a for a in union if a is not type(None)]
        return len(members) == 1 and _unchecked_in(members[0], seen, memo)
    if get_origin(tp) in (list, dict):
        args = get_args(tp)
        return bool(args) and _unchecked_in(args[-1], seen, memo)
    if not isinstance(tp, type):
        return False
    if tp in memo:
        return memo[tp]
    if tp in seen:
        return False
    seen.add(tp)
    if issubclass(tp, Model):  # a field's own ``Annotated`` is checked either way; what is inside it may not be
        hints = [_split_annotated(hint)[0] for hint in _model_fields(tp).values()]
    elif _is_typed_dict_class(tp):
        hints = [_key_type(hint) for hint in class_annotations(tp).values()]
    elif is_dataclass(tp):
        annotations = inherited_annotations(tp)
        hints = [annotations.get(f.name, f.type) for f in dataclass_fields(tp) if f.init]
    else:
        return False
    found = any(_unchecked_in(hint, seen, memo) for hint in hints)
    if found:
        memo[tp] = True
    return found


def _check_annotated(name: str, val: Any, tp: Any, fi: Optional[FieldInfo], loc: list[Any]) -> None:
    """Refuse a value that doesn't fit the type inside ``Annotated``. The value stays as it was sent."""
    union = _union_args(tp)
    if val is None and type(None) in union:
        return
    if union:  # ``Annotated[int | None, field(gt=0)]``: the constraints are the int's
        tp = next(a for a in union if a is not type(None))
    validate_value(name, val, tp, fi, loc=loc)


def _checks_annotated(loc: list[Any]) -> bool:
    """Whether ``Annotated`` values at ``loc`` are to be checked: the app asks for it, and this is a JSON body."""
    return _CHECK_ANNOTATED.get() and not (_REPLY.get() or _IN_UNION.get() or _TEXT_BODY.get() or loc[0] in _TEXT_SOURCES)


def _is_class_var(annotation: Any) -> bool:
    if isinstance(annotation, str):  # one that names something not defined yet
        return annotation.split("[", 1)[0].strip() in ("ClassVar", "typing.ClassVar")
    return annotation is ClassVar or get_origin(annotation) is ClassVar


def _model_fields(model_cls: type[Model]) -> dict[str, Any]:
    """The fields a model is validated and described with.

    ``model_config = {"inherit_fields": True}`` adds the fields of parent models.
    """
    own = class_annotations(model_cls)
    if not _model_config(model_cls).get("inherit_fields"):
        return own
    return {n: t for n, t in inherited_annotations(model_cls).items() if n in own or not _is_class_var(t)}


def _reply_only_fields(model_cls: type[Model]) -> dict[str, Any]:
    """Parent fields that a reply keeps although requests don't use them.

    That is the case when ``inherit_fields`` isn't set either way.
    """
    if "inherit_fields" in _model_config(model_cls):
        return {}
    own = class_annotations(model_cls)
    return {n: t for n, t in inherited_annotations(model_cls).items() if n not in own and not _is_class_var(t)}


def _bind_validator(fn: Any, model_cls: type[Model]) -> Any:
    """``fn`` as a call with the value alone, whether or not it was written with a ``cls`` first."""
    if isinstance(fn, classmethod):
        return fn.__get__(None, model_cls)
    if isinstance(fn, staticmethod):
        fn = fn.__func__
    try:
        takes = signature(fn)
        takes.bind(model_cls, None)
    except (TypeError, ValueError):  # it takes the value only, or is a builtin that doesn't say
        return fn
    try:
        takes.bind(None)
    except TypeError:
        return lambda value: fn(model_cls, value)
    if next(iter(takes.parameters)) in ("cls", "self"):
        return lambda value: fn(model_cls, value)

    def either(value: Any) -> Any:  # such as ``def positive(value, allow_zero=False)``
        try:
            return fn(model_cls, value)
        except TypeError:
            return fn(value)

    return either


def _marked_functions(model_cls: type[Model], mark: str) -> list[tuple[Any, dict[str, Any]]]:
    """The validators of a model and its parents, parents' first.

    Each counts once, and one that a subclass defines again is replaced.
    """
    found: dict[str, tuple[Any, dict[str, Any]]] = {}
    for cls in reversed(model_cls.__mro__):
        for name in sorted(vars(cls)):
            obj = vars(cls)[name]
            meta = getattr(getattr(obj, "__func__", obj), mark, None)
            if not isinstance(meta, dict):
                continue
            found.pop(name, None)
            found[name] = (_bind_validator(obj, model_cls), meta)
    return list(found.values())


def _collect_field_validators(model_cls: type[Model]):
    out: dict[str, dict[str, list[Any]]] = {}
    for fn, meta in _marked_functions(model_cls, "__cheema_field_validator__"):
        for field_name in meta.get("fields", ()):
            bucket = out.setdefault(field_name, {"before": [], "after": []})
            bucket[meta.get("mode", "after")].append(fn)
    return out


def _collect_model_validators(model_cls: type[Model]):
    out: dict[str, list[Any]] = {"before": [], "after": []}
    for fn, meta in _marked_functions(model_cls, "__cheema_model_validator__"):
        out[meta.get("mode", "after")].append(fn)
    return out


# A default that holds more than this is a lookup table: copying it would slow every request down.
_LARGE_DEFAULT = 1000
# Values that are safe to hand to every request.
_PLAIN = frozenset({type(None), str, int, float, bool, bytes, complex, Decimal, datetime, date, time, UUID})


def _copied(value: Any) -> Any:
    """``value`` with its lists, dicts and sets made anew. Other objects, a connection say, stay shared."""
    cls = value.__class__
    if cls in _PLAIN:
        return value
    if cls is list:
        return [_copied(v) for v in value]
    if cls is dict or cls is _ValidatedModel:
        return cls((k, _copied(v)) for k, v in list(value.items()))  # a list, as another thread may be adding to it
    if cls is set:
        return set(value)
    if cls is tuple:
        items = [_copied(v) for v in value]
        return value if all(a is b for a, b in zip(items, value)) else tuple(items)
    if isinstance(value, (list, dict, set, deque, bytearray)):
        if cls.__module__ not in ("builtins", "collections"):
            return value  # a class of the app's own, such as ``class Store(dict)``, is an object it means to share
        new = copy.copy(value)
        if cls is not bytearray:
            for k, v in list(new.items() if isinstance(new, dict) else enumerate(new)):
                new[k] = _copied(v)
        return new
    if is_pydantic_model_instance(value):
        new = copy.copy(value)
        for held in (new.__dict__, new.__pydantic_extra__, new.__pydantic_private__):
            for k, v in list((held or {}).items()):
                held[k] = _copied(v)
        return new
    if is_dataclass(value) and not isinstance(value, type):
        new = None
        for f in dataclass_fields(value):
            old = getattr(value, f.name, None)
            made = _copied(old)
            if made is not old:
                new = copy.copy(value) if new is None else new
                object.__setattr__(new, f.name, made)
        return value if new is None else new
    return value


def _is_large(value: Any) -> bool:
    inner: Any
    waiting, found = [value], 0
    while waiting and found <= _LARGE_DEFAULT:
        value = waiting.pop()
        if isinstance(value, dict):
            inner = value.values()
        elif is_dataclass(value) and not isinstance(value, type):
            inner = [getattr(value, f.name, None) for f in dataclass_fields(value)]
        elif is_pydantic_model_instance(value):
            inner = value.__dict__.values()
        else:
            inner = value if isinstance(value, (list, tuple, set, deque)) else ()
        found += len(inner)
        if found <= _LARGE_DEFAULT:
            waiting += inner
    return found > _LARGE_DEFAULT


def default_copier(default: Any) -> Any:
    """What makes a request's own copy of a default, or ``None`` when one object can serve them all.

    Without it a handler that appends to a default list changes it for everyone.
    """
    if default.__class__ in _PLAIN:
        return None
    try:
        if _is_large(default) or _copied(default) is default:
            return None
    except Exception:  # something in it can't be copied
        return None
    if default.__class__ in (list, dict, set) and all(v.__class__ in _PLAIN for v in (default.values() if isinstance(default, dict) else default)):
        return lambda: default.copy() if len(default) <= _LARGE_DEFAULT else default

    def make() -> Any:
        # Asked again each time: a lookup table may be filled when the app starts.
        try:
            return default if _is_large(default) else _copied(default)
        except Exception:  # and may hold something by now that can't be copied
            return default

    return make


def _own_default(default: Any) -> Any:
    """A dataclass field's default, for one request."""
    if default.__class__ in _PLAIN:
        return default
    from .deps import Param  # it imports this module

    if isinstance(default, Param):
        default = default.default
    elif isinstance(default, FieldInfo):
        default = None
    make = default_copier(default)
    return default if make is None else make()


def _class_default(model_cls: type[Model], name: str) -> Any:
    """What the class sets for a field: its default or ``field()``, or ``_MISSING``."""
    for cls in model_cls.__mro__:
        # A field may be named ``schema``, or like something every class has, such as ``mro``.
        if cls is not Model and cls is not object and name in vars(cls):
            break
    else:
        return _MISSING
    value = getattr(model_cls, name, _MISSING)
    from .deps import Param  # it imports this module

    # ``x: int = Body(ge=1)`` is meant for a handler parameter. Only its default counts here.
    return value.default if isinstance(value, Param) else value


_VALIDATOR_CACHE: Dict[type, Any] = {}
# Validators of models that name something not defined yet: kept until more names exist.
_PROVISIONAL: Dict[type, tuple[Any, Any]] = {}
_TYPE_VALIDATORS: dict[type, dict[str, list[Any]]] = {}


def type_validator(tp: type, *, mode: str = "after"):
    mode = mode.lower().strip()
    if mode not in ("before", "after"):
        raise ValueError("type_validator mode must be 'before' or 'after'")
    if not isinstance(tp, type):
        raise TypeError("type_validator target must be a type")

    def deco(fn):
        bucket = _TYPE_VALIDATORS.setdefault(tp, {"before": [], "after": []})
        bucket[mode].append(fn)
        _FAST_MODELS.clear()  # fast paths bypass type validators; rebuild lazily
        _PLAIN_INSIDE.clear()  # a type with its own validator isn't a plain value
        return fn

    return deco


class _Slow(Exception):
    """Raised by fast-path validators on anything unusual (bad input, constraint hit).

    The caller then re-runs the original, fully-featured validation path, which
    produces the exact error (message, type, loc). The fast path therefore never
    has to build error objects or track `loc`, and success results are identical.
    """


# model class -> fast validator (callable) or None when the model is not eligible.
_FAST_MODELS: dict[type, Any] = {}
_FAST_BUILDING: set[type] = set()


def _fast_model(model_cls: type[Model]):
    try:
        return _FAST_MODELS[model_cls]
    except KeyError:
        pass
    if model_cls in _FAST_BUILDING:  # self-referential model: use the slow path
        return None
    held = _PROVISIONAL.get(model_cls)
    if held is not None and held[0] == names_state(model_cls):
        return None  # no new names since its annotations were last read
    if any(is_unresolved(a) for a in _model_fields(model_cls).values()):
        return None  # ask again once the class it names exists
    _FAST_BUILDING.add(model_cls)
    try:
        try:
            fn = _build_fast_model(model_cls)
        except Exception:
            fn = None
    finally:
        _FAST_BUILDING.discard(model_cls)
    _FAST_MODELS[model_cls] = fn
    return fn


def _build_fast_model(model_cls: type[Model]):
    """Build a single-pass validator, or None if the model needs the general path.

    Models with field/model validators keep the general path (their hooks may have
    side effects and must run exactly once).
    """
    mv = _collect_model_validators(model_cls)
    if mv["before"] or mv["after"] or _collect_field_validators(model_cls):
        return None
    populate_by_name = _get_populate_by_name(model_cls)
    steps = []
    for name, tp in _model_fields(model_cls).items():
        base_tp, ann_fi = _split_annotated(tp)
        dv = _class_default(model_cls, name)
        fi = None
        default = _MISSING
        if isinstance(dv, FieldInfo):
            fi = dv
        elif dv is not _MISSING:
            default = dv
        if ann_fi is not None:
            fi = ann_fi
        node = _fast_node(unwrap_optional(base_tp), fi)
        if node is None:
            return None
        alias = fi.alias if fi is not None and fi.alias else None
        steps.append((name, alias, node, is_optional(base_tp), default))
    steps = tuple(steps)
    reply_only = _reply_only_fields(model_cls)
    reply_filters: dict[str, Any] = {}

    return _generate_fast_model(model_cls, steps, populate_by_name, reply_only, reply_filters)


# For an exact value of the field's type the generated code needs no call; anything else
# (a subclass, an int for a float, bad input) goes to the field's own validator.
_INLINE_CHECKS = {
    "str": "{v}.__class__ is not str",
    "int": "{v}.__class__ is not int",
    "float": "{v}.__class__ is not float",
    "bool": "{v} is not True and {v} is not False",
}


def _generate_fast_model(model_cls: type[Model], steps: tuple, populate_by_name: bool, reply_only: Any, reply_filters: dict[str, Any]):
    """Write out ``steps`` as one Python function, built once per model.

    A loop over the fields with a call for each one costs more than the checks themselves.
    Field names, defaults and validators are passed in as variables: no text from the model
    is put into the source.
    """
    namespace: dict[str, Any] = {
        "_Slow": _Slow, "_Model": _ValidatedModel, "_REPLY": _REPLY, "_add": _add_reply_only_fields,
        "_cls": model_cls, "_only": reply_only, "_filters": reply_filters,
    }
    lines = ["def fast(raw):", "    if not isinstance(raw, dict):", "        raise _Slow", "    out = _Model()"]
    for i, (name, alias, node, optional, default) in enumerate(steps):
        namespace[f"name{i}"] = name
        namespace[f"node{i}"] = node
        namespace[f"default{i}"] = default
        if alias:
            namespace[f"alias{i}"] = alias
        keys = [f"name{i}"] if not alias else [f"alias{i}", f"name{i}"] if populate_by_name else [f"alias{i}"]
        for position, key in enumerate(keys):
            lines.append(f"    {'elif' if position else 'if'} {key} in raw:")
            lines.append(f"        v = raw[{key}]")
            lines += _field_lines(i, node, optional)
        lines.append("    else:")
        if default is not _MISSING:
            make = default_copier(default)
            if make is not None:
                namespace[f"make{i}"] = make
            lines.append(f"        out[name{i}] = default{i}" if make is None else f"        out[name{i}] = make{i}()")
        elif optional:
            lines.append(f"        out[name{i}] = None")
        else:
            lines.append("        raise _Slow")
    if reply_only:
        lines += ["    if _REPLY.get():", "        _add(_cls, _only, _filters, raw, out)"]
    lines.append("    return out")
    exec(compile("\n".join(lines), f"<cheema validator for {model_cls.__qualname__}>", "exec"), namespace)
    return namespace["fast"]


def _field_lines(i: int, node: Any, optional: bool) -> list[str]:
    """The lines that check ``v`` and store it as field number ``i``."""
    kind = getattr(node, "_inline", None)
    if kind == "any":
        return [f"        out[name{i}] = v"]
    check = _INLINE_CHECKS.get(kind) if kind else None
    if check is None:
        value = f"None if v is None else node{i}(v)" if optional else f"node{i}(v)"
        return [f"        out[name{i}] = {value}"]
    condition = check.format(v="v")
    if optional:
        condition = f"v is not None and ({condition})"
    return [f"        if {condition}:", f"            v = node{i}(v)", f"        out[name{i}] = v"]


def _fast_node(tp: Any, fi: Optional[FieldInfo]):
    """Compile `tp` (+ constraints) into `f(value) -> validated value | raise _Slow`.

    Returns None when `tp` is not covered; the owner then uses the general path.
    Mirrors validate_value() semantics for the covered types.
    """
    if tp is Any:
        def anything(v):
            return v

        anything._inline = "any"
        return anything
    if not isinstance(tp, type) and get_origin(tp) not in (list, dict, Literal):
        return None
    if isinstance(tp, type) and tp in _TYPE_VALIDATORS:
        return None
    if isinstance(tp, type):
        if issubclass(tp, Model):
            return _fast_model(tp)
        if is_pydantic_model_class(tp) or _is_typed_dict_class(tp) or is_dataclass(tp):
            return None

    origin = get_origin(tp)
    args = get_args(tp)
    if origin is Literal:
        allowed = tuple(args)

        def lit(v):
            if v not in allowed:
                raise _Slow
            return v

        return lit
    if origin is list:
        inner = _fast_node(args[0], None) if args else (lambda v: v)
        if inner is None:
            return None
        lo = fi.min_items if fi else None
        hi = fi.max_items if fi else None
        # Items of exactly this class pass unchanged, so a list of them is just copied.
        exact = {"str": str, "int": int, "float": float, "bool": bool}.get(getattr(inner, "_inline", None))

        def lst(v):
            if not isinstance(v, list):
                raise _Slow
            if (lo is not None and len(v) < lo) or (hi is not None and len(v) > hi):
                raise _Slow
            if exact is not None and v.__class__ is list:
                for x in v:
                    if x.__class__ is not exact:
                        break
                else:
                    return v[:]
            return [inner(x) for x in v]

        return lst
    if origin is dict:
        inner = _fast_node(args[1], None) if len(args) == 2 else (lambda v: v)
        if inner is None:
            return None
        least, most = (fi.min_items, fi.max_items) if fi else (None, None)

        def dct(v):
            if not isinstance(v, dict):
                raise _Slow
            if (least is not None and len(v) < least) or (most is not None and len(v) > most):
                raise _Slow
            return {str(k): inner(x) for k, x in v.items()}

        return dct
    if origin is not None or not isinstance(tp, type):
        return None  # unions, Annotated, other generics

    if issubclass(tp, Enum):
        def enm(v):
            try:
                return tp(v)
            except Exception:
                raise _Slow from None

        return enm
    if tp is str:
        lo, hi = (fi.min_len, fi.max_len) if fi else (None, None)
        rx = re.compile(fi.regex).search if fi and fi.regex is not None else None
        if lo is None and hi is None and rx is None:
            def s(v):
                if v.__class__ is str or isinstance(v, str):
                    return v
                raise _Slow

            s._inline = "str"
        else:
            def s(v):
                if not isinstance(v, str):
                    raise _Slow
                if (lo is not None and len(v) < lo) or (hi is not None and len(v) > hi):
                    raise _Slow
                if rx is not None and rx(v) is None:
                    raise _Slow
                return v
        return s
    if tp is int or tp is float:
        if fi and fi.multiple_of is not None:
            return None
        ge, le, gt, lt = (fi.ge, fi.le, fi.gt, fi.lt) if fi else (None, None, None, None)
        constrained = any(c is not None for c in (ge, le, gt, lt))
        is_int = tp is int
        if not is_int:  # a float compares with a Decimal limit as the number that was written
            ge, le, gt, lt = (float(c) if isinstance(c, Decimal) else c for c in (ge, le, gt, lt))

        def num(v):
            c = v.__class__
            if c is int:
                pass
            elif c is float:
                if is_int:
                    raise _Slow
            elif c is bool or not isinstance(v, (int,) if is_int else (int, float)):
                raise _Slow
            if not is_int:
                try:
                    v = float(v)
                except OverflowError:
                    raise _Slow from None
            if constrained:  # ``not v >= ge``: NaN is within no limit
                if (ge is not None and not v >= ge) or (le is not None and not v <= le) or (gt is not None and not v > gt) or (lt is not None and not v < lt):
                    raise _Slow
            return v

        if not constrained:
            num._inline = "int" if is_int else "float"
        return num
    if tp is bool:
        def b(v):
            if v is True or v is False:
                return v
            raise _Slow

        b._inline = "bool"
        return b
    if tp is bytes:
        shortest, longest = (fi.min_len, fi.max_len) if fi else (None, None)

        def by(v):
            if isinstance(v, str):
                try:
                    v = v.encode("utf-8")
                except UnicodeEncodeError:
                    raise _Slow from None
            elif not isinstance(v, bytes):
                raise _Slow
            if (shortest is not None and len(v) < shortest) or (longest is not None and len(v) > longest):
                raise _Slow
            return v

        return by
    if tp is datetime or tp is date or tp is time or tp is UUID:
        def parsed(v):
            if not isinstance(v, str):
                # Already the right type (e.g. a handler returning datetime.now()).
                # A datetime is also a date, so date fields go the slow way to check it.
                if type(v) is tp or (tp is not date and isinstance(v, tp)):
                    return v
                raise _Slow
            try:
                if tp is datetime:
                    return datetime.fromisoformat(v.replace("Z", "+00:00"))
                if tp is UUID:
                    return UUID(v)
                return tp.fromisoformat(v)
            except ValueError:
                raise _Slow from None

        return parsed
    if tp is Decimal or (fi and (fi.min_items is not None or fi.max_items is not None)):
        return None
    return lambda v: v  # unknown plain type: validate_value passes it through untouched


def compile_model_validator(model_cls: type[Model]):
    if model_cls in _VALIDATOR_CACHE:
        return _VALIDATOR_CACHE[model_cls]
    held = _PROVISIONAL.get(model_cls)
    if held is not None and held[0] == names_state(model_cls):
        return held[1]

    annotations = _model_fields(model_cls)
    # A field that names a class defined later is not kept, or it would go unchecked for good.
    complete = not any(is_unresolved(a) for a in annotations.values())
    reply_only = _reply_only_fields(model_cls)
    reply_filters: dict[str, Any] = {}
    populate_by_name = _get_populate_by_name(model_cls)
    field_validators = _collect_field_validators(model_cls)
    model_validators = _collect_model_validators(model_cls)

    compiled = []
    none: dict[str, list[Any]] = {"before": [], "after": []}
    for name, tp in annotations.items():
        base_tp, ann_fi = _split_annotated(tp)
        dv = _class_default(model_cls, name)
        fi = None
        real_default = _MISSING
        if isinstance(dv, FieldInfo):
            fi = dv
        elif dv is not _MISSING:
            real_default = dv
        if ann_fi is not None:
            fi = ann_fi
        alias = fi.alias if fi is not None and fi.alias else None
        hooks = field_validators.get(name, none)
        compiled.append((
            name, alias, unwrap_optional(base_tp), is_optional(base_tp), fi,
            real_default, default_copier(real_default), hooks["before"], hooks["after"],
        ))
    # A ``ClassVar`` belongs to the class: a client can't set it.
    class_vars = set() if _model_config(model_cls).get("class_var_fields") else {name for name, tp in annotations.items() if _is_class_var(_split_annotated(tp)[0])}

    def inner(data: Any, *, loc_prefix: tuple[Any, ...] = (), try_fast: bool = True):
        if try_fast:
            fast = _FAST_MODELS.get(model_cls, _MISSING)
            if fast is _MISSING:
                fast = _fast_model(model_cls)
            if fast is not None:
                try:
                    return fast(data)
                except _Slow:
                    pass  # re-run below to produce the exact error
        raw = data
        for fn in model_validators["before"]:
            try:
                raw = _run_validator(fn, raw)
            except HTTPError as exc:
                _with_prefixed_loc(exc, list(loc_prefix))
            except Exception as exc:
                _validation_error(list(loc_prefix) or ["body"], str(exc), "value_error.model_validator")

        if raw is None:
            _validation_error(list(loc_prefix) or ["body"], "Body required", "type_error.none_not_allowed")
        if not isinstance(raw, dict):
            _validation_error(list(loc_prefix) or ["body"], "Input should be an object", "type_error.object")

        out = _ValidatedModel()
        errors: list = []  # one field's error doesn't hide the next one's
        for field_name, alias, base, optional, fi, default_value, make_default, before, after in compiled:
            if field_name in class_vars:
                if default_value is _MISSING:
                    # A reply may still carry a value for it; a request's is ignored.
                    if not (_REPLY.get() and (field_name in raw or alias in raw)):
                        continue
                elif not _REPLY.get():
                    out[field_name] = default_value if make_default is None else make_default()
                    continue
            try:
                present = False
                source_key = field_name
                if alias:
                    if alias in raw:
                        present = True
                        source_key = alias
                    elif populate_by_name and field_name in raw:
                        present = True
                        source_key = field_name
                elif field_name in raw:
                    present = True
                    source_key = field_name

                if not present:
                    if default_value is not _MISSING:
                        out[field_name] = default_value if make_default is None else make_default()
                        continue
                    if optional:
                        out[field_name] = None
                        continue
                    missing_key = alias or field_name
                    _validation_error([*loc_prefix, missing_key], "Field required", "value_error.missing")

                value = raw[source_key]
                field_loc = [*loc_prefix, source_key]
                if value is None and optional:
                    out[field_name] = None
                    continue

                parsed = value
                for fn in before:
                    try:
                        parsed = _run_validator(fn, parsed)
                    except HTTPError as exc:
                        _with_prefixed_loc(exc, field_loc)
                    except Exception as exc:
                        _validation_error(field_loc, str(exc), "value_error.field_validator")

                parsed = validate_value(field_name, parsed, base, fi, loc=field_loc)

                for fn in after:
                    try:
                        parsed = _run_validator(fn, parsed)
                    except HTTPError as exc:
                        _with_prefixed_loc(exc, field_loc)
                    except Exception as exc:
                        _validation_error(field_loc, str(exc), "value_error.field_validator")

                out[field_name] = parsed
            except HTTPError as exc:
                detail = exc.detail
                if exc.status != 422 or not isinstance(detail, dict) or not isinstance(detail.get("errors"), list):
                    raise
                errors.extend(detail["errors"])
        if errors:
            raise HTTPError(422, "Validation Error", {"errors": errors})

        if reply_only and _REPLY.get():
            _add_reply_only_fields(model_cls, reply_only, reply_filters, raw, out)

        result = out
        for fn in model_validators["after"]:
            try:
                maybe = _run_validator(fn, result)
                if maybe is not None:
                    result = maybe
            except HTTPError as exc:
                _with_prefixed_loc(exc, list(loc_prefix))
            except Exception as exc:
                _validation_error(list(loc_prefix) or ["body"], str(exc), "value_error.model_validator")
        return result

    def validate(data: Any, *, loc_prefix: tuple[Any, ...] = ()):
        fast = _FAST_MODELS.get(model_cls, _MISSING)
        if fast is _MISSING:
            fast = _fast_model(model_cls)
        if fast is not None:
            try:
                return fast(data)
            except _Slow:
                pass
        token = _TRIED.set(_Tried()) if _TRIED.get() is None else None
        try:
            return inner(data, loc_prefix=loc_prefix, try_fast=False)
        except RecursionError:
            _nested_too_deeply(loc_prefix)
        finally:
            if token is not None:
                _TRIED.reset(token)

    validate.inner = inner  # type: ignore[attr-defined]  # for a model inside another value
    if complete:
        _VALIDATOR_CACHE[model_cls] = validate
        _PROVISIONAL.pop(model_cls, None)
    else:
        _PROVISIONAL[model_cls] = (names_state(model_cls), validate)
    return validate


def _add_reply_only_fields(model_cls: type[Model], fields: dict[str, Any], filters: dict[str, Any], raw: dict, out: dict) -> None:
    """Copy the parent fields of a reply across.

    They are not validated, so a reply that was sent before is still sent. Models inside them
    keep only their declared keys.
    """
    from .response_filter import compile_response_filter  # it imports this module

    for name, tp in fields.items():
        default = _class_default(model_cls, name)
        info = default if isinstance(default, FieldInfo) else _split_annotated(tp)[1]
        alias = info.alias if info is not None else None
        if alias and alias in raw:
            value = raw[alias]
        elif name in raw:
            value = raw[name]
        elif default is not _MISSING and not isinstance(default, FieldInfo):
            out[name] = _own_default(default)
            continue
        else:
            continue
        if name not in filters:
            filters[name] = None if is_unresolved(tp) else compile_response_filter(tp)
        keep = filters[name]
        out[name] = value if keep is None else keep(value)


def _run_validator(fn: Any, value: Any) -> Any:
    """Call a validator of the app, and note that it may have changed a value in place."""
    tried = _TRIED.get()
    if tried is not None:
        tried.calls += 1
    return fn(value)


def _nested_too_deeply(loc_prefix: tuple[Any, ...]) -> None:
    """Answer the ``RecursionError`` of a request's body. Called from an ``except``."""
    if _REPLY.get():
        raise  # noqa: PLE0704
    _validation_error(list(loc_prefix) or ["body"], "Input is nested too deeply", "value_error.nesting")


def compile_type_validator(tp: Any):
    fi = None
    while True:  # ``Annotated[Item, "a note"]`` and ``type X = ...`` stand for the type inside
        if type(tp).__name__ == "TypeAliasType":
            tp = tp.__value__
        elif get_origin(tp) is Annotated:
            tp, inner = _split_annotated(tp)
            fi = fi or inner
        else:
            break
    if isinstance(tp, type) and issubclass(tp, Model):
        return compile_model_validator(tp)
    if is_pydantic_model_class(tp):
        def _validate_pyd(data: Any, *, loc_prefix: tuple[Any, ...] = ("body",)):
            if tp in _TYPE_VALIDATORS:
                return validate_value("body", data, tp, None, loc=list(loc_prefix))
            return validate_pydantic_model(tp, data, loc_prefix=loc_prefix)
        return _validate_pyd

    def validate(data: Any, *, loc_prefix: tuple[Any, ...] = ("body",)):
        if data is None and _union_args(tp):  # a body that is null or wasn't sent, not a null inside one
            inside = _IN_UNION.set(True)  # ``validate_annotated`` doesn't refuse a null that is taken without it
            try:
                return _validate_union(None, tp, list(loc_prefix), fi=fi)
            finally:
                _IN_UNION.reset(inside)
        token = _TRIED.set(_Tried()) if _TRIED.get() is None else None
        try:
            return validate_value("body", data, tp, fi, loc=list(loc_prefix))
        except RecursionError:
            _nested_too_deeply(loc_prefix)
        finally:
            if token is not None:
                _TRIED.reset(token)

    return validate


def _validate_literal(val: Any, tp: Any, loc: list[Any]):
    allowed = get_args(tp)
    if val not in allowed:
        _validation_error(loc, "Invalid literal value", "value_error.literal", {"allowed": list(allowed)})
    return val


def _discriminator_tags_for_arg(arg: Any, discriminator: str) -> list[Any]:
    annotation = None
    if isinstance(arg, type) and issubclass(arg, Model):
        annotation = _model_fields(arg).get(discriminator)
    elif _is_typed_dict_class(arg):
        annotation = class_annotations(arg).get(discriminator)
    elif isinstance(arg, type) and is_dataclass(arg):
        for f in dataclass_fields(arg):
            if f.name == discriminator:
                annotation = inherited_annotations(arg).get(f.name, f.type)
                break
    if annotation is None:
        return []
    annotation = _split_annotated(annotation)[0]
    if get_origin(annotation) is Literal:
        return list(get_args(annotation))
    return []


def _validate_union(val: Any, tp: Any, loc: list[Any], fi: Optional[FieldInfo] = None):
    if _checks_annotated(loc):
        members = [a for a in _union_args(tp) if a is not type(None)]
        if len(members) > 1:
            token = _IN_UNION.set(True)
            try:
                return _validate_union(val, tp, loc, fi=fi)
            finally:
                _IN_UNION.reset(token)
        if fi is not None and members and get_origin(members[0]) is Annotated and _plain_inside(members[0]) is not None:
            return validate_value("union", val, members[0], fi, loc=loc)  # the limits outside count as well
    if fi is None and get_origin(tp) is Annotated:
        _, fi = _split_annotated(tp)
        tp = unwrap_optional(tp)

    args = [a for a in _union_args(tp) if a is not type(None)]
    if fi and fi.discriminator:
        disc = fi.discriminator
        if not isinstance(val, dict):
            _validation_error(loc, "Discriminated union input must be an object", "type_error.object")
        if disc not in val:
            _validation_error([*loc, disc], "Discriminator field required", "value_error.discriminator.missing")
        tag = val.get(disc)
        if isinstance(tag, (list, dict)):  # can't be looked up, and is never a tag
            tag = _MISSING
        mapping: dict[Any, Any] = {}
        for arg in args:
            for literal in _discriminator_tags_for_arg(arg, disc):
                mapping[literal] = arg
        if tag not in mapping:
            _validation_error([*loc, disc], "Invalid discriminator tag", "value_error.discriminator.invalid", {"expected": sorted(str(x) for x in mapping.keys())})
        return validate_value("union", val, mapping[tag], None, loc=loc)

    # A member that is a model with this same union inside would otherwise have everything below
    # it checked again for each member, at every level: twice the work for each level of nesting.
    tried = _TRIED.get() if len(args) > 1 and isinstance(val, (dict, list)) else None
    known = key = None
    if tried is not None:
        if tried.depth:
            try:
                key = (id(val), tuple(args))  # not ``tp``: ``A | B`` equals ``B | A``
                known = tried.recall(key, loc)
            except TypeError:  # a type that can't be looked up
                key = None
        tried.depth += 1
        calls = tried.calls
    try:
        if known is not None:
            taken, out, errors = known
        else:
            taken = out = None
            errors = []
            for idx, arg in enumerate(args):
                try:
                    out = validate_value("union", val, arg, None, loc=loc)
                    taken = arg
                    break
                except HTTPError as exc:
                    if exc.status != 422:
                        raise
                    detail = exc.detail if isinstance(exc.detail, dict) else {}
                    variant_errors = detail.get("errors", [{"loc": loc, "msg": exc.message, "type": "value_error"}])
                    errors.append((idx, arg, variant_errors))
            if taken is None:
                errors = _shortened([{"variant": idx, "type": str(arg), "errors": found} for idx, arg, found in errors])
            if tried is not None and key is not None:
                tried.found[key] = (val, loc, calls, (taken, out, errors))
    finally:
        if tried is not None:
            tried.depth -= 1
            if not tried.depth and tried.found:
                tried.found = {}
    if taken is None:
        _validation_error(loc, "Input does not match any union variant", "value_error.union", {"variants": errors})
    if fi is not None:
        _check_union_limits(out, taken, fi, loc)
    return out


class _Tried:
    """What the unions inside a union made of each value, so that it is found out once."""

    depth = 0
    calls = 0  # how often a validator of the app ran
    again = 1000

    def __init__(self) -> None:
        self.found: dict[Any, Any] = {}

    def recall(self, key: Any, loc: list[Any]) -> Any:
        found = self.found.get(key)
        if found is None or found[1] != loc:
            return None
        if found[2] != self.calls and self.again > 0:
            # A validator may have changed the value in place meanwhile. It is checked anew for the
            # next member, as if for the first time, until that has been done too often.
            self.again -= 1
            return None
        return found[3]


_TRIED: ContextVar[Optional[_Tried]] = ContextVar("cheema_union_tried", default=None)
_MAX_UNION_ERRORS = 200


def _error_count(errors: Any) -> int:
    if not isinstance(errors, list):  # from an HTTPError that a validator raised
        return 1
    return len(errors) + sum(_error_count(v["errors"]) for err in errors for v in _inner_variants(err))


def _inner_variants(err: Any) -> Any:
    return err["ctx"]["variants"] if isinstance(err, dict) and err.get("type") == "value_error.union" and "ctx" in err else ()


def _shortened(variants: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the errors of a union at a readable length: the unions furthest in don't list theirs.

    Each level of nesting would otherwise multiply them.
    """

    def without(variants: Any, levels: int) -> list[dict[str, Any]]:
        out = []
        for variant in variants:
            errors = variant["errors"]
            if isinstance(errors, list):
                errors = [brief(err, levels) if _inner_variants(err) else err for err in errors]
            out.append({**variant, "errors": errors})
        return out

    def brief(err: dict[str, Any], levels: int) -> dict[str, Any]:
        if levels:
            return {**err, "ctx": {**err["ctx"], "variants": without(err["ctx"]["variants"], levels - 1)}}
        return {k: v for k, v in err.items() if k != "ctx"}

    out = variants
    for levels in (4, 3, 2, 1, 0):
        if sum(_error_count(v["errors"]) for v in out) <= _MAX_UNION_ERRORS:
            break
        out = without(variants, levels)
    return out


def _check_str(val: str, fi: FieldInfo, path: list[Any]) -> None:
    if fi.min_len is not None and len(val) < fi.min_len:
        _validation_error(path, "String too short", "value_error.string.min_length", {"min_length": fi.min_len})
    if fi.max_len is not None and len(val) > fi.max_len:
        _validation_error(path, "String too long", "value_error.string.max_length", {"max_length": fi.max_len})
    if fi.regex is not None and re.search(fi.regex, val) is None:
        _validation_error(path, "String does not match pattern", "value_error.string.pattern", {"pattern": fi.regex})


def _check_bytes(val: bytes, fi: FieldInfo, path: list[Any]) -> None:
    if fi.min_len is not None and len(val) < fi.min_len and not _REPLY.get():
        _validation_error(path, "Value too short", "value_error.bytes.min_length", {"min_length": fi.min_len})
    if fi.max_len is not None and len(val) > fi.max_len and not _REPLY.get():
        _validation_error(path, "Value too long", "value_error.bytes.max_length", {"max_length": fi.max_len})


def _check_list(val: Any, fi: FieldInfo, path: list[Any]) -> None:
    if fi.min_items is not None and len(val) < fi.min_items:
        _validation_error(path, "List has too few items", "value_error.list.min_items", {"min_items": fi.min_items})
    if fi.max_items is not None and len(val) > fi.max_items:
        _validation_error(path, "List has too many items", "value_error.list.max_items", {"max_items": fi.max_items})


def _check_items(val: Any, fi: FieldInfo, path: list[Any]) -> None:
    """``min_items`` and ``max_items`` of a dict, set, tuple or other collection."""
    if not isinstance(val, (list, dict, tuple, set, frozenset, deque)):
        return
    if fi.min_items is not None and len(val) < fi.min_items and not _REPLY.get():
        _validation_error(path, "Too few items", "value_error.min_items", {"min_items": fi.min_items})
    if fi.max_items is not None and len(val) > fi.max_items and not _REPLY.get():
        _validation_error(path, "Too many items", "value_error.max_items", {"max_items": fi.max_items})


def _is_collection(tp: Any) -> bool:
    cls = get_origin(tp) or tp
    return isinstance(cls, type) and issubclass(cls, Iterable) and not issubclass(cls, (str, bytes, Enum))


def _exact(limit: Any) -> Any:
    """A float limit as the decimal it was written as: 0.1, not 0.1000000000000000055."""
    return Decimal(repr(limit)) if isinstance(limit, float) else limit


def _check_number(val: Any, fi: FieldInfo, path: list[Any]) -> None:
    ge, le, gt, lt = fi.ge, fi.le, fi.gt, fi.lt
    num = val
    if val.__class__ is Decimal and not val.is_nan():
        ge, le, gt, lt = (_exact(limit) for limit in (ge, le, gt, lt))
    elif not isinstance(val, int):
        num = float(val)  # a Decimal NaN can't be compared
        ge, le, gt, lt = (float(limit) if isinstance(limit, Decimal) else limit for limit in (ge, le, gt, lt))
    # ``not num >= ge``, so that NaN is within no limit
    if ge is not None and not num >= ge and not _reply_may(val, fi):
        _validation_error(path, "Value too small", "value_error.number.not_ge", {"ge": fi.ge})
    if le is not None and not num <= le and not _reply_may(val, fi):
        _validation_error(path, "Value too large", "value_error.number.not_le", {"le": fi.le})
    if gt is not None and not num > gt and not _reply_may(val, fi):
        _validation_error(path, "Value too small", "value_error.number.not_gt", {"gt": fi.gt})
    if lt is not None and not num < lt and not _reply_may(val, fi):
        _validation_error(path, "Value too large", "value_error.number.not_lt", {"lt": fi.lt})
    if fi.multiple_of is not None and not _is_multiple(val, fi.multiple_of):
        if val.__class__ is Decimal and _REPLY.get():
            return
        _validation_error(path, "Value is not a multiple", "value_error.number.multiple_of", {"multiple_of": fi.multiple_of})


def _reply_may(val: Any, fi: FieldInfo) -> bool:
    """A reply's numbers are compared as floats, and NaN is let through: the app made them itself."""
    if not _REPLY.get() or isinstance(val, int):
        return False
    num = float(val)
    ge, le, gt, lt = (None if limit is None else float(limit) for limit in (fi.ge, fi.le, fi.gt, fi.lt))
    return not ((ge is not None and num < ge) or (le is not None and num > le) or (gt is not None and num <= gt) or (lt is not None and num >= lt))


def _is_multiple(val: Any, step: Any) -> bool:
    if val.__class__ is Decimal or (isinstance(step, Decimal) and isinstance(val, int)):
        return _is_decimal_multiple(Decimal(val), Decimal(_exact(step)))
    if isinstance(val, int) and (isinstance(step, int) or step.is_integer()):
        return val % int(step) == 0
    try:
        times = float(val) / float(step)
    except OverflowError:  # an int too large for a float
        return False
    if not math.isfinite(times):
        return False
    # 0.07 / 0.01 is 7.000000000000001: near enough, as binary can't hold either number exactly.
    return times % 1 == 0 or abs(times - round(times)) <= min(abs(times) * 1e-15, 0.01)


def _is_decimal_multiple(val: Decimal, step: Decimal) -> bool:
    """Worked out on the digits, since ``%`` gives up on numbers of very different size."""
    if not val.is_finite() or not step.is_finite():
        return False
    _, digits, exponent = val.as_tuple()
    _, step_digits, step_exponent = step.as_tuple()
    if len(digits) > 1000:
        return False
    number = int("".join(map(str, digits)))
    unit = int("".join(map(str, step_digits)))
    if number == 0:
        return True
    shift = int(exponent) - int(step_exponent)
    if shift >= 0:
        return number * pow(10, shift, unit) % unit == 0
    return -shift <= len(digits) and number % (unit * 10**-shift) == 0


def _check_union_limits(val: Any, tp: Any, fi: FieldInfo, path: list[Any]) -> None:
    """The limits of a union's field, for the member that took the value."""
    if _REPLY.get():
        return
    if tp is int or tp is float or tp is Decimal:
        if isinstance(val, (int, float, Decimal)) and not isinstance(val, bool):
            _check_number(val, fi, path)
    elif tp is str:
        if isinstance(val, str):
            _check_str(val, fi, path)
    elif tp is bytes:
        if isinstance(val, bytes):
            _check_bytes(val, fi, path)
    elif get_origin(tp) is list:
        if isinstance(val, list):
            _check_list(val, fi, path)
    elif _is_collection(tp) and not _is_typed_dict_class(tp):
        _check_items(val, fi, path)


def _with_type_validators(hooks: dict[str, list[Any]], name: str, val: Any, tp: Any, fi: Optional[FieldInfo], path: list[Any]) -> Any:
    for fn in hooks["before"]:
        try:
            val = _run_validator(fn, val)
        except Exception as exc:
            _validation_error(path, str(exc), "value_error.type_validator")
    out = validate_value(name, val, tp, fi, loc=path, hooks=False)
    for fn in hooks["after"]:
        try:
            out = _run_validator(fn, out)
        except Exception as exc:
            _validation_error(path, str(exc), "value_error.type_validator")
    return out


def validate_value(name: str, val: Any, tp: Any, fi: Optional[FieldInfo], *, loc: Optional[list[Any]] = None, hooks: bool = True):
    path = list(loc or [name])
    # ``Annotated[int, ...]`` inside a list, dict or ``Optional``, or on a dataclass or typed dict
    # field, isn't checked unless the app asks with ``validate_annotated=True``: checking it by default
    # would start refusing requests that are accepted today. It covers plain values in a JSON body, and
    # hands them on as sent. Replies, text values and unions of several types are left as they are.
    if _CHECK_ANNOTATED.get() and get_origin(tp) is Annotated and _checks_annotated(path):
        wrapped = _plain_inside(tp)
        if wrapped is not None:
            _check_annotated(name, val, wrapped[0], wrapped[1], path)
            if fi is not None:  # ``Optional[Annotated[int, field(ge=1)]] = field(le=10)`` has both limits
                _check_annotated(name, val, wrapped[0], fi, path)
            return val
    if hooks and _TYPE_VALIDATORS and isinstance(tp, type):
        typed = _TYPE_VALIDATORS.get(tp)
        if typed:
            return _with_type_validators(typed, name, val, tp, fi, path)

    if isinstance(tp, type) and tp not in _PLAIN:
        if issubclass(tp, Model):
            return compile_model_validator(tp).inner(val, loc_prefix=tuple(path))
        if is_pydantic_model_class(tp):
            return _run_validator(lambda data: validate_pydantic_model(tp, data, loc_prefix=tuple(path)), val)
        if _is_typed_dict_class(tp):
            return _validate_typed_dict(val, tp, path)
        if is_dataclass(tp):
            return _validate_dataclass(val, tp, path)

    origin = get_origin(tp)
    args = get_args(tp)
    members = _union_args(tp)
    if members:
        if val is None and type(None) in members:
            return None
        return _validate_union(val, tp, path, fi=fi)
    if origin is Literal:
        return _validate_literal(val, tp, path)
    if origin is list:
        if not isinstance(val, list):
            _validation_error(path, "Input should be a list", "type_error.list")
        if fi:
            _check_list(val, fi, path)
        inner = args[0] if args else Any
        return [validate_value(name, item, inner, None, loc=[*path, idx]) for idx, item in enumerate(val)]
    if origin is dict:
        if not isinstance(val, dict):
            _validation_error(path, "Input should be an object", "type_error.object")
        if fi:
            _check_items(val, fi, path)
        inner = args[1] if len(args) == 2 else Any
        return {str(k): validate_value(name, v, inner, None, loc=[*path, str(k)]) for k, v in val.items()}

    if isinstance(tp, type) and issubclass(tp, Enum):
        try:
            return tp(val)
        except Exception:
            _validation_error(path, "Invalid enum value", "value_error.enum", {"allowed": [m.value for m in tp]})

    if tp is str:
        if not isinstance(val, str):
            _validation_error(path, "Input should be a valid string", "type_error.string")
        if fi:
            _check_str(val, fi, path)
        return val

    if tp is bytes:
        if isinstance(val, str):
            try:
                val = val.encode("utf-8")
            except UnicodeEncodeError:  # half of a surrogate pair
                pass
        if not isinstance(val, bytes):
            _validation_error(path, "Input should be bytes", "type_error.bytes")
        if fi:
            _check_bytes(val, fi, path)
        return val

    if tp is int:
        if not isinstance(val, int) or isinstance(val, bool):
            _validation_error(path, "Input should be a valid integer", "type_error.integer")
        if fi:
            _check_number(val, fi, path)
        return val

    if tp is float:
        if not isinstance(val, (int, float)) or isinstance(val, bool):
            _validation_error(path, "Input should be a valid number", "type_error.number")
        try:
            num = float(val)
        except OverflowError:  # an int with hundreds of digits
            _validation_error(path, "Input should be a valid number", "type_error.number")
        if fi:
            _check_number(num, fi, path)
        return num

    if tp is Decimal:
        try:
            dec = Decimal(str(val))
        except (InvalidOperation, ValueError):
            _validation_error(path, "Input should be a valid decimal", "type_error.decimal")
        if dec.is_snan():  # any use of it raises
            _validation_error(path, "Input should be a valid decimal", "type_error.decimal")
        if fi:
            _check_number(dec, fi, path)
        return dec

    if tp is bool:
        if not isinstance(val, bool):
            _validation_error(path, "Input should be a valid boolean", "type_error.boolean")
        return val

    if tp is datetime:
        if isinstance(val, datetime):
            return val
        if not isinstance(val, str):
            _validation_error(path, "Input should be a valid datetime string", "type_error.datetime")
        try:
            return datetime.fromisoformat(val.replace("Z", "+00:00"))
        except ValueError:
            _validation_error(path, "Invalid datetime format", "value_error.datetime")

    if tp is date:
        if isinstance(val, datetime):
            # Like Pydantic: a datetime at exactly midnight is accepted as its date.
            if val.time() == time(0):
                return val.date()
            _validation_error(path, "Datetimes provided to dates should have zero time", "value_error.date.not_exact")
        if isinstance(val, date):
            return val
        if not isinstance(val, str):
            _validation_error(path, "Input should be a valid date string", "type_error.date")
        try:
            return date.fromisoformat(val)
        except ValueError:
            _validation_error(path, "Invalid date format", "value_error.date")

    if tp is time:
        if isinstance(val, time):
            return val
        if not isinstance(val, str):
            _validation_error(path, "Input should be a valid time string", "type_error.time")
        try:
            return time.fromisoformat(val)
        except ValueError:
            _validation_error(path, "Invalid time format", "value_error.time")

    if tp is UUID:
        if isinstance(val, UUID):
            return val
        if not isinstance(val, str):
            _validation_error(path, "Input should be a valid UUID string", "type_error.uuid")
        try:
            return UUID(val)
        except ValueError:
            _validation_error(path, "Invalid UUID format", "value_error.uuid")

    if fi and _is_collection(tp):
        _check_items(val, fi, path)
    return val


# Classes whose schema is being built, to stop self-referential types recursing.
_SCHEMA_STACK: ContextVar[tuple[type, ...]] = ContextVar("cheema_schema_stack", default=())
# While a document is built: the schema name given to each class, so two that share a name don't.
_COMPONENT_NAMES: ContextVar[Optional[dict[Any, str]]] = ContextVar("cheema_component_names", default=None)
# While a document is built: adds a pydantic model to it and gives the reference to use.
_PYDANTIC_REF: ContextVar[Optional[Callable[[type], Dict[str, Any]]]] = ContextVar("cheema_pydantic_ref", default=None)


def schema_name(name: str) -> str:
    """``name`` with only what a schema's name may hold: ``Page[int]`` is ``Page_int_``."""
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name)


def component_name(cls: type) -> str:
    """The class's schema name: its own name, or with its module added when another took that."""
    names = _COMPONENT_NAMES.get()
    if names is None:
        return cls.__name__
    found = names.get(cls)
    if found is None:
        taken = set(names.values())
        found = schema_name(cls.__name__)
        if found in taken:
            found = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{cls.__module__}.{cls.__qualname__}")
        number = 2
        base = found
        while found in taken:
            found = f"{base}_{number}"
            number += 1
        names[cls] = found
    return found


def model_to_json_schema(model_cls: type[Model]) -> Dict[str, Any]:
    stack = _SCHEMA_STACK.get()
    if model_cls in stack:
        return {"$ref": f"#/components/schemas/{component_name(model_cls)}"}
    token = _SCHEMA_STACK.set((*stack, model_cls))
    try:
        return _model_schema(model_cls)
    finally:
        _SCHEMA_STACK.reset(token)


def _model_schema(model_cls: type[Model]) -> Dict[str, Any]:
    annotations = _model_fields(model_cls)
    required = []
    props = {}
    schema_by_alias = _get_schema_by_alias(model_cls)
    class_var_fields = _model_config(model_cls).get("class_var_fields")
    for name, tp in annotations.items():
        base_tp, ann_fi = _split_annotated(tp)
        dv = _class_default(model_cls, name)
        if dv is _MISSING and not class_var_fields and _is_class_var(base_tp):
            continue  # belongs to the class, and no client sends it
        fi = dv if isinstance(dv, FieldInfo) else ann_fi
        has_default = dv is not _MISSING and not isinstance(dv, FieldInfo)
        optional = is_optional(base_tp)
        key = fi.alias if schema_by_alias and fi is not None and fi.alias else name
        if not optional and not has_default:
            required.append(key)
        props[key] = type_to_schema(base_tp, fi)
    schema = {"type": "object", "properties": props}
    if required:
        schema["required"] = required
    return schema


# Marks around the type of a field that say nothing about its value.
_QUALIFIERS = tuple(q for q in (Required, NotRequired, getattr(typing, "ReadOnly", None), typing.Final) if q is not None)


def nullable_schema(schema: Dict[str, Any]) -> Dict[str, Any]:
    """``schema``, or ``null``."""
    if not schema:
        return schema  # anything at all
    if "$ref" in schema:
        return {"nullable": True, "allOf": [schema]}
    out = {**schema, "nullable": True}
    if "enum" in out and None not in out["enum"]:
        out["enum"] = [*out["enum"], None]
    return out


def container_schema(tp: Any, inner: Callable[[Any], Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The schema of a dict, list, set, tuple or the like, or ``None`` for another type.

    ``inner`` gives the schema of what it holds.
    """
    base = get_origin(tp) or tp
    if not isinstance(base, type) or issubclass(base, (str, bytes, bytearray, memoryview, Enum)):
        return None
    args = get_args(tp)
    if issubclass(base, abc.Mapping):
        return {"type": "object", "additionalProperties": inner(args[1])} if len(args) == 2 else {"type": "object"}
    if not issubclass(base, (abc.Sequence, abc.Set)) and base not in (abc.Iterable, abc.Collection):
        return None
    if issubclass(base, tuple) and args and args[-1] is not Ellipsis:
        kinds: list[Dict[str, Any]] = []
        for arg in args:
            kind = inner(arg)
            if kind not in kinds:
                kinds.append(kind)
        return {"type": "array", "items": kinds[0] if len(kinds) == 1 else {"anyOf": kinds}, "minItems": len(args), "maxItems": len(args)}
    return {"type": "array", "items": inner(args[0]) if args else {}}


def type_to_schema(tp: Any, fi: Optional[FieldInfo]) -> Dict[str, Any]:
    tp, ann_fi = _split_annotated(tp)
    fi = ann_fi or fi
    if get_origin(tp) in _QUALIFIERS:
        return type_to_schema(get_args(tp)[0], fi)
    documenting = _COMPONENT_NAMES.get() is not None
    if isinstance(tp, type) and issubclass(tp, Model):
        return model_to_json_schema(tp)
    if _is_typed_dict_class(tp) or (isinstance(tp, type) and is_dataclass(tp)):
        stack = _SCHEMA_STACK.get()
        if tp in stack:
            return {"type": "object"}
        token = _SCHEMA_STACK.set((*stack, tp))
        try:
            return _typed_dict_to_schema(tp) if _is_typed_dict_class(tp) else _dataclass_to_schema(tp)
        finally:
            _SCHEMA_STACK.reset(token)
    if _union_args(tp):
        members = [a for a in _union_args(tp) if a is not type(None)]
        if documenting and is_optional(tp):
            return nullable_schema(type_to_schema(unwrap_optional(tp), fi))
        if len(members) == 1:
            return type_to_schema(members[0], fi)
        if not (fi and fi.discriminator):
            # Not oneOf: 1 is both an int and a float, and a body can fit two models.
            schema = {"anyOf": [type_to_schema(a, None) for a in members]}
        else:
            # The mapping below names schemas, so in a document the choices are those, not copies.
            schema = {"oneOf": [
                {"$ref": f"#/components/schemas/{component_name(a)}"} if documenting and isinstance(a, type) and issubclass(a, Model) else type_to_schema(a, None)
                for a in members
            ]}
            disc = {"propertyName": fi.discriminator}
            mapping = {}
            for arg in members:
                if isinstance(arg, type) and issubclass(arg, Model):
                    for tag in _discriminator_tags_for_arg(arg, fi.discriminator):
                        mapping[str(tag)] = f"#/components/schemas/{component_name(arg)}"
            if mapping:
                disc["mapping"] = mapping
            schema["discriminator"] = disc
        return schema
    origin = get_origin(tp)
    args = get_args(tp)
    if origin is Literal:
        vals = list(args)
        val_types = {type(v) for v in vals}
        if len(val_types) == 1:
            base = type_to_schema(next(iter(val_types)), None)
            base["enum"] = vals
            return base
        return {"enum": vals}
    if tp is Any or tp is object:
        return {} if documenting else {"type": "string"}  # a form can only ask for text
    if is_pydantic_model_class(tp):
        reference = _PYDANTIC_REF.get()
        return reference(tp) if reference is not None else pydantic_model_json_schema(tp)
    contained = container_schema(tp, lambda a: type_to_schema(a, None))
    if contained is not None:
        schema = contained
        if fi and schema["type"] == "array":
            if fi.min_items is not None:
                schema["minItems"] = fi.min_items
            if fi.max_items is not None:
                schema["maxItems"] = fi.max_items
        return schema
    if isinstance(tp, type) and issubclass(tp, Enum):
        values = [m.value for m in tp]
        val_types = {type(v) for v in values}
        if len(val_types) == 1:
            base = type_to_schema(next(iter(val_types)), None)
            base["enum"] = values
            return base
        return {"enum": values}
    if tp is str:
        schema = {"type": "string"}
        if fi:
            if fi.min_len is not None:
                schema["minLength"] = fi.min_len
            if fi.max_len is not None:
                schema["maxLength"] = fi.max_len
            if fi.regex is not None:
                schema["pattern"] = fi.regex
        return schema
    if tp is bytes:
        return {"type": "string", "format": "binary"}
    if tp is int:
        schema = {"type": "integer"}
        if fi:
            if fi.ge is not None:
                schema["minimum"] = fi.ge
            if fi.le is not None:
                schema["maximum"] = fi.le
            if fi.gt is not None:
                schema["exclusiveMinimum"] = fi.gt
            if fi.lt is not None:
                schema["exclusiveMaximum"] = fi.lt
            if fi.multiple_of is not None:
                schema["multipleOf"] = fi.multiple_of
        return schema
    if tp is float:
        schema = {"type": "number"}
        if fi:
            if fi.ge is not None:
                schema["minimum"] = fi.ge
            if fi.le is not None:
                schema["maximum"] = fi.le
            if fi.gt is not None:
                schema["exclusiveMinimum"] = fi.gt
            if fi.lt is not None:
                schema["exclusiveMaximum"] = fi.lt
            if fi.multiple_of is not None:
                schema["multipleOf"] = fi.multiple_of
        return schema
    if tp is Decimal:
        schema = {"type": "string", "format": "decimal"}
        if fi:
            if fi.ge is not None:
                schema["minimum"] = fi.ge
            if fi.le is not None:
                schema["maximum"] = fi.le
        return schema
    if tp is bool:
        return {"type": "boolean"}
    if tp is datetime:
        return {"type": "string", "format": "date-time"}
    if tp is date:
        return {"type": "string", "format": "date"}
    if tp is time:
        return {"type": "string", "format": "time"}
    if tp is UUID:
        return {"type": "string", "format": "uuid"}
    return {"type": "string"}


def _is_typed_dict_class(tp: Any):
    return isinstance(tp, type) and issubclass(tp, dict) and hasattr(tp, "__annotations__") and (hasattr(tp, "__required_keys__") or hasattr(tp, "__optional_keys__"))


def _typed_dict_required(tp: Any, annotations: dict[str, Any]) -> set[str]:
    required = set(getattr(tp, "__required_keys__", set(annotations.keys())))
    # Python < 3.14 cannot see Required/NotRequired inside a string annotation.
    for key, ann in annotations.items():
        if get_origin(ann) is Annotated:
            ann = get_args(ann)[0]
        if get_origin(ann) is NotRequired:
            required.discard(key)
        elif get_origin(ann) is Required:
            required.add(key)
    return required


def _validate_typed_dict(val: Any, tp: Any, loc: list[Any]):
    if not isinstance(val, dict):
        _validation_error(loc, "Input should be an object", "type_error.object")
    annotations = class_annotations(tp)
    required = _typed_dict_required(tp, annotations)
    out = {}
    for k, ann in annotations.items():
        if k not in val:
            if k in required:
                _validation_error([*loc, k], "Field required", "value_error.missing")
            continue
        if _checks_annotated(loc):
            ann = _key_type(ann)
        out[k] = validate_value(k, val[k], ann, None, loc=[*loc, k])
    return out


def _typed_dict_to_schema(tp: Any):
    annotations = class_annotations(tp)
    required = [k for k in annotations if k in _typed_dict_required(tp, annotations)]
    props = {k: type_to_schema(v, None) for k, v in annotations.items()}
    schema: dict[str, Any] = {"type": "object", "properties": props}
    if required:
        schema["required"] = required
    return schema


def _validate_dataclass(val: Any, tp: Any, loc: list[Any]):
    if not isinstance(val, dict):
        _validation_error(loc, "Input should be an object", "type_error.object")
    kwargs: dict[str, Any] = {}
    hints = inherited_annotations(tp)
    for f in dataclass_fields(tp):
        if not f.init:  # the class sets it itself
            continue
        if f.name not in val:
            if f.default is not MISSING:
                kwargs[f.name] = _own_default(f.default)
                continue
            if f.default_factory is not MISSING:
                kwargs[f.name] = f.default_factory()
                continue
            _validation_error([*loc, f.name], "Field required", "value_error.missing")
        hint = hints.get(f.name, f.type)
        if val[f.name] is None and f.default is None and get_origin(hint) is Annotated:
            kwargs[f.name] = None  # null for ``Annotated[int, ...] = None`` says "no value"
            continue
        kwargs[f.name] = validate_value(f.name, val[f.name], hint, None, loc=[*loc, f.name])
    if not hasattr(tp, "__post_init__"):
        return tp(**kwargs)
    try:
        return _run_validator(lambda given: tp(**given), kwargs)
    except (ValueError, AssertionError) as exc:
        if _REPLY.get():
            raise
        _validation_error(loc, str(exc), "value_error")


def _dataclass_to_schema(tp: Any):
    props: dict[str, Any] = {}
    required: list[str] = []
    hints = inherited_annotations(tp)
    for f in dataclass_fields(tp):
        props[f.name] = type_to_schema(hints.get(f.name, f.type), None)
        if f.init and f.default is MISSING and f.default_factory is MISSING:
            required.append(f.name)
    schema: dict[str, Any] = {"type": "object", "properties": props}
    if required:
        schema["required"] = required
    return schema
