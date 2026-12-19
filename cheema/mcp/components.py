"""Resources and prompts for the MCP endpoint, and the helpers behind ``@mcp.tool()``."""

from __future__ import annotations

import functools
import inspect
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from ..data import CSVResponse, _row_dict, iter_rows, table_columns, table_kind
from ..response import JSONResponse, Response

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
    _pattern: Optional[re.Pattern[str]] = field(default=None, repr=False)

    @property
    def is_template(self) -> bool:
        return bool(self.variables)

    def match(self, uri: str) -> Optional[dict[str, str]]:
        if not self.variables:
            return {} if uri == self.uri else None
        if self._pattern is None:
            self._pattern = template_pattern(self.uri)
        found = self._pattern.fullmatch(uri)
        return dict(found.groupdict()) if found else None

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
        result = self.fn(**{k: v for k, v in arguments.items() if v is not None})
        if inspect.isawaitable(result):
            result = await result
        return prompt_messages(result)


def template_variables(uri: str) -> tuple[str, ...]:
    names = tuple(_VAR.findall(uri))
    if len(set(names)) != len(names):
        raise ValueError(f"resource URI {uri!r} repeats a variable")
    return names


def template_pattern(uri: str) -> re.Pattern[str]:
    out = []
    pos = 0
    for m in _VAR.finditer(uri):
        out.append(re.escape(uri[pos:m.start()]))
        out.append(f"(?P<{m.group(1)}>[^/?#]+)")
        pos = m.end()
    out.append(re.escape(uri[pos:]))
    return re.compile("".join(out))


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


def capped_handler(fn: Callable[..., Any], *, max_rows: int, mime_type: str) -> Callable[..., Any]:
    """Wrap a resource function so lists and tables stop at ``max_rows`` rows.

    The wrapper keeps the function's signature, so its parameters and dependencies work as
    they do on a route.
    """

    @functools.wraps(fn)
    async def handler(*args: Any, **kwargs: Any) -> Any:
        result = fn(*args, **kwargs)
        if inspect.isawaitable(result):
            result = await result
        return await shape_rows(result, max_rows=max_rows, mime_type=mime_type)

    return handler


async def shape_rows(result: Any, *, max_rows: int, mime_type: str) -> Any:
    if isinstance(result, (Response, str, bytes, bytearray, dict)) or result is None:
        return result
    tabular = table_kind(result) is not None or isinstance(result, (list, tuple)) or inspect.isgenerator(result) or inspect.isasyncgen(result)
    if not tabular:
        return result
    columns = table_columns(result)
    rows: list[Any] = []
    cut = False
    async for row in iter_rows(result):
        if len(rows) >= max_rows:
            cut = True
            break
        rows.append(_row_dict(row, columns, None))
    headers = [(ROWS_CUT_HEADER.encode("ascii"), str(max_rows).encode("ascii"))] if cut else None
    if mime_type == "text/csv":
        return CSVResponse(rows, columns=columns, headers=headers)
    return JSONResponse(rows, headers=headers)
