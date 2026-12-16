from typing import Any, Mapping, Optional, Union


class HTTPError(Exception):
    """An error that becomes an HTTP response with ``status``.

    ``headers`` are added to that response, for example
    ``{"Retry-After": "30"}`` or ``{"WWW-Authenticate": "Bearer"}``.
    """

    def __init__(self, status:int, message:str='Error', detail=None, *, problem_type: Optional[str] = None, headers: Optional[Union[Mapping[str, str], list[tuple[str, str]]]] = None):
        super().__init__(message)
        self.status=int(status)
        self.message=str(message)
        self.detail=detail
        self.problem_type=problem_type
        self.headers = dict(headers) if headers else None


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
