"""Turn annotations back into real types before the framework inspects them.

With ``from __future__ import annotations`` (PEP 563), or a quoted annotation,
``inspect.signature`` and ``__annotations__`` hand back strings. On Python 3.14+
(PEP 649) they can also raise ``NameError`` for names that only exist under
``TYPE_CHECKING``. Everything here copes with both.
"""

from __future__ import annotations

import functools
import inspect
import sys
import weakref
from typing import (
    Annotated,
    Any,
    ForwardRef,
    Literal,
    Mapping,
    Optional,
    get_args,
    get_origin,
    get_type_hints,
)

if sys.version_info >= (3, 14):
    import annotationlib

    def signature(fn: Any) -> inspect.Signature:
        """``inspect.signature`` that does not raise on unresolvable annotations."""
        return inspect.signature(fn, annotation_format=annotationlib.Format.FORWARDREF)

    def _own_annotations(cls: type) -> dict[str, Any]:
        return annotationlib.get_annotations(cls, format=annotationlib.Format.FORWARDREF)

else:

    def signature(fn: Any) -> inspect.Signature:
        """``inspect.signature`` that does not raise on unresolvable annotations."""
        return inspect.signature(fn)

    def _own_annotations(cls: type) -> dict[str, Any]:
        return getattr(cls, "__annotations__", {})


_SIGNATURES: dict[Any, inspect.Signature] = {}
_SIGNATURES_LIMIT = 4096
_CLASSES: "weakref.WeakKeyDictionary[type, dict[str, Any]]" = weakref.WeakKeyDictionary()


def is_unresolved(ann: Any) -> bool:
    """True if `ann` still contains a string or forward reference."""
    if isinstance(ann, (str, ForwardRef)):
        return True
    if isinstance(ann, (list, tuple)):  # e.g. the argument list of Callable[[...], ...]
        return any(is_unresolved(a) for a in ann)
    origin = get_origin(ann)
    if origin is Literal:  # its string arguments are values, not types
        return False
    args = get_args(ann)
    if origin is Annotated:  # the rest is metadata
        args = args[:1]
    return any(is_unresolved(a) for a in args)


def has_later_names(ann: Any, _seen: Optional[set[int]] = None) -> bool:
    """True if `ann`, or a field of a class it is made of, names something not defined yet."""
    if is_unresolved(ann):
        return True
    seen = _seen if _seen is not None else set()
    if isinstance(ann, type):
        if id(ann) in seen or ann.__module__ in ("builtins", "typing") or hasattr(ann, "model_validate"):  # pydantic does its own
            return False
        seen.add(id(ann))
        return any(has_later_names(a, seen) for a in inherited_annotations(ann).values())
    origin = get_origin(ann)
    if origin is Literal:
        return False
    args = get_args(ann)
    if origin is Annotated:
        args = args[:1]
    return any(has_later_names(a, seen) for a in args)


def later_fields(ann: Any, _seen: Optional[set[int]] = None) -> list[str]:
    """``Class.field`` for each field inside `ann` that names something not defined yet."""
    seen = _seen if _seen is not None else set()
    if isinstance(ann, type):
        if id(ann) in seen or ann.__module__ in ("builtins", "typing") or hasattr(ann, "model_validate"):
            return []
        seen.add(id(ann))
        found: list[str] = []
        for name, field_type in inherited_annotations(ann).items():
            if is_unresolved(field_type):
                found.append(f"{ann.__name__}.{name}")
            else:
                found.extend(later_fields(field_type, seen))
        return found
    if is_unresolved(ann) or get_origin(ann) is Literal:
        return []
    args = get_args(ann)[:1] if get_origin(ann) is Annotated else get_args(ann)
    return [name for arg in args for name in later_fields(arg, seen)]


def resolve_name(ann: Any, fn: Any, localns: Optional[Mapping[str, Any]] = None) -> Any:
    """`ann` with its names looked up where `fn` was written; unchanged if they aren't there."""
    return _evaluate(ann, _globals_for(fn), localns)


def namespace_size(fn: Any) -> int:
    return len(_globals_for(fn))


