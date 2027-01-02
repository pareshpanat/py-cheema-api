"""Structured JSON logs, request and trace IDs on every line, an access log and named events.

Everything here uses the standard library only. Turn it on with one setting::

    app = Cheema(title="orders", log_format="json")      # or "datadog", "gcp", "azure", ...

or call :func:`configure_logging` yourself. Any ``logging.getLogger(__name__).info(...)``
written inside a request then carries ``request_id``, ``trace_id`` and ``span_id``.
"""
from __future__ import annotations

import contextvars
import functools
import json
import logging
import math
import os
import re
import secrets
import socket
import sys
import time
import traceback
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Optional, TextIO
from urllib.parse import unquote, unquote_plus

from .observability import _header_map, _request_id_ctx, get_request_id
from .utils import watch_disconnect

__all__ = [
    "LOG_FORMATS",
    "JSONFormatter",
    "LogContextFilter",
    "LoggingMiddleware",
    "RedactingFilter",
    "TraceContext",
    "configure_logging",
    "get_trace_context",
    "install_log_redaction",
    "log_event",
    "parse_traceparent",
]

LOG_FORMATS = ("json", "datadog", "newrelic", "gelf", "cloudwatch", "gcp", "azure", "otel")

logger = logging.getLogger("cheema")
access_logger = logging.getLogger("cheema.access")
events_logger = logging.getLogger("cheema.events")
error_logger = logging.getLogger("cheema.error")

# A library adds a NullHandler so nothing is printed until the app configures logging.
if not any(isinstance(h, logging.NullHandler) for h in logger.handlers):
    logger.addHandler(logging.NullHandler())


# --- Trace context ------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TraceContext:
    """W3C trace context for the current request.

    ``trace_id`` (32 hex) and ``parent_span_id`` (16 hex) come from an incoming
    ``traceparent`` header when there is one; ``span_id`` (16 hex) is this request's own
    span. Without an incoming header a new trace is started.
    """

    trace_id: str
    span_id: str
    parent_span_id: Optional[str] = None
    sampled: bool = False

    def traceparent(self) -> str:
        """The ``traceparent`` header to send on outgoing calls, naming this request as parent."""
        return f"00-{self.trace_id}-{self.span_id}-{'01' if self.sampled else '00'}"


_trace_ctx: contextvars.ContextVar[Optional[TraceContext]] = contextvars.ContextVar("cheema_trace_context", default=None)
_HEX = frozenset("0123456789abcdef")


def _is_hex(value: str, length: int) -> bool:
    return len(value) == length and set(value) <= _HEX and value.strip("0") != ""


def parse_traceparent(value: Optional[str]) -> Optional[tuple[str, str, bool]]:
    """Parse a W3C ``traceparent`` header into ``(trace_id, parent_span_id, sampled)``.

    Returns ``None`` for a missing or malformed header, as the W3C spec asks.
    """
    if not value:
        return None
    parts = value.strip().lower().split("-")
    if len(parts) < 4:
        return None
    version, trace_id, span_id, flags = parts[0], parts[1], parts[2], parts[3]
    if len(version) != 2 or not set(version) <= _HEX or version == "ff":
        return None
    if version == "00" and len(parts) != 4:
        return None
    if not _is_hex(trace_id, 32) or not _is_hex(span_id, 16):
        return None
    if len(flags) != 2 or not set(flags) <= _HEX:
        return None
    return trace_id, span_id, bool(int(flags, 16) & 0x01)


def _otel_context() -> Optional[TraceContext]:
    mod = sys.modules.get("opentelemetry.trace")
    if mod is None:
        return None
    try:
        ctx = mod.get_current_span().get_span_context()
        if not ctx.is_valid:
            return None
        return TraceContext(trace_id=format(ctx.trace_id, "032x"), span_id=format(ctx.span_id, "016x"), sampled=bool(ctx.trace_flags & 0x01))
    except Exception:
        return None


def get_trace_context() -> Optional[TraceContext]:
    """The trace context of the current request, or ``None`` outside a request.

    An active OpenTelemetry span wins over the context read from headers, so log lines
    match the spans your tracer exports.
    """
    return _otel_context() or _trace_ctx.get()


# --- Records ------------------------------------------------------------------------------

