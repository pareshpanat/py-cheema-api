"""Stream rows and tables as CSV, NDJSON or JSON, with only the standard library.

* ``CSVResponse(rows, columns=[...])`` and ``NDJSONResponse(rows)`` stream from a list,
  a generator or an async generator, so a large export never sits in memory.
* ``JSONArrayResponse(rows)`` streams the same rows as one JSON array.
* ``table_response(request, data)`` picks one of the three from ``?format=`` or the
  ``Accept`` header.
* A handler can also return a table straight away: a pandas or polars DataFrame, a
  pyarrow Table or RecordBatchReader, a DuckDB relation or a DB-API cursor. Cheema
  spots them by their methods, so none of those libraries is imported here.
"""
from __future__ import annotations

import asyncio
import csv
import inspect
import io
from dataclasses import is_dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from numbers import Number
from time import perf_counter
from typing import Any, AsyncIterator, Callable, Iterable, Optional, Sequence

from .errors import HTTPError
from .pydantic_compat import is_pydantic_model_instance
from .response import (
    APP_ENCODERS,
    Background,
    Encoder,
    Headers,
    StreamingResponse,
    _find_encoder,
    content_disposition,
    dumps_json,
    header_pairs,
    negotiate_content_type,
    to_jsonable,
)

CSV_MEDIA_TYPE = "text/csv; charset=utf-8"
NDJSON_MEDIA_TYPE = "application/x-ndjson"
JSON_MEDIA_TYPE = "application/json"

FORMATS = {"json": JSON_MEDIA_TYPE, "csv": CSV_MEDIA_TYPE, "ndjson": NDJSON_MEDIA_TYPE}
_FORMAT_ALIASES = {"jsonl": "ndjson", "jsonlines": "ndjson"}
_ACCEPT_TYPES = {
    "application/json": "json",
    "text/csv": "csv",
    "application/x-ndjson": "ndjson",
    "application/ndjson": "ndjson",
    "application/jsonl": "ndjson",
    "application/json-lines": "ndjson",
}

DEFAULT_BATCH_SIZE = 1000
# How many seconds the rows of a list or a plain generator are made before others get a turn.
_TURN = 0.02


# ---------------------------------------------------------------- reading tables

def _has(obj: Any, *names: str) -> bool:
    return all(callable(getattr(obj, n, None)) for n in names)


def table_kind(data: Any) -> Optional[str]:
    """Name the kind of table ``data`` is, or ``None`` if it isn't one Cheema knows.

    Detection goes by methods only: ``"pyarrow"`` (``to_batches`` or ``read_next_batch``
    with a ``schema``), ``"polars"`` (``iter_rows``), ``"pandas"`` (``itertuples``),
    ``"cursor"`` (``fetchmany`` with ``description``, which covers DB-API cursors) and
    ``"duckdb"`` (a DuckDB relation: ``fetchmany`` with ``columns``, or ``iter_rows`` with
    ``fetchall`` from DuckDB 2 on).
    """
    if data is None or isinstance(data, (str, bytes, bytearray, dict, list, tuple, set)):
        return None
    if isinstance(data, type):
        return None
    if hasattr(data, "schema") and (_has(data, "to_batches") or _has(data, "read_next_batch") or (_has(data, "to_pylist") and hasattr(data, "num_columns"))):
        return "pyarrow"
    if _has(data, "iter_rows") and hasattr(data, "columns") and not _has(data, "fetchall"):
        return "polars"
    if _has(data, "itertuples") and hasattr(data, "columns"):
        return "pandas"
    if _has(data, "fetchmany") and hasattr(data, "description"):
        return "cursor"
    if (_has(data, "fetchmany") or _has(data, "iter_rows")) and hasattr(data, "columns"):
        return "duckdb"
    return None


def is_table(data: Any) -> bool:
    """True if ``data`` is a table that a handler can return as is."""
    return table_kind(data) is not None


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _arrow_names(data: Any) -> list[str]:
    names = getattr(data, "column_names", None)
    if names is None:
        names = getattr(getattr(data, "schema", None), "names", None)
    return [str(n) for n in (names or [])]


def _batch_rows(batch: Any, columns: list[str]) -> Iterable[Any]:
    if _has(batch, "to_pylist"):
        return batch.to_pylist()
    return [dict(zip(columns, row)) for row in batch]


