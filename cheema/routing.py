from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Dict, Optional
from uuid import UUID


@dataclass(slots=True)
class Match:
    handler: Callable
    params: Dict[str,str]

def _is_valid_converter_value(converter: str, value: str) -> bool:
    if converter == "str":
        return len(value) > 0
    if converter == "int":
        try:
            int(value)
            return True
        except ValueError:
            return False
    if converter == "float":
        try:
            float(value)
            return True
        except ValueError:
            return False
    if converter == "uuid":
        try:
            UUID(value)
            return True
        except ValueError:
            return False
    if converter == "path":
        return True
    return False


def _parse_param_segment(seg: str):
    inner = seg[1:-1].strip()
    if ":" in inner:
        name, converter = inner.split(":", 1)
        name = name.strip()
        converter = converter.strip().lower()
    else:
        name = inner
        converter = "str"
    if converter not in {"str", "int", "float", "uuid", "path"}:
        raise ValueError(f"unsupported path converter: {converter}")
    return name, converter


_PARAM = re.compile(r"\{[^{}]*\}")


def _segment_parts(seg: str) -> list:
    """Split one path segment into literal strings and ``(name, converter)`` pairs.

    ``"{name}.{ext}"`` gives ``[("name", "str"), ".", ("ext", "str")]``. A segment whose
    braces don't form such a pattern is read as before 1.3.0: one parameter when it starts
    and ends with a brace, plain text otherwise.
    """
    parts: list = []
    pos = 0
    try:
        for found in _PARAM.finditer(seg):
            if found.start() > pos:
                parts.append(seg[pos:found.start()])
            parts.append(_parse_param_segment(found.group()))
            pos = found.end()
        if pos < len(seg):
            parts.append(seg[pos:])
    except ValueError:
        parts = []
    adjacent = any(not isinstance(a, str) and not isinstance(b, str) for a, b in zip(parts, parts[1:]))
    path_in_mixed = len(parts) > 1 and any(not isinstance(p, str) and p[1] == "path" for p in parts)
    if parts and not adjacent and not path_in_mixed:
        return parts
    if seg.startswith("{") and seg.endswith("}"):
        return [_parse_param_segment(seg)]
    return [seg]


def _segment_params(seg: str) -> list[tuple[str, str]]:
    return [p for p in _segment_parts(seg) if not isinstance(p, str)]


# Which dynamic segment is tried first where several fit: ones with literal text, then the
# narrower converters.
_ORDER = {"int": 1, "float": 2, "uuid": 3, "str": 4, "path": 5}


def _pattern(parts: list) -> tuple[str, tuple[str, ...], str]:
    """The text before the first parameter, between each two, and after the last."""
    texts = [p for p in parts if isinstance(p, str)]
    before = texts.pop(0) if isinstance(parts[0], str) else ""
    after = texts.pop() if isinstance(parts[-1], str) else ""
    return before, tuple(texts), after


def _split_segment(pattern: tuple[str, tuple[str, ...], str], seg: str) -> Optional[tuple[str, ...]]:
    """The value of each parameter in ``seg``, or ``None``. Every value but the last is as short as
    it can be, and none is empty. One pass over the text, so a long segment stays cheap."""
    before, between, after = pattern
    if not seg.startswith(before) or not seg.endswith(after):
        return None
    start, end = len(before), len(seg) - len(after)
    values = []
    for text in between:
        found = seg.find(text, start + 1, end)
        if found < 0:
            return None
        values.append(seg[start:found])
        start = found + len(text)
    if start >= end:
        return None
    values.append(seg[start:end])
    if "\n" in seg and any("\n" in value for value in values):
        return None
    return tuple(values)


class _Param:
    __slots__ = ("key", "converters", "pattern", "rank", "node")

    def __init__(self, key: tuple, converters: tuple, pattern: Optional[tuple[str, tuple[str, ...], str]], rank: int):
        self.key = key
        self.converters = converters
        self.pattern = pattern  # None when the whole segment is one parameter
        self.rank = rank
        self.node = _Node()


