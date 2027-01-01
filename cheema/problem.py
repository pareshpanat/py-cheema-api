"""RFC 9457 problem details (``application/problem+json``) helpers."""
from __future__ import annotations

from http import HTTPStatus
from typing import Any, Optional

from .response import (
    APP_ENCODERS,
    Background,
    Encoder,
    Headers,
    Response,
    dumps_json,
    typed_headers,
    utf8,
)

PROBLEM_CONTENT_TYPE = b"application/problem+json"
_STANDARD_MEMBERS = frozenset({"type", "title", "status", "detail", "instance"})


def status_phrase(status: int) -> str:
    try:
        return HTTPStatus(int(status)).phrase
    except ValueError:
        return "Error"


def build_problem(
    status: int,
    *,
    title: Optional[str] = None,
    detail: Optional[str] = None,
    type: str = "about:blank",
    instance: Optional[str] = None,
    extensions: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"type": type or "about:blank", "title": title or status_phrase(status), "status": int(status)}
    if detail is not None and detail != payload["title"]:
        payload["detail"] = detail
    if instance is not None:
        payload["instance"] = instance
    for key, value in (extensions or {}).items():
        if key not in _STANDARD_MEMBERS:
            payload[key] = value
    return payload


def problem_from_error(status: int, message: Optional[str], detail: Any = None, *, instance: Optional[str] = None, problem_type: Optional[str] = None) -> dict[str, Any]:
    """Map py-cheema-api's ``(status, message, detail)`` error triple onto a problem object.

    ``message`` becomes ``detail``. A dict ``detail`` is merged in as extension members
    (so validation errors keep their ``errors`` list); a list becomes ``errors``; any other
    value is kept under ``context``.
    """
    extensions: dict[str, Any] = {}
    if isinstance(detail, dict):
        if _STANDARD_MEMBERS.intersection(detail):
            extensions["context"] = detail
        else:
            extensions.update(detail)
    elif isinstance(detail, (list, tuple)):
        extensions["errors"] = list(detail)
    elif detail is not None:
        extensions["context"] = detail
    text = None if message in (None, "", "Error") else message
    return build_problem(status, detail=text, type=problem_type or "about:blank", instance=instance, extensions=extensions)


class ProblemDetailsResponse(Response):
    """A response whose body is an RFC 9457 problem object.

    Extra keyword arguments become extension members of the problem object.
    """

    def __init__(
        self,
        status: int,
        *,
        title: Optional[str] = None,
        detail: Optional[str] = None,
        type: str = "about:blank",
        instance: Optional[str] = None,
        headers: Optional[Headers] = None,
        encoders: Optional[dict[Any, Encoder]] = None,
        background: Optional[Background] = None,
        **extensions: Any,
    ):
        payload = build_problem(status, title=title, detail=detail, type=type, instance=instance, extensions=extensions)
        self.problem = payload
        encoders = APP_ENCODERS.get() if encoders is None else encoders
        super().__init__(status=int(status), headers=typed_headers(headers, PROBLEM_CONTENT_TYPE), body=utf8(dumps_json(payload, encoders=encoders)), background=background)

    @classmethod
    def from_payload(cls, payload: dict[str, Any], *, headers: Optional[Headers] = None, encoders: Optional[dict[Any, Encoder]] = None) -> "ProblemDetailsResponse":
        obj = cls.__new__(cls)
        obj.problem = dict(payload)
        encoders = APP_ENCODERS.get() if encoders is None else encoders
        Response.__init__(obj, status=int(payload.get("status", 500)), headers=typed_headers(headers, PROBLEM_CONTENT_TYPE), body=utf8(dumps_json(payload, encoders=encoders)))
        return obj


def scope_wants_problem_details(scope: dict) -> bool:
    return bool(scope.get("cheema.problem_details"))


def raw_error_body(scope: dict, status: int, message: str) -> tuple[bytes, bytes]:
    """Content type and body for an error sent straight from ASGI middleware."""
    if scope_wants_problem_details(scope):
        payload = problem_from_error(status, message, instance=scope.get("path"))
        return PROBLEM_CONTENT_TYPE, utf8(dumps_json(payload))
    return b"application/json; charset=utf-8", utf8(dumps_json({"error": message}))
