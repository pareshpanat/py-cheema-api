"""Send only the declared fields when ``response_model`` wraps a model.

``response_model=Out`` validates the reply and keeps the fields of ``Out``. This module covers
the other shapes: ``list[Out]``, ``Out | None``, ``dict[str, Out]``, unions, dataclasses, typed
dicts and any mix of them.

It only removes keys. Values are not validated, converted or given defaults, so a reply that
was sent before is still sent, without the fields the model doesn't declare.
"""

from __future__ import annotations

import inspect
import logging
import types
from collections import OrderedDict, defaultdict, deque
from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    AsyncIterator,
    Collection,
    Generator,
    Iterable,
    Iterator,
    Mapping,
    MutableMapping,
    MutableSequence,
    MutableSet,
    Sequence,
)
from collections.abc import Set as AbstractSet
from dataclasses import fields as dataclass_fields
from dataclasses import is_dataclass, replace
from typing import (
    Annotated,
    Any,
    Callable,
    ClassVar,
    Optional,
    TypeVar,
    Union,
    cast,
    get_args,
    get_origin,
)

from .annotations import class_annotations, inherited_annotations, is_unresolved
from .data import _Rows, is_table, iter_rows, table_columns
from .models import (
    FieldInfo,
    Model,
    _discriminator_tags_for_arg,
    _model_config,
    _model_fields,
    _split_annotated,
    _ValidatedModel,
    unwrap_optional,
)
from .pydantic_compat import is_pydantic_model_class, is_pydantic_model_instance
from .response import SSEEvent, _find_encoder

logger = logging.getLogger("cheema")

_SEQUENCES = (list, tuple, set, frozenset, deque, Sequence, MutableSequence, Iterable, Collection, AbstractSet, MutableSet)
_STREAMS = (Iterator, Generator, AsyncIterator, AsyncIterable, AsyncGenerator)
_MAPPINGS = (dict, Mapping, MutableMapping, OrderedDict, defaultdict)


def _is_typed_dict(tp: Any) -> bool:
    return isinstance(tp, type) and issubclass(tp, dict) and hasattr(tp, "__required_keys__")


def _is_object_class(tp: Any) -> bool:
    """True for the classes whose instances have a declared set of fields."""
    return isinstance(tp, type) and (
        (issubclass(tp, Model) and tp is not Model)
        or is_pydantic_model_class(tp)
        or is_dataclass(tp)
        or _is_typed_dict(tp)
    )


def _is_root_model(tp: Any) -> bool:
    return is_pydantic_model_class(tp) and bool(getattr(tp, "__pydantic_root_model__", False))


def _is_secret(tp: Any) -> bool:
    """True for pydantic's ``SecretStr`` and ``SecretBytes``, on their own or with ``None``."""
    tp = _strip(tp)
    if _is_union(tp):
        return any(_is_secret(a) for a in get_args(tp))
    return isinstance(tp, type) and any(
        base.__module__.startswith("pydantic") and base.__name__ in ("SecretStr", "SecretBytes")
        for base in tp.__mro__
    )


def _mask(value: Any) -> Any:
    # pydantic sends a secret as asterisks; a plain string in a dict gets the same.
    return "**********" if isinstance(value, (str, bytes)) and value else value


def _strip(tp: Any) -> Any:
    """Remove the wrappers that don't change the shape of a value."""
    while True:
        origin = get_origin(tp)
        if origin is Annotated or getattr(origin, "_name", None) in ("Required", "NotRequired", "Final", "ReadOnly"):
            tp = get_args(tp)[0]
        elif _is_root_model(tp):
            tp = tp.model_fields["root"].annotation
        elif hasattr(tp, "__supertype__"):  # NewType
            tp = tp.__supertype__
        elif type(tp).__name__ == "TypeAliasType":  # ``type Users = list[Out]``
            tp = tp.__value__
        else:
            return tp


def _is_union(tp: Any) -> bool:
    return get_origin(tp) in (Union, types.UnionType)