async def _iter_table(data: Any, kind: str, batch_size: int) -> AsyncIterator[Any]:
    if kind == "pyarrow":
        columns = _arrow_names(data)
        if _has(data, "to_batches"):
            for batch in data.to_batches(max_chunksize=batch_size) if _accepts(data.to_batches, "max_chunksize") else data.to_batches():
                for row in _batch_rows(batch, columns):
                    yield row
        elif not _has(data, "read_next_batch"):  # a single RecordBatch
            for row in _batch_rows(data, columns):
                yield row
        else:
            while True:
                try:
                    batch = data.read_next_batch()
                except StopIteration:
                    break
                for row in _batch_rows(batch, columns):
                    yield row
        return
    if kind == "polars":
        for row in data.iter_rows(named=False):
            yield row
        return
    if kind == "pandas":
        for row in data.itertuples(index=False, name=None):
            yield row
        return
    if not _has(data, "fetchmany"):  # a relation of DuckDB 2
        for row in data.iter_rows():
            yield row
        return
    # DB-API cursors and older DuckDB relations: fetch in batches, awaiting async cursors.
    while True:
        rows = await _maybe_await(data.fetchmany(batch_size))
        if not rows:
            break
        if type(rows[0]).__module__ == "sqlite3":  # sqlite3.Row, which SQLiteDatabase uses
            rows = [tuple(row) for row in rows]
        for row in rows:
            yield row


def _accepts(fn: Any, name: str) -> bool:
    try:
        return name in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def table_columns(data: Any) -> Optional[list[str]]:
    """Column names of a table, or ``None`` when they can't be read up front."""
    kind = table_kind(data)
    if kind == "pyarrow":
        return _arrow_names(data)
    if kind in ("polars", "pandas", "duckdb"):
        return [str(c) for c in list(data.columns)]
    if kind == "cursor":
        desc = data.description
        return [str(d[0]) for d in desc] if desc else None
    return None


async def iter_rows(data: Any, *, batch_size: int = DEFAULT_BATCH_SIZE) -> AsyncIterator[Any]:
    """Iterate the rows of a table, a list, a generator or an async generator.

    Rows come out as they are stored: dicts, tuples or lists. Tables are read in
    batches of ``batch_size`` rows.
    """
    kind = table_kind(data)
    if kind is not None:
        async for row in _iter_table(data, kind, max(1, int(batch_size))):
            yield row
        return
    if hasattr(data, "__aiter__"):
        async for row in data:
            yield row
        return
    since = perf_counter()
    for row in data:
        yield row
        # A whole batch of a slow generator would hold up every other request.
        if perf_counter() - since > _TURN:
            await asyncio.sleep(0)
            since = perf_counter()


# A DataFrame marks a missing value with NaN, NaT or pd.NA, none of which JSON has.
_MISSING_KINDS = ("pandas", "polars", "pyarrow")
_PLAIN_CELLS = frozenset((str, int, bool, type(None), datetime, date, bytes))


def _is_missing(value: Any) -> bool:
    if isinstance(value, Decimal):
        return value.is_nan()
    if type(value).__name__ in ("NAType", "NaTType"):
        return True
    return isinstance(value, Number) and bool(value != value)


def _clear_missing(value: Any, claimed: Callable[[Any], bool]) -> Any:
    """``value`` with None in place of a missing value, in the lists and structs of an Arrow cell too.

    ``claimed`` says whether a custom encoder takes the value, which then decides what is sent.
    """
    cls = value.__class__
    if cls in _PLAIN_CELLS or (cls is float and value == value):
        return value
    if cls is list:
        return [_clear_missing(v, claimed) for v in value]
    if cls is dict:
        return {k: _clear_missing(v, claimed) for k, v in value.items()}
    return None if _is_missing(value) and not claimed(value) else value


def _missing_places(data: Any, kind: Optional[str], names: Sequence[str]) -> list[int]:
    """The columns of a table that can hold a missing value, so the others needn't be looked at."""
    if kind not in _MISSING_KINDS:
        return []
    try:
        if kind == "pandas":
            return [i for i, found in enumerate(data.isna().any()) if found]
        if kind == "pyarrow":
            return [i for i, f in enumerate(data.schema) if "float" in str(f.type) or "double" in str(f.type)]
    except Exception:  # a table that only looks like one of these
        pass
    return list(range(len(names)))