_RESERVED = frozenset(logging.LogRecord("", 0, "", 0, "", None, None).__dict__) | {
    "message",
    "asctime",
    "request_id",
    "trace_id",
    "span_id",
    "trace_sampled",
    "taskName",
}

_LEVEL_NAMES = {
    # level: (datadog, gcp, azure, syslog for GELF, otel severity number)
    logging.DEBUG: ("debug", "DEBUG", "Verbose", 7, 5),
    logging.INFO: ("info", "INFO", "Information", 6, 9),
    logging.WARNING: ("warn", "WARNING", "Warning", 4, 13),
    logging.ERROR: ("error", "ERROR", "Error", 3, 17),
    logging.CRITICAL: ("critical", "CRITICAL", "Critical", 2, 21),
}


def _level_info(levelno: int):
    for level in (logging.CRITICAL, logging.ERROR, logging.WARNING, logging.INFO):
        if levelno >= level:
            return _LEVEL_NAMES[level]
    return _LEVEL_NAMES[logging.DEBUG]


class LogContextFilter(logging.Filter):
    """Copies the request ID and trace context onto every record.

    Add it to your own handlers if you don't use :func:`configure_logging`; it never
    drops a record.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "request_id"):
            record.request_id = get_request_id()
        if not hasattr(record, "trace_id"):
            ctx = get_trace_context()
            record.trace_id = ctx.trace_id if ctx else None
            record.span_id = ctx.span_id if ctx else None
            record.trace_sampled = ctx.sampled if ctx else None
        return True


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _jsonable(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None  # JSON has no NaN or Infinity, and strict readers refuse the whole line
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


class JSONFormatter(logging.Formatter):
    """Formats each record as one JSON object, with field names for a log system.

    ``preset`` is one of :data:`LOG_FORMATS`:

    - ``json``: ``timestamp``, ``level``, ``logger``, ``message``, ``request_id``, ``trace_id``, ``span_id``
    - ``datadog``: ``status`` and ``dd.trace_id``/``dd.span_id``/``dd.service``/``dd.env``/``dd.version``
    - ``newrelic``: ``trace.id``, ``span.id``, ``entity.name``, ``hostname``, epoch-millisecond ``timestamp``
    - ``gelf``: GELF 1.1 (``version``, ``host``, ``short_message``, syslog ``level``, extra fields prefixed with ``_``)
    - ``cloudwatch``: plain JSON that CloudWatch Logs Insights reads, with ``trace_id``
    - ``gcp``: Google Cloud ``severity``, ``logging.googleapis.com/trace``/``spanId``/``trace_sampled``, ``httpRequest``
    - ``azure``: Azure Monitor ``level`` names and ``operation_Id``/``operation_ParentId``
    - ``otel``: OpenTelemetry log data model names (``severity_text``, ``body``, ``attributes``, ``resource``)

    ``service``, ``version`` and ``environment`` fall back to the usual environment
    variables (``DD_SERVICE``/``OTEL_SERVICE_NAME``, ``DD_VERSION``, ``DD_ENV``).
    ``project`` (Google Cloud) falls back to ``GOOGLE_CLOUD_PROJECT``, and turns the
    trace field into ``projects/<project>/traces/<trace_id>`` so Cloud Trace links it.
    ``static_fields`` are added to every line (with the leading ``_`` that GELF asks for in ``gelf``).
    """

    def __init__(
        self,
        preset: str = "json",
        *,
        service: Optional[str] = None,
        version: Optional[str] = None,
        environment: Optional[str] = None,
        project: Optional[str] = None,
        host: Optional[str] = None,
        static_fields: Optional[Mapping[str, Any]] = None,
    ):
        super().__init__()
        preset = (preset or "json").lower()
        if preset not in LOG_FORMATS:
            raise ValueError(f"unknown log format {preset!r}; choose one of {', '.join(LOG_FORMATS)}")
        env = os.environ
        self.preset = preset
        self.service = service or env.get("DD_SERVICE") or env.get("OTEL_SERVICE_NAME")
        self.version = version or env.get("DD_VERSION")
        self.environment = environment or env.get("DD_ENV")
        self.project = project or env.get("GOOGLE_CLOUD_PROJECT")
        self.host = host or socket.gethostname()
        self.static_fields = dict(static_fields or {})
        self._build = getattr(self, f"_build_{preset}")

    # Shared pieces

    @staticmethod
    def _context(record: logging.LogRecord):
        request_id = getattr(record, "request_id", None)
        trace_id = getattr(record, "trace_id", None)
        span_id = getattr(record, "span_id", None)
        sampled = getattr(record, "trace_sampled", None)
        if request_id is None and trace_id is None and not hasattr(record, "request_id"):
            request_id = get_request_id()
            ctx = get_trace_context()
            if ctx is not None:
                trace_id, span_id, sampled = ctx.trace_id, ctx.span_id, ctx.sampled
        return request_id, trace_id, span_id, sampled

    @staticmethod
    def _extras(record: logging.LogRecord) -> dict[str, Any]:
        return {k: _jsonable(v) for k, v in record.__dict__.items() if k not in _RESERVED and not k.startswith("_")}

    def _error(self, record: logging.LogRecord) -> Optional[dict[str, str]]:
        if not record.exc_info or record.exc_info == (None, None, None):
            return None
        exc_type, exc, tb = record.exc_info
        message = str(exc)
        stack = "".join(traceback.format_exception(exc_type, exc, tb)).rstrip()
        if getattr(record, _REDACTED_FLAG, False):
            # A RedactingFilter cleaned record.exc_text; this is made from the exception itself.
            message, stack = _redact_text(message), _redact_text(stack)
        return {"kind": getattr(exc_type, "__name__", str(exc_type)), "message": message, "stack": stack}

    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        payload = self._build(record, message)
        if self.static_fields:
            static = {k: _jsonable(v) for k, v in self.static_fields.items()}
            if self.preset == "gelf":
                named: dict[str, Any] = {}
                for key, value in static.items():
                    self._gelf_add(named, key, value)
                static = named
            for key, value in static.items():
                payload.setdefault(key, value)
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
        if not line.isascii():
            try:
                line.encode("utf-8")
            except UnicodeEncodeError:  # half a surrogate pair: a stream would refuse the line
                line = json.dumps(payload, separators=(",", ":"), default=str)
        return line

    # Presets

    def _build_json(self, record, message, *, timestamp_key="timestamp"):
        request_id, trace_id, span_id, _sampled = self._context(record)
        out: dict[str, Any] = {
            timestamp_key: _iso(record.created),
            "level": record.levelname,
            "logger": record.name,
            "message": message,
        }
        if self.service:
            out["service"] = self.service
        if request_id:
            out["request_id"] = request_id
        if trace_id:
            out["trace_id"] = trace_id
            out["span_id"] = span_id
        out.update(self._extras(record))
        err = self._error(record)
        if err:
            out["error"] = err
        return out

    def _build_cloudwatch(self, record, message):
        return self._build_json(record, message)

    def _build_datadog(self, record, message):
        request_id, trace_id, span_id, _sampled = self._context(record)
        out: dict[str, Any] = {
            "timestamp": _iso(record.created),
            "status": _level_info(record.levelno)[0],
            "message": message,
            "logger": {"name": record.name, "thread_name": record.threadName},
        }
        if self.service:
            out["service"] = self.service
        if request_id:
            out["request_id"] = request_id
        dd: dict[str, str] = {}
        if trace_id:
            # Datadog correlates on the lower 64 bits of the trace ID, as an unsigned decimal.
            dd["trace_id"] = str(int(trace_id[-16:], 16))
            dd["span_id"] = str(int(span_id, 16))
        if self.service:
            dd["service"] = self.service
        if self.environment:
            dd["env"] = self.environment
        if self.version:
            dd["version"] = self.version
        if dd:
            out["dd"] = dd
        extras = self._extras(record)
        http = extras.get("http")
        if isinstance(http, dict):
            del extras["http"]
            out["http"] = {
                "method": http.get("method"),
                "status_code": http.get("status_code"),
                "url": http.get("url"),
                "route": http.get("route"),
                "useragent": http.get("user_agent"),
                "url_details": {"path": http.get("path"), "queryString": http.get("query")},
                "version": http.get("protocol"),
            }
            if http.get("client_ip"):
                out["network"] = {"client": {"ip": http.get("client_ip")}, "bytes_written": http.get("response_size")}
            if http.get("duration_ms") is not None:
                out["duration"] = int(float(http["duration_ms"]) * 1_000_000)
        out.update(extras)
        err = self._error(record)
        if err:
            out["error"] = err
        return out

    def _build_newrelic(self, record, message):
        request_id, trace_id, span_id, _sampled = self._context(record)
        out: dict[str, Any] = {
            "timestamp": int(record.created * 1000),
            "level": record.levelname,
            "message": message,
            "logger.name": record.name,
            "hostname": self.host,
        }
        if self.service:
            out["entity.name"] = self.service
        if request_id:
            out["request_id"] = request_id
        if trace_id:
            out["trace.id"] = trace_id
            out["span.id"] = span_id
        out.update(self._extras(record))
        err = self._error(record)
        if err:
            out["error.class"] = err["kind"]
            out["error.message"] = err["message"]
            out["error.stack"] = err["stack"]
        return out

    def _build_gelf(self, record, message):
        request_id, trace_id, span_id, _sampled = self._context(record)
        short, _, rest = message.partition("\n")
        out: dict[str, Any] = {
            "version": "1.1",
            "host": self.host,
            "short_message": short or record.name,
            "timestamp": round(record.created, 3),
            "level": _level_info(record.levelno)[3],
            "_logger": record.name,
        }
        err = self._error(record)
        full = message if rest else None
        if err:
            full = f"{message}\n{err['stack']}"
            out["_error_kind"] = err["kind"]
        if full:
            out["full_message"] = full
        if self.service:
            out["_service"] = self.service
        if request_id:
            out["_request_id"] = request_id
        if trace_id:
            out["_trace_id"] = trace_id
            out["_span_id"] = span_id
        for key, value in self._extras(record).items():
            self._gelf_add(out, key, value)
        return out

    @classmethod
    def _gelf_add(cls, out: dict[str, Any], key: str, value: Any):
        # GELF wants flat additional fields named [\w.-]+ with a leading underscore; "_id" is reserved.
        if isinstance(value, dict):
            for sub_key, sub_value in value.items():
                cls._gelf_add(out, f"{key}_{sub_key}", sub_value)
            return
        name = "".join(c if (c.isalnum() or c in "_.-") else "_" for c in str(key))
        name = "_" + name.lstrip("_")
        if name == "_id":
            name = "_id_"
        out[name] = value if isinstance(value, (str, int, float, bool)) or value is None else json.dumps(value, default=str)

    def _build_gcp(self, record, message):
        request_id, trace_id, span_id, sampled = self._context(record)
        out: dict[str, Any] = {
            "severity": _level_info(record.levelno)[1],
            "message": message,
            "time": _iso(record.created),
            "logging.googleapis.com/sourceLocation": {
                "file": record.pathname,
                "line": str(record.lineno),
                "function": record.funcName,
            },
        }
        labels: dict[str, str] = {"logger": record.name}
        if self.service:
            labels["service"] = self.service
        if request_id:
            labels["request_id"] = request_id
        out["logging.googleapis.com/labels"] = labels
        if trace_id:
            out["logging.googleapis.com/trace"] = f"projects/{self.project}/traces/{trace_id}" if self.project else trace_id
            out["logging.googleapis.com/spanId"] = span_id
            out["logging.googleapis.com/trace_sampled"] = bool(sampled)
        extras = self._extras(record)
        http = extras.get("http")
        if isinstance(http, dict):
            del extras["http"]
            req: dict[str, Any] = {
                "requestMethod": http.get("method"),
                "requestUrl": http.get("url"),
                "status": http.get("status_code"),
                "userAgent": http.get("user_agent"),
                "remoteIp": http.get("client_ip"),
                "protocol": http.get("protocol"),
            }
            if http.get("response_size") is not None:
                req["responseSize"] = str(http["response_size"])
            if http.get("duration_ms") is not None:
                req["latency"] = f"{float(http['duration_ms']) / 1000.0:.6f}s"
            out["httpRequest"] = {k: v for k, v in req.items() if v is not None}
            if http.get("route"):
                labels["route"] = str(http["route"])
        out.update(extras)
        err = self._error(record)
        if err:
            # Error Reporting picks up a stack trace in the message.
            out["message"] = f"{message}\n{err['stack']}"
        return out

    def _build_azure(self, record, message):
        request_id, trace_id, span_id, _sampled = self._context(record)
        out: dict[str, Any] = {
            "time": _iso(record.created),
            "level": _level_info(record.levelno)[2],
            "message": message,
            "logger": record.name,
        }
        if self.service:
            out["cloud_RoleName"] = self.service
        if request_id:
            out["request_id"] = request_id
        if trace_id:
            out["operation_Id"] = trace_id
            out["operation_ParentId"] = span_id
        out.update(self._extras(record))
        err = self._error(record)
        if err:
            out["exception"] = err
        return out

    def _build_otel(self, record, message):
        request_id, trace_id, span_id, sampled = self._context(record)
        info = _level_info(record.levelno)
        attributes: dict[str, Any] = {"logger.name": record.name, "code.filepath": record.pathname, "code.lineno": record.lineno, "code.function": record.funcName}
        if request_id:
            attributes["request.id"] = request_id
        extras = self._extras(record)
        http = extras.get("http")
        if isinstance(http, dict):
            del extras["http"]
            mapping = {
                "method": "http.request.method",
                "path": "url.path",
                "query": "url.query",
                "route": "http.route",
                "status_code": "http.response.status_code",
                "user_agent": "user_agent.original",
                "client_ip": "client.address",
                "response_size": "http.response.body.size",
                "protocol": "network.protocol.version",
                "duration_ms": "http.server.duration_ms",
            }
            for key, value in http.items():
                if value is not None and key in mapping:
                    attributes[mapping[key]] = value
        attributes.update(extras)
        err = self._error(record)
        if err:
            attributes["exception.type"] = err["kind"]
            attributes["exception.message"] = err["message"]
            attributes["exception.stacktrace"] = err["stack"]
        out: dict[str, Any] = {
            "timestamp": _iso(record.created),
            "severity_text": record.levelname,
            "severity_number": info[4],
            "body": message,
            "attributes": attributes,
        }
        if trace_id:
            out["trace_id"] = trace_id
            out["span_id"] = span_id
            out["trace_flags"] = "01" if sampled else "00"
        resource: dict[str, Any] = {}
        if self.service:
            resource["service.name"] = self.service
        if self.version:
            resource["service.version"] = self.version
        if self.environment:
            resource["deployment.environment"] = self.environment
        if resource:
            out["resource"] = resource
        return out


# --- Setup --------------------------------------------------------------------------------

_INSTALLED_FLAG = "_cheema_installed"


def configure_logging(
    format: str = "json",
    *,
    level: int | str = "INFO",
    stream: Optional[TextIO] = None,
    handler: Optional[logging.Handler] = None,
    root: bool = True,
    service: Optional[str] = None,
    version: Optional[str] = None,
    environment: Optional[str] = None,
    project: Optional[str] = None,
    static_fields: Optional[Mapping[str, Any]] = None,
) -> logging.Handler:
    """Send JSON log lines in ``format`` to ``stream`` (stdout by default).

    With ``root=True`` (the default) the handler goes on the root logger, so your own
    loggers, the ``cheema`` loggers and library loggers all write the same JSON. With
    ``root=False`` only the ``cheema`` loggers do. Calling it again replaces the handler
    it installed before, so lines are never written twice; other handlers are left alone.
    Returns the handler, which you may adjust further.
    """
    formatter = JSONFormatter(format, service=service, version=version, environment=environment, project=project, static_fields=static_fields)
    if handler is None:
        handler = logging.StreamHandler(stream if stream is not None else sys.stdout)
    handler.setFormatter(formatter)
    if not any(isinstance(f, LogContextFilter) for f in handler.filters):
        handler.addFilter(LogContextFilter())
    setattr(handler, _INSTALLED_FLAG, True)
    target = logging.getLogger() if root else logger
    for owner in (logging.getLogger(), logger):  # root= may differ from the last call
        for existing in list(owner.handlers):
            if getattr(existing, _INSTALLED_FLAG, False):
                owner.removeHandler(existing)
    target.addHandler(handler)
    lvl = logging.getLevelName(level.upper()) if isinstance(level, str) else int(level)
    if not isinstance(lvl, int):
        raise ValueError(f"unknown log level {level!r}")
    target.setLevel(lvl)
    if root:
        logger.setLevel(logging.NOTSET)
    return handler


_NO_NAME: Any = object()


def log_event(name: str = _NO_NAME, /, *, level: int = logging.INFO, message: Optional[str] = None, **fields: Any) -> None:
    """Write a named application event, such as ``order.created``, on the ``cheema.events`` logger.

    Every event line has the same shape: ``event`` holds the name and the keyword
    arguments become fields. Cheema writes its own events the same way: ``app.startup``,
    ``app.shutdown``, ``app.startup_failed``, ``job.failed``, ``rate_limit.exceeded`` and
    ``csrf.rejected``. A field whose name a log record already uses gets a ``_`` after it, so
    ``log_event("user.created", name="bob")`` writes ``name_``.
    """
    if name is _NO_NAME:  # log_event(name="order.created")
        if "name" not in fields:
            raise TypeError("log_event() missing 1 required positional argument: 'name'")
        name = fields.pop("name")
    if not events_logger.isEnabledFor(level):
        return
    extra = {"event": name}
    for key, value in fields.items():
        extra[key if key not in _RESERVED else f"{key}_"] = value
    events_logger.log(level, message or name, extra=extra)


# --- Redaction ----------------------------------------------------------------------------


_REDACTED_FLAG = "_cheema_redacted"
_HIDDEN = "[redacted]"


def _redact_text(text: str) -> str:
    from .llm import redact_secrets

    try:
        return redact_secrets(text)
    except Exception:  # a log call must not fail, and the text can't be shown unchecked
        return _HIDDEN


@functools.lru_cache(maxsize=1024)
def _secret_name(name: str) -> bool:
    """Whether ``redact_secrets()`` would hide a value written as ``"name": "..."``."""
    return "a-value" not in _redact_text(f'"{name[:200]}": "a-value"')


def _named_field(name: Any, value: Any) -> Any:
    # A list too: ``parse_qs()`` and a form with several values give ``{"password": ["..."]}``.
    hide = isinstance(value, (str, bytes, list, tuple)) and value and isinstance(name, str) and _secret_name(name)
    return _HIDDEN if hide else _plain_field(value)


def _plain_field(value: Any) -> Any:
    """``value`` in the types ``redact_value()`` looks into. An object is replaced by its text when
    that text holds a secret: a formatter would write it."""
    if value is None or isinstance(value, (str, int, float)):
        return value
    if isinstance(value, Mapping):
        return {k: _named_field(k, v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        items = [_plain_field(v) for v in value]
        return tuple(items) if type(value) is tuple else items
    if isinstance(value, (set, frozenset)):
        items = [_redact_text(v) if isinstance(v, str) else _plain_field(v) for v in value]
        return value if set(items) == value else items
    text = str(value)
    cleaned = _redact_text(text)
    return value if cleaned == text else cleaned


def _redact_field(key: str, value: Any) -> Any:
    from .llm import redact_value

    try:
        if value is None or isinstance(value, (int, float)):
            return value
        return redact_value({key: _named_field(key, value)})[key]
    except Exception:  # an object that can't be walked or turned into text
        return _HIDDEN


class RedactingFilter(logging.Filter):
    """A logging filter that hides tokens, keys, passwords and card numbers in each record.

    It rewrites the message, any exception text and the fields added with ``extra=`` or
    ``log_event()``, using ``cheema.llm.redact_secrets``. Put it on a handler so it sees records
    from every logger: ``handler.addFilter(RedactingFilter())``, or call
    ``install_log_redaction()``. ``Cheema(redact_secrets=True)`` does that for you.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # a broken format string: leave it for the handler to report
            return True
        cleaned = _redact_text(message)
        if cleaned != message:
            self._rewrite(record, cleaned)
        if record.exc_info and not record.exc_text:
            try:
                record.exc_text = logging.Formatter().formatException(record.exc_info)
            except Exception:
                pass
        if record.exc_text:
            record.exc_text = _redact_text(record.exc_text)
        if record.stack_info:
            record.stack_info = _redact_text(record.stack_info)
        for key, value in list(record.__dict__.items()):
            if key not in _RESERVED:
                setattr(record, key, _redact_field(key, value))
        setattr(record, _REDACTED_FLAG, True)  # JSONFormatter reads it
        return True

    @staticmethod
    def _rewrite(record: logging.LogRecord, cleaned: str) -> None:
        # Some formatters read args themselves (uvicorn's access log unpacks them), so clean the
        # arguments where that is enough and fold them into the message only where it isn't.
        if isinstance(record.args, tuple):
            args = tuple(_redact_text(a) if isinstance(a, str) else a for a in record.args)
            if record.name == "uvicorn.access":
                record.args = args
                return
            try:
                text = str(record.msg) % args
            except Exception:
                text = ""
            if text == cleaned:
                record.args = args
                return
        record.msg = cleaned
        record.args = None