def wraps_model(tp: Any, _seen: Optional[set[int]] = None) -> bool:
    """True if a model, dataclass or typed dict appears anywhere in ``tp``."""
    seen = set() if _seen is None else _seen
    try:
        tp = _strip(tp)
    except Exception:  # a type alias that names something missing
        return False
    if id(tp) in seen:
        return False
    seen.add(id(tp))
    if _is_object_class(tp) or _is_object_class(get_origin(tp)):
        return True
    return any(wraps_model(arg, seen) for arg in get_args(tp))


def _bind(ann: Any, typevars: dict[Any, Any]) -> Any:
    """Fill in the type variables of a generic dataclass or model field."""
    if isinstance(ann, TypeVar):
        return typevars.get(ann, ann)
    params = getattr(ann, "__parameters__", None)
    if typevars and params and not isinstance(ann, type):
        try:
            return ann[tuple(typevars.get(p, p) for p in params)]
        except TypeError:
            return ann
    return ann


def _declared_fields(cls: Any, typevars: dict[Any, Any]) -> Iterator[tuple[list[str], Any]]:
    """``(the keys a reply may use for it, its declared type)`` for each field of a class."""
    if is_pydantic_model_class(cls):
        for name, info in cls.model_fields.items():
            if info.exclude is True:  # pydantic never sends these
                continue
            keys = [name, info.alias, info.serialization_alias]
            validation = info.validation_alias
            keys.extend(getattr(validation, "choices", None) or [validation])
            yield [key for key in keys if isinstance(key, str)], info.annotation
        for name, computed in getattr(cls, "model_computed_fields", {}).items():
            yield [key for key in (name, computed.alias) if key], computed.return_type
    elif issubclass(cls, Model):
        # inherit_fields=False keeps a model to its own fields; otherwise parents' fields count.
        inherit = _model_config(cls).get("inherit_fields", True)
        for name, ann in (inherited_annotations if inherit else class_annotations)(cls).items():
            if ann is ClassVar or get_origin(ann) is ClassVar:
                continue
            info = getattr(cls, name, None)
            if not isinstance(info, FieldInfo):
                meta = get_args(ann)[1:] if get_origin(ann) is Annotated else ()
                info = next((m for m in meta if isinstance(m, FieldInfo)), None)
            yield [name, info.alias] if info is not None and info.alias else [name], _bind(ann, typevars)
    elif is_dataclass(cls):
        annotations = inherited_annotations(cls)
        for f in dataclass_fields(cls):
            yield [f.name], _bind(annotations.get(f.name, f.type), typevars)
    else:
        for name, ann in class_annotations(cls).items():  # a typed dict
            yield [name], _bind(ann, typevars)


def _field_types(cls: Any, typevars: dict[Any, Any]) -> tuple[dict[str, Any], bool]:
    """``({key a reply may use: declared type}, keep unknown keys)`` for one class."""
    out = {key: declared for keys, declared in _declared_fields(cls, typevars) for key in keys}
    return out, is_pydantic_model_class(cls) and cls.model_config.get("extra") == "allow"


def field_aliases(tp: Any) -> tuple[dict[str, frozenset[str]], dict[str, frozenset[str]]]:
    """For each key of a field that has an alias, all the keys of that field.

    The first dict covers the top-level objects of a reply of type ``tp``, the second every depth.
    """
    top: dict[str, frozenset[str]] = {}
    every: dict[str, frozenset[str]] = {}
    seen: set[tuple[Any, bool]] = set()

    def walk(tp: Any, outer: bool) -> None:
        try:
            tp = _strip(tp)
        except Exception:  # a type alias that names something missing
            return
        origin = get_origin(tp) or tp
        if _is_object_class(origin):
            if (origin, outer) in seen:
                return
            seen.add((origin, outer))
            for keys, declared in _declared_fields(origin, dict(zip(getattr(origin, "__parameters__", ()), get_args(tp)))):
                group = frozenset(keys)
                for key in group if len(group) > 1 else ():
                    every[key] = every.get(key, group) | group
                    if outer:
                        top[key] = top.get(key, group) | group
                walk(declared, False)
            return
        for arg in get_args(tp):
            walk(arg, outer and origin not in _MAPPINGS)

    walk(tp, True)
    return top, every


