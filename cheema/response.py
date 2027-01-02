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
from collections import deque
from contextvars import ContextVar
from dataclasses import asdict, dataclass, is_dataclass
from datetime import date, datetime, time, timezone
from decimal import Decimal
from email.utils import format_datetime, formatdate
from enum import Enum
from http.cookies import SimpleCookie
from time import time as time_module
from typing import Any, Callable, Iterable, Mapping, Optional, Tuple, Union
from urllib.parse import quote
from uuid import UUID

from .models import _ValidatedModel
from .pydantic_compat import dump_pydantic_model, is_pydantic_model_instance
from .utils import call_callable

# What ``headers=`` takes: ``{"x-total": "3"}`` or a list of pairs, as text or bytes.
Headers = Union[Mapping[Any, Any], Iterable[Tuple[Any, Any]]]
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

def utf8(text: str) -> bytes:
    """The bytes of a reply. JSON input can hold half of a surrogate pair (``"\\ud800"``), which
    UTF-8 has no bytes for; it goes out as that same escape, so JSON keeps its value."""
    return text.encode("utf-8", "backslashreplace")

def _app_encoders(encoders: Optional[dict[type, Encoder]]) -> Optional[dict[type, Encoder]]:
    """The encoders given, or else those of the app that is answering."""
    return APP_ENCODERS.get() if encoders is None else encoders

_BAD_NAME = re.compile(rb"[\x00-\x20\x7f()<>@,;:\[\]={}\\\"]")
_BAD_VALUE = re.compile(rb"[\r\n\x00]")

def _header_name(name: Any) -> bytes:
    raw = name.lower().encode("latin-1") if isinstance(name, str) else bytes(name)
    if not raw or _BAD_NAME.search(raw):
        raise ValueError(f"{name!r} is not a header name")
    return raw

def _header_value(value: Any) -> bytes:
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
    elif value is None:
        raise TypeError("a header value can't be None")
    else:  # a number too: ``bytes(3)`` would be three NUL bytes
        raw = str(value).encode("latin-1")
    if _BAD_VALUE.search(raw):  # no server sends these: the reply would be lost
        raise ValueError(f"a header value can't hold a line break or NUL: {value!r}")
    return raw

def header_pairs(headers: Optional[Headers]) -> list[tuple[bytes, bytes]]:
    """``headers=`` as the list of byte pairs a server takes. Pairs of bytes are kept as they are."""
    if not headers:
        return []
    pairs: Any = headers.items() if headers.__class__ is not list and isinstance(headers, Mapping) else headers
    return [
        (name, value) if name.__class__ is bytes and value.__class__ is bytes else (_header_name(name), _header_value(value))
        for name, value in pairs
    ]

def typed_headers(headers: Optional[Headers], content_type: bytes) -> list[tuple[bytes, bytes]]:
    """``headers=`` with this ``Content-Type``, unless the caller gave one."""
    if not headers:
        return [(b"content-type", content_type)]
    pairs = header_pairs(headers)
    if not any(name.lower() == b"content-type" for name, _ in pairs):
        pairs.append((b"content-type", content_type))
    return pairs

def content_disposition(filename: str) -> bytes:
    """The ``Content-Disposition`` value that makes a browser save the reply under ``filename``."""
    name = re.sub(r"[\x00-\x1f\x7f]", "", str(filename))
    quoted = name.replace("\\", "\\\\").replace('"', '\\"')
    value = f'attachment; filename="{quoted}"'.encode("latin-1", "ignore")
    if not name.isascii():  # the form above can't hold every letter; browsers prefer this one
        value += b"; filename*=UTF-8''" + quote(name.encode("utf-8", "replace"), safe="").encode("ascii")
    return value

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
        return _header_value(value)

    def append(self, pair: Any) -> None:
        super().append(header_pairs([pair])[0])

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
            # Without a time zone it is UTC, as the header is.
            expires = expires.replace(tzinfo=timezone.utc) if expires.tzinfo is None else expires.astimezone(timezone.utc)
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
    return _header_value(morsel.OutputString())


