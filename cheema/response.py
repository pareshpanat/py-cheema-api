from __future__ import annotations

import asyncio
import inspect
import json
import mimetypes
import os
import re
import signal
import threading
import weakref
from contextvars import ContextVar
from dataclasses import asdict, dataclass, is_dataclass
from datetime import date, datetime, time
from decimal import Decimal
from email.utils import format_datetime, formatdate
from enum import Enum
from http.cookies import SimpleCookie
from time import time as time_module
from typing import Any, Callable, Iterable, Optional, Tuple, Union
from uuid import UUID

from .models import _ValidatedModel
from .pydantic_compat import dump_pydantic_model, is_pydantic_model_instance
from .utils import call_callable

Headers = Iterable[Tuple[bytes, bytes]]
Body = Union[bytes, bytearray, memoryview]
Encoder = Callable[[Any], Any]
Background = Callable[[], Any]

_JSON_ENCODERS: dict[type, Encoder] = {}
# The encoders of the app that answers this request (``app.json_encoder()``, ``strict_json``), or None.
# The app sets it at the start of every request, so replies a handler builds itself follow them too.
APP_ENCODERS: ContextVar[Optional[dict[type, Encoder]]] = ContextVar("cheema_app_encoders", default=None)

def register_json_encoder(tp: type, fn: Encoder):
    _JSON_ENCODERS[tp] = fn

def _find_encoder(value: Any, encoders: Optional[dict[type, Encoder]] = None):
    if not _JSON_ENCODERS and not encoders:  # the usual case, checked for every value
        return None
    merged = dict(_JSON_ENCODERS)
    if encoders:
        merged.update(encoders)
    for tp, fn in merged.items():
        if isinstance(value, tp):
            return fn
    return None

def to_jsonable(value: Any, *, encoders: Optional[dict[type, Encoder]] = None):
    encoder = _find_encoder(value, encoders=encoders)
    if encoder is not None:
        return encoder(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple, set)):
        return [to_jsonable(v, encoders=encoders) for v in value]
    if isinstance(value, dict):
        return {str(k): to_jsonable(v, encoders=encoders) for k, v in value.items()}
    if is_dataclass(value) and not isinstance(value, type):
        return to_jsonable(asdict(value), encoders=encoders)
    if is_pydantic_model_instance(value):
        return to_jsonable(dump_pydantic_model(value), encoders=encoders)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Enum):
        return to_jsonable(value.value, encoders=encoders)
    return str(value)

# Sent as they are. Exact classes only: a subclass may be an enum or print itself its own way.
_PLAIN = frozenset((str, int, float, bool, type(None)))

def _json_ready(value: Any) -> Any:
    """What ``to_jsonable`` would give when no custom encoders exist, without copying what is
    already JSON. A reply made of dicts, lists, strings and numbers is only looked through, so
    the C encoder does the work; anything else goes through ``to_jsonable``."""
    cls = value.__class__
    changed: Any = None
    if cls is dict or cls is _ValidatedModel:
        for key, item in value.items():
            if key.__class__ is not str:  # ``True``, ``None`` or an enum: to_jsonable uses str(key)
                return to_jsonable(value)
            if item.__class__ in _PLAIN:
                continue
            ready = _json_ready(item)
            if ready is not item:
                if changed is None:
                    changed = dict(value)
                changed[key] = ready
    elif cls is list:
        for index, item in enumerate(value):
            if item.__class__ in _PLAIN:
                continue
            ready = _json_ready(item)
            if ready is not item:
                if changed is None:
                    changed = list(value)
                changed[index] = ready
    elif cls in _PLAIN:
        return value
    else:
        return to_jsonable(value)
    return value if changed is None else changed

# Built once: ``json.dumps`` with these options makes a new encoder on every call.
_encode_json = json.JSONEncoder(separators=(",", ":"), ensure_ascii=False).encode

def dumps_json(data: Any, *, encoders: Optional[dict[type, Encoder]] = None):
    if encoders or _JSON_ENCODERS:  # a custom encoder can claim any value, strings included
        return _encode_json(to_jsonable(data, encoders=encoders))
    return _encode_json(_json_ready(data))