class _Node:
    __slots__=("static","params","handler","names")
    def __init__(self):
        self.static={}
        self.params: list[_Param]=[]
        self.handler=None
        self.names: tuple[str, ...]=()

class Router:
    def __init__(self):
        self._trees={}
        self._static={}  # (method, path) of routes without parameters, matched without walking the tree
    def add(self, method:str, path:str, handler:Callable):
        method=method.upper()
        if not path.startswith("/"):
            raise ValueError("path must start with /")
        root=self._trees.setdefault(method, _Node())
        node=root
        names: list[str] = []
        segments = [s for s in path.split("/") if s]
        for idx, seg in enumerate(segments):
            parts = _segment_parts(seg)
            found = [p for p in parts if not isinstance(p, str)]
            if not found:
                node=node.static.setdefault(seg, _Node())
                continue
            converters = tuple(converter for _name, converter in found)
            if "path" in converters and idx != len(segments) - 1:
                raise ValueError("path converter must be the final segment")
            names.extend(name or "param" for name, _converter in found)
            key = tuple(p if isinstance(p, str) else ("{}", p[1]) for p in parts)
            child = next((p for p in node.params if p.key == key), None)
            if child is None:
                if len(parts) == 1:
                    child = _Param(key, converters, None, _ORDER[converters[0]])
                else:
                    child = _Param(key, converters, _pattern(parts), 0)
                node.params.append(child)
                node.params.sort(key=lambda p: p.rank)
            node=child.node
        if node.handler is not None:
            raise ValueError(f"duplicate route: {method} {path}")
        node.handler=handler
        node.names=tuple(names)
        if not names:
            self._static[method, "/" + "/".join(segments)] = handler

    def match(self, method:str, path:str)->Optional[Match]:
        method=method.upper()
        # A literal route always wins over one with parameters, so it needs no search.
        handler=self._static.get((method, path))
        if handler is not None:
            return Match(handler=handler, params={})
        root=self._trees.get(method)
        if root is None:
            return None
        segments=[s for s in path.split("/") if s]
        found = self._find(root, segments, 0, ())
        if found is None:
            return None
        node, values = found
        return Match(handler=node.handler, params=dict(zip(node.names, values)))

    def methods(self, path: str) -> list[str]:
        """The HTTP methods that have a route for ``path``."""
        return sorted(m for m in self._trees if m != "WS" and self.match(m, path) is not None)

    def _find(self, node: _Node, segments: list[str], i: int, values: tuple):
        # Literal segments win over {param}; a branch that leads nowhere is backed out of.
        end = len(segments)
        while i < end:
            seg = segments[i]
            static = node.static.get(seg)
            if not node.params:
                if static is None:
                    return None
                node = static
                i += 1
                continue
            elif static is None and len(node.params) == 1 and node.params[0].pattern is None and node.params[0].converters[0] != "path":
                # One parameter and nothing else to try: no need to be able to come back here.
                param = node.params[0]
                converter = param.converters[0]
                if converter != "str" and not _is_valid_converter_value(converter, seg):
                    return None
                values += (seg,)
                node = param.node
                i += 1
                continue
            if static is not None:
                found = self._find(static, segments, i + 1, values)
                if found is not None:
                    return found
            for param in node.params:
                if param.pattern is not None:
                    hit = _split_segment(param.pattern, seg)
                    if hit is None or not all(map(_is_valid_converter_value, param.converters, hit)):
                        continue
                    found = self._find(param.node, segments, i + 1, values + hit)
                elif param.converters[0] == "path":
                    found = self._find(param.node, segments, end, values + ("/".join(segments[i:]),))
                elif _is_valid_converter_value(param.converters[0], seg):
                    found = self._find(param.node, segments, i + 1, values + (seg,))
                else:
                    continue
                if found is not None:
                    return found
            return None
        return (node, values) if node.handler is not None else None
