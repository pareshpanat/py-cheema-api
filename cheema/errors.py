from typing import Any, Mapping, Optional, Union


class _Headers(dict):
    """A dict made from pairs in which a name repeats, such as two ``Set-Cookie``: ``items()`` gives them all."""

    def __init__(self, pairs: list[tuple[str, str]]):
        super().__init__(pairs)
        last = {name: i for i, (name, _value) in enumerate(pairs)}
        self._earlier = [pair for i, pair in enumerate(pairs) if last[pair[0]] != i]

    def items(self):
        return [*(pair for pair in self._earlier if pair[0] in self), *super().items()]


def _header_dict(headers: Any) -> dict[str, str]:
    pairs = [(name, value) for name, value in (headers.items() if isinstance(headers, Mapping) else headers)]
    plain = dict(pairs)
    return plain if len(plain) == len(pairs) else _Headers(pairs)


class HTTPError(Exception):
    """An error that becomes an HTTP response with ``status``.

    ``headers`` are added to that response, for example
    ``{"Retry-After": "30"}`` or ``{"WWW-Authenticate": "Bearer"}``. Give a list of pairs to
    send a name more than once. A subclass can set ``headers`` on the class instead.
    ``retry_guidance`` tells the client how to fix the request; it is sent with the error as
    given, in place of the hints ``Cheema(self_healing_errors=True)`` would work out.
    """

    headers: Optional[Mapping[str, str]] = None
    retry_guidance: Optional[list[dict[str, Any]]] = None

    def __init__(self, status:int, message:str='Error', detail=None, *, problem_type: Optional[str] = None, headers: Optional[Union[Mapping[str, str], list[tuple[str, str]]]] = None, retry_guidance: Optional[list[dict[str, Any]]] = None):
        super().__init__(message)
        self.status=int(status)
        self.message=str(message)
        self.detail=detail
        self.problem_type=problem_type
        if headers:
            self.headers = _header_dict(headers)
        if retry_guidance is not None:
            self.retry_guidance = retry_guidance


def error_headers(exc: BaseException) -> list[tuple[bytes, bytes]]:
    """The extra response headers an ``HTTPError`` carries, as ASGI byte pairs."""
    raw = getattr(exc, "headers", None)
    if not raw:
        return []
    items = raw.items() if isinstance(raw, Mapping) else raw
    out: list[tuple[bytes, bytes]] = []
    for name, value in items:
        key = str(name).strip().lower()
        val = str(value)
        if not key or "\r" in key or "\n" in key or "\r" in val or "\n" in val:
            continue
        if key in ("content-type", "content-length"):
            continue
        out.append((key.encode("latin-1"), val.encode("latin-1")))
    return out

HTTPException = HTTPError


class NoMatchFound(LookupError):
    """Raised by ``url_for()``/``url_path_for()`` when no route matches the name and params."""

    def __init__(self, name: str, path_params: Optional[dict[str, Any]] = None, reason: str = ""):
        self.name = name
        self.path_params = dict(path_params or {})
        params = ", ".join(sorted(self.path_params))
        msg = f"No route named {name!r} matches path params [{params}]"
        if reason:
            msg = f"{msg}: {reason}"
        super().__init__(msg)