class _Builder:
    """Turns a type into a function that drops undeclared keys, or ``None`` if nothing to do."""

    def __init__(self, encoders: Optional[dict[type, Any]], keep_encoded: bool = False):
        self.encoders = encoders
        self.keep_encoded = keep_encoded  # leave what a custom encoder writes as it is
        self.cache: dict[Any, Optional[_Shape]] = {}

    def build(self, declared: list[Any]) -> Optional[_Shape]:
        flat: list[Any] = []
        nullable_free: list[Any] = list(declared)
        discriminator = None
        while nullable_free:
            tp = nullable_free.pop(0)
            if get_origin(tp) is Annotated:
                info = next((m for m in get_args(tp)[1:] if isinstance(m, FieldInfo)), None)
                if info is not None and info.discriminator:
                    discriminator = info.discriminator
            tp = _strip(tp)
            if _is_union(tp):
                nullable_free[:0] = get_args(tp)
            elif tp is not type(None) and tp not in flat:
                flat.append(tp)

        key: Any = (tuple(flat), discriminator)
        try:
            return self.cache[key]
        except KeyError:
            pass
        except TypeError:  # unhashable annotation
            key = None
        shape = None
        if any(wraps_model(tp) for tp in flat):
            shape = _Shape(self, flat, discriminator)
        if key is not None:
            self.cache[key] = shape
        if shape is not None:
            shape.compile()
            if shape.empty:
                shape = None
                if key is not None:
                    self.cache[key] = None
        return shape