def _clear_row(row: Any, places: Sequence[Any], claimed: Callable[[Any], bool]) -> Any:
    """A table row with None for the missing values in ``places``; the same object if it has none."""
    out: Any = None
    for place in places:
        value = row[place]
        if value is None or (value.__class__ is float and value == value):
            continue
        cleared = _clear_missing(value, claimed)
        if cleared is not value:
            if out is None:
                out = dict(row) if isinstance(row, dict) else list(row)
            out[place] = cleared
    return row if out is None else out


def _name_positions(names: Sequence[str], columns: Sequence[Any]) -> Optional[list[int]]:
    """Where each of ``columns`` is in a table with ``names``; ``None`` if one isn't there.

    A name asked for twice takes the table's next column of that name.
    """
    places: dict[str, list[int]] = {}
    for index, name in enumerate(names):
        places.setdefault(name, []).append(index)
    found: list[int] = []
    for column in columns:
        left = places.get(str(column))
        if not left:
            return None
        found.append(left.pop(0) if len(left) > 1 else left[0])
    return found


# ---------------------------------------------------------------- encoding rows

def _encodable(text: str, *, json: bool = True) -> str:
    """``text`` without lone surrogates, which UTF-8 can't hold: escaped in JSON, else ``?``."""
    if text.isascii():
        return text
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        # A surrogate becomes \udXXX, which is how JSON writes it too.
        return text.encode("utf-8", "backslashreplace" if json else "replace").decode("utf-8")
    return text


def _row_dict(row: Any, columns: Optional[Sequence[str]], encoders: Optional[dict[type, Encoder]]) -> Any:
    if isinstance(row, dict):
        return row
    if isinstance(row, (list, tuple)):
        if columns:
            return dict(zip(columns, row))
        return list(row)
    value = to_jsonable(row, encoders=encoders)
    return value


_FORMULA_STARTS = frozenset("=+-@\t\r")


# The types CSV writes its own way, ahead of the app's encoders.
_CELL_TYPES = (str, int, float, date, time, Enum, bytes, bytearray)


def _quoted(cell: str, original: Any) -> str:
    """A cell that a spreadsheet would run as a formula, as text. A negative number stays one."""
    if isinstance(original, Enum):
        original = original.value
    return cell if isinstance(original, (Number, timedelta)) else "'" + cell


def _without_formulas(cells: list[Any], originals: Sequence[Any]) -> list[Any]:
    for cell in cells:  # most rows have none, and this runs for every one
        if isinstance(cell, str) and cell[:1] in _FORMULA_STARTS:
            break
    else:
        return cells
    return [_quoted(c, o) if isinstance(c, str) and c[:1] in _FORMULA_STARTS else c for c, o in zip(cells, originals)]


def _own_cell(value: Any, encoders: Optional[dict[type, Encoder]], own: dict[type, Encoder]) -> Any:
    """A cell for which the encoders given to the response itself come first, whatever its type."""
    if isinstance(value, _CELL_TYPES):
        encode = next((fn for tp, fn in own.items() if isinstance(value, tp)), None)
        if encode is not None:
            return _csv_cell(encode(value), None)
        if isinstance(value, Enum):
            return _own_cell(value.value, encoders, own)
    return _csv_cell(value, encoders)


def _csv_cell(value: Any, encoders: Optional[dict[type, Encoder]]) -> Any:
    if value is None:
        return ""
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Enum):
        return _csv_cell(value.value, encoders)
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    converted = to_jsonable(value, encoders=encoders)
    if isinstance(converted, (dict, list)):
        return dumps_json(converted)
    return converted


def _dict_values(row: dict, columns: list[Any]) -> list[Any]:
    """The values for ``columns``, None for one that isn't there. A key such as ``2025`` goes by its text."""
    if row.__class__ is dict:  # a Counter or defaultdict would make up a value
        try:
            return [row[c] for c in columns]
        except KeyError:
            pass
    by_text = {str(k): v for k, v in row.items() if k.__class__ is not str}
    return [row[c] if c in row else by_text.get(c) for c in columns]


def _first_row_columns(row: Any, encoders: Optional[dict[type, Encoder]]) -> Optional[list[str]]:
    if isinstance(row, dict):
        return [str(k) for k in row]
    if isinstance(row, (list, tuple)):
        return None
    value = to_jsonable(row, encoders=encoders)
    if isinstance(value, dict):
        return [str(k) for k in value]
    return None


