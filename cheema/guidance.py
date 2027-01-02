"""Machine-readable hints that tell a client how to fix a refused request.

With ``Cheema(self_healing_errors=True)`` an error reply also carries ``retry_guidance``: one
entry per problem, with where it is (``location``), what to do (``action``), what the value has
to be (``constraint``, in JSON Schema words) and a sentence (``hint``).

A hint says only what is certain. Where the value at a location can't be matched to one declared
type, it repeats what the error itself shows and names nothing. A key or value the client sent
never appears in a sentence, because an AI agent reads those sentences as instructions.

Nothing here runs while requests succeed.
"""
from __future__ import annotations

import inspect
import json
import math
import re
from dataclasses import MISSING, is_dataclass
from dataclasses import fields as dataclass_fields
from datetime import date, datetime, time
from decimal import Decimal
from enum import Enum
from typing import Annotated, Any, Literal, Optional, get_args, get_origin
from uuid import UUID

from .annotations import class_annotations, inherited_annotations
from .coerce import is_body_type, is_model_type, strip_type
from .deps import _is_list_annotation, callable_plan
from .errors import HTTPError
from .models import (
    FieldInfo,
    Model,
    _is_typed_dict_class,
    _model_fields,
    _split_annotated,
    _union_args,
    _unqualified,
)

MAX_ITEMS = 50  # entries in one reply
_MAX_CHOICES = 50  # allowed values spelled out
_MAX_DEPTH = 32  # how far into a body a location is followed
_MODEL_SOURCES = ("query", "header", "cookie", "form")  # where a model is read field by field
_PARAM_SOURCES = ("query", "path", "header", "cookie", "form", "file")
_REPEATABLE = ("query", "header", "form")  # a list is sent by repeating the name
_SCALARS: dict[type, dict[str, Any]] = {
    str: {"type": "string"},
    int: {"type": "integer"},
    float: {"type": "number"},
    bool: {"type": "boolean"},
    date: {"type": "string", "format": "date"},
    datetime: {"type": "string", "format": "date-time"},
    time: {"type": "string", "format": "time"},
    UUID: {"type": "string", "format": "uuid"},
    Decimal: {"type": "string", "format": "decimal"},
}
_NUMBER_LIMITS = (("ge", "minimum"), ("le", "maximum"), ("gt", "exclusiveMinimum"), ("lt", "exclusiveMaximum"))
_STRING_LIMITS = (("min_len", "minLength"), ("max_len", "maxLength"), ("regex", "pattern"))
# What an error's ``ctx`` calls a limit, and what JSON Schema calls it.
_UNSURE = "_unsure"  # marks limits that contradict each other, or can't be written down
_FILE = "_file"  # marks a form model's field that takes an upload
_CTX_KEYS = {
    "ge": "minimum", "le": "maximum", "gt": "exclusiveMinimum", "lt": "exclusiveMaximum",
    "multiple_of": "multipleOf", "min_length": "minLength", "max_length": "maxLength",
    "min_items": "minItems", "max_items": "maxItems", "pattern": "pattern", "allowed": "enum",
}
# Error types that name the kind of value on their own.
_TYPE_HINTS: dict[str, dict[str, Any]] = {
    f"type_error.{name}": {"type": name} for name in ("string", "integer", "number", "boolean", "object")
}
_TYPE_HINTS["type_error.list"] = {"type": "array"}
for _name, _tp in (("date", date), ("datetime", datetime), ("time", time), ("uuid", UUID), ("decimal", Decimal)):
    _TYPE_HINTS[f"type_error.{_name}"] = _TYPE_HINTS[f"value_error.{_name}"] = _SCALARS[_tp]
_TYPE_HINTS["value_error.date.not_exact"] = _SCALARS[date]
_KINDS = {
    "integer": "an integer", "number": "a number", "string": "a string", "boolean": "true or false",
    "array": "a list", "object": "an object",
}
_FORMATS = {
    "date": "a date written YYYY-MM-DD",
    "date-time": "a date and time written YYYY-MM-DDTHH:MM:SSZ",
    "time": "a time written HH:MM:SS",
    "uuid": "a UUID written xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
    "decimal": "a decimal number",
}
_WORDS = (
    ("minimum", "at least {}"), ("exclusiveMinimum", "more than {}"),
    ("maximum", "at most {}"), ("exclusiveMaximum", "less than {}"),
    ("multipleOf", "a multiple of {}"), ("minLength", "with at least {} characters"),
    ("maxLength", "with at most {} characters"), ("pattern", "matching the pattern {}"),
    ("minItems", "with at least {} items"), ("maxItems", "with at most {} items"),
    ("minProperties", "with at least {} entries"), ("maxProperties", "with at most {} entries"),
)