class _Shape:
    """What one position in a reply may hold: objects, a sequence, a mapping, or a mix."""

    def __init__(self, builder: _Builder, members: list[Any], discriminator: Optional[str]):
        self.builder = builder
        self.members = members
        self.discriminator = discriminator
        self.classes: list[type] = []
        self.typevars: dict[Any, Any] = {}
        self.items: Optional[_Shape] = None
        self.values: Optional[_Shape] = None
        self.empty = False
        self.any_items = False  # a list of anything is allowed here
        self._fields: Optional[dict[type, tuple[dict[str, Any], bool]]] = None
        self._merged: dict[tuple[type, ...], tuple[dict[str, Optional[Callable[[Any], Any]]], bool]] = {}
        self._warned = False

    def compile(self) -> None:
        items: list[Any] = []
        values: list[Any] = []
        any_mapping = any_sequence = False
        for tp in self.members:
            if tp is Any or tp is object:
                any_mapping = any_sequence = True
                continue
            origin = get_origin(tp) or tp
            args = get_args(tp)
            if _is_object_class(origin):
                self.classes.append(origin)
                self.typevars.update(zip(getattr(origin, "__parameters__", ()), args))
            elif origin in _STREAMS:
                items.extend(args[:1])  # the rest of Generator[...] is what it is sent and returns
                any_sequence = any_sequence or not args
            elif origin in _SEQUENCES:
                found = [a for a in args if a is not Ellipsis]
                if found:
                    items.extend(found)
                else:
                    any_sequence = True
            elif origin in _MAPPINGS:
                if len(args) == 2:
                    values.append(args[1])
                else:
                    any_mapping = True
        # A plain ``list`` or ``dict`` among the choices allows any content.
        if any_mapping:
            self.classes, values = [], []
        if any_sequence:
            items = []
        self.any_items = any_sequence
        self.items = self.builder.build(items) if items else None
        self.values = self.builder.build(values) if values else None
        self.empty = not (self.classes or self.items or self.values)

    # --- objects ----------------------------------------------------------------------

    def _class_fields(self) -> dict[type, tuple[dict[str, Any], bool]]:
        if self._fields is None:
            self._fields = {cls: _field_types(cls, self.typevars) for cls in self.classes}
        return self._fields

    def fields(self, classes: tuple[type, ...]) -> tuple[dict[str, Optional[Callable[[Any], Any]]], bool]:
        """The keys that ``classes`` declare between them, each with its own shape."""
        try:
            return self._merged[classes]
        except KeyError:
            pass
        declared: dict[str, list[Any]] = {}
        keep_unknown = False
        for cls in classes:
            names, extra = self._class_fields()[cls]
            keep_unknown = keep_unknown or extra
            for name, ann in names.items():
                declared.setdefault(name, []).append(ann)
        merged: dict[str, Optional[Callable[[Any], Any]]] = {}
        for name, anns in declared.items():
            if any(is_unresolved(a) for a in anns):
                merged[name] = None
            elif any(_is_secret(a) for a in anns):
                merged[name] = _mask
            else:
                merged[name] = self.builder.build(anns)
        self._merged[classes] = (merged, keep_unknown)
        return merged, keep_unknown

    def _choose(self, data: Mapping[Any, Any]) -> tuple[type, ...]:
        """The classes ``data`` may be: one if a discriminator says so, else all of them."""
        if self.discriminator and len(self.classes) > 1:
            tag = data.get(self.discriminator)
            for cls in self.classes:
                if not is_pydantic_model_class(cls) and tag in _discriminator_tags_for_arg(cls, self.discriminator):
                    return (cls,)
        return tuple(self.classes)

    def project(self, data: Mapping[Any, Any], classes: Optional[tuple[type, ...]] = None) -> dict[Any, Any]:
        fields, keep_unknown = self.fields(classes or self._choose(data))
        # A Model that was validated holds what it may: its fields and what its own validators added.
        keep_unknown = keep_unknown or (self.builder.keep_encoded and isinstance(data, _ValidatedModel))
        out = {}
        for key, value in data.items():
            name = key if isinstance(key, str) else str(key)
            if name in fields:
                shape = fields[name]
                out[key] = value if shape is None else shape(value)
            elif keep_unknown:
                out[key] = value
        if data and not out and not self._warned:
            self._warned = True
            logger.warning(
                "response_model removed every key of a reply: none of them is a field of %s. "
                "Keys must match field names or aliases, including case.",
                " or ".join(cls.__name__ for cls in self.classes),
            )
        return out

    def _instance(self, value: Any) -> Any:
        cls = type(value)
        if is_pydantic_model_instance(value):
            if cls in self.classes:
                return value  # pydantic already dumps only what the class declares
            for declared in cast(list[Any], self.classes):
                if is_pydantic_model_class(declared) and isinstance(value, declared):
                    return declared.__pydantic_serializer__.to_python(value, mode="json")
            return self.project(value.model_dump(mode="json"))
        if is_dataclass(value) and not isinstance(value, type):
            data = {f.name: getattr(value, f.name) for f in dataclass_fields(value)}
            matching = tuple(c for c in self.classes if c is cls)
            return self.project(data, matching or None)
        return self._table(value, self) if is_table(value) else value

    # --- values -------------------------------------------------------------------------

    def __call__(self, value: Any) -> Any:
        if value is None or isinstance(value, (str, bytes, bytearray, int, float)):
            return value
        encoder = _find_encoder(value, self.builder.encoders)
        if encoder is not None:
            if self.builder.keep_encoded:
                return value
            encoded = encoder(value)
            return self._plain(encoded) if isinstance(encoded, (dict, list, tuple)) else value
        return self._plain(value)

    def _plain(self, value: Any) -> Any:
        if type(value) is dict or isinstance(value, Mapping):
            if self.classes and (self.values is None or not value or any(str(k) in self.fields(tuple(self.classes))[0] for k in value)):
                return self.project(value)
            if self.values is not None:
                return {k: self.values(v) for k, v in value.items()}
            return value
        if isinstance(value, (list, tuple, set, frozenset, deque)):
            if self.items is None:
                return value
            out = [self.items(v) for v in value]
            return tuple(out) if isinstance(value, tuple) else out
        if self.items is not None and self.items.classes and is_table(value):
            return self._table(value, self.items)
        if self.classes:
            return self._instance(value)
        return value

    def _table(self, table: Any, item: _Shape) -> Any:
        columns = table_columns(table)
        if columns is None:
            return table
        fields, keep_unknown = item.fields(tuple(item.classes))
        kept = columns if keep_unknown else [c for c in columns if c in fields]
        return _FilteredTable(table, columns, kept, item)

    def _stream_item(self) -> Optional["_Shape"]:
        """The shape of each item of a stream: this one, unless it says what its items are."""
        return self.items if self.items is not None or self.any_items else self

    def events(self, source: Any) -> Any:
        """Filter the data of a generator that a server-sent event response streams."""
        item = self._stream_item()
        if item is None or not (inspect.isgenerator(source) or inspect.isasyncgen(source)):
            return source

        def one(value: Any) -> Any:
            if isinstance(value, SSEEvent):  # a dataclass too, so this comes first
                return replace(value, data=one(value.data))
            if isinstance(value, (Mapping, list, tuple, deque)) or is_pydantic_model_instance(value) or (is_dataclass(value) and not isinstance(value, type)):
                return item(value)
            return value  # text and the like carry no fields

        if inspect.isgenerator(source):
            return (one(value) for value in source)

        async def filtered():
            async for value in source:
                yield one(value)

        return filtered()

    def rows(self, source: Any) -> Any:
        """Filter the rows of a generator that a CSV, NDJSON or JSON response streams."""
        item = self._stream_item()
        if item is None or not (inspect.isgenerator(source) or inspect.isasyncgen(source)):
            return source

        async def filtered():
            async for row in iter_rows(source):
                yield item(row)

        return filtered()