class _Rows:
    """Rows plus the column names known before the first row is read."""

    def __init__(self, rows: Any, columns: Optional[Sequence[str]], batch_size: int, claimed: Callable[[Any], bool] = lambda value: False):
        names = table_columns(rows)
        columns = list(columns) if columns is not None else None
        self.columns = columns if columns is not None else names
        self.source = rows
        self.batch_size = batch_size
        # ``columns`` picks a table's columns by name. Names the table doesn't have rename them in order.
        picked = _name_positions(names, columns) if names and columns is not None else None
        self._picked = None if names and picked == list(range(len(names))) else picked
        self._claimed = claimed
        self._names = names or []

    def __aiter__(self):
        rows = iter_rows(self.source, batch_size=self.batch_size)
        places = _missing_places(self.source, table_kind(self.source), self._names)
        if self._picked is None and not places:
            return rows.__aiter__()
        return self._prepared(rows, places)

    async def _prepared(self, rows: AsyncIterator[Any], places: list[int]) -> AsyncIterator[Any]:
        picked, columns, claimed = self._picked, self.columns or [], self._claimed
        keys = [self._names[i] for i in places]
        async for row in rows:
            if isinstance(row, dict):
                if places:
                    row = _clear_row(row, keys, claimed)
                if picked is not None:
                    row = {c: row[c] for c in columns if c in row}
            elif isinstance(row, (list, tuple)):
                if places:
                    row = _clear_row(row, places, claimed)
                if picked is not None:
                    row = tuple([row[i] for i in picked])
            yield row


class CSVResponse(StreamingResponse):
    """Stream rows as CSV.

    ``rows`` is a list, a generator, an async generator or a table (see ``is_table``).
    Each row is a dict, a tuple or list, a dataclass or a model. ``columns`` sets the
    header and the column order; without it the header comes from the first dict row,
    and tuple rows go out with no header. ``header=False`` leaves the header out.
    For a table, ``columns`` picks its columns by name; names it doesn't have rename its
    columns in order.
    ``filename`` adds a ``Content-Disposition`` header so browsers save the file.
    Text cells and column names that start with ``=``, ``+``, ``-``, ``@``, a tab or a carriage
    return get a ``'`` in front, so a spreadsheet shows them as text instead of running them as
    formulas. ``escape_formulas=False`` turns that off, for files that no spreadsheet opens
    and whose cells must stay exactly as they are, such as negative numbers kept as text.
    Dates, numbers and text follow ``encoders`` given here, but not the app's own encoders.
    """

    media_type = CSV_MEDIA_TYPE

    def __init__(
        self,
        rows: Any,
        *,
        columns: Optional[Sequence[str]] = None,
        header: bool = True,
        delimiter: str = ",",
        filename: Optional[str] = None,
        status: int = 200,
        headers: Optional[Headers] = None,
        encoders: Optional[dict[type, Encoder]] = None,
        batch_size: int = DEFAULT_BATCH_SIZE,
        background: Optional[Background] = None,
        escape_formulas: bool = True,
    ):
        hdrs = _with_filename(headers, filename)
        self._rows = _Rows(rows, columns, batch_size, self._claims)
        self._escape = bool(escape_formulas)
        self._header = header
        self._delimiter = delimiter
        self._encoders = encoders if encoders is not None else APP_ENCODERS.get()
        self._own_encoders = encoders
        self._batch_size = max(1, int(batch_size))
        super().__init__(self._chunks(), status=status, headers=hdrs, media_type=self.media_type, background=background)

    def _claims(self, value: Any) -> bool:
        if isinstance(value, _CELL_TYPES):
            return any(isinstance(value, tp) for tp in self._own_encoders or ())
        return _find_encoder(value, self._encoders) is not None

    def _names(self, columns: Sequence[Any]) -> list[Any]:
        return _without_formulas([str(c) for c in columns], columns) if self._escape else list(columns)

    async def _chunks(self) -> AsyncIterator[str]:
        buf = io.StringIO()
        writer = csv.writer(buf, delimiter=self._delimiter, lineterminator="\r\n")
        columns = self._rows.columns
        wrote_header = False
        pending = 0
        if columns is not None and self._header:
            writer.writerow(self._names(columns))
            wrote_header = True
        async for row in self._rows:
            if columns is None:
                columns = _first_row_columns(row, self._encoders)
                if columns is not None and self._header and not wrote_header:
                    writer.writerow(self._names(columns))
                    wrote_header = True
            writer.writerow(self._cells(row, columns))
            pending += 1
            if pending >= self._batch_size:
                yield _encodable(buf.getvalue(), json=False)
                buf.seek(0)
                buf.truncate(0)
                pending = 0
        rest = buf.getvalue()
        if rest:
            yield _encodable(rest, json=False)

    def _cells(self, row: Any, columns: Optional[list[str]]) -> list[Any]:
        enc, own = self._encoders, self._own_encoders
        originals: Any = None
        if not isinstance(row, (dict, list, tuple)):
            converted = to_jsonable(row, encoders=enc)
            if self._escape and isinstance(converted, dict) and (is_dataclass(row) or is_pydantic_model_instance(row)):
                # Its numbers are text by now, so the row itself says which cells were numbers.
                originals = [getattr(row, c, None) for c in (converted if columns is None else columns)]
            row = converted if isinstance(converted, (dict, list)) else [converted]
            own = None  # it has been encoded
        if isinstance(row, dict):
            values = list(row.values()) if columns is None else _dict_values(row, columns)
        else:
            values = list(row)
        cells = [_own_cell(v, enc, own) for v in values] if own else [_csv_cell(v, enc) for v in values]
        return _without_formulas(cells, originals or values) if self._escape else cells


