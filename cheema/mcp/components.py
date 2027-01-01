"""Resources and prompts for the MCP endpoint, and the helpers behind ``@mcp.tool()``."""

from __future__ import annotations

import functools
import inspect
import json
import re
from dataclasses import dataclass, field
from itertools import islice
from typing import Any, Callable, Optional
from urllib.parse import unquote

from ..data import CSVResponse, _row_dict, iter_rows, table_columns, table_kind
from ..response import JSONResponse, Response
from ..routing import _segment_params
from ..utils import call_callable, is_async_callable, run_sync

_VAR = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
ROWS_CUT_HEADER = "x-cheema-mcp-rows-cut"


@dataclass
class MCPResource:
    """A resource or resource template: what ``resources/read`` reads and how."""

    uri: str
    name: str
    description: Optional[str]
    mime_type: str
    method: str
    path: str
    variables: tuple[str, ...]
    via_query: bool
    title: Optional[str] = None
    max_rows: Optional[int] = None
    route: Any = None  # the app's route that @mcp.expose_resource() marked
    _pattern: Optional["_Template"] = field(default=None, repr=False)

    @property
    def is_template(self) -> bool:
        return bool(self.variables)

    def match(self, uri: str) -> Optional[dict[str, str]]:
        if not self.variables:
            return {} if uri == self.uri else None
        if self._pattern is None:
            names = [pair for seg in self.path.split("/") for pair in _segment_params(seg)]
            self._pattern = _Template(self.uri, rest=next((name for name, converter in names if converter == "path"), None))
        found = self._pattern.match(uri)
        if found is None:
            return None
        if not self.via_query:  # the route's path, which a server decodes as a whole
            return {name: unquote(value) for name, value in found.items()}
        return {name: _decoded(value) for name, value in found.items()}

    def definition(self) -> dict[str, Any]:
        item: dict[str, Any] = {"uriTemplate" if self.variables else "uri": self.uri, "name": self.name, "mimeType": self.mime_type}
        if self.title:
            item["title"] = self.title
        if self.description:
            item["description"] = self.description
        return item


@dataclass
class MCPPrompt:
    """A prompt: a function that returns the messages to start a conversation with."""

    name: str
    title: Optional[str]
    description: Optional[str]
    fn: Callable[..., Any]
    arguments: tuple[tuple[str, bool], ...]

    def definition(self) -> dict[str, Any]:
        item: dict[str, Any] = {"name": self.name, "arguments": [{"name": n, "required": r} for n, r in self.arguments]}
        if self.title:
            item["title"] = self.title
        if self.description:
            item["description"] = self.description
        return item

    async def render(self, arguments: dict[str, Any]) -> list[dict[str, Any]]:
        allowed = {n for n, _ in self.arguments}
        unknown = sorted(set(arguments) - allowed)
        if unknown:
            raise ValueError(f"Unknown arguments for prompt {self.name}: {', '.join(unknown)}")
        missing = [n for n, required in self.arguments if required and arguments.get(n) is None]
        if missing:
            raise ValueError(f"Missing required arguments for prompt {self.name}: {', '.join(missing)}")
        given = {k: v for k, v in arguments.items() if v is not None}
        for name, param in inspect.signature(self.fn).parameters.items():
            if param.annotation in (str, "str") and isinstance(given.get(name), (int, float)):
                given[name] = json.dumps(given[name])  # arguments are text; some clients send a number as one
        result = await call_callable(self.fn, **given)
        return prompt_messages(result)


def template_variables(uri: str) -> tuple[str, ...]:
    names = tuple(_VAR.findall(uri))
    if len(set(names)) != len(names):
        raise ValueError(f"resource URI {uri!r} repeats a variable")
    return names


class _Template:
    """Matches a URI against ``scheme://{name}.{ext}`` in time that grows with its length only.

    A variable holds one or more characters other than ``/``, ``?`` and ``#``, and the first
    ones take as much as they can. ``rest`` names the one that may also hold ``/``.
    """

    def __init__(self, uri: str, rest: Optional[str] = None):
        self.segments = []
        self.rest: Optional[int] = None
        for i, seg in enumerate(uri.split("/")):
            pieces = _VAR.split(seg)  # text, name, text, name, ..., text
            if rest in pieces[1::2]:
                self.rest = i
            self.segments.append((pieces[0::2], pieces[1::2]))

    def match(self, uri: str) -> Optional[dict[str, str]]:
        given = uri.split("/")
        extra = len(given) - len(self.segments)
        if extra and (extra < 0 or self.rest is None):
            return None
        if extra and self.rest is not None:
            end = self.rest + extra + 1
            given[self.rest:end] = ["/".join(given[self.rest:end])]
        values: dict[str, str] = {}
        for i, (texts, names) in enumerate(self.segments):
            found = _split_segment(given[i], texts)
            if found is None or any(not _VALUE.fullmatch(v) and not (i == self.rest and _REST.fullmatch(v)) for v in found):
                return None
            values.update(zip(names, found))
        return values


_VALUE = re.compile(r"[^/?#]+")
_REST = re.compile(r"[^?#]+")


def _split_segment(seg: str, texts: list[str]) -> Optional[list[str]]:
    """The values between ``texts`` in ``seg``. Each text is looked for from the end, so the first
    values are the longest, and no place is looked at twice."""
    if len(texts) == 1:
        return [] if seg == texts[0] else None
    if not seg.startswith(texts[0]) or not seg.endswith(texts[-1]):
        return None
    start, end = len(texts[0]), len(seg) - len(texts[-1])
    values = []
    for text in reversed(texts[1:-1]):
        at = seg.rfind(text, start, max(start, end - 1))
        if at < 0:
            return None
        values.append(seg[at + len(text):end])
        end = at
    if end <= start:
        return None
    values.append(seg[start:end])
    return values[::-1]


