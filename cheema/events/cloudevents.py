"""CloudEvents 1.0 in JSON form and over HTTP (structured and binary modes), stdlib only.

    event = CloudEvent(type="com.example.order.created", source="/orders", data={"id": 7})
    return CloudEventResponse(event)                      # application/cloudevents+json

    @app.post("/hooks")
    async def hook(event: CloudEvent = Depends(read_cloud_event)): ...
"""
from __future__ import annotations

import base64
import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Optional
from urllib.parse import quote, unquote

from .._handlers import json_default
from ..deps import Body
from ..errors import HTTPError
from ..request import Request
from ..response import Response

__all__ = ["CloudEvent", "CloudEventResponse", "read_cloud_event", "STRUCTURED_CONTENT_TYPE"]

STRUCTURED_CONTENT_TYPE = "application/cloudevents+json"
BATCH_CONTENT_TYPE = "application/cloudevents-batch+json"
_CORE = ("id", "source", "specversion", "type", "datacontenttype", "dataschema", "subject", "time")
_EXT_NAME = re.compile(r"^[a-z0-9]{1,20}$")
# Header values keep printable ASCII except space, double quote and percent (CloudEvents HTTP binding).
_HEADER_SAFE = "".join(chr(c) for c in range(0x21, 0x7F) if chr(c) not in '"%')


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _format_time(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat().replace("+00:00", "Z")
    return str(value)


def _is_json_type(content_type: Optional[str]) -> bool:
    if not content_type:
        return True
    media = content_type.split(";", 1)[0].strip().lower()
    return media == "application/json" or media.endswith("+json") or media == "text/json"


@dataclass(slots=True)
class CloudEvent:
    """One CloudEvents 1.0 event.

    ``type`` and ``source`` are required; ``id`` defaults to a random hex string and ``time`` to now
    (UTC). ``data`` can be any JSON value, ``str`` or ``bytes``. ``extensions`` holds extra
    attributes, whose names must be 1 to 20 lowercase letters or digits.
    """

    type: str
    source: str
    data: Any = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    time: Optional[str] = field(default_factory=_now)
    subject: Optional[str] = None
    datacontenttype: Optional[str] = None
    dataschema: Optional[str] = None
    specversion: str = "1.0"
    extensions: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.time = _format_time(self.time)
        self.validate()

    def validate(self) -> None:
        for name in ("id", "source", "type", "specversion"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"CloudEvent attribute {name!r} is required and must be a non-empty string")
        if self.specversion != "1.0":
            raise ValueError(f"unsupported CloudEvents specversion {self.specversion!r}; only 1.0 is supported")
        media = self.datacontenttype
        if media is not None and not (isinstance(media, str) and media.isascii() and media.replace("\t", " ").isprintable()):
            # It becomes a header when the event is sent in binary mode.
            raise ValueError("CloudEvent attribute 'datacontenttype' must be a media type in printable ASCII")
        for name, value in self.extensions.items():
            if name in _CORE or name in ("data", "data_base64") or not _EXT_NAME.match(name):
                raise ValueError(f"invalid CloudEvent extension name {name!r}: use 1 to 20 lowercase letters or digits")
            if value is not None and not isinstance(value, (str, int, bool)):
                raise ValueError(f"CloudEvent extension {name!r} must be a string, integer or boolean")

    # -- attributes -----------------------------------------------------------------------
    def attributes(self) -> dict[str, Any]:
        """Context attributes (everything but data), leaving out unset ones."""
        out: dict[str, Any] = {"specversion": self.specversion, "id": self.id, "source": self.source, "type": self.type}
        for name in ("time", "subject", "datacontenttype", "dataschema"):
            value = getattr(self, name)
            if value is not None:
                out[name] = value
        for name, value in self.extensions.items():
            if value is not None:
                out[name] = value
        return out

    # -- JSON format ----------------------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        out = self.attributes()
        if isinstance(self.data, (bytes, bytearray, memoryview)):
            out["data_base64"] = base64.b64encode(bytes(self.data)).decode("ascii")
        elif self.data is not None:
            out["data"] = self.data
        return out

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), separators=(",", ":"), ensure_ascii=False, default=json_default)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "CloudEvent":
        if not isinstance(value, Mapping):
            raise ValueError("a CloudEvent in JSON form must be an object")
        missing = [name for name in ("id", "source", "type", "specversion") if value.get(name) is None]  # null means unset
        if missing:
            raise ValueError(f"CloudEvent is missing {', '.join(missing)}")
        for name in _CORE:
            if isinstance(value.get(name), (dict, list)):
                raise ValueError(f"CloudEvent attribute {name!r} must be a string")
        if "data" in value and "data_base64" in value:
            raise ValueError("a CloudEvent can't have both data and data_base64")
        data: Any = value.get("data")
        if "data_base64" in value:
            if not isinstance(value["data_base64"], str):
                raise ValueError("data_base64 must be a string")
            try:
                data = base64.b64decode(value["data_base64"], validate=True)
            except (ValueError, TypeError) as exc:
                raise ValueError("data_base64 is not valid base64") from exc
        extensions = {k: v for k, v in value.items() if k not in _CORE and k not in ("data", "data_base64")}
        return cls(
            type=str(value["type"]),
            source=str(value["source"]),
            data=data,
            id=str(value["id"]),
            time=value.get("time"),
            subject=value.get("subject"),
            datacontenttype=value.get("datacontenttype"),
            dataschema=value.get("dataschema"),
            specversion=str(value["specversion"]),
            extensions=extensions,
        )

    @classmethod
    def from_json(cls, text: str | bytes) -> "CloudEvent":
        try:
            value = json.loads(text)
        except (ValueError, RecursionError) as exc:
            raise ValueError("CloudEvent is not valid JSON") from exc
        return cls.from_dict(value)

    # -- HTTP binding ---------------------------------------------------------------------
    def to_http(self, mode: str = "structured") -> tuple[dict[str, str], bytes]:
        """Headers and body for an HTTP request or response. ``mode`` is ``"structured"`` or ``"binary"``."""
        if mode == "structured":
            return {"content-type": f"{STRUCTURED_CONTENT_TYPE}; charset=utf-8"}, self.to_json().encode("utf-8")
        if mode != "binary":
            raise ValueError("mode must be 'structured' or 'binary'")
        headers: dict[str, str] = {}
        for name, value in self.attributes().items():
            if name == "datacontenttype":
                continue
            if isinstance(value, bool):
                value = "true" if value else "false"
            headers[f"ce-{name}"] = quote(str(value), safe=_HEADER_SAFE)
        data = self.data
        content_type = self.datacontenttype
        if data is None:
            body = b""
        elif isinstance(data, (bytes, bytearray, memoryview)):
            body = bytes(data)
            content_type = content_type or "application/octet-stream"
        elif isinstance(data, str) and not _is_json_type(content_type):
            body = data.encode("utf-8")
        else:
            body = json.dumps(data, separators=(",", ":"), ensure_ascii=False, default=json_default).encode("utf-8")
            content_type = content_type or "application/json"
        if content_type:
            headers["content-type"] = content_type
        return headers, body

    @classmethod
    def from_http(cls, headers: Mapping[str, str], body: bytes | str | None) -> "CloudEvent":
        """Read a CloudEvent from HTTP headers and body, in structured or binary mode."""
        lowered = {str(k).lower(): str(v) for k, v in headers.items()}
        raw = body.encode("utf-8") if isinstance(body, str) else (body or b"")
        content_type = lowered.get("content-type", "")
        media = content_type.split(";", 1)[0].strip().lower()
        if media == BATCH_CONTENT_TYPE:
            raise ValueError("batched CloudEvents aren't supported; send one event per request")
        if media == STRUCTURED_CONTENT_TYPE:
            return cls.from_json(raw)
        attrs = {name[3:]: unquote(value) for name, value in lowered.items() if name.startswith("ce-")}
        if not attrs:
            raise ValueError("no CloudEvent in this request: expected application/cloudevents+json or ce- headers")
        missing = [name for name in ("id", "source", "type", "specversion") if name not in attrs]
        if missing:
            raise ValueError(f"CloudEvent is missing ce-{', ce-'.join(missing)}")
        data: Any
        if not raw:
            data = None
        elif _is_json_type(content_type or None):
            try:
                data = json.loads(raw)
            except (ValueError, RecursionError) as exc:
                raise ValueError("CloudEvent data is not valid JSON") from exc
        elif media.startswith("text/"):
            data = raw.decode("utf-8", "replace")
        else:
            data = raw
        extensions = {k: v for k, v in attrs.items() if k not in _CORE}
        return cls(
            type=attrs["type"],
            source=attrs["source"],
            data=data,
            id=attrs["id"],
            time=attrs.get("time"),
            subject=attrs.get("subject"),
            datacontenttype=content_type or None,
            dataschema=attrs.get("dataschema"),
            specversion=attrs["specversion"],
            extensions=extensions,
        )


class CloudEventResponse(Response):
    """Return a ``CloudEvent`` from a handler, in ``"structured"`` (default) or ``"binary"`` mode."""

    def __init__(self, event: CloudEvent, *, mode: str = "structured", status: int = 200, headers: Optional[list[tuple[bytes, bytes]]] = None, background: Any = None):
        ce_headers, body = event.to_http(mode)
        hdrs = list(headers or [])
        hdrs.extend((k.encode("latin-1"), v.encode("latin-1")) for k, v in ce_headers.items())
        super().__init__(status=status, headers=hdrs, body=body, background=background)
        self.event = event


async def read_cloud_event(req: Request, body: Any = Body(default=None, media_type="application/octet-stream")) -> CloudEvent:
    """Dependency that reads the request as a CloudEvent: ``event: CloudEvent = Depends(read_cloud_event)``.

    Answers 400 when the request holds no valid CloudEvent.
    """
    raw = body if isinstance(body, (bytes, bytearray)) else (b"" if body is None else str(body).encode("utf-8"))
    try:
        return CloudEvent.from_http(req.headers, bytes(raw))
    except ValueError as exc:
        raise HTTPError(400, f"Invalid CloudEvent: {exc}") from exc