class Response:
    status: int = 200
    headers: Optional[Headers] = None
    body: Body = b""
    background: Optional[Background] = None

    def __init__(self, status: int = 200, headers: Optional[Headers] = None, body: Body = b"", background: Optional[Background] = None):
        self.status = status
        # A copy, so that a cookie set on this reply doesn't end up in a list shared by others.
        self.headers = headers if headers is None or isinstance(headers, MutableHeaders) else header_pairs(headers)
        self.body = body
        self.background = background

    @property
    def status_code(self) -> int:
        """Alias of ``status``, the name Starlette-based apps use."""
        return self.status

    @status_code.setter
    def status_code(self, value: int) -> None:
        self.status = int(value)

    def _header_list(self) -> list:
        if not isinstance(self.headers, list):
            self.headers = header_pairs(self.headers)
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
        super().__init__(status=status, body=utf8(text), background=background)
        self.headers = typed_headers(headers, b"text/plain; charset=utf-8")

class HTMLResponse(Response):
    def __init__(self, html: str, status: int=200, headers: Optional[Headers]=None, background: Optional[Background]=None):
        super().__init__(status=status, body=utf8(html), background=background)
        self.headers = typed_headers(headers, b"text/html; charset=utf-8")

class JSONResponse(Response):
    def __init__(self, data: Any, status: int=200, headers: Optional[Headers]=None, dumps=None, encoders: Optional[dict[type, Encoder]] = None, background: Optional[Background]=None):
        payload = utf8(dumps(data) if dumps else dumps_json(data, encoders=_app_encoders(encoders)))
        super().__init__(status=status, body=payload, background=background)
        self.headers = typed_headers(headers, b"application/json; charset=utf-8")

# Every printable ASCII character: a URL that works as it is stays as it is, ``%20`` included.
_URL_SAFE = "".join(map(chr, range(0x21, 0x7F)))

class RedirectResponse(Response):
    def __init__(self, url: str, status: int = 307, headers: Optional[Headers] = None, background: Optional[Background] = None):
        hdrs = header_pairs(headers)
        hdrs.append((b"location", quote(str(url), safe=_URL_SAFE, errors="surrogatepass").encode("ascii")))
        hdrs.append((b"content-length", b"0"))
        super().__init__(status=status, body=b"", background=background)
        self.headers = hdrs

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
    out = header_pairs(headers)
    if cache_control:
        out.append((b"cache-control", _header_value(cache_control)))
    if etag:
        out.append((b"etag", _header_value(etag)))
    if last_modified:
        out.append((b"last-modified", _header_value(last_modified)))
    return out

def negotiate_content_type(accept_header: str, available: list[str], default: Optional[str] = None) -> Optional[str]:
    if not available:
        return None
    if not accept_header.strip():
        return default or available[0]
    ranges: list[tuple[str, float]] = []
    for item in accept_header.split(","):
        media, *params = [x.strip().lower() for x in item.split(";")]
        if not media:
            continue
        q = 1.0
        for param in params:
            name, _, value = param.partition("=")
            if name.strip() == "q":
                try:
                    q = float(value)
                except ValueError:
                    q = 0.0
        ranges.append((media, q if q > 0 else 0.0))
    best: Optional[tuple[float, int, int]] = None
    chosen = default
    for position, actual in enumerate(available):
        base = actual.split(";", 1)[0].strip().lower()
        # The most specific range that matches says how much this type is wanted, 0 being not at all.
        for wanted in ({actual.lower(), base}, {base.split("/", 1)[0] + "/*"}, {"*/*"}):
            matched = [(q, -i) for i, (media, q) in enumerate(ranges) if media in wanted]
            if matched:
                break
        if not matched or not max(matched)[0]:
            continue
        preferred = actual == default if "*/*" in wanted else any(actual.lower() == media for media, _ in ranges)
        rank = (*max(matched), 1 if preferred else -position)
        if best is None or rank > best:
            best = rank
            # ``*/*`` leaves the choice to the server.
            chosen = default if "*/*" in wanted and default and default not in available else actual
    return chosen