class NDJSONResponse(StreamingResponse):
    """Stream rows as newline-delimited JSON, one JSON object per line.

    Tuple rows become objects when ``columns`` names them (tables name them for you),
    and arrays otherwise. ``columns`` also picks which columns of a table are sent.
    """

    media_type = NDJSON_MEDIA_TYPE

    def __init__(
        self,
        rows: Any,
        *,
        columns: Optional[Sequence[str]] = None,
        filename: Optional[str] = None,
        status: int = 200,
        headers: Optional[Headers] = None,
        encoders: Optional[dict[type, Encoder]] = None,
        batch_size: int = DEFAULT_BATCH_SIZE,
        background: Optional[Background] = None,
    ):
        hdrs = _with_filename(headers, filename)
        hdrs.append((b"x-accel-buffering", b"no"))  # let each line through a proxy as it is written
        self._encoders = encoders if encoders is not None else APP_ENCODERS.get()
        self._rows = _Rows(rows, columns, batch_size, lambda value: _find_encoder(value, self._encoders) is not None)
        self._batch_size = max(1, int(batch_size))
        super().__init__(self._chunks(), status=status, headers=hdrs, media_type=self.media_type, background=background)

    async def _chunks(self) -> AsyncIterator[str]:
        lines: list[str] = []
        columns = self._rows.columns
        async for row in self._rows:
            lines.append(dumps_json(_row_dict(row, columns, self._encoders), encoders=self._encoders))
            if len(lines) >= self._batch_size:
                yield _encodable("\n".join(lines) + "\n")
                lines = []
        if lines:
            yield _encodable("\n".join(lines) + "\n")


class JSONArrayResponse(StreamingResponse):
    """Stream rows as one JSON array, written a batch at a time."""

    media_type = JSON_MEDIA_TYPE

    def __init__(
        self,
        rows: Any,
        *,
        columns: Optional[Sequence[str]] = None,
        filename: Optional[str] = None,
        status: int = 200,
        headers: Optional[Headers] = None,
        encoders: Optional[dict[type, Encoder]] = None,
        batch_size: int = DEFAULT_BATCH_SIZE,
        background: Optional[Background] = None,
    ):
        hdrs = _with_filename(headers, filename)
        self._encoders = encoders if encoders is not None else APP_ENCODERS.get()
        self._rows = _Rows(rows, columns, batch_size, lambda value: _find_encoder(value, self._encoders) is not None)
        self._batch_size = max(1, int(batch_size))
        super().__init__(self._chunks(), status=status, headers=hdrs, media_type=self.media_type, background=background)

    async def _chunks(self) -> AsyncIterator[str]:
        parts: list[str] = []
        first = True
        columns = self._rows.columns
        async for row in self._rows:
            parts.append(dumps_json(_row_dict(row, columns, self._encoders), encoders=self._encoders))
            if len(parts) >= self._batch_size:
                yield _encodable(("[" if first else ",") + ",".join(parts))
                first = False
                parts = []
        if parts:
            yield _encodable(("[" if first else ",") + ",".join(parts))
            first = False
        yield "[]" if first else "]"