class MutableHeaders(list):
    """A list of ``(name, value)`` byte pairs that can also be used like a dict of strings.

    ``headers["x-total"] = "3"`` replaces any existing header of that name, ``headers["x-total"]``
    reads the last one, and ``append()`` adds another, which is how repeated headers such as
    ``set-cookie`` are kept. Names are case-insensitive.
    """

    @staticmethod
    def _key(name: Any) -> bytes:
        return (name.encode("latin-1") if isinstance(name, str) else bytes(name)).lower()

    @staticmethod
    def _value(value: Any) -> bytes:
        return value.encode("latin-1") if isinstance(value, str) else bytes(value)

    def __getitem__(self, key):
        if isinstance(key, (str, bytes)):
            k = self._key(key)
            for name, value in reversed(self):
                if name.lower() == k:
                    return value.decode("latin-1")
            raise KeyError(key)
        return super().__getitem__(key)

    def __setitem__(self, key, value):
        if isinstance(key, (str, bytes)):
            k = self._key(key)
            self[:] = [(n, v) for n, v in self if n.lower() != k]
            super().append((k, self._value(value)))
            return
        super().__setitem__(key, value)

    def __delitem__(self, key):
        if isinstance(key, (str, bytes)):
            k = self._key(key)
            kept = [(n, v) for n, v in self if n.lower() != k]
            if len(kept) == len(self):
                raise KeyError(key)
            self[:] = kept
            return
        super().__delitem__(key)

    def __contains__(self, key):
        if isinstance(key, (str, bytes)):
            k = self._key(key)
            return any(n.lower() == k for n, _v in self)
        return super().__contains__(key)

    def get(self, key: Any, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default


def build_set_cookie(key: str, value: str = "", *, max_age: Optional[int] = None, expires: Any = None, path: Optional[str] = "/", domain: Optional[str] = None, secure: bool = False, httponly: bool = False, samesite: Optional[str] = "lax") -> bytes:
    """Encode one ``Set-Cookie`` header value. ``expires`` takes a datetime, seconds from now, or a preformatted string."""
    cookie: SimpleCookie = SimpleCookie()
    cookie[key] = value
    morsel = cookie[key]
    if max_age is not None:
        morsel["max-age"] = int(max_age)
    if expires is not None:
        if isinstance(expires, datetime):
            morsel["expires"] = format_datetime(expires, usegmt=True)
        elif isinstance(expires, (int, float)):
            morsel["expires"] = formatdate(time_module() + float(expires), usegmt=True)
        else:
            morsel["expires"] = str(expires)
    if path is not None:
        morsel["path"] = path
    if domain is not None:
        morsel["domain"] = domain
    if secure:
        morsel["secure"] = True
    if httponly:
        morsel["httponly"] = True
    if samesite is not None:
        if samesite.lower() not in ("strict", "lax", "none"):
            raise ValueError("samesite must be 'strict', 'lax' or 'none'")
        morsel["samesite"] = samesite.capitalize()
    return morsel.OutputString().encode("latin-1")


class Response:
    status: int = 200
    headers: Optional[Headers] = None
    body: Body = b""
    background: Optional[Background] = None

    def __init__(self, status: int = 200, headers: Optional[Headers] = None, body: Body = b"", background: Optional[Background] = None):
        self.status = status
        self.headers = headers
        self.body = body
        self.background = background

    @property
    def status_code(self) -> int:
        """Alias of ``status``, matching FastAPI and Starlette."""
        return self.status

    @status_code.setter
    def status_code(self, value: int) -> None:
        self.status = int(value)

    def _header_list(self) -> list:
        if not isinstance(self.headers, list):
            self.headers = list(self.headers or [])
        return self.headers

    def set_cookie(self, key: str, value: str = "", *, max_age: Optional[int] = None, expires: Any = None, path: Optional[str] = "/", domain: Optional[str] = None, secure: bool = False, httponly: bool = False, samesite: Optional[str] = "lax") -> None:
        """Add a ``Set-Cookie`` header."""
        self._header_list().append((b"set-cookie", build_set_cookie(key, value, max_age=max_age, expires=expires, path=path, domain=domain, secure=secure, httponly=httponly, samesite=samesite)))

    def delete_cookie(self, key: str, *, path: Optional[str] = "/", domain: Optional[str] = None, secure: bool = False, httponly: bool = False, samesite: Optional[str] = "lax") -> None:
        """Add a ``Set-Cookie`` header that removes the cookie."""
        self.set_cookie(key, "", max_age=0, expires="Thu, 01 Jan 1970 00:00:00 GMT", path=path, domain=domain, secure=secure, httponly=httponly, samesite=samesite)

    async def _run_background(self):
        if self.background is None:
            return
        val = self.background()
        if inspect.isawaitable(val):
            await val

    async def send(self, send):
        headers = list(self.headers or [])
        await send({"type":"http.response.start","status":self.status,"headers":headers})
        await send({"type":"http.response.body","body":bytes(self.body)})
        await self._run_background()

class TextResponse(Response):
    def __init__(self, text: str, status: int=200, headers: Optional[Headers]=None, background: Optional[Background]=None):
        hdrs=list(headers or [])
        hdrs.append((b"content-type", b"text/plain; charset=utf-8"))
        super().__init__(status=status, headers=hdrs, body=text.encode("utf-8"), background=background)

class HTMLResponse(Response):
    def __init__(self, html: str, status: int=200, headers: Optional[Headers]=None, background: Optional[Background]=None):
        hdrs=list(headers or [])
        hdrs.append((b"content-type", b"text/html; charset=utf-8"))
        super().__init__(status=status, headers=hdrs, body=html.encode("utf-8"), background=background)

class JSONResponse(Response):
    def __init__(self, data: Any, status: int=200, headers: Optional[Headers]=None, dumps=None, encoders: Optional[dict[type, Encoder]] = None, background: Optional[Background]=None):
        dumps_fn = dumps or (lambda v: dumps_json(v, encoders=encoders))
        payload=dumps_fn(data).encode("utf-8")
        hdrs=list(headers or [])
        hdrs.append((b"content-type", b"application/json; charset=utf-8"))
        super().__init__(status=status, headers=hdrs, body=payload, background=background)

class RedirectResponse(Response):
    def __init__(self, url: str, status: int = 307, headers: Optional[Headers] = None, background: Optional[Background] = None):
        hdrs = list(headers or [])
        hdrs.append((b"location", url.encode("latin1")))
        hdrs.append((b"content-length", b"0"))
        super().__init__(status=status, headers=hdrs, body=b"", background=background)

def build_cache_control(
    *,
    max_age: Optional[int] = None,
    s_maxage: Optional[int] = None,
    public: bool = False,
    private: bool = False,
    no_cache: bool = False,
    no_store: bool = False,
    must_revalidate: bool = False,
    immutable: bool = False,
) -> str:
    parts: list[str] = []
    if no_store:
        parts.append("no-store")
    if no_cache:
        parts.append("no-cache")
    if public:
        parts.append("public")
    if private:
        parts.append("private")
    if max_age is not None:
        parts.append(f"max-age={int(max_age)}")
    if s_maxage is not None:
        parts.append(f"s-maxage={int(s_maxage)}")
    if must_revalidate:
        parts.append("must-revalidate")
    if immutable:
        parts.append("immutable")
    return ", ".join(parts)

def with_cache_headers(
    headers: Optional[Headers] = None,
    *,
    cache_control: Optional[str] = None,
    etag: Optional[str] = None,
    last_modified: Optional[str] = None,
) -> list[tuple[bytes, bytes]]:
    out = list(headers or [])
    if cache_control:
        out.append((b"cache-control", cache_control.encode("latin1")))
    if etag:
        out.append((b"etag", etag.encode("latin1")))
    if last_modified:
        out.append((b"last-modified", last_modified.encode("latin1")))
    return out

def negotiate_content_type(accept_header: str, available: list[str], default: Optional[str] = None) -> Optional[str]:
    if not available:
        return None
    if not accept_header.strip():
        return default or available[0]
    ranges = [x.strip() for x in accept_header.split(",") if x.strip()]
    parsed: list[tuple[str, float]] = []
    for item in ranges:
        media = item
        q = 1.0
        if ";" in item:
            media, *params = [x.strip() for x in item.split(";")]
            for param in params:
                if param.startswith("q="):
                    try:
                        q = float(param[2:])
                    except ValueError:
                        q = 0.0
        parsed.append((media.lower(), q))
    parsed.sort(key=lambda x: x[1], reverse=True)
    lowers = [x.lower() for x in available]
    bases = [x.split(";", 1)[0].strip().lower() for x in available]
    for media, q in parsed:
        if q <= 0:
            continue
        if media == "*/*":
            return default or available[0]
        if media in lowers:
            return available[lowers.index(media)]
        if media in bases:
            return available[bases.index(media)]
        if media.endswith("/*"):
            prefix = media.split("/", 1)[0] + "/"
            for actual, base in zip(available, bases):
                if base.startswith(prefix):
                    return actual
    return default

class NegotiatedResponse(Response):
    def __init__(self, accept_header: str, variants: dict[str, Any], *, status: int = 200, headers: Optional[Headers] = None, default_media_type: Optional[str] = None, background: Optional[Background] = None):
        chosen = negotiate_content_type(accept_header, list(variants.keys()), default=default_media_type)
        if chosen is None:
            super().__init__(status=406, headers=[(b"content-length", b"0")], body=b"", background=background)
            return
        value = variants[chosen]
        if isinstance(value, bytes):
            body = value
        elif isinstance(value, str):
            body = value.encode("utf-8")
        else:
            body = dumps_json(value).encode("utf-8")
        hdrs = list(headers or [])
        hdrs.append((b"content-type", chosen.encode("latin1")))
        super().__init__(status=status, headers=hdrs, body=body, background=background)

class StreamingResponse(Response):
    #: Stop the content when the client leaves. ``None`` does what the app says
    #: (``Cheema(stop_streams_on_disconnect=...)``).
    stop_on_disconnect: Optional[bool] = None
    _last_event: float = 0.0  # when an event stream's content last gave an event, on the loop's clock

    def __init__(self, content, status: int = 200, headers: Optional[Headers] = None, media_type: str = "application/octet-stream", background: Optional[Background]=None):
        hdrs = list(headers or [])
        hdrs.append((b"content-type", media_type.encode("latin1")))
        super().__init__(status=status, headers=hdrs, body=b"", background=background)
        self.content = content

    async def send(self, send):
        await self._stream(send)
        await self._run_background()

    async def _stream(self, send):
        headers = list(self.headers or [])
        await send({"type":"http.response.start","status":self.status,"headers":headers})
        content = self.content
        # A server takes what is sent to a client that has left without pausing, so content that
        # never waits would hold up every other request: give them a turn after each chunk.
        if hasattr(content, "__aiter__"):
            async for chunk in content:
                b = chunk.encode("utf-8") if isinstance(chunk, str) else bytes(chunk)
                await send({"type":"http.response.body","body":b,"more_body":True})
                await asyncio.sleep(0)
        else:
            for chunk in content:
                b = chunk.encode("utf-8") if isinstance(chunk, str) else bytes(chunk)
                await send({"type":"http.response.body","body":b,"more_body":True})
                await asyncio.sleep(0)
        await send({"type":"http.response.body","body":b"","more_body":False})

async def _client_left(receive: Callable[[], Any]) -> None:
    while (await receive()).get("type") != "http.disconnect":
        await asyncio.sleep(0.1)  # a server only has the disconnect left to report; don't spin if not

# One event for each event loop with an event stream open, set when the server is told to stop.
_stop_events: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Event]" = weakref.WeakKeyDictionary()