def install_log_redaction(*logger_names: str) -> int:
    """Add a ``RedactingFilter`` to every handler of the root logger and the named loggers.

    The ``cheema``, ``uvicorn``, ``uvicorn.access`` and ``uvicorn.error`` loggers are always
    included. Handlers that have one already are skipped. Returns how many handlers got one.
    """
    names = ["", "cheema", "cheema.events", "cheema.error", "cheema.access", "uvicorn", "uvicorn.access", "uvicorn.error", *logger_names]
    added = 0
    for name in dict.fromkeys(names):
        for handler in logging.getLogger(name).handlers:
            if isinstance(handler, logging.NullHandler):
                continue
            if any(isinstance(f, RedactingFilter) for f in handler.filters):
                continue
            handler.addFilter(RedactingFilter())
            added += 1
    return added


# --- Middleware ---------------------------------------------------------------------------


DEFAULT_REDACTED_QUERY = (
    "token", "access_token", "refresh_token", "id_token", "password", "passwd", "secret",
    "client_secret", "code", "key", "api_key", "apikey", "signature", "sig", "auth", "session",
)


def _redact_query(query: str, names: frozenset) -> str:
    if not query or not names:
        return query
    parts = query.split("&")
    changed = False
    for i, part in enumerate(parts):
        name, sep, _ = part.partition("=")
        if sep and unquote_plus(name).lower() in names:
            parts[i] = name + "=***"
            changed = True
    return "&".join(parts) if changed else query