def _with_filename(headers: Optional[Headers], filename: Optional[str]) -> list:
    hdrs = header_pairs(headers)
    if filename:
        hdrs.append((b"content-disposition", content_disposition(filename)))
    return hdrs


_RESPONSES: dict[str, Any] = {"json": JSONArrayResponse, "csv": CSVResponse, "ndjson": NDJSONResponse}


def pick_format(request: Any = None, *, query_param: Optional[str] = "format", default: str = "json", formats: Sequence[str] = ("json", "csv", "ndjson")) -> Optional[str]:
    """Choose ``"json"``, ``"csv"`` or ``"ndjson"`` for a request.

    ``?format=`` (or the ``query_param`` you name) wins; ``jsonl`` counts as ``ndjson``.
    Then the ``Accept`` header decides. Returns ``None`` when the client accepts none of
    ``formats``, and raises ``HTTPError(400)`` for an unknown ``?format=`` value.
    """
    allowed = [_FORMAT_ALIASES.get(f, f) for f in formats]
    for f in allowed:
        if f not in FORMATS:
            raise ValueError(f"unknown format {f!r}; use json, csv or ndjson")
    if default not in allowed:
        raise ValueError("default must be one of formats")
    if request is None:
        return default
    if query_param:
        raw = request.query_params.get(query_param) if hasattr(request, "query_params") else None
        if raw:
            fmt = _FORMAT_ALIASES.get(raw.strip().lower(), raw.strip().lower())
            if fmt not in allowed:
                raise HTTPError(400, f"Unknown {query_param}", {"allowed": allowed})
            return fmt
    accept = request.headers.get("accept", "") if hasattr(request, "headers") else ""
    accept = accept if isinstance(accept, str) else ""
    offered = [m for m, f in _ACCEPT_TYPES.items() if f in allowed]
    ordered = [FORMATS[default].split(";", 1)[0]] + [m for m in offered if m != FORMATS[default].split(";", 1)[0]]
    chosen = negotiate_content_type(accept, ordered)
    if chosen is None:
        return None
    return _ACCEPT_TYPES.get(chosen.split(";", 1)[0].strip().lower(), default)


def table_response(
    request: Any,
    data: Any,
    *,
    columns: Optional[Sequence[str]] = None,
    format: Optional[str] = None,
    formats: Sequence[str] = ("json", "csv", "ndjson"),
    default: str = "json",
    query_param: Optional[str] = "format",
    filename: Optional[str] = None,
    status: int = 200,
    headers: Optional[Headers] = None,
    encoders: Optional[dict[type, Encoder]] = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    background: Optional[Background] = None,
    escape_formulas: bool = True,
) -> StreamingResponse:
    """Stream ``data`` as JSON, CSV or NDJSON, whichever the client asked for.

    ``format`` forces one. Otherwise ``?format=json|csv|ndjson`` decides, then the
    ``Accept`` header, then ``default``. A client that accepts none of ``formats`` gets
    a 406. ``filename`` is a stem: the right extension is added for the format chosen.
    ``escape_formulas`` is passed to ``CSVResponse`` when the format is CSV.
    """
    fmt = _FORMAT_ALIASES.get(format, format) if format else pick_format(request, query_param=query_param, default=default, formats=formats)
    if fmt is None:
        raise HTTPError(406, "Not Acceptable", {"available": [FORMATS[_FORMAT_ALIASES.get(f, f)] for f in formats]})
    if fmt not in _RESPONSES:
        raise ValueError(f"unknown format {fmt!r}; use json, csv or ndjson")
    name = None
    if filename:
        ext = {"json": ".json", "csv": ".csv", "ndjson": ".ndjson"}[fmt]
        name = filename if filename.lower().endswith(ext) else filename + ext
    cls = _RESPONSES[fmt]
    if fmt == "csv":
        return CSVResponse(data, columns=columns, filename=name, status=status, headers=headers, encoders=encoders, batch_size=batch_size, background=background, escape_formulas=escape_formulas)
    return cls(data, columns=columns, filename=name, status=status, headers=headers, encoders=encoders, batch_size=batch_size, background=background)


__all__ = [
    "CSVResponse",
    "NDJSONResponse",
    "JSONArrayResponse",
    "table_response",
    "pick_format",
    "is_table",
    "table_kind",
    "table_columns",
    "iter_rows",
]