class NegotiatedResponse(Response):
    def __init__(self, accept_header: str, variants: dict[str, Any], *, status: int = 200, headers: Optional[Headers] = None, default_media_type: Optional[str] = None, background: Optional[Background] = None):
        chosen = negotiate_content_type(accept_header, list(variants.keys()), default=default_media_type)
        if chosen is None:
            super().__init__(status=406, headers=[(b"content-length", b"0")], body=b"", background=background)
            return
        value = variants[chosen]
        if isinstance(value, bytes):
            body = value
        else:
            body = utf8(value if isinstance(value, str) else dumps_json(value, encoders=APP_ENCODERS.get()))
        # The type that was negotiated is the one sent, whatever ``headers`` says.
        hdrs = [pair for pair in header_pairs(headers) if pair[0].lower() != b"content-type"]
        hdrs.append((b"content-type", chosen.encode("latin1")))
        super().__init__(status=status, body=body, background=background)
        self.headers = hdrs

def _chunk(chunk: Any) -> bytes:
    if isinstance(chunk, str):
        return utf8(chunk)
    if isinstance(chunk, int):  # ``bytes(3)`` would be three NUL bytes
        return str(chunk).encode("ascii")
    return bytes(chunk)

class StreamingResponse(Response):
    #: Stop the content when the client leaves. ``None`` does what the app says
    #: (``Cheema(stop_streams_on_disconnect=...)``).
    stop_on_disconnect: Optional[bool] = None
    _last_event: float = 0.0  # when an event stream's content last gave an event, on the loop's clock
    _pace: Optional[Callable[[], Any]] = None  # waited on after each chunk, once the client has left

    def __init__(self, content, status: int = 200, headers: Optional[Headers] = None, media_type: str = "application/octet-stream", background: Optional[Background]=None):
        super().__init__(status=status, body=b"", background=background)
        self.headers = typed_headers(headers, media_type.encode("latin1"))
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
                await send({"type":"http.response.body","body":_chunk(chunk),"more_body":True})
                await (asyncio.sleep(0) if self._pace is None else self._pace())
        else:
            for chunk in content:
                await send({"type":"http.response.body","body":_chunk(chunk),"more_body":True})
                await (asyncio.sleep(0) if self._pace is None else self._pace())
        await send({"type":"http.response.body","body":b"","more_body":False})

class ClientWatch:
    """Reads what the server has from the client while a stream goes out, to see when the client leaves.

    What it reads of a body that nothing has read yet is kept for the content, which may still want
    it: up to ``limit`` bytes, after which a reader gets 413 in any case."""

    __slots__ = ("left", "waited", "_request", "_waiting", "_receive", "_limit", "_kept", "_events", "_news", "_task")

    def __init__(self, request: Any, receive: Callable[[], Any], limit: int):
        self.left = False
        self.waited = False  # whether the client was still there when we looked, and left later
        self._request = request
        self._waiting = 0
        self._receive = receive
        self._limit = limit
        self._kept = 0
        self._events: deque[dict[str, Any]] = deque()
        self._news = asyncio.Event()
        self._task: Optional["asyncio.Task[None]"] = None

    def start(self) -> "asyncio.Task[None]":
        """A task that ends when the client has left."""
        self._task = asyncio.ensure_future(self._run())
        return self._task

    async def _run(self) -> None:
        try:
            await self._read()
        finally:
            self._news.set()  # a reader must not wait for a watch that has ended, or that failed

    def _still_there(self) -> None:
        self.waited = True

    async def _read(self) -> None:
        request = self._request
        while request.scope.get("cheema.reading"):  # the message that someone waits for already is theirs
            await asyncio.sleep(0.05)
        keep = request._body is None and request._form_multi is None
        untouched = "cheema.reading" not in request.scope and not self._waiting
        whole = False
        while True:
            self.waited = False
            waiting = asyncio.get_running_loop().call_soon(self._still_there)
            try:
                event = await self._receive()
            finally:
                waiting.cancel()
            if event.get("type") == "http.disconnect":
                self.left = True
                return
            again = whole
            if event.get("type") == "http.request" and not whole:
                whole = not event.get("more_body", False)
                size = len(event.get("body") or b"")
                if untouched and keep and whole and not size and not self._waiting and not self._events:
                    request._body = b""  # there is no body, and content that waits for the disconnect gets that first
                elif keep and self._kept <= self._limit:
                    self._kept += size
                    self._events.append(event)
                    self._news.set()
            # After the body a server only has the disconnect left to report: don't spin if it doesn't wait.
            await asyncio.sleep(0.1 if again else 0)

    async def receive(self) -> dict[str, Any]:
        """The next message for the content: body it hasn't read yet, and then the disconnect."""
        while not self._events:
            if self.left or self._task is None or self._task.done():
                failed = None if self._task is None or not self._task.done() or self._task.cancelled() else self._task.exception()
                if failed is not None:  # such as from a middleware that limits the body: it is for who reads
                    raise failed
                return {"type": "http.disconnect"}
            self._news.clear()
            self._waiting += 1
            try:
                await self._news.wait()
            finally:
                self._waiting -= 1
        return self._events.popleft()

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._news.set()  # also if it was cancelled before it began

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

