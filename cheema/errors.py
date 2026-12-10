from typing import Any, Optional


class HTTPError(Exception):
    def __init__(self, status:int, message:str='Error', detail=None, *, problem_type: Optional[str] = None):
        super().__init__(message)
        self.status=int(status)
        self.message=str(message)
        self.detail=detail
        self.problem_type=problem_type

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