def _tell_streams() -> None:
    for loop, stop in list(_stop_events.items()):
        if not loop.is_closed():
            loop.call_soon_threadsafe(stop.set)

def _server_stop_event() -> Optional[asyncio.Event]:
    """An event set when the process gets SIGINT or SIGTERM, or ``None`` if that can't be seen.

    A server waits for open requests before it runs the app's shutdown, and ASGI has no message for
    "stopping", so the signal is the only sign. The handler already installed (the server's) is
    still called. With none installed, the signals are left alone."""
    loop = asyncio.get_running_loop()
    if threading.current_thread() is threading.main_thread():
        for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            number = getattr(signal, name, None)
            if number is None:  # SIGBREAK is Windows' own
                continue
            current = signal.getsignal(number)
            if not callable(current) or getattr(current, "_cheema_stop", False):
                continue

            def handler(signum, frame, previous=current):
                _tell_streams()
                previous(signum, frame)

            setattr(handler, "_cheema_stop", True)
            signal.signal(number, handler)
            _stop_events.pop(loop, None)  # a server that has just started on this loop
    stop = _stop_events.get(loop)
    if stop is None:
        stop = _stop_events[loop] = asyncio.Event()
    return stop

async def stream_until_disconnect(
    response: StreamingResponse, send, receive, *, quiet: float = 0.0, linger: float = 0.0,
    gone: Optional[asyncio.Event] = None,
) -> None:
    """Send ``response``, and stop its content if the client leaves first. The background task
    runs either way. Only for a request whose body has been read: this takes what is left.

    With ``quiet``, for an event stream, the content is stopped only once the client has left *and*
    no event has come for that many seconds. ``receive=None`` is a client that can't be watched,
    because the body was never read: a quiet stream is then ended, whole, as before 1.5.0. With
    ``linger``, an event stream that has been quiet that long is also ended, whole, once the server
    is told to stop, so that it doesn't hold the server open. ``gone`` is set when the client leaves,
    for content that watches for that too."""
    clock = asyncio.get_running_loop().time
    response._last_event = clock()
    stop = _server_stop_event() if linger else None
    streaming = asyncio.ensure_future(response._stream(send))
    watching = asyncio.ensure_future(_client_left(receive) if receive is not None else asyncio.sleep(0))
    if gone is not None:
        watching.add_done_callback(lambda task: None if task.cancelled() or task.exception() else gone.set())
    stopping = asyncio.ensure_future(stop.wait()) if stop is not None else None
    left = ended = False
    try:
        while not streaming.done():
            left = watching.done() and watching.exception() is None
            closing = stopping is not None and stopping.done()
            idle = clock() - response._last_event
            if (left and idle >= quiet) or (closing and idle >= linger):
                ended = True
                break
            if watching.done() and not left and stopping is None:  # nothing left to wait for
                break
            waits = [t for t in (streaming, watching, stopping) if t is not None and not t.done()]
            due = [after - idle for after, waiting in ((quiet, left), (linger, closing)) if waiting]
            await asyncio.wait(waits, timeout=min(due) if due else None, return_when=asyncio.FIRST_COMPLETED)
        if not ended:
            await streaming
    finally:
        tasks = [t for t in (streaming, watching, stopping) if t is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if gone is not None:  # the watcher has stopped: a later reader must not wait on it
            gone.set()
    if not streaming.cancelled():
        streaming.result()  # raises what the content raised
    else:
        # Cancelling reaches a generator that was waiting; one paused at ``yield`` is closed here.
        content = response.content
        if hasattr(content, "aclose"):
            await content.aclose()
        elif inspect.isgenerator(content):
            content.close()
        if receive is None or not left:  # the client may well still be there
            await send({"type":"http.response.body","body":b"","more_body":False})
    await response._run_background()

@dataclass(slots=True)
class SSEEvent:
    data: Any
    event: Optional[str] = None
    id: Optional[str] = None
    retry: Optional[int] = None
    comment: Optional[str] = None

_LINE_BREAK = re.compile(r"\r\n|\r|\n")

def _sse_lines(text: str) -> list[str]:
    """Split only where the SSE format ends a line (not at U+2028 and the like)."""
    lines = _LINE_BREAK.split(text)
    if len(lines) > 1 and lines[-1] == "":
        lines.pop()
    return lines

def encode_sse_event(event: Any) -> bytes:
    if isinstance(event, bytes):
        if event.endswith(b"\n\n"):
            return event
        return event + b"\n\n"
    if isinstance(event, str):
        payload = SSEEvent(data=event)
    elif isinstance(event, dict) and "data" in event:
        payload = SSEEvent(
            data=event.get("data"),
            event=event.get("event"),
            id=event.get("id"),
            retry=event.get("retry"),
            comment=event.get("comment"),
        )
    elif isinstance(event, SSEEvent):
        payload = event
    else:
        payload = SSEEvent(data=event)

    lines: list[str] = []
    if payload.comment is not None:
        for line in _sse_lines(str(payload.comment)):
            lines.append(f": {line}")
    if payload.id is not None:
        lines.append(f"id: {_LINE_BREAK.sub(' ', str(payload.id))}")
    if payload.event is not None:
        lines.append(f"event: {_LINE_BREAK.sub(' ', str(payload.event))}")
    if payload.retry is not None:
        lines.append(f"retry: {int(payload.retry)}")
    data = payload.data
    if isinstance(data, (dict, list, int, float, bool)) or data is None or is_pydantic_model_instance(data) or (is_dataclass(data) and not isinstance(data, type)):
        text = dumps_json(data)
    else:
        text = str(data)
    for line in _sse_lines(text):
        lines.append(f"data: {line}")
    return ("\n".join(lines) + "\n\n").encode("utf-8")

class EventSourceResponse(StreamingResponse):
    def __init__(self, events, *, status: int = 200, headers: Optional[Headers] = None, ping_interval: Optional[float] = 15.0, ping_message: str = "ping", background: Optional[Background] = None):
        hdrs = list(headers or [])
        hdrs.append((b"cache-control", b"no-cache"))
        hdrs.append((b"connection", b"keep-alive"))
        hdrs.append((b"x-accel-buffering", b"no"))
        super().__init__(events, status=status, headers=hdrs, media_type="text/event-stream; charset=utf-8", background=background)
        self.ping_interval = ping_interval
        self.ping_message = ping_message

    async def _stream(self, send):
        headers = list(self.headers or [])
        await send({"type":"http.response.start","status":self.status,"headers":headers})
        content = self.content
        if not hasattr(content, "__aiter__"):
            for item in content:
                await send({"type":"http.response.body","body":encode_sse_event(item),"more_body":True})
                await asyncio.sleep(0)
        elif not self.ping_interval or self.ping_interval <= 0:
            async for item in content:
                await send({"type":"http.response.body","body":encode_sse_event(item),"more_body":True})
                await asyncio.sleep(0)
        else:
            await self._stream_with_pings(content, send, float(self.ping_interval))
        await send({"type":"http.response.body","body":b"","more_body":False})

    async def _stream_with_pings(self, content, send, interval: float) -> None:
        # Pings come from a task of their own. Waiting for the next event with a timeout would
        # cancel the generator that is making it, which ends the stream.
        clock = asyncio.get_running_loop().time
        lock = asyncio.Lock()
        last = clock()

        async def put(body: bytes) -> None:
            nonlocal last
            async with lock:
                await send({"type":"http.response.body","body":body,"more_body":True})
                last = clock()

        async def ping() -> None:
            chunk = encode_sse_event(SSEEvent(data=self.ping_message, event="ping"))
            while True:
                idle = clock() - last
                if idle < interval:
                    await asyncio.sleep(interval - idle)
                else:
                    await put(chunk)

        pinging = asyncio.ensure_future(ping())
        try:
            async for item in content:
                await put(encode_sse_event(item))
                self._last_event = clock()
                await asyncio.sleep(0)
        finally:
            pinging.cancel()
            await asyncio.gather(pinging, return_exceptions=True)

class FileResponse(Response):
    def __init__(self, path: str, status: int = 200, headers: Optional[Headers] = None, filename: Optional[str] = None, chunk_size: int = 64 * 1024, background: Optional[Background]=None):
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        self.path = path
        self.chunk_size = chunk_size
        self.filename = filename
        self.range_start: Optional[int] = None
        self.range_end: Optional[int] = None
        self.content_type = mimetypes.guess_type(filename or path)[0] or "application/octet-stream"
        self.file_size = os.path.getsize(path)
        stat = os.stat(path)
        self.last_modified = formatdate(stat.st_mtime, usegmt=True)
        self.etag = f'W/"{self.file_size:x}-{int(stat.st_mtime_ns):x}"'
        hdrs = list(headers or [])
        if filename:
            hdrs.append((b"content-disposition", f'attachment; filename="{filename}"'.encode("latin1", "ignore")))
        super().__init__(status=status, headers=hdrs, body=b"", background=background)

    def _header_map(self):
        out = {}
        for k, v in list(self.headers or []):
            out[k.lower()] = v
        return out

    def _set_base_headers(self):
        hm = self._header_map()
        hm[b"content-type"] = self.content_type.encode("latin1")
        hm[b"accept-ranges"] = b"bytes"
        hm[b"etag"] = self.etag.encode("latin1")
        hm[b"last-modified"] = self.last_modified.encode("latin1")
        if self.range_start is None:
            hm[b"content-length"] = str(self.file_size).encode("ascii")
            hm.pop(b"content-range", None)
        else:
            range_end = self.range_end if self.range_end is not None else (self.file_size - 1)
            length = range_end - self.range_start + 1
            hm[b"content-length"] = str(length).encode("ascii")
            hm[b"content-range"] = f"bytes {self.range_start}-{range_end}/{self.file_size}".encode("ascii")
        self.headers = [(k, v) for k, v in hm.items()]

    def _parse_range(self, value: str):
        if not value.startswith("bytes="):
            return None
        part = value[len("bytes="):].strip()
        if "," in part:
            return None
        if "-" not in part:
            return None
        a, b = part.split("-", 1)
        a = a.strip()
        b = b.strip()
        if not a and not b:
            return None
        if a:
            try:
                start = int(a)
            except ValueError:
                return None
            if b:
                try:
                    end = int(b)
                except ValueError:
                    return None
            else:
                end = self.file_size - 1
        else:
            try:
                suffix = int(b)
            except ValueError:
                return None
            if suffix <= 0:
                return None
            if suffix >= self.file_size:
                start = 0
            else:
                start = self.file_size - suffix
            end = self.file_size - 1
        if start < 0 or end < start or start >= self.file_size:
            return None
        end = min(end, self.file_size - 1)
        return start, end

    def prepare_for_request(self, headers: dict[str, str], method: str = "GET"):
        self.range_start = None
        self.range_end = None
        inm = headers.get("if-none-match")
        if inm:
            tags = [x.strip() for x in inm.split(",")]
            if "*" in tags or self.etag in tags:
                self.status = 304
                self.body = b""
                self._set_base_headers()
                hm = self._header_map()
                hm.pop(b"content-length", None)
                hm.pop(b"content-range", None)
                self.headers = [(k, v) for k, v in hm.items()]
                return
        if method.upper() == "GET":
            rng = headers.get("range")
            if rng:
                parsed = self._parse_range(rng)
                if parsed is None:
                    self.status = 416
                    hm = self._header_map()
                    hm[b"content-range"] = f"bytes */{self.file_size}".encode("ascii")
                    hm[b"content-length"] = b"0"
                    hm[b"content-type"] = self.content_type.encode("latin1")
                    hm[b"accept-ranges"] = b"bytes"
                    hm[b"etag"] = self.etag.encode("latin1")
                    hm[b"last-modified"] = self.last_modified.encode("latin1")
                    self.headers = [(k, v) for k, v in hm.items()]
                    self.body = b""
                    return
                self.status = 206
                self.range_start, self.range_end = parsed
        self._set_base_headers()

    async def send(self, send):
        self._set_base_headers() if self.headers is None else None
        headers = list(self.headers or [])
        await send({"type":"http.response.start","status":self.status,"headers":headers})
        if self.status in (304, 416):
            await send({"type":"http.response.body","body":b""})
            await self._run_background()
            return
        start: int = self.range_start if self.range_start is not None else 0
        end: int = self.range_end if self.range_end is not None else (self.file_size - 1)
        with open(self.path, "rb") as f:
            f.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                chunk = f.read(min(self.chunk_size, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                await send({"type":"http.response.body","body":chunk,"more_body":remaining > 0})
        if end < start:
            await send({"type":"http.response.body","body":b""})
        await self._run_background()

class BackgroundTasks:
    """Work to run after the response is sent. Declare a parameter with this type to get one."""

    def __init__(self):
        self.tasks: list[BackgroundTask] = []

    def add_task(self, fn: Callable[..., Any], *args, **kwargs) -> None:
        self.tasks.append(BackgroundTask(fn, *args, **kwargs))

    async def __call__(self) -> None:
        for task in self.tasks:
            await call_callable(task.fn, *task.args, **task.kwargs)

class BackgroundTask:
    def __init__(self, fn: Callable[..., Any], *args, **kwargs):
        self.fn = fn
        self.args = args
        self.kwargs = kwargs
    def __call__(self):
        return self.fn(*self.args, **self.kwargs)