async def close_content(content: Any) -> None:
    """Run what a stopped stream's content has in ``finally``. Cancelling reaches a generator that
    was waiting; one paused at ``yield`` has to be closed."""
    if hasattr(content, "aclose"):
        await content.aclose()
    elif inspect.isgenerator(content):
        content.close()

async def stream_until_disconnect(
    response: StreamingResponse, send, watch: ClientWatch, *, quiet: float = 0.0, linger: float = 0.0,
    abandoned: Optional[Callable[[Callable[[], None]], None]] = None,
) -> None:
    """Send ``response``, and stop its content if the client leaves first. The background task
    runs either way.

    With ``quiet``, for an event stream, the content is stopped only once the client has left *and*
    no event has come for that many seconds; ``abandoned`` is then called as the client leaves, with
    a function that stops the content all the same. With ``linger``, an event stream that has been
    quiet that long is also ended, whole, once the server is told to stop, so that it doesn't hold
    the server open."""
    loop = asyncio.get_running_loop()
    clock = loop.time
    response._last_event = clock()
    stop = _server_stop_event() if linger else None
    sent = False

    async def last_seen(message):
        nonlocal sent
        if message.get("type") == "http.response.body" and not message.get("more_body"):
            sent = True  # from here on a server says "disconnect" though nobody has left
        await send(message)

    streaming = asyncio.ensure_future(response._stream(last_seen))
    watching = watch.start()
    stopping = asyncio.ensure_future(stop.wait()) if stop is not None else None
    cut: "asyncio.Future[None]" = loop.create_future()
    told = ended = False
    try:
        while not streaming.done() and not sent:
            left = watch.left
            if left and quiet and not told and abandoned is not None:
                told = True
                abandoned(lambda: None if cut.done() else cut.set_result(None))
            closing = stopping is not None and stopping.done()
            idle = clock() - response._last_event
            if (left and idle >= quiet) or (closing and idle >= linger) or cut.done():
                ended = True
                break
            if watching.done() and not left and stopping is None:  # nothing left to wait for
                break
            waits: list[Any] = [t for t in (streaming, watching, stopping, cut if told else None) if t is not None and not t.done()]
            due = [after - idle for after, waiting in ((quiet, left), (linger, closing)) if waiting]
            await asyncio.wait(waits, timeout=min(due) if due else None, return_when=asyncio.FIRST_COMPLETED)
        if not ended:
            await streaming
    finally:
        tasks = [t for t in (streaming, stopping) if t is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await watch.stop()
    if not streaming.cancelled():
        streaming.result()  # raises what the content raised
    else:
        await close_content(response.content)
        if not watch.left:  # the client may well still be there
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
_LAST_BREAK = re.compile(r"(?:\r\n|\r|\n)\Z")

def _sse_lines(text: str) -> list[str]:
    """Split only where the SSE format ends a line (not at U+2028 and the like)."""
    return _LINE_BREAK.split(text)

def encode_sse_event(event: Any, *, encoders: Optional[dict[type, Encoder]] = None) -> bytes:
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
        for line in _sse_lines(_LAST_BREAK.sub("", str(payload.comment))):
            lines.append(f": {line}")
    if payload.id is not None:
        lines.append(f"id: {_LINE_BREAK.sub(' ', str(payload.id))}")
    if payload.event is not None:
        lines.append(f"event: {_LINE_BREAK.sub(' ', str(payload.event))}")
    if payload.retry is not None:
        lines.append(f"retry: {int(payload.retry)}")
    data = payload.data
    if isinstance(data, (dict, list, int, float, bool)) or data is None or is_pydantic_model_instance(data) or (is_dataclass(data) and not isinstance(data, type)):
        text = dumps_json(data, encoders=_app_encoders(encoders))
    else:
        text = str(data)
    # Text that ends in a line break gives an empty last line: that is how the client gets the break.
    for line in _sse_lines(text):
        lines.append(f"data: {line}")
    return utf8("\n".join(lines) + "\n\n")

class EventSourceResponse(StreamingResponse):
    _encoders: Optional[dict[type, Encoder]] = None

    def __init__(self, events, *, status: int = 200, headers: Optional[Headers] = None, ping_interval: Optional[float] = 15.0, ping_message: str = "ping", background: Optional[Background] = None):
        hdrs = header_pairs(headers)
        hdrs.append((b"cache-control", b"no-cache"))
        hdrs.append((b"connection", b"keep-alive"))
        hdrs.append((b"x-accel-buffering", b"no"))
        super().__init__(events, status=status, headers=hdrs, media_type="text/event-stream; charset=utf-8", background=background)
        self.ping_interval = ping_interval
        self.ping_message = ping_message
        self._encoders = APP_ENCODERS.get()  # read here: the events may be sent from another context

    async def _stream(self, send):
        headers = list(self.headers or [])
        await send({"type":"http.response.start","status":self.status,"headers":headers})
        content = self.content
        if not hasattr(content, "__aiter__"):
            for item in content:
                await send({"type":"http.response.body","body":encode_sse_event(item, encoders=self._encoders),"more_body":True})
                await (asyncio.sleep(0) if self._pace is None else self._pace())
        elif not self.ping_interval or self.ping_interval <= 0:
            async for item in content:
                await send({"type":"http.response.body","body":encode_sse_event(item, encoders=self._encoders),"more_body":True})
                await (asyncio.sleep(0) if self._pace is None else self._pace())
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
                await put(encode_sse_event(item, encoders=self._encoders))
                self._last_event = clock()
                await (asyncio.sleep(0) if self._pace is None else self._pace())
        finally:
            pinging.cancel()
            await asyncio.gather(pinging, return_exceptions=True)

_FILE_HEADERS = frozenset({b"content-type", b"accept-ranges", b"etag", b"last-modified", b"content-length", b"content-range"})

class FileResponse(Response):
    def __init__(self, path: str, status: int = 200, headers: Optional[Headers] = None, filename: Optional[str] = None, chunk_size: int = 64 * 1024, background: Optional[Background]=None):
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        self.path = path
        self.chunk_size = chunk_size
        self.filename = filename
        self.range_start: Optional[int] = None
        self.range_end: Optional[int] = None
        hdrs = header_pairs(headers)
        given = [value for name, value in hdrs if name.lower() == b"content-type"]
        guessed = mimetypes.guess_type(filename or path)[0] or "application/octet-stream"
        self.content_type = given[-1].decode("latin-1") if given else guessed
        self.file_size = os.path.getsize(path)
        stat = os.stat(path)
        self.last_modified = formatdate(stat.st_mtime, usegmt=True)
        self.etag = f'W/"{self.file_size:x}-{int(stat.st_mtime_ns):x}"'
        if filename:
            hdrs = [pair for pair in hdrs if pair[0].lower() != b"content-disposition"]
            hdrs.append((b"content-disposition", content_disposition(filename)))
        super().__init__(status=status, body=b"", background=background)
        self.headers = hdrs
        self._prepared = False
        self._head = False
        self._own_status: Optional[int] = None  # the 206, 304 or 416 given for a request
        self._status_before = self.status

    def _replace_headers(self, own: dict[bytes, str]) -> None:
        """Set the headers that describe the file; the others stay, repeated ones such as cookies too."""
        kept = [(name.lower(), value) for name, value in self.headers or [] if name.lower() not in _FILE_HEADERS]
        self.headers = [*kept, *((name, value.encode("latin-1")) for name, value in own.items())]

    def _file_headers(self) -> dict[bytes, str]:
        return {
            b"content-type": self.content_type, b"accept-ranges": "bytes", b"etag": self.etag, b"last-modified": self.last_modified,
        }

    def _set_base_headers(self):
        own = self._file_headers()
        if self.range_start is None:
            own[b"content-length"] = str(self.file_size)
        else:
            range_end = self.range_end if self.range_end is not None else (self.file_size - 1)
            own[b"content-length"] = str(range_end - self.range_start + 1)
            own[b"content-range"] = f"bytes {self.range_start}-{range_end}/{self.file_size}"
        self._replace_headers(own)

    def _parse_range(self, value: str):
        part = value.partition("=")[2].strip()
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

    def _wants_range(self, headers: Mapping[str, str]) -> bool:
        """Whether to answer ``Range`` at all. Without it the whole file is sent."""
        unit, _, ranges = headers.get("range", "").partition("=")
        if unit.strip().lower() != "bytes" or "," in ranges:  # another unit, or several parts at once
            return False
        # The client has the start of a file and wants the rest, but only if it is still that file.
        unchanged = headers.get("if-range")
        return not unchanged or unchanged.strip() in (self.etag, self.last_modified)

    def prepare_for_request(self, headers: dict[str, str], method: str = "GET"):
        if self._own_status is not None and self.status == self._own_status:
            self.status = self._status_before  # the same object answered another request before
        self._status_before = self.status
        self._own_status = None
        self._prepared = True
        self._head = method.upper() == "HEAD"
        self.range_start = None
        self.range_end = None
        inm = headers.get("if-none-match")
        if inm:
            tags = [x.strip() for x in inm.split(",")]
            if "*" in tags or self.etag in tags:
                self.status = self._own_status = 304
                self._replace_headers(self._file_headers())
                return
        if method.upper() == "GET" and self._wants_range(headers):
            parsed = self._parse_range(headers["range"])
            if parsed is None:
                self.status = self._own_status = 416
                self._replace_headers({**self._file_headers(), b"content-range": f"bytes */{self.file_size}", b"content-length": "0"})
                return
            self.status = self._own_status = 206
            self.range_start, self.range_end = parsed
        self._set_base_headers()

    async def send(self, send):
        if not self._prepared:  # sent without going through a route, from a middleware for one
            self._set_base_headers()
        start: int = self.range_start if self.range_start is not None else 0
        end: int = self.range_end if self.range_end is not None else (self.file_size - 1)
        whole = self.status not in (304, 416) and not self._head
        await send({"type":"http.response.start","status":self.status,"headers":list(self.headers or [])})
        if not whole or end < start:
            await send({"type":"http.response.body","body":b""})
            await self._run_background()
            return
        with open(self.path, "rb") as f:
            f.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                chunk = f.read(min(self.chunk_size, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                await send({"type":"http.response.body","body":chunk,"more_body":remaining > 0})
                # A server takes what is sent to a client that has left without pausing: let others in.
                await asyncio.sleep(0)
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