def _item(location: list[Any], action: str, hint: str, constraint: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    item: dict[str, Any] = {"location": location, "action": action, "hint": hint}
    if constraint:
        item["constraint"] = constraint
    return item


# -- limits ---------------------------------------------------------------------------------------
def _number(value: Any) -> Optional[Any]:
    """A limit exactly as JSON can carry it, or ``None``."""
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        if value == value.to_integral_value():
            return int(value)
        number = float(value)
        return number if Decimal(repr(number)) == value else None  # never a rounded limit
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return value if isinstance(value, int) else None  # a ``Fraction`` or the like has no JSON number


def _put(out: dict[str, Any], key: str, limit: Any) -> None:
    """Add a limit; one that can't be written exactly leaves the whole value undescribed."""
    if limit is None:
        return
    number = _number(limit)
    if number is None:
        out[_UNSURE] = True
    else:
        out[key] = number


def _is_json_scalar(value: Any) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    return value is None or isinstance(value, (str, int))


def _pattern(value: Any) -> Optional[str]:
    """The text of a pattern, or ``None`` where it can't stand alone (compiled with flags, or bytes)."""
    if isinstance(value, re.Pattern):
        if value.flags & ~re.UNICODE:
            return None
        value = value.pattern
    return value if isinstance(value, str) and not value.startswith("re.compile(") else None


def _fits(value: Any, limits: dict[str, Any]) -> bool:
    """Whether an allowed value also passes the other limits, as far as that can be told."""
    kind = limits.get("type")
    if kind in ("integer", "number"):  # another declaration of the same name may want a number
        wanted = (int,) if kind == "integer" else (int, float)
        if isinstance(value, bool) or not isinstance(value, wanted):
            return False
    if isinstance(value, str):
        return limits.get("minLength", 0) <= len(value) <= limits.get("maxLength", len(value))
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return not (
            ("minimum" in limits and value < limits["minimum"])
            or ("maximum" in limits and value > limits["maximum"])
            or ("exclusiveMinimum" in limits and value <= limits["exclusiveMinimum"])
            or ("exclusiveMaximum" in limits and value >= limits["exclusiveMaximum"])
        )
    return True


def _usable(constraint: dict[str, Any], as_text: bool) -> dict[str, Any]:
    """``constraint`` with only what a client can act on. ``as_text`` is for a value sent as text."""
    if as_text and constraint.get("type") == "object":  # a query or form value is text
        return {_UNSURE: True}
    if "enum" in constraint:
        if "pattern" in constraint:
            return {_UNSURE: True}
        values = [v for v in constraint["enum"] if _fits(v, constraint) and not (as_text and v is None)]
        # As text, ``true`` is read by how Python writes it, so a JSON spelling would be refused.
        if not values or (as_text and any(isinstance(v, bool) for v in values)):
            return {_UNSURE: True}
        return {**constraint, "enum": values}
    out = dict(constraint)
    for low, high in (("minimum", "maximum"), ("minLength", "maxLength"), ("minItems", "maxItems")):
        if low in out and high in out and out[low] > out[high]:  # nothing can meet both
            return {_UNSURE: True}
    for low, high in (("exclusiveMinimum", "maximum"), ("minimum", "exclusiveMaximum"), ("exclusiveMinimum", "exclusiveMaximum")):
        if low in out and high in out and out[low] >= out[high]:
            return {_UNSURE: True}
    if out.get("type") == "integer":  # such as more than 0 and less than 1
        lows = [math.ceil(out["minimum"])] if "minimum" in out else []
        lows += [math.floor(out["exclusiveMinimum"]) + 1] if "exclusiveMinimum" in out else []
        highs = [math.floor(out["maximum"])] if "maximum" in out else []
        highs += [math.ceil(out["exclusiveMaximum"]) - 1] if "exclusiveMaximum" in out else []
        if lows and highs and max(lows) > min(highs):
            return {_UNSURE: True}
    if out.get("type") == "object":
        for items, properties in (("minItems", "minProperties"), ("maxItems", "maxProperties")):
            if items in out:
                out[properties] = out.pop(items)
    # A length counts characters only where the value is known to be text.
    if out.get("type") != "string" and "format" not in out:
        dropped = [out.pop(key) for key in ("minLength", "maxLength") if key in out]
        if dropped and "type" not in out:  # the rest alone would leave out what may have refused
            return {_UNSURE: True}
    if "items" in out:
        items = _usable(out["items"], as_text)
        if _UNSURE in items:
            return {_UNSURE: True}
        if items:
            out["items"] = items
        else:
            del out["items"]
    return out


def _choices(values: Any) -> dict[str, Any]:
    """``{"enum": [...]}`` for allowed values a client can write in JSON, else nothing."""
    values = [v.value if isinstance(v, Enum) else v for v in values]
    if not values or len(values) > _MAX_CHOICES or not all(_is_json_scalar(v) for v in values):
        return {}
    kinds = {type(v) for v in values}
    base = _SCALARS.get(next(iter(kinds))) if len(kinds) == 1 else None
    return {**(base or {}), "enum": values}


def _schema(tp: Any, fi: Optional[FieldInfo], *, annotated: bool, depth: int = 0) -> dict[str, Any]:
    """What one value has to be, as far as it is certain. An unknown type says nothing.

    ``annotated`` says whether limits written inside ``Annotated`` here are enforced.
    """
    tp = _unqualified(tp)
    if get_origin(tp) is Annotated:
        tp, inside = _split_annotated(tp)
        if annotated and inside is not None:
            if fi is not None and depth <= 4:  # the field's limits and the type's both apply
                return _strictest(
                    _schema(tp, fi, annotated=annotated, depth=depth + 1),
                    _schema(tp, inside, annotated=annotated, depth=depth + 1),
                )
            fi = inside
    if depth > 4:
        return {}
    union = _union_args(tp)
    if union:
        members = [a for a in union if a is not type(None)]
        return _schema(members[0], fi, annotated=annotated, depth=depth + 1) if len(members) == 1 else {}
    origin = get_origin(tp)
    args = get_args(tp)
    if origin is Literal:
        return _choices(args)
    if tp in (list, set, frozenset) or origin in (list, set, frozenset) or (origin is tuple and len(args) == 2 and args[1] is Ellipsis):
        out: dict[str, Any] = {"type": "array"}
        if tp in (set, frozenset) or origin in (set, frozenset):
            out["uniqueItems"] = True
        for attr, key in (("min_items", "minItems"), ("max_items", "maxItems")):
            if fi is not None:
                _put(out, key, getattr(fi, attr))
        items = _schema(args[0], None, annotated=annotated, depth=depth + 1) if args else {}
        if items and items.get("type") not in ("array", "object"):
            out["items"] = items
        return out
    if tp is dict or origin is dict:
        out = {"type": "object"}
        for attr, key in (("min_items", "minProperties"), ("max_items", "maxProperties")):
            if fi is not None:
                _put(out, key, getattr(fi, attr))
        return out
    if not isinstance(tp, type) or tp.__name__ == "UploadFile":
        return {}
    if issubclass(tp, Model) or is_dataclass(tp) or _is_typed_dict_class(tp):
        return {"type": "object"}
    if issubclass(tp, Enum):
        return _choices(list(tp))
    if tp not in _SCALARS:
        return {}
    out = dict(_SCALARS[tp])
    if fi is not None:
        limits = _STRING_LIMITS if tp is str else _NUMBER_LIMITS if tp in (int, float, Decimal) else ()
        for attr, key in limits:
            value = getattr(fi, attr)
            if key != "pattern":
                _put(out, key, value)
            elif value is not None:
                if (text := _pattern(value)) is None:
                    out[_UNSURE] = True
                else:
                    out[key] = text
        if tp in (int, float, Decimal):
            _put(out, "multipleOf", fi.multiple_of)
    return out


def _strictest(first: dict[str, Any], second: dict[str, Any]) -> dict[str, Any]:
    """Both sets of limits at once, for a value that two declarations read."""
    out = dict(first)
    kinds = {first.get("type"), second.get("type")} - {None}
    if len(kinds) == 2 and kinds != {"integer", "number"}:
        # Text takes anything, so the other kind wins, unless the text has limits of its own.
        text = first if first["type"] == "string" else second if second["type"] == "string" else None
        if text is None or set(text) & {"format", "enum", "pattern", "minLength", "maxLength"}:
            out[_UNSURE] = True
    # Allowed values beside a format, or a list beside a single value: which one holds can't be told.
    if ("enum" in first and "format" in second) or ("format" in first and "enum" in second):
        out[_UNSURE] = True
    described = [s for s in (first, second) if "type" in s or "enum" in s]
    if len(described) == 2 and (first.get("type") == "array") != (second.get("type") == "array"):
        out[_UNSURE] = True
    for key, value in second.items():
        if key == "type" and {out.get(key), value} == {"integer", "number"}:
            out[key] = "integer"
        elif key not in out or (key == "type" and out[key] == "string" and "format" not in out):
            out[key] = value
        elif key in ("minimum", "exclusiveMinimum", "minLength", "minItems", "minProperties"):
            out[key] = max(out[key], value)
        elif key in ("maximum", "exclusiveMaximum", "maxLength", "maxItems", "maxProperties"):
            out[key] = min(out[key], value)
        elif key == "enum":
            out[key] = [v for v in out[key] if v in value]
        elif key == "items":
            out[key] = _strictest(out[key], value)
        elif key in ("pattern", "multipleOf", "format") and out[key] != value:
            out[_UNSURE] = True  # a sentence can't say both
    return out


# -- describing a value ---------------------------------------------------------------------------
def describe(constraint: dict[str, Any]) -> str:
    """``constraint`` in words: "an integer, at least 1, at most 10"."""
    if "enum" in constraint:
        return "one of " + ", ".join(json.dumps(v) for v in constraint["enum"])
    parts = [_FORMATS.get(constraint.get("format", ""), "") or _KINDS.get(constraint.get("type", ""), "")]
    for key, words in _WORDS:
        if key in constraint:
            text = words.format(constraint[key])
            if constraint[key] == 1 and text.endswith("s"):
                text = text[:-3] + "y" if text.endswith("ies") else text[:-1]
            parts.append(text)
    text = ", ".join(p for p in parts if p)
    if "uniqueItems" in constraint and text:
        text += ", all different"
    if "items" in constraint:
        text += f"; each item {describe(constraint['items'])}"
    return text


# -- looking a value up ---------------------------------------------------------------------------
class _Route:
    """The declarations of one route, read once for all the errors of a reply."""

    def __init__(self, route: Any, app: Any):
        self.route = route
        self.strict = bool(getattr(app, "validate_annotated", False))
        self.typed = bool(getattr(app, "typed_params", False))
        self.overrides = getattr(app, "dependency_overrides", {})
        self._fields: dict[type, dict[str, tuple[str, Any, Optional[FieldInfo]]]] = {}
        self._body: Optional[list[tuple[Optional[str], Any, Any, str]]] = None
        self._params: Optional[dict[tuple[str, str], dict[str, Any]]] = None

    def _dependencies(self) -> list[Any]:
        """The parameters of every dependency, as a request would read them."""
        pending = [spec.dep.call for spec in self.route.param_specs if spec.kind == "dep"]
        seen: set[int] = set()
        out: list[Any] = []
        while pending:
            call = pending.pop(0)
            for _ in range(2):  # a request looks an override up twice
                call = self.overrides.get(call, call)
            if id(call) in seen:
                continue
            seen.add(id(call))
            for spec in callable_plan(call):
                if spec.kind == "dep":
                    pending.append(spec.dep.call)
                else:
                    out.append(spec)
        return out

    def _body_names(self) -> set[str]:
        names = set(self.route.request_body_param_names or ())
        if self.route.request_body_param_name:
            names.add(self.route.request_body_param_name)
        return names

    # body
    def body_roots(self) -> list[tuple[Optional[str], Any, Any, str]]:
        """``(key, type, marker, name)`` for each thing read from the body. ``key`` is ``None``
        where the body is the value itself."""
        if self._body is None:
            names = self._body_names()
            handler = [spec for spec in self.route.param_specs if spec.kind != "dep" and spec.name in names]
            roots: list[tuple[Optional[str], Any, Any, str]] = []
            for spec in handler:
                param = spec.param
                embed = param.embed if param is not None and param.embed is not None else len(handler) > 1
                key = (param.alias if param is not None and param.alias else spec.name) if embed else None
                roots.append((key, spec.annotation, param, (param.alias if param is not None else None) or spec.name))
            for spec in self._dependencies():
                if spec.param is not None and spec.param.source == "body":
                    roots.append((spec.param.alias or spec.name, spec.annotation, spec.param, spec.param.alias or spec.name))
                elif spec.kind == "auto" and spec.default is inspect.Parameter.empty and is_body_type(spec.annotation):
                    base = strip_type(spec.annotation)
                    roots.append((None, base if is_model_type(base) else spec.annotation, None, spec.name))
            self._body = roots
        return self._body

    def fields(self, tp: type) -> dict[str, tuple[str, Any, Optional[FieldInfo]]]:
        """``{key the client sends: (name to show, type, limits)}`` for a model, dataclass or typed dict."""
        if tp in self._fields:
            return self._fields[tp]
        out: dict[str, tuple[str, Any, Optional[FieldInfo]]] = {}
        if issubclass(tp, Model):
            plain: dict[str, tuple[str, Any, Optional[FieldInfo]]] = {}
            for name, hint in _model_fields(tp).items():
                default = getattr(tp, name, MISSING)
                base, inside = _split_annotated(hint)
                fi = inside or (default if isinstance(default, FieldInfo) else None)
                shown = fi.alias if fi and fi.alias else name
                out[shown] = plain[name] = (shown, base, fi)
            for name, entry in plain.items():
                out.setdefault(name, entry)  # an alias wins over another field's name
        elif _is_typed_dict_class(tp):
            for name, hint in class_annotations(tp).items():
                out[name] = (name, hint, None)
        elif is_dataclass(tp):
            hints = inherited_annotations(tp)
            for f in dataclass_fields(tp):
                out[f.name] = (f.name, hints.get(f.name, f.type), None)
        self._fields[tp] = out
        return out

    def _walk(self, tp: Any, path: list[Any]) -> Optional[tuple[str, Any, Optional[FieldInfo]]]:
        """Follow ``path`` into ``tp``: the label, type and limits there, or ``None`` if unsure."""
        label, fi = "", None
        if len(path) > _MAX_DEPTH:
            return None
        for segment in path:
            tp = _split_annotated(_unqualified(tp))[0]
            members = [a for a in _union_args(tp) if a is not type(None)]
            if members:
                if len(members) != 1:
                    return None
                tp = _split_annotated(members[0])[0]
            origin = get_origin(tp)
            args = get_args(tp)
            if origin is list and isinstance(segment, int) and args:
                tp, fi, label = args[0], None, f"{label}[{segment}]"
            elif origin is dict and len(args) == 2:
                tp, fi, label = args[1], None, f"{label}.*"  # the key is the client's own text
            elif isinstance(tp, type) and isinstance(segment, str) and segment in self.fields(tp):
                shown, tp, fi = self.fields(tp)[segment]
                label = f"{label}.{shown}" if label else shown
            else:
                return None
        return label, tp, fi

    def body(self, path: list[Any]) -> Optional[tuple[str, dict[str, Any]]]:
        """The label and limits at ``path``, when every declaration that reaches it agrees."""
        found: list[tuple[str, dict[str, Any]]] = []
        for key, tp, param, _name in self.body_roots():
            if key is None:
                rest, prefix = path, ""
            elif path and path[0] == key:
                rest, prefix = path[1:], key
            else:
                continue
            reached = self._walk(tp, rest)
            if reached is None:
                continue
            label, value, fi = reached
            schema = _schema(value, fi, annotated=self.strict)
            if not rest and param is not None:
                schema = self._marked(value, schema, param)
            if prefix and label and not label.startswith(("[", ".")):
                label = f"{prefix}.{label}"
            else:
                label = prefix + label
            found.append((label, schema))
        if not found or any(other != found[0] for other in found[1:]):
            return None
        return found[0]

    def whole_body(self, path: list[Any]) -> Optional[dict[str, Any]]:
        """The limits of a body that is one number, string or list, which an error names after
        the parameter although the client sends it bare."""
        roots = self.body_roots()
        if len(roots) != 1 or len(path) != 1:
            return None
        key, tp, param, name = roots[0]
        if key is not None or param is None or not param.has_constraints or path[0] != name:
            return None
        schema = _schema(tp, None, annotated=self.strict)
        if schema.get("type") not in ("array", "string", "integer", "number"):
            return None
        return self._marked(tp, schema, param)

    def _marked(self, tp: Any, schema: dict[str, Any], param: Any) -> dict[str, Any]:
        """A body parameter with a marker: limits in its own ``Annotated`` are enforced too."""
        base, inside = _split_annotated(_unqualified(tp))
        if inside is not None:
            schema = _strictest(schema, _schema(base, inside, annotated=self.strict))
        return _limited(schema, param) if param.has_constraints else schema

    # parameters
    def params(self) -> dict[tuple[str, str], dict[str, Any]]:
        """``{(source, name): limits}`` for the query, path, header, cookie and form parameters."""
        if self._params is None:
            out: dict[tuple[str, str], dict[str, Any]] = {}
            names = self._body_names()
            handler = [s for s in self.route.param_specs if s.kind != "dep" and not (s.kind == "auto" and s.name in names)]
            for spec in [*handler, *self._dependencies()]:
                for (source, name), schema in self._param(spec):
                    key = (source, _param_name(source, name))
                    out[key] = _strictest(out[key], schema) if key in out else schema
            self._params = out
        return self._params

    def _param(self, spec: Any) -> list[tuple[tuple[str, str], dict[str, Any]]]:
        param = spec.param
        if spec.kind not in ("auto", "param") or (param is not None and param.source == "body"):
            return []
        if param is not None:
            source, name = param.source, param.alias or spec.name
        elif spec.name in self.route.path_param_names:
            source, name = "path", spec.name
        elif spec.default is inspect.Parameter.empty and is_body_type(spec.annotation):
            return []
        else:
            source, name = "query", spec.name
        if source == "host":
            source, name = "header", "host"
        if source == "file":
            return [((source, name), {})]
        model = strip_type(spec.annotation)
        if param is not None and source in _MODEL_SOURCES and is_model_type(model):
            fields = self.fields(model) if isinstance(model, type) else {}
            return [((source, key), {_FILE: True} if _is_upload(hint) else _schema(hint, fi, annotated=self.strict)) for key, (_shown, hint, fi) in fields.items()]
        annotation = str if spec.annotation is inspect.Parameter.empty or spec.annotation is None else spec.annotation
        tp = _split_annotated(annotation)[0]
        # Without ``typed_params`` most types are handed on as the text sent, so nothing about them holds.
        if self.typed or _is_cast(tp):
            schema = _schema(tp, None, annotated=False)
        else:
            schema = {"type": "array"} if _is_list_annotation(tp) else {}
        if not schema and (self.typed or (param is not None and param.has_constraints)):
            schema = {_UNSURE: True}  # a type that can't be described, such as a fixed tuple
        elif param is not None and param.has_constraints:
            schema = _limited(schema, param)
        return [((source, name), schema)]


def _is_cast(tp: Any) -> bool:
    """Whether a parameter of this type is converted without ``typed_params``."""
    members = [a for a in _union_args(tp) if a is not type(None)]
    if members:
        return len(members) == 1 and _is_cast(members[0])
    if get_origin(tp) is list:
        args = get_args(tp)
        return bool(args) and _is_cast(args[0])
    return tp in (str, int, float, bool)


def _param_name(source: str, name: str) -> str:
    """A header is one header however it is spelled."""
    return name.lower().replace("_", "-") if source == "header" else name


def _is_upload(tp: Any) -> bool:
    tp = _split_annotated(_unqualified(tp))[0]
    members = [a for a in _union_args(tp) if a is not type(None)]
    args = members or (get_args(tp) if get_origin(tp) is list else ())
    if args:
        return any(_is_upload(a) for a in args)
    return isinstance(tp, type) and tp.__name__ == "UploadFile"


def _limited(schema: dict[str, Any], param: Any) -> dict[str, Any]:
    """Add the limits of a ``Query(ge=...)``-style marker. A list's length is the list's own."""
    is_list = schema.get("type") == "array"
    out = dict(schema)
    target = dict(schema.get("items") or {}) if is_list else out
    lengths = ("minItems", "maxItems") if is_list else ("minLength", "maxLength")
    for attr, key in (("min_length", lengths[0]), ("max_length", lengths[1])):
        value = getattr(param, attr)
        if value is not None:
            limit: dict[str, Any] = {}
            _put(limit, key, value)
            out.update(_strictest({k: out[k] for k in (key,) if k in out}, limit))
    for attr, key in _NUMBER_LIMITS:
        value = getattr(param, attr)
        if value is None:
            continue
        number = _number(value)
        if number is None:
            out[_UNSURE] = True
        else:
            target.update(_strictest({k: target[k] for k in (key,) if k in target}, {key: number}))
    if param.pattern is not None:
        pattern = _pattern(param.pattern)
        if pattern is None:
            out[_UNSURE] = True
        elif "pattern" in target and target["pattern"] != pattern:
            out[_UNSURE] = True
        else:
            target["pattern"] = pattern
    if is_list and target:
        out["items"] = target
    return out


# -- one error ------------------------------------------------------------------------------------
def _from_error(kind: str, ctx: dict[str, Any], is_list: bool) -> dict[str, Any]:
    """The limits the error itself shows. They are the ones that refused the value."""
    out = dict(_TYPE_HINTS.get(kind, {}))
    items: dict[str, Any] = {}
    for key, value in ctx.items():
        word = _CTX_KEYS.get(key)
        if word is None or value is None:
            continue
        if word == "enum":
            if isinstance(value, (list, tuple)):
                out.update(_choices(value))
        elif word == "pattern":
            if (text := _pattern(value)) is None:
                out[_UNSURE] = True
            else:
                (items if is_list else out)[word] = text
        elif isinstance(value, (int, float, Decimal)) and (number := _number(value)) is not None:
            if is_list and word.endswith("Length"):
                out[word.replace("Length", "Items")] = number
            elif is_list and not word.endswith("Items"):
                items[word] = number
            else:
                out[word] = number
    if items:
        out["items"] = items
    return out


def _named(source: Any, label: str) -> str:
    if source == "header":
        return f"the `{label}` header"
    if source in ("query", "cookie", "form", "file"):
        words = {"query": "query parameter", "cookie": "cookie", "form": "form field", "file": "file"}[source]
        return f"the `{label}` {words}"
    if source == "path":
        return f"`{label}` in the path"
    if not label:
        return "the request body"
    if ".*" in label and not (label.count(".*") == 1 and label.endswith(".*")):
        return "the value at `location`"
    if label.endswith(".*"):
        return f"each entry of `{label[:-2]}`" if label != ".*" else "each entry of the request body"
    return f"`{label}`"


def _for_error(declared_in: Optional[_Route], error: dict[str, Any]) -> dict[str, Any]:
    raw = error.get("loc") or []
    loc = list(raw) if isinstance(raw, (list, tuple)) else [raw]
    kind = str(error.get("type", ""))
    ctx = error.get("ctx") if isinstance(error.get("ctx"), dict) else {}
    source = loc[0] if loc else None
    location = list(loc)
    label: Optional[str] = None  # stays None unless the value is matched to its declaration
    schema: dict[str, Any] = {}
    if source in _PARAM_SOURCES and len(loc) >= 2:
        name = loc[1]
        if source == "header" and isinstance(name, str):
            location[1] = name.lower().replace("_", "-")  # the header that is read for ``x_tenant``
        if declared_in is not None and isinstance(name, str):
            declared = declared_in.params().get((source, _param_name(source, name)))
            if declared is not None and source in ("cookie", "path") and declared.get("type") == "array":
                declared = {_UNSURE: True}  # only one value can be sent there
            if declared is not None and len(loc) == 2:
                label, schema = str(location[1]), declared
            elif declared is not None and len(loc) == 3 and isinstance(loc[2], int) and "items" in declared:
                label, schema = f"{location[1]}[{loc[2]}]", declared["items"]
    elif source == "body" and declared_in is not None:
        whole = declared_in.whole_body(loc[1:])
        if whole is not None:
            loc, location, label, schema = ["body"], ["body"], "", whole
        elif (reached := declared_in.body(loc[1:])) is not None:
            label, schema = reached

    shown = _from_error(kind, ctx, schema.get("type") == "array")
    if schema.get("type") and shown.get("type") and shown["type"] != schema["type"]:
        label, schema = None, {}  # the error is about something other than what is declared here
        shown = _from_error(kind, ctx, False)
    if label is None:  # with no declaration, a pattern's flags can't be known
        shown.pop("pattern", None)
        shown.get("items", {}).pop("pattern", None)
    constraint = _strictest(schema, shown)
    constraint = _usable(constraint, source in _PARAM_SOURCES)
    if constraint.pop(_UNSURE, False):
        constraint, ctx = {}, {}
    # A limit on a declaration of several kinds, such as ``int | str``, says too little to follow.
    if label is not None and not any(key in constraint for key in ("type", "format", "enum", _FILE)):
        constraint = {}
    at_root = source == "body" and len(loc) == 1
    if at_root:
        what = "the request body"
    else:
        what = _named(source, label) if label is not None else "the value at `location`"
    wanted = describe(constraint)
    tail = f": {wanted}" if wanted else ""
    is_list = constraint.get("type") == "array" and source in _REPEATABLE and len(loc) == 2
    once = f" Repeat the name once for each value{tail}."
    unsure = f"Correct {what}. The error message says what is wrong."

    if source == "file" or kind == "type_error.file" or constraint.pop(_FILE, False):
        action = "add_field" if kind == "value_error.missing" else "change_type"
        return _item(location, action, f"Send {what} as a file part of a multipart/form-data body.")
    if kind == "value_error.missing" or (kind == "type_error.none_not_allowed" and at_root):
        if at_root:
            return _item(location, "add_field", f"Send a request body{tail}.", constraint)
        action = "add_header" if source == "header" else "add_field"
        if is_list:
            return _item(location, action, f"Add {what}.{once}", constraint)
        return _item(location, action, f"{'Send' if source == 'header' else 'Add'} {what}{tail}.", constraint)
    if kind == "type_error.none_not_allowed":
        return _item(location, "change_value", f"Set {what} to a value, not null{tail}.", constraint)
    if "enum" in constraint:
        return _item(location, "choose_allowed", f"Set {what} to {wanted}.", constraint)
    if "allowed" in ctx:
        return _item(location, "choose_allowed", f"Set {what} to one of the allowed values in the error's `ctx`.", constraint)

    if kind.startswith("value_error.number."):
        action = "change_value"
    elif kind.endswith((".min_length", ".max_length", ".min_items", ".max_items")):
        action = "change_length"
    elif "format" in constraint and (kind in _TYPE_HINTS or kind.startswith("type_error.")):
        action = "use_format"
    elif kind.startswith("type_error."):
        action = "change_type"
    elif kind == "value_error.string.pattern":
        action = "change_value"
    else:
        # A validator of the app's own, a union or a discriminator: the message says what is wrong.
        return _item(location, "change_value", unsure, constraint)
    # "Set x to with at least ..." says nothing a client can use.
    if not wanted or wanted.startswith(("with ", "matching ")):
        return _item(location, action, unsure, constraint)
    if is_list:
        return _item(location, action, f"Correct {what}.{once}", constraint)
    if action == "use_format":
        return _item(location, action, f"Send {what} as {wanted}.", constraint)
    return _item(location, action, f"Set {what} to {wanted}.", constraint)


# -- the whole reply ------------------------------------------------------------------------------
def _add_credential(source: str, name: str) -> dict[str, Any]:
    if source == "header":
        return _item(["header", name.lower()], "add_header", f"Send your API key in the `{name}` header.")
    return _item([source, name], "add_field", f"Send your API key in the `{name}` {'cookie' if source == 'cookie' else 'query parameter'}.")


def _sent_as_text(route: _Route, errors: list[dict[str, Any]], content_type: str) -> bool:
    """A form or text body where JSON is read: its values are all text, so some can never pass."""
    sent = content_type.split(";", 1)[0].strip().lower()
    if not (sent in ("application/x-www-form-urlencoded", "multipart/form-data") or sent.startswith("text/")):
        return False
    if not any(str(e.get("type", "")).startswith("type_error.") and list(e.get("loc") or [None])[0] == "body" for e in errors):
        return False
    roots = route.body_roots()
    return bool(roots) and all(param is None or "json" in (param.media_type or "json") for _key, _tp, param, _name in roots)


def build(route: Any, exc: HTTPError, app: Any = None, headers: Optional[dict[str, str]] = None) -> list[dict[str, Any]]:
    """The hints for one error, or an empty list when there is nothing certain to say."""
    status, message = exc.status, exc.message
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    headers = headers or {}
    if status == 422 and isinstance(detail.get("errors"), list):
        # An error of the app's own that names no place gets no hint.
        errors = [e for e in detail["errors"][:MAX_ITEMS] if isinstance(e, dict) and e.get("loc")]
        # A route kept out of the API document has its declarations kept out of hints too.
        described = route is not None and route.include_in_schema
        declared_in = _Route(route, app) if described else None
        hints = [_for_error(declared_in, e) for e in errors]
        if declared_in is not None and _sent_as_text(declared_in, errors, headers.get("content-type", "")):
            hints.insert(0, _item(["header", "content-type"], "add_header", "Send the body as JSON with `Content-Type: application/json`."))
        return hints[:MAX_ITEMS]
    if message == "Malformed JSON body":
        where = f" It stops being JSON at line {detail['line']}, column {detail['column']}." if "line" in detail and "column" in detail else ""
        return [_item(["body"], "use_format", f"Send the body as valid JSON, encoded as UTF-8.{where}", {"format": "json"})]
    wanted_scopes = detail.get("required")
    if isinstance(wanted_scopes, (list, tuple)) and status == 403 and (message == "Insufficient scope" or getattr(exc, "_required_kind", None) == "scopes"):
        scopes = [str(s) for s in wanted_scopes]
        which = "one of these scopes" if detail.get("mode") == "any" else "all of these scopes"
        location = ["header", "authorization"] if "authorization" in headers else ["auth"]
        return [_item(location, "request_scope", f"The caller needs {which}: {', '.join(scopes)}.", {"scopes": scopes})]
    if message == "Missing API key":
        return [_add_credential(source, str(detail[source])) for source in ("header", "query", "cookie") if source in detail]
    if status == 401 and message == "Missing Authorization header":
        return [_item(["header", "authorization"], "add_header", "Send the `Authorization` header with your token, such as `Bearer <token>`.")]
    if message == "Missing or invalid Basic credentials":
        return [_item(["header", "authorization"], "add_header", "Send `Authorization: Basic ` followed by base64 of `username:password`.")]
    if message == "CSRF token missing" and "header" in detail:
        name = str(detail["header"])
        return [_item(["header", name.lower()], "add_header", f"Send the CSRF token in the `{name}` header.")]
    if status == 415 and isinstance(detail.get("expected"), str):
        expected = detail["expected"]
        if expected.startswith("multipart/"):
            return [_item(["header", "content-type"], "add_header", f"Send the body as `{expected}`, with its boundary in the `Content-Type` header.")]
        return [_item(["header", "content-type"], "add_header", f"Send the body with `Content-Type: {expected}`.", {"enum": [expected]})]
    return []


__all__ = ["MAX_ITEMS", "build", "describe"]