# A decoded path can hold line breaks, which would start a made-up line in a plain text log.
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def one_line(text: str) -> str:
    """``text`` with its control characters escaped."""
    if text.isprintable():
        return text
    return _CONTROL.sub(lambda m: f"\\x{ord(m.group()):02x}" if ord(m.group()) < 256 else f"\\u{ord(m.group()):04x}", text)


def _full_path(scope: Mapping[str, Any]) -> str:
    """The path the client asked for, with ``root_path`` in front once, whether or not ``path`` holds it."""
    root, path = scope.get("root_path") or "", scope.get("path", "")
    if scope.get("cheema.path_root") == root:  # the app took it off, or cut a mount's prefix off
        return root + path
    if root and (path == root or path.startswith(root.rstrip("/") + "/")):
        raw = scope.get("raw_path")
        if not raw or unquote(raw.decode("latin-1")) != root + path:
            return path
    return root + path


class LoggingMiddleware:
    """ASGI middleware that sets the request ID and trace context and writes an access log.

    - Request ID: an existing one (set by ``RequestIDMiddleware``), else the ``x-request-id``
      header, else a new one.
    - Trace context: from the incoming W3C ``traceparent`` header, else a new trace. This
      request gets its own span ID. Read it with :func:`get_trace_context`.
    - Access log (``access_log=True``): one line per request on the ``cheema.access`` logger
      with method, path, query, route template, status, duration, response size, client IP,
      user agent and protocol. ``5xx`` responses are logged at ``ERROR``. Values of query
      parameters named in ``redact_query`` (tokens, passwords, codes, keys and signatures by
      default) are written as ``***``.

    ``Cheema(log_format=...)`` installs it for you; add it with ``app.use_asgi(LoggingMiddleware())``
    if you configure logging yourself.
    """

    def __init__(self, *, access_log: bool = True, request_id_header: str = "x-request-id", skip_paths: Optional[list[str]] = None, id_generator: Optional[Callable[[], str]] = None, redact_query: Optional[Iterable[str]] = None):
        self.access_log = bool(access_log)
        self.redact_query = frozenset(n.lower() for n in (DEFAULT_REDACTED_QUERY if redact_query is None else redact_query))
        self.request_id_header = request_id_header.lower()
        self.skip_paths = frozenset(skip_paths or ())
        self.id_generator = id_generator or (lambda: uuid.uuid4().hex)

    def __call__(self, app):
        async def wrapped(scope, receive, send):
            scope_type = scope.get("type")
            if scope_type not in ("http", "websocket"):
                await app(scope, receive, send)
                return
            headers = _header_map(scope.get("headers"))
            request_id = scope.get("cheema.request_id")
            chosen: Optional[list[Any]] = None
            if not request_id:
                sent = headers.get(self.request_id_header)
                request_id = sent or self.id_generator()
                scope["cheema.request_id"] = request_id
                # A RequestIDMiddleware further in has its own header and generator, so it may put
                # another ID here. Shared with the copies of the scope that mounted apps get.
                chosen = scope["cheema.request_id_chosen"] = [request_id, bool(sent)]
            parsed = parse_traceparent(headers.get("traceparent"))
            if parsed is not None:
                ctx = TraceContext(trace_id=parsed[0], span_id=secrets.token_hex(8), parent_span_id=parsed[1], sampled=parsed[2])
            else:
                ctx = TraceContext(trace_id=secrets.token_hex(16), span_id=secrets.token_hex(8))
            scope["cheema.trace_context"] = ctx
            rid_token = _request_id_ctx.set(request_id)
            trace_token = _trace_ctx.set(ctx)
            log_access = self.access_log and scope_type == "http" and scope.get("path", "") not in self.skip_paths
            status_code = 500 if scope_type == "http" else 1011

            def client_closed(code):
                nonlocal status_code
                status_code = code

            size = 0
            started = time.perf_counter()

            async def send_wrapper(msg):
                nonlocal status_code, size
                typ = msg.get("type")
                if typ == "http.response.start":
                    status_code = int(msg.get("status", 200))
                elif typ == "http.response.body":
                    size += len(msg.get("body", b"") or b"")
                elif typ == "websocket.close":
                    status_code = int(msg.get("code", 1000))
                await send(msg)

            error: Optional[BaseException] = None
            try:
                await app(scope, watch_disconnect(receive, client_closed), send_wrapper)
            except Exception as exc:
                error = exc
                raise
            finally:
                if chosen is not None:
                    _request_id_ctx.set(chosen[0])
                if log_access and access_logger.isEnabledFor(logging.ERROR if status_code >= 500 else logging.INFO):
                    self._write(scope, headers, status_code, size, (time.perf_counter() - started) * 1000.0, error)
                _trace_ctx.reset(trace_token)
                _request_id_ctx.reset(rid_token)

        return wrapped

    def _write(self, scope, headers, status_code, size, duration_ms, error):
        method = scope.get("method", "")
        path = _full_path(scope)
        query = _redact_query((scope.get("query_string") or b"").decode("latin1"), self.redact_query)
        client = scope.get("client")
        client_ip = client[0] if isinstance(client, (tuple, list)) and client else None
        host = headers.get("host", "")
        url = f"{scope.get('scheme', 'http')}://{host}{path}" + (f"?{query}" if query else "") if host else path + (f"?{query}" if query else "")
        http = {
            "method": method,
            "path": path,
            "query": query or None,
            "url": url,
            "route": scope.get("cheema.route"),
            "status_code": status_code,
            "duration_ms": round(duration_ms, 3),
            "response_size": size,
            "client_ip": client_ip,
            "user_agent": headers.get("user-agent"),
            "protocol": "HTTP/" + str(scope.get("http_version", "1.1")),
        }
        level = logging.ERROR if status_code >= 500 else logging.INFO
        message = one_line(f'{method} {path}{"?" + query if query else ""} {status_code} {duration_ms:.1f}ms')
        extra: dict[str, Any] = {"http": http}
        if error is not None:
            extra["error_kind"] = type(error).__name__
        access_logger.log(level, message, extra=extra)
