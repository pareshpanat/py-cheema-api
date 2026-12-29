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

import csv
import inspect
import io
from datetime import date, datetime, time
from enum import Enum
from typing import Any, AsyncIterator, Iterable, Optional, Sequence

from .errors import HTTPError
from .response import (
    Background,
    Encoder,
    Headers,
    StreamingResponse,
    dumps_json,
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


# ---------------------------------------------------------------- reading tables

def _has(obj: Any, *names: str) -> bool:
    return all(callable(getattr(obj, n, None)) for n in names)


def table_kind(data: Any) -> Optional[str]:
    """Name the kind of table ``data`` is, or ``None`` if it isn't one Cheema knows.

    Detection goes by methods only: ``"pyarrow"`` (``to_batches`` or ``read_next_batch``
    with a ``schema``), ``"polars"`` (``iter_rows``), ``"pandas"`` (``itertuples``),
    ``"cursor"`` (``fetchmany`` with ``description``, which covers DB-API cursors) and
    ``"duckdb"`` (``fetchmany`` with ``columns``, a DuckDB relation).
    """
    if data is None or isinstance(data, (str, bytes, bytearray, dict, list, tuple, set)):
        return None
    if isinstance(data, type):
        return None
    if hasattr(data, "schema") and (_has(data, "to_batches") or _has(data, "read_next_batch") or (_has(data, "to_pylist") and hasattr(data, "num_columns"))):
        return "pyarrow"
    if _has(data, "iter_rows") and hasattr(data, "columns"):
        return "polars"
    if _has(data, "itertuples") and hasattr(data, "columns"):
        return "pandas"
    if _has(data, "fetchmany") and hasattr(data, "description"):
        return "cursor"
    if _has(data, "fetchmany") and hasattr(data, "columns"):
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
    # DB-API cursors and DuckDB relations: fetch in batches, awaiting async cursors.
    while True:
        rows = await _maybe_await(data.fetchmany(batch_size))
        if not rows:
            break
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
        async for row in _iter_table(data, kind, batch_size):
            yield row
        return
    if hasattr(data, "__aiter__"):
        async for row in data:
            yield row
        return
    for row in data:
        yield row


# ---------------------------------------------------------------- encoding rows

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

    def __init__(self, rows: Any, columns: Optional[Sequence[str]], batch_size: int):
        self.columns = list(columns) if columns is not None else table_columns(rows)
        self.source = rows
        self.batch_size = batch_size

    def __aiter__(self):
        return iter_rows(self.source, batch_size=self.batch_size).__aiter__()


class CSVResponse(StreamingResponse):
    """Stream rows as CSV.

    ``rows`` is a list, a generator, an async generator or a table (see ``is_table``).
    Each row is a dict, a tuple or list, a dataclass or a model. ``columns`` sets the
    header and the column order; without it the header comes from the first dict row,
    and tuple rows go out with no header. ``header=False`` leaves the header out.
    ``filename`` adds a ``Content-Disposition`` header so browsers save the file.
    Text cells that start with ``=``, ``+``, ``-``, ``@``, a tab or a carriage return get
    a ``'`` in front, so a spreadsheet shows them as text instead of running them as
    formulas. ``escape_formulas=False`` turns that off, for files that no spreadsheet opens
    and whose cells must stay exactly as they are, such as negative numbers kept as text.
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
        self._rows = _Rows(rows, columns, batch_size)
        self._escape = bool(escape_formulas)
        self._header = header
        self._delimiter = delimiter
        self._encoders = encoders
        self._batch_size = max(1, int(batch_size))
        super().__init__(self._chunks(), status=status, headers=hdrs, media_type=self.media_type, background=background)

    async def _chunks(self) -> AsyncIterator[str]:
        buf = io.StringIO()
        writer = csv.writer(buf, delimiter=self._delimiter, lineterminator="\r\n")
        columns = self._rows.columns
        wrote_header = False
        pending = 0
        if columns is not None and self._header:
            writer.writerow(columns)
            wrote_header = True
        async for row in self._rows:
            if columns is None:
                columns = _first_row_columns(row, self._encoders)
                if columns is not None and self._header and not wrote_header:
                    writer.writerow(columns)
                    wrote_header = True
            writer.writerow(self._cells(row, columns))
            pending += 1
            if pending >= self._batch_size:
                yield buf.getvalue()
                buf.seek(0)
                buf.truncate(0)
                pending = 0
        rest = buf.getvalue()
        if rest:
            yield rest

    def _cells(self, row: Any, columns: Optional[list[str]]) -> list[Any]:
        cells = self._raw_cells(row, columns)
        if self._escape:
            return [("'" + c) if isinstance(c, str) and c[:1] in _FORMULA_STARTS else c for c in cells]
        return cells

    def _raw_cells(self, row: Any, columns: Optional[list[str]]) -> list[Any]:
        enc = self._encoders
        if not isinstance(row, (dict, list, tuple)):
            converted = to_jsonable(row, encoders=enc)
            row = converted if isinstance(converted, (dict, list)) else [converted]
        if isinstance(row, dict):
            if columns is None:
                return [_csv_cell(v, enc) for v in row.values()]
            return [_csv_cell(row.get(c), enc) for c in columns]
        return [_csv_cell(v, enc) for v in row]


class NDJSONResponse(StreamingResponse):
    """Stream rows as newline-delimited JSON, one JSON object per line.

    Tuple rows become objects when ``columns`` names them (tables name them for you),
    and arrays otherwise.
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
        self._rows = _Rows(rows, columns, batch_size)
        self._encoders = encoders
        self._batch_size = max(1, int(batch_size))
        super().__init__(self._chunks(), status=status, headers=hdrs, media_type=self.media_type, background=background)

    async def _chunks(self) -> AsyncIterator[str]:
        lines: list[str] = []
        columns = self._rows.columns
        async for row in self._rows:
            lines.append(dumps_json(_row_dict(row, columns, self._encoders), encoders=self._encoders))
            if len(lines) >= self._batch_size:
                yield "\n".join(lines) + "\n"
                lines = []
        if lines:
            yield "\n".join(lines) + "\n"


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
        self._rows = _Rows(rows, columns, batch_size)
        self._encoders = encoders
        self._batch_size = max(1, int(batch_size))
        super().__init__(self._chunks(), status=status, headers=hdrs, media_type=self.media_type, background=background)

    async def _chunks(self) -> AsyncIterator[str]:
        parts: list[str] = []
        first = True
        columns = self._rows.columns
        async for row in self._rows:
            parts.append(dumps_json(_row_dict(row, columns, self._encoders), encoders=self._encoders))
            if len(parts) >= self._batch_size:
                yield ("[" if first else ",") + ",".join(parts)
                first = False
                parts = []
        if parts:
            yield ("[" if first else ",") + ",".join(parts)
            first = False
        yield "[]" if first else "]"


def _with_filename(headers: Optional[Headers], filename: Optional[str]) -> list:
    hdrs = list(headers or [])
    if filename:
        safe = filename.replace('"', "").replace("\r", "").replace("\n", "")
        hdrs.append((b"content-disposition", f'attachment; filename="{safe}"'.encode("latin1", "ignore")))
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
