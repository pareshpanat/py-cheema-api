"""Turning request strings into the types a parameter or a parameter model declares."""

from __future__ import annotations

import inspect
import types
from dataclasses import fields as dataclass_fields
from dataclasses import is_dataclass
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Annotated, Any, Literal, Union, get_args, get_origin
from uuid import UUID

from .annotations import class_annotations, inherited_annotations
from .models import FieldInfo, Model, _model_fields
from .pydantic_compat import is_pydantic_model_class

_MULTI = (list, set, frozenset, tuple)
_TRUE = ("true", "1", "yes", "y", "on")
_FALSE = ("false", "0", "no", "n", "off")


def strip_type(ann: Any) -> Any:
    """``ann`` without ``Annotated``, ``| None`` and ``type X = ...`` wrappers."""
    while True:
        if type(ann).__name__ == "TypeAliasType":
            ann = ann.__value__
            continue
        origin = get_origin(ann)
        if origin is Annotated:
            ann = get_args(ann)[0]
            continue
        if origin in (Union, types.UnionType):
            args = [a for a in get_args(ann) if a is not type(None)]
            if len(args) == 1:
                ann = args[0]
                continue
        return ann


def multi_origin(ann: Any) -> Any:
    """``list``, ``set``, ``frozenset`` or ``tuple`` when ``ann`` takes several values."""
    ann = strip_type(ann)
    origin = get_origin(ann) or ann
    return origin if origin in _MULTI else None


def convert(raw: str, ann: Any) -> Any:
    """One request string as ``ann``. Raises ``ValueError`` if it doesn't fit."""
    ann = strip_type(ann)
    if ann is str or ann is Any or ann is inspect._empty or ann is None:
        return raw
    if ann is bool:
        value = raw.lower().strip()
        if value in _TRUE:
            return True
        if value in _FALSE:
            return False
        raise ValueError(raw)
    if ann is int or ann is float:
        return ann(raw)
    if ann is datetime:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if ann is date or ann is time:
        return ann.fromisoformat(raw)
    if ann is UUID:
        return UUID(raw)
    if ann is Decimal:
        try:
            number = Decimal(raw)
        except InvalidOperation:
            raise ValueError(raw) from None
        if not number.is_finite():
            raise ValueError(raw)
        return number
    if ann is bytes:
        return raw.encode("utf-8")
    if isinstance(ann, type) and issubclass(ann, Enum):
        for member in ann:
            if str(member.value) == raw:
                return member
        raise ValueError(raw)
    origin = get_origin(ann)
    if origin is Literal:
        for allowed in get_args(ann):
            if isinstance(allowed, bool):
                if raw.lower() == str(allowed).lower():
                    return allowed
            elif str(allowed.value if isinstance(allowed, Enum) else allowed) == raw:
                return allowed
        raise ValueError(raw)
    if origin in (Union, types.UnionType):
        for option in get_args(ann):
            if option is type(None):
                continue
            try:
                return convert(raw, option)
            except ValueError:
                continue
        raise ValueError(raw)
    return raw


def convert_values(values: list[str], ann: Any, *, last: bool = False) -> Any:
    """The values sent for one parameter, as ``ann``."""
    origin = multi_origin(ann)
    if origin is None:
        return convert(values[-1 if last else 0], ann)
    args = get_args(strip_type(ann))
    if origin is tuple and args and Ellipsis not in args and len(args) > 1:
        if len(values) != len(args):
            raise ValueError(f"expected {len(args)} values")
        return tuple(convert(v, a) for v, a in zip(values, args))
    inner = args[0] if args else str
    return origin(convert(v, inner) for v in values)


def is_model_type(tp: Any) -> bool:
    """A ``Model``, pydantic model, dataclass or typed dict (but not an uploaded file)."""
    from .request import UploadFile

    if not isinstance(tp, type) or issubclass(tp, UploadFile) or tp is Model:
        return False
    return (
        issubclass(tp, Model)
        or is_pydantic_model_class(tp)
        or is_dataclass(tp)
        or (issubclass(tp, dict) and hasattr(tp, "__required_keys__"))
    )


def is_body_type(ann: Any) -> bool:
    """A type that can only come from a request body: a model, a list or union of models, or a dict."""
    ann = strip_type(ann)
    if is_model_type(ann):
        return True
    origin = get_origin(ann)
    if ann is dict or origin is dict:
        return True
    if origin is list:
        args = get_args(ann)
        return bool(args) and is_model_type(strip_type(args[0]))
    if origin in (Union, types.UnionType):
        return all(is_model_type(strip_type(a)) for a in get_args(ann) if a is not type(None))
    return False


def _pydantic_keys(info: Any) -> list[tuple[str, bool]]:
    """The names a pydantic field is read from, and whether it wants all the values sent as one."""
    alias = info.validation_alias if info.validation_alias is not None else info.alias
    if alias is None:
        return []
    out = []
    for choice in getattr(alias, "choices", None) or [alias]:
        if isinstance(choice, str):
            out.append((choice, False))
        elif getattr(choice, "path", None):  # ``AliasPath("names", 0)``: the first of ``names``
            out.append((str(choice.path[0]), len(choice.path) > 1))
    return out


def model_params(cls: Any) -> list[tuple[str, str | None, Any]]:
    """``(name, alias, type)`` for each field of a model used as query, header, cookie or form."""
    if is_pydantic_model_class(cls):
        return [(name, next((key for key, _ in _pydantic_keys(info)), None), info.annotation) for name, info in cls.model_fields.items()]
    if issubclass(cls, Model):
        out = []
        for name, ann in _model_fields(cls).items():
            info = getattr(cls, name, None)
            if not isinstance(info, FieldInfo):
                meta = get_args(ann)[1:] if get_origin(ann) is Annotated else ()
                info = next((m for m in meta if isinstance(m, FieldInfo)), None)
            out.append((name, info.alias if info is not None else None, ann))
        return out
    if is_dataclass(cls):
        annotations = inherited_annotations(cls)
        return [(f.name, None, annotations.get(f.name, f.type)) for f in dataclass_fields(cls) if f.init]
    return [(name, None, ann) for name, ann in class_annotations(cls).items()]


def model_values(cls: Any, sent: dict[str, list[Any]], *, header: bool = False) -> dict[str, Any]:
    """The fields of ``cls`` that the request sent, converted where they can be.

    A value that doesn't convert stays a string, so the model's own validation reports it.
    pydantic converts strings itself, so it gets them as they were sent.
    """
    out: dict[str, Any] = {}
    pydantic = is_pydantic_model_class(cls)
    for name, alias, ann in model_params(cls):
        keys = [alias, name] if alias else [name]
        nested: set[str] = set()
        if pydantic:
            found = _pydantic_keys(cls.model_fields[name])
            keys = [*(key for key, _ in found), name]
            nested = {key for key, whole in found if whole}
        for key in keys:
            values = sent.get(key.lower().replace("_", "-") if header else key)
            if values is None and header and key != name:
                values = sent.get(key.lower())  # a header really named with ``_``
            if values is None:
                continue
            origin = multi_origin(ann) or key in nested
            if pydantic:
                out[key] = list(values) if origin else values[-1 if header else 0]
            else:
                try:
                    out[key] = convert_values(values, ann, last=header)
                except (ValueError, TypeError):
                    out[key] = list(values) if origin else values[-1 if header else 0]
            break
    return out