def _decoded(value: str) -> str:
    """Percent-decoded text, except that an encoded ``/`` stays as it was sent: the function has
    never been given one in a variable, and one that builds a file path counts on that."""
    return "".join(piece if piece.lower() == "%2f" else unquote(piece) for piece in re.split("(%2[Ff])", value))


def check_uri(uri: str) -> None:
    if not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", uri):
        raise ValueError(f"resource URI {uri!r} needs a scheme, such as orders://recent")


def prompt_arguments(fn: Callable[..., Any]) -> tuple[tuple[str, bool], ...]:
    out = []
    for name, param in inspect.signature(fn).parameters.items():
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            raise ValueError(f"prompt {fn.__name__!r} can't take *args or **kwargs")
        out.append((name, param.default is inspect.Parameter.empty))
    return tuple(out)


def prompt_messages(result: Any) -> list[dict[str, Any]]:
    """A prompt function's return value as MCP messages.

    A string is one user message. A list holds strings (user messages), ``(role, text)``
    pairs or ``{"role": ..., "content": ...}`` dicts.
    """
    items = result if isinstance(result, (list, tuple)) and not _is_pair(result) else [result]
    messages = []
    for item in items:
        if isinstance(item, str):
            role, text = "user", item
        elif _is_pair(item):
            role, text = item
        elif isinstance(item, dict) and "role" in item and "content" in item:
            role, content = item["role"], item["content"]
            if isinstance(content, dict):
                messages.append({"role": _role(role), "content": content})
                continue
            text = content
        else:
            raise TypeError("a prompt returns a string, a list of strings, (role, text) pairs or {'role', 'content'} dicts")
        messages.append({"role": _role(role), "content": {"type": "text", "text": str(text)}})
    return messages


def _is_pair(value: Any) -> bool:
    return isinstance(value, tuple) and len(value) == 2 and all(isinstance(v, str) for v in value) and value[0] in ("user", "assistant")


def _role(role: Any) -> str:
    if role not in ("user", "assistant"):
        raise ValueError(f"prompt message role must be 'user' or 'assistant', not {role!r}")
    return str(role)


def capped_handler(fn: Callable[..., Any], *, max_rows: int, mime_type: str, encoders: Any = None) -> Callable[..., Any]:
    """Wrap a resource function so lists and tables stop at ``max_rows`` rows.

    The wrapper keeps the function's signature, so its parameters and dependencies work as
    they do on a route. A ``def`` function runs in a thread, and its rows are read there too,
    since a database cursor may only work in the thread that made it.
    """

    def in_thread(*args: Any, **kwargs: Any) -> tuple[Any, Any]:
        result = fn(*args, **kwargs)
        return result, _first_rows(result, max_rows)

    @functools.wraps(fn)
    async def handler(*args: Any, **kwargs: Any) -> Any:
        rows = None
        if is_async_callable(fn):
            result = await fn(*args, **kwargs)
        else:
            result, rows = await run_sync(in_thread, *args, **kwargs)
            if inspect.isawaitable(result):
                result = await result
        return await shape_rows(result, max_rows=max_rows, mime_type=mime_type, encoders=encoders, rows=rows)

    return handler


def _first_rows(result: Any, max_rows: int) -> Optional[tuple[Any, list[Any]]]:
    """The columns and one row more than the limit of a generator or a database cursor, read now."""
    if inspect.isgenerator(result):
        try:
            return None, list(islice(result, max_rows + 1))
        finally:
            result.close()
    if table_kind(result) in ("cursor", "duckdb") and not hasattr(result, "__aiter__") and not inspect.iscoroutinefunction(result.fetchmany):
        return table_columns(result), list(result.fetchmany(max_rows + 1) or ())
    return None


async def shape_rows(result: Any, *, max_rows: int, mime_type: str, encoders: Any = None, rows: Optional[tuple[Any, list[Any]]] = None) -> Any:
    if isinstance(result, (str, bytes, bytearray)) and mime_type != "application/json":
        # the type the resource was declared with, not the one plain text or bytes would get
        charset = "; charset=utf-8" if mime_type.startswith("text/") and "charset" not in mime_type else ""
        body = result.encode("utf-8") if isinstance(result, str) else bytes(result)
        return Response(status=200, headers=[(b"content-type", f"{mime_type}{charset}".encode("latin-1"))], body=body)
    if isinstance(result, (Response, str, bytes, bytearray, dict)) or result is None:
        return result
    tabular = table_kind(result) is not None or isinstance(result, (list, tuple)) or inspect.isgenerator(result) or inspect.isasyncgen(result)
    if not tabular:
        return result
    columns, source = rows if rows is not None else (table_columns(result), result)
    shaped: list[Any] = []
    cut = False
    async for row in iter_rows(source):
        if len(shaped) >= max_rows:
            cut = True
            break
        shaped.append(_row_dict(row, columns, encoders))
    headers = [(ROWS_CUT_HEADER.encode("ascii"), str(max_rows).encode("ascii"))] if cut else None
    if mime_type == "text/csv":
        return CSVResponse(shaped, columns=columns, headers=headers, encoders=encoders)
    return JSONResponse(shaped, headers=headers, encoders=encoders)
