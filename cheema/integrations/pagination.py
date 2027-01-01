from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any, Iterable, Optional

from ..deps import Param, Query
from ..errors import HTTPError

_MAX_INT = 2**63 - 1  # the largest number a database takes as an offset


@dataclass(slots=True)
class PageParams:
    page: int
    size: int
    offset: int
    limit: int
    sort: Optional[str] = None
    order: str = "asc"


def parse_pagination(
    page: Optional[int] = Query(required=False),
    size: Optional[int] = Query(required=False),
    offset: Optional[int] = Query(required=False),
    limit: Optional[int] = Query(required=False),
    sort: Optional[str] = Query(required=False),
    order: Optional[str] = Query(required=False),
    *,
    default_size: int = 20,
    max_size: int = 100,
) -> PageParams:
    """The page a client asked for, as a dependency: ``page: PageParams = Depends(parse_pagination)``.

    ``default_size`` and ``max_size`` are yours to set, not the client's:
    ``Depends(functools.partial(parse_pagination, max_size=500))``.
    """
    if isinstance(page, Param):
        page = None
    if isinstance(size, Param):
        size = None
    if isinstance(offset, Param):
        offset = None
    if isinstance(limit, Param):
        limit = None
    if isinstance(sort, Param):
        sort = None
    if isinstance(order, Param):
        order = None

    page_val = int(page if page is not None else 1)
    size_val = int(size if size is not None else default_size)
    offset_val = int(offset if offset is not None else (page_val - 1) * size_val)
    limit_val = int(limit if limit is not None else size_val)
    order_val = str(order or "asc").lower()

    if page_val < 1:
        raise HTTPError(422, "Validation Error", {"errors": [{"loc": ["query", "page"], "msg": "must be >= 1", "type": "value_error.number.not_ge"}]})
    if offset_val > _MAX_INT:
        source = "page" if offset is None else "offset"
        raise HTTPError(422, "Validation Error", {"errors": [{"loc": ["query", source], "msg": "is too large", "type": "value_error.number.not_le"}]})
    if size_val < 1:
        raise HTTPError(422, "Validation Error", {"errors": [{"loc": ["query", "size"], "msg": "must be >= 1", "type": "value_error.number.not_ge"}]})
    if size_val > max_size:
        raise HTTPError(422, "Validation Error", {"errors": [{"loc": ["query", "size"], "msg": f"must be <= {max_size}", "type": "value_error.number.not_le"}]})
    if offset_val < 0:
        raise HTTPError(422, "Validation Error", {"errors": [{"loc": ["query", "offset"], "msg": "must be >= 0", "type": "value_error.number.not_ge"}]})
    if limit_val < 1:
        raise HTTPError(422, "Validation Error", {"errors": [{"loc": ["query", "limit"], "msg": "must be >= 1", "type": "value_error.number.not_ge"}]})
    if limit_val > max_size:
        raise HTTPError(422, "Validation Error", {"errors": [{"loc": ["query", "limit"], "msg": f"must be <= {max_size}", "type": "value_error.number.not_le"}]})
    if order_val not in ("asc", "desc"):
        raise HTTPError(422, "Validation Error", {"errors": [{"loc": ["query", "order"], "msg": "must be 'asc' or 'desc'", "type": "value_error.enum"}]})

    return PageParams(
        page=page_val,
        size=size_val,
        offset=offset_val,
        limit=limit_val,
        sort=sort or None,
        order=order_val,
    )


class _WithoutLimits(inspect.Signature):
    """Leaves ``default_size`` and ``max_size`` out of what the dependency reads from the request."""

    __slots__ = ()

    def bind_partial(self, /, *args: Any, **kwargs: Any) -> inspect.BoundArguments:
        # functools.partial(parse_pagination, max_size=500) is checked against this signature.
        return super().bind_partial(*args, **{k: v for k, v in kwargs.items() if k not in ("default_size", "max_size")})


_signature = inspect.signature(parse_pagination)
parse_pagination.__signature__ = _WithoutLimits(  # type: ignore[attr-defined]
    [p for name, p in _signature.parameters.items() if name not in ("default_size", "max_size")],
    return_annotation=_signature.return_annotation,
)


def apply_pagination(items: Iterable[Any], params: PageParams):
    seq = list(items)
    return seq[params.offset : params.offset + params.limit]


def apply_sorting(items: Iterable[Any], *, sort: Optional[str], order: str = "asc"):
    """Sort by a field. Items without a value for it come last (first with ``order="desc"``), so an
    unknown field leaves the order as it was."""
    seq = list(items)
    if not sort:
        return seq
    reverse = str(order).lower() == "desc"
    try:
        return sorted(seq, key=lambda item: _sort_key(item, sort), reverse=reverse)
    except TypeError:  # a null, or values of different types
        pass
    try:
        return sorted(seq, key=lambda item: _nulls_last(_sort_key(item, sort)), reverse=reverse)
    except TypeError:
        return sorted(seq, key=lambda item: _nulls_last(_sort_key(item, sort), text=True), reverse=reverse)


def apply_filters(items: Iterable[Any], filters: dict[str, Any] | None):
    if not filters:
        return list(items)
    out = []
    for item in items:
        if _matches_filters(item, filters):
            out.append(item)
    return out


def _sort_key(item: Any, field_name: str):
    if isinstance(item, dict):
        return item.get(field_name)
    return getattr(item, field_name, None)


def _nulls_last(value: Any, *, text: bool = False) -> tuple[bool, Any]:
    return (value is None, 0 if value is None else str(value) if text else value)


def _matches_filters(item: Any, filters: dict[str, Any]):
    for key, expected in filters.items():
        if isinstance(item, dict):
            value = item.get(key)
        else:
            value = getattr(item, key, None)
        if value != expected:
            return False
    return True