class _FilteredTable:
    """A table (DataFrame, Arrow table, cursor) with the undeclared columns left out.

    It offers ``columns`` and ``fetchmany``, so the table responses read it like any other.
    """

    def __init__(self, source: Any, all_columns: list[str], columns: list[str], item: _Shape):
        self.columns = columns
        self._source = source
        self._all_columns = all_columns
        self._item = item
        self._rows: Any = None

    async def fetchmany(self, size: int) -> list[Any]:
        if self._rows is None:
            self._rows = _Rows(self._source, None, size).__aiter__()  # missing values as None, like any table
        out: list[Any] = []
        while len(out) < size:
            try:
                row = await self._rows.__anext__()
            except StopAsyncIteration:
                break
            if not isinstance(row, Mapping):
                row = dict(zip(self._all_columns, row))
            out.append(self._item(dict(row)))
        return out


def compile_response_filter(tp: Any, encoders: Optional[dict[type, Any]] = None) -> Optional[Callable[[Any], Any]]:
    """A function that drops the keys ``tp`` doesn't declare, or ``None`` if ``tp`` has no model.

    ``encoders`` are the app's JSON encoders, so objects they turn into dicts are filtered too.
    """
    return _Builder(encoders).build([tp])


def _checks_everything(tp: Any, seen: set[Any]) -> bool:
    """Whether validating a value as ``tp`` leaves only declared keys, in the models inside it too."""
    if isinstance(tp, type):
        if is_pydantic_model_class(tp):  # an instance of a subclass is accepted as it is
            return False
        if not _is_object_class(tp) or tp in seen:
            return True
        seen.add(tp)
        if issubclass(tp, Model):
            return all(_checks_everything(unwrap_optional(_split_annotated(ann)[0]), seen) for ann in _model_fields(tp).values())
        return all(_checks_everything(ann, seen) for _keys, ann in _declared_fields(tp, {}))
    args = get_args(tp)
    if _is_union(tp) or get_origin(tp) is list:
        return all(_checks_everything(a, seen) for a in args)
    if get_origin(tp) is dict:
        return _checks_everything(args[1], seen)
    return not wraps_model(tp)


def compile_validated_filter(model: type[Model], encoders: Optional[dict[type, Any]] = None) -> Optional[Callable[[Any], Any]]:
    """Drops undeclared keys from the fields of a validated reply whose types validation passes over.

    That is a tuple, set, ``Sequence`` or ``Mapping`` of models, a generic model, a ``type`` alias
    and the like. ``None`` if ``model`` has no such field.
    """
    if _checks_everything(model, set()):
        return None
    shape = _Builder(encoders, keep_encoded=True).build([model])
    if shape is None:
        return None
    return lambda reply: shape(reply if isinstance(reply, _ValidatedModel) else _ValidatedModel(reply))