def _evaluate(ann: Any, globalns: Mapping[str, Any], localns: Optional[Mapping[str, Any]]) -> Any:
    """Resolve one annotation, returning it unchanged if that is not possible.

    One at a time, so that a single unresolvable name (a ``TYPE_CHECKING``
    import, say) does not leave every other annotation as a string.
    """
    if not is_unresolved(ann):
        return ann

    class Holder:
        pass

    Holder.__annotations__ = {"value": ann}
    try:
        return get_type_hints(Holder, dict(globalns), dict(localns or {}), include_extras=True)["value"]
    except Exception:
        return ann


def _module_namespace(obj: Any) -> dict[str, Any]:
    module = sys.modules.get(getattr(obj, "__module__", None) or "")
    return getattr(module, "__dict__", {})


def _globals_for(fn: Any) -> dict[str, Any]:
    """The namespace in which the annotations of `fn`'s signature were written."""
    if isinstance(fn, functools.partial):
        return _globals_for(fn.func)
    target = inspect.unwrap(fn)
    if isinstance(target, type):
        init = inspect.unwrap(target.__init__)
        return getattr(init, "__globals__", None) or _module_namespace(target)
    found = getattr(target, "__globals__", None)
    if found is None:
        found = getattr(getattr(target, "__func__", None), "__globals__", None)
    if found is None:
        call = getattr(type(target), "__call__", None)
        found = getattr(call, "__globals__", None)
    return found if found is not None else _module_namespace(target)


def resolved_signature(fn: Any, localns: Optional[Mapping[str, Any]] = None) -> inspect.Signature:
    """The signature of `fn` with parameter annotations turned into real types."""
    cacheable = True
    try:
        return _SIGNATURES[fn]
    except KeyError:
        pass
    except TypeError:  # unhashable callable
        cacheable = False

    sig = signature(fn)
    if any(is_unresolved(p.annotation) for p in sig.parameters.values()):
        globalns = _globals_for(fn)
        params = [p.replace(annotation=_evaluate(p.annotation, globalns, localns)) for p in sig.parameters.values()]
        sig = sig.replace(parameters=params)
    if cacheable and not any(is_unresolved(p.annotation) for p in sig.parameters.values()):
        if len(_SIGNATURES) >= _SIGNATURES_LIMIT:
            _SIGNATURES.clear()
        _SIGNATURES[fn] = sig
    return sig


_RETURNS: dict[Any, Any] = {}


def resolved_return(fn: Any, localns: Optional[Mapping[str, Any]] = None) -> Any:
    """The return annotation of `fn` as a real type.

    ``inspect.Signature.empty`` when there is none; a string or forward reference when it
    can't be resolved (see ``is_unresolved``).
    """
    try:
        return _RETURNS[fn]
    except (KeyError, TypeError):
        pass
    try:
        ann = signature(fn).return_annotation
    except (TypeError, ValueError):
        return inspect.Signature.empty
    if is_unresolved(ann):
        ann = _evaluate(ann, _globals_for(fn), localns)
    if not is_unresolved(ann):
        if len(_RETURNS) >= _SIGNATURES_LIMIT:
            _RETURNS.clear()
        try:
            _RETURNS[fn] = ann
        except TypeError:  # unhashable callable
            pass
    return ann


def _resolve_own(cls: type, localns: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    raw = _own_annotations(cls)
    if not any(is_unresolved(a) for a in raw.values()):
        return dict(raw)
    # Names visible in the class body, plus the class itself for self-references.
    namespace = {**(localns or {}), cls.__name__: cls, **vars(cls)}
    globalns = _module_namespace(cls)
    return {name: _evaluate(ann, globalns, namespace) for name, ann in raw.items()}


def class_annotations(cls: type, localns: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """The annotations declared on `cls` itself, turned into real types."""
    try:
        return _CLASSES[cls]
    except KeyError:
        pass
    resolved = _resolve_own(cls, localns)
    if not any(is_unresolved(a) for a in resolved.values()):
        _CLASSES[cls] = resolved
    return resolved


def names_state(cls: type) -> tuple[int, int]:
    """Changes when a name that ``cls`` could not look up may have become known."""
    return len(_module_namespace(cls)), len(_CLASSES)


def inherited_annotations(cls: type, localns: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """Like `class_annotations`, including base classes (for dataclass fields)."""
    out: dict[str, Any] = {}
    for base in reversed(cls.__mro__[:-1]):
        out.update(class_annotations(base, localns))
    return out
