from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import inspect
import ipaddress
import json
import math
import re
import secrets
import time
import zlib
from typing import Any, Awaitable, Callable, Iterable, Optional
from urllib.parse import quote, unquote

from .annotations import signature
from .cache import MemoryCache
from .logs import log_event
from .problem import raw_error_body
from .request import session_as_text, session_state, share_session
from .security import api_key_headers

HTTPMiddleware = Callable[..., Awaitable[Any]]
ASGIApp = Callable[[dict, Callable, Callable], Awaitable[Any]]


def _headers_to_map(scope_headers: list[tuple[bytes, bytes]] | None) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for k, v in scope_headers or []:
        kk = k.decode("latin1").lower()
        out.setdefault(kk, []).append(v.decode("latin1"))
    return out


def _match_host(pattern: str, host: str) -> bool:
    p = pattern.lower()
    h = host.lower()
    if p == "*":
        return True
    if p.startswith("*."):
        return h.endswith(p[1:])
    return h == p


def _upsert_header(headers: list[tuple[bytes, bytes]], key: bytes, value: bytes):
    target = key.lower()
    headers[:] = [(k, v) for k, v in headers if k.lower() != target]
    headers.append((key, value))


def _append_vary(headers: list[tuple[bytes, bytes]], value: str):
    existing_values = []
    for k, v in headers:
        if k.lower() == b"vary":
            existing_values.extend([x.strip() for x in v.decode("latin1").split(",") if x.strip()])
    merged = {x.lower(): x for x in existing_values}
    if value.lower() not in merged:
        existing_values.append(value)
    if existing_values:
        _upsert_header(headers, b"vary", ", ".join(existing_values).encode("latin1"))


async def _call_maybe_await(fn, *args, **kwargs):
    out = fn(*args, **kwargs)
    if inspect.isawaitable(out):
        return await out
    return out


_HOST_HEADER = re.compile(r"^(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\.?|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?$")
# A name or an address, with an optional port, and nothing that could make it another host in a URL.
_HOST_NAME = re.compile(r"([A-Za-z0-9._-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]*)?")


def _host_patterns(hosts: Iterable[str]) -> list[str]:
    """Lower case, and an IPv6 address in the brackets that a ``Host`` header has around it."""
    lowered = [h.lower() for h in hosts]
    return [f"[{h}]" if h.count(":") > 1 and not h.startswith("[") else h for h in lowered]


# What a path may hold unquoted in a URL.
_PATH_SAFE = "/:@!$&'()*+,;=-._~"


def _full_path(scope: dict) -> str:
    """The quoted path of the URL that was asked for, with the ``root_path`` in front."""
    root, path = scope.get("root_path") or "", scope.get("path", "")
    raw = scope.get("raw_path")
    if raw:
        # As it was sent, when it is for this path: a middleware may have changed ``path`` alone.
        sent = unquote(raw.decode("latin1"), errors="replace")
        if sent == root + path or (sent == path and (path + "/").startswith(root + "/")):
            return quote(raw, safe=_PATH_SAFE + "%")
    # Some servers put the root path in front of ``path`` themselves.
    if root and not (path + "/").startswith(root.rstrip("/") + "/"):
        path = root + path
    return quote(path, safe=_PATH_SAFE, errors="replace")


class HTTPSRedirectMiddleware:
    """Send plain HTTP requests to the same URL on HTTPS.

    ``allowed_hosts`` lists the hosts it may redirect to (``"example.com"``,
    ``"*.example.com"``). A request for any other host gets a 400, so a forged ``Host``
    header can't turn the redirect into a link to another site. Without it, any well
    formed host is used as sent; a ``Host`` header that isn't a plain host name or IP
    address, with an optional port, gets a 400 either way.
    """

    def __init__(self, *, redirect_status_code: int = 307, allowed_hosts: Optional[list[str]] = None):
        self.redirect_status_code = int(redirect_status_code)
        self.allowed_hosts = None if allowed_hosts is None else _host_patterns(allowed_hosts)

    def _host_ok(self, host: str) -> bool:
        if not host or not _HOST_HEADER.match(host):
            return False
        if self.allowed_hosts is None:
            return True
        name = host.rsplit("]", 1)[0] + "]" if host.startswith("[") else host.split(":", 1)[0]
        return any(_match_host(pattern, name.lower()) for pattern in self.allowed_hosts)

    def __call__(self, app: ASGIApp):
        async def wrapped(scope, receive, send):
            scope_type = scope.get("type")
            if scope_type not in ("http", "websocket"):
                await app(scope, receive, send)
                return

            scheme = (scope.get("scheme") or ("ws" if scope_type == "websocket" else "http")).lower()
            secure = scheme in ("https", "wss")
            if secure:
                await app(scope, receive, send)
                return

            headers = _headers_to_map(scope.get("headers"))
            host = (headers.get("host") or [""])[-1]
            if scope_type == "websocket":
                await send({"type": "websocket.close", "code": 1008, "reason": "HTTPS required"})
                return
            if not self._host_ok(host):
                content_type, error_body = raw_error_body(scope, 400, "Invalid Host header")
                await send({"type": "http.response.start", "status": 400, "headers": [(b"content-type", content_type)]})
                await send({"type": "http.response.body", "body": error_body})
                return
            qs = scope.get("query_string", b"")
            location = f"https://{host}{_full_path(scope)}"
            if qs:
                location += "?" + qs.decode("latin1")
            await send(
                {
                    "type": "http.response.start",
                    "status": self.redirect_status_code,
                    "headers": [(b"location", location.encode("latin1")), (b"content-length", b"0")],
                }
            )
            await send({"type": "http.response.body", "body": b""})

        return wrapped


def _hop_address(hop: str) -> str:
    """The bare address in one ``X-Forwarded-For`` entry: no port, no brackets, IPv4 as IPv4."""
    if ":" not in hop:
        return hop
    if hop.startswith("["):
        host = hop[1:].split("]", 1)[0]
    else:
        host = hop.split(":", 1)[0] if hop.count(":") == 1 else hop
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return hop  # "unknown" or some other name: as it was sent
    return str(getattr(ip, "ipv4_mapped", None) or ip)


class ProxyHeadersMiddleware:
    def __init__(
        self,
        *,
        trusted_hosts: Optional[list[str]] = None,
        trusted_cidrs: Optional[list[str]] = None,
        forwarded_proto_header: str = "x-forwarded-proto",
        forwarded_for_header: str = "x-forwarded-for",
        forwarded_host_header: str = "x-forwarded-host",
    ):
        self.trusted_hosts = set((trusted_hosts or ["127.0.0.1", "::1"]))
        self.trusted_hosts |= {_hop_address(h) for h in self.trusted_hosts}
        self.trusted_cidrs = [ipaddress.ip_network(c) for c in (trusted_cidrs or ["127.0.0.0/8", "::1/128"])]
        self.forwarded_proto_header = forwarded_proto_header.lower()
        self.forwarded_for_header = forwarded_for_header.lower()
        self.forwarded_host_header = forwarded_host_header.lower()

    def _is_trusted(self, client_ip: str) -> bool:
        # A server that listens on IPv6 for both sees 10.0.0.1 as ::ffff:10.0.0.1. Either form may be listed.
        address = _hop_address(client_ip)
        if client_ip in self.trusted_hosts or address in self.trusted_hosts:
            return True
        try:
            ips = [ipaddress.ip_address(a) for a in {client_ip, address}]
        except ValueError:
            return False
        return any(ip in net for net in self.trusted_cidrs for ip in ips)

    def __call__(self, app: ASGIApp):
        async def wrapped(scope, receive, send):
            if scope.get("type") not in ("http", "websocket"):
                await app(scope, receive, send)
                return
            client = scope.get("client")
            client_ip = client[0] if isinstance(client, (tuple, list)) and client else ""
            if not client_ip or not self._is_trusted(client_ip):
                await app(scope, receive, send)
                return
            headers = _headers_to_map(scope.get("headers"))
            child_scope = dict(scope)
            child_headers = list(scope.get("headers", []))

            proto = (headers.get(self.forwarded_proto_header) or [""])[-1].split(",")[-1].strip().lower()
            if proto:
                child_scope["scheme"] = proto
            host = (headers.get(self.forwarded_host_header) or [""])[-1].split(",")[-1].strip()
            if host:
                _upsert_header(child_headers, b"host", host.encode("latin1"))
                child_scope["headers"] = child_headers
            xff = ",".join(headers.get(self.forwarded_for_header) or [])  # a proxy may add a line of its own
            if xff:
                # Each proxy appends the address it saw, so only the right end is trustworthy:
                # walk from the right past our own proxies. The left end is whatever the client sent.
                hops = [_hop_address(h.strip()) for h in xff.split(",") if h.strip()]
                chosen = ""
                for hop in reversed(hops):
                    chosen = hop
                    if not self._is_trusted(hop):
                        break
                if chosen:
                    port = child_scope.get("client", ("", 0))[1] if child_scope.get("client") else 0
                    child_scope["client"] = (chosen, port)
            await app(child_scope, receive, send)

        return wrapped


class CORSMiddleware:
    def __init__(
        self,
        allow_origins: Optional[list[str]] = None,
        allow_methods: Optional[list[str]] = None,
        allow_headers: Optional[list[str]] = None,
        expose_headers: Optional[list[str]] = None,
        allow_credentials: bool = False,
        max_age: int = 600,
        allow_origin_regex: Optional[str] = None,
    ):
        if allow_origins is None:
            # Any origin only when nothing narrower was given: an empty list plus a regex
            # means "only what the regex matches".
            allow_origins = [] if allow_origin_regex else ["*"]
        self.allow_origins = list(allow_origins)
        if allow_credentials and "*" in self.allow_origins:
            # Reflecting every Origin with credentials lets any website read a signed-in
            # user's responses. List the origins (or use allow_origin_regex) instead.
            raise ValueError("allow_credentials=True needs explicit allow_origins or allow_origin_regex, not '*'")
        methods = [m.upper() for m in (allow_methods or ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])]
        self.allow_methods_any = "*" in methods
        self.allow_methods = methods
        headers = [h.lower() for h in (allow_headers or ["*"])]
        self.allow_headers_any = "*" in headers
        self.allow_headers = headers
        self.expose_headers = expose_headers or []
        self.allow_credentials = allow_credentials
        self.max_age = int(max_age)
        self.allow_origin_regex = re.compile(allow_origin_regex) if allow_origin_regex else None

    def _origin_allowed(self, origin: str) -> bool:
        if "*" in self.allow_origins:
            return True
        if origin in self.allow_origins:
            return True
        if self.allow_origin_regex and self.allow_origin_regex.fullmatch(origin):
            return True
        return False

    def _method_allowed(self, method: str) -> bool:
        return self.allow_methods_any or method in self.allow_methods

    def _allow_origin_value(self, origin: str) -> str:
        if "*" in self.allow_origins and not self.allow_credentials and self.allow_origin_regex is None:
            return "*"
        return origin

    def __call__(self, app: ASGIApp):
        async def wrapped(scope, receive, send):
            if scope.get("type") != "http":
                await app(scope, receive, send)
                return

            headers = _headers_to_map(scope.get("headers"))
            origin = (headers.get("origin") or [""])[-1]
            method = scope.get("method", "").upper()
            req_method = (headers.get("access-control-request-method") or [""])[-1].upper()
            req_headers = (headers.get("access-control-request-headers") or [""])[-1]
            is_preflight = method == "OPTIONS" and bool(origin) and bool(req_method)

            any_origin = self._allow_origin_value("") == "*"

            def cors_headers() -> list[tuple[bytes, bytes]]:
                # A cache may keep this reply and give it to a page of another origin, so it says
                # that it depends on the origin, or allows any, whatever this request came with.
                out: list[tuple[bytes, bytes]] = [] if any_origin else [(b"vary", b"Origin")]
                if not any_origin and not (origin and self._origin_allowed(origin)):
                    return out
                out.append((b"access-control-allow-origin", self._allow_origin_value(origin).encode("latin1")))
                if self.allow_credentials:
                    out.append((b"access-control-allow-credentials", b"true"))
                if self.expose_headers:
                    out.append((b"access-control-expose-headers", ",".join(self.expose_headers).encode("latin1")))
                return out

            if is_preflight and self._origin_allowed(origin) and self._method_allowed(req_method):
                if self.allow_headers_any:
                    allowed_headers = req_headers or "*"
                else:
                    allowed_headers = ",".join(self.allow_headers)
                methods = ",".join(self.allow_methods if not self.allow_methods_any else ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
                h = cors_headers()
                h.extend(
                    [
                        (b"access-control-allow-methods", methods.encode("latin1")),
                        (b"access-control-allow-headers", allowed_headers.encode("latin1")),
                        (b"access-control-max-age", str(self.max_age).encode("ascii")),
                        (b"content-length", b"0"),
                    ]
                )
                await send({"type": "http.response.start", "status": 200, "headers": h})
                await send({"type": "http.response.body", "body": b""})
                return

            async def send_wrapper(msg):
                if msg.get("type") == "http.response.start":
                    headers0 = list(msg.get("headers", []))
                    present = {k.lower(): v for k, v in headers0}
                    for k, v in cors_headers():
                        if k == b"vary":
                            _append_vary(headers0, v.decode("latin1"))
                        elif k not in present or k == b"access-control-expose-headers":  # a list may be spread
                            headers0.append((k, v))
                        elif origin and present[k] != origin.encode("latin1"):  # two values would make the browser refuse the reply
                            _upsert_header(headers0, k, v)
                    msg = dict(msg)
                    msg["headers"] = headers0
                await send(msg)

            await app(scope, receive, send_wrapper)

        return wrapped


def _is_event_stream(start: Any) -> bool:
    """True for the start message of a server-sent event stream."""
    return any(k.lower() == b"content-type" and v.lower().startswith(b"text/event-stream") for k, v in start.get("headers", []))


_REFUSED_ENCODING = re.compile(r";\s*q=0(?:\.0*)?\s*(?:;|$)")


def _accepted_encodings(values: list[str]) -> str:
    """The ``Accept-Encoding`` lines as one lower-case list, without what they refuse with ``q=0``."""
    accepted = ",".join(values).lower()
    if "q=0" in accepted:
        accepted = ",".join(x for x in accepted.split(",") if not _REFUSED_ENCODING.search(x))
    return accepted


class GZipMiddleware:
    def __init__(self, minimum_size: int = 500):
        self.minimum_size = int(minimum_size)

    def __call__(self, app: ASGIApp):
        async def wrapped(scope, receive, send):
            if scope.get("type") != "http":
                await app(scope, receive, send)
                return

            req_headers = _headers_to_map(scope.get("headers"))
            accepted_encodings = _accepted_encodings(req_headers.get("accept-encoding") or [])
            if "gzip" not in accepted_encodings:
                await app(scope, receive, send)
                return

            start_msg: Optional[dict[str, Any]] = None
            passthrough = False

            async def capture_send(msg):
                nonlocal start_msg, passthrough
                msg_type = msg.get("type")
                if msg_type == "http.response.start":
                    if _is_event_stream(msg):  # events must go out as they happen
                        passthrough = True
                        await send(msg)
                        return
                    start_msg = dict(msg)
                    return
                if msg_type == "http.response.body":
                    if passthrough:
                        await send(msg)
                        return
                    if msg.get("more_body"):  # a stream isn't compressed, so don't hold it back
                        passthrough = True
                        await send(start_msg)
                        await send(msg)
                        return
                    # The whole reply: send it now, since background tasks may still run before the app returns.
                    passthrough = True
                    await send_whole(send, start_msg, bytes(msg.get("body", b"")))
                    return
                await send(msg)

            await app(scope, receive, capture_send)
            if not passthrough and start_msg is not None:
                await send_whole(send, start_msg, b"")

        async def send_whole(send, start_msg: dict[str, Any], raw: bytes):
            status = int(start_msg.get("status", 200))
            headers0 = list(start_msg.get("headers", []))
            header_map = {k.lower(): v for k, v in headers0}
            content_type = header_map.get(b"content-type", b"").decode("latin1").lower()

            should_skip = (
                len(raw) < self.minimum_size
                or b"content-encoding" in header_map
                or status < 200
                # 206: Content-Range counts the bytes as they are, so they can't be compressed.
                or status in (204, 206, 304)
                or content_type.startswith("text/event-stream")
            )
            if should_skip:
                await send(start_msg)
                await send({"type": "http.response.body", "body": raw, "more_body": False})
                return

            gz = gzip.compress(raw)
            _upsert_header(headers0, b"content-encoding", b"gzip")
            _append_vary(headers0, "Accept-Encoding")
            _upsert_header(headers0, b"content-length", str(len(gz)).encode("ascii"))

            start_msg = dict(start_msg)
            start_msg["headers"] = headers0
            await send(start_msg)
            await send({"type": "http.response.body", "body": gz, "more_body": False})

        return wrapped


class CompressionMiddleware:
    def __init__(self, minimum_size: int = 500, *, prefer: Optional[list[str]] = None):
        self.minimum_size = int(minimum_size)
        self.prefer = [x.lower() for x in (prefer or ["br", "gzip", "deflate"])]
        try:
            import brotli  # type: ignore
            self._brotli = brotli
        except Exception:
            self._brotli = None

    def _select_encoding(self, accepted_encodings: str):
        accepted = accepted_encodings.lower()
        for name in self.prefer:
            if name == "br" and self._brotli is not None and "br" in accepted:
                return "br"
            if name == "gzip" and "gzip" in accepted:
                return "gzip"
            if name == "deflate" and "deflate" in accepted:
                return "deflate"
        return None

    def __call__(self, app: ASGIApp):
        async def wrapped(scope, receive, send):
            if scope.get("type") != "http":
                await app(scope, receive, send)
                return

            req_headers = _headers_to_map(scope.get("headers"))
            accepted_encodings = _accepted_encodings(req_headers.get("accept-encoding") or [])
            encoding = self._select_encoding(accepted_encodings)
            if encoding is None:
                await app(scope, receive, send)
                return

            start_msg: Optional[dict[str, Any]] = None
            passthrough = False

            async def capture_send(msg):
                nonlocal start_msg, passthrough
                msg_type = msg.get("type")
                if msg_type == "http.response.start":
                    if _is_event_stream(msg):  # events must go out as they happen
                        passthrough = True
                        await send(msg)
                        return
                    start_msg = dict(msg)
                    return
                if msg_type == "http.response.body":
                    if passthrough:
                        await send(msg)
                        return
                    if msg.get("more_body"):  # a stream isn't compressed, so don't hold it back
                        passthrough = True
                        await send(start_msg)
                        await send(msg)
                        return
                    # The whole reply: send it now, since background tasks may still run before the app returns.
                    passthrough = True
                    await send_whole(send, encoding, start_msg, bytes(msg.get("body", b"")))
                    return
                await send(msg)

            await app(scope, receive, capture_send)
            if not passthrough and start_msg is not None:
                await send_whole(send, encoding, start_msg, b"")

        async def send_whole(send, encoding: str, start_msg: dict[str, Any], raw: bytes):
            status = int(start_msg.get("status", 200))
            headers0 = list(start_msg.get("headers", []))
            header_map = {k.lower(): v for k, v in headers0}
            content_type = header_map.get(b"content-type", b"").decode("latin1").lower()

            should_skip = (
                len(raw) < self.minimum_size
                or b"content-encoding" in header_map
                or status < 200
                # 206: Content-Range counts the bytes as they are, so they can't be compressed.
                or status in (204, 206, 304)
                or content_type.startswith("text/event-stream")
            )
            if should_skip:
                await send(start_msg)
                await send({"type": "http.response.body", "body": raw, "more_body": False})
                return

            if encoding == "br" and self._brotli is not None:
                compressed = self._brotli.compress(raw)
            elif encoding == "gzip":
                compressed = gzip.compress(raw)
            else:
                compressed = zlib.compress(raw)

            _upsert_header(headers0, b"content-encoding", encoding.encode("latin1"))
            _append_vary(headers0, "Accept-Encoding")
            _upsert_header(headers0, b"content-length", str(len(compressed)).encode("ascii"))

            start_msg = dict(start_msg)
            start_msg["headers"] = headers0
            await send(start_msg)
            await send({"type": "http.response.body", "body": compressed, "more_body": False})

        return wrapped


class RateLimitMiddleware:
    def __init__(
        self,
        max_requests: int = 100,
        window_seconds: float = 60.0,
        *,
        key_func: Optional[Callable[[dict], str]] = None,
        include_headers: bool = True,
        max_keys: int = 100_000,
    ):
        self.max_requests = int(max_requests)
        self.max_keys = max(1, int(max_keys))
        self.window_seconds = float(window_seconds)
        self.key_func = key_func
        self.include_headers = bool(include_headers)
        self._counters: dict[str, tuple[int, float]] = {}

    def _key(self, scope: dict):
        if self.key_func is not None:
            try:
                return str(self.key_func(scope))
            except Exception:
                return "unknown"
        client = scope.get("client")
        ip = client[0] if isinstance(client, (tuple, list)) and client else "unknown"
        path = scope.get("path", "")
        if "//" in path or path.endswith("/"):  # routes with parameters answer these spellings too
            path = "/" + "/".join(seg for seg in path.split("/") if seg)
        return f"{ip}:{path}"

    def _evict(self, now: float) -> None:
        # Drop finished windows first; if every key is still live, drop the oldest ones so
        # many distinct keys (paths, spoofed addresses) can't grow the table without limit.
        for k in [k for k, (_, reset_at) in self._counters.items() if reset_at <= now]:
            del self._counters[k]
        while len(self._counters) >= self.max_keys:
            del self._counters[next(iter(self._counters))]

    def __call__(self, app: ASGIApp):
        async def wrapped(scope, receive, send):
            if scope.get("type") != "http":
                await app(scope, receive, send)
                return

            key = self._key(scope)
            now = time.time()
            count, reset_at = self._counters.get(key, (0, now + self.window_seconds))
            if now >= reset_at:
                count = 0
                reset_at = now + self.window_seconds
            if count >= self.max_requests:
                retry_after = max(1, math.ceil(reset_at - now))  # rounded down, the next try would be refused too
                log_event("rate_limit.exceeded", level=30, key=key, path=scope.get("path", ""), limit=self.max_requests, window_seconds=self.window_seconds, retry_after=retry_after)
                content_type, error_body = raw_error_body(scope, 429, "Too Many Requests")
                headers = [(b"content-type", content_type)]
                if self.include_headers:
                    headers.extend(
                        [
                            (b"retry-after", str(retry_after).encode("ascii")),
                            (b"x-ratelimit-limit", str(self.max_requests).encode("ascii")),
                            (b"x-ratelimit-remaining", b"0"),
                            (b"x-ratelimit-reset", str(math.ceil(reset_at)).encode("ascii")),
                        ]
                    )
                await send({"type": "http.response.start", "status": 429, "headers": headers})
                await send({"type": "http.response.body", "body": error_body})
                return
            count += 1
            if key not in self._counters and len(self._counters) >= self.max_keys:
                self._evict(now)
            self._counters[key] = (count, reset_at)

            async def send_wrapper(msg):
                if self.include_headers and msg.get("type") == "http.response.start":
                    headers = list(msg.get("headers", []))
                    remaining = max(0, self.max_requests - count)
                    headers.extend(
                        [
                            (b"x-ratelimit-limit", str(self.max_requests).encode("ascii")),
                            (b"x-ratelimit-remaining", str(remaining).encode("ascii")),
                            (b"x-ratelimit-reset", str(math.ceil(reset_at)).encode("ascii")),
                        ]
                    )
                    msg = dict(msg)
                    msg["headers"] = headers
                await send(msg)

            await app(scope, receive, send_wrapper)

        return wrapped


def _session_changes(scope: dict) -> int:
    state = session_state(scope)
    return state["changes"] if state is not None else 0


class ResponseCacheMiddleware:
    def __init__(
        self,
        ttl_seconds: float = 10.0,
        *,
        methods: Optional[list[str]] = None,
        key_func: Optional[Callable[[dict], str]] = None,
        max_entries: int = 1024,
        cache_statuses: Optional[set[int]] = None,
        cache: Optional["MemoryCache"] = None,
        private_headers: Optional[Iterable[str]] = None,
    ):
        self.ttl_seconds = float(ttl_seconds)
        # None: x-api-key and the headers api_key_auth() reads. () caches them like any other.
        self.private_headers = None if private_headers is None else tuple(h.lower() for h in private_headers)
        self.methods = {m.upper() for m in (methods or ["GET", "HEAD"])}
        self.key_func = key_func
        self.cache_statuses = set(cache_statuses or {200})
        self.cache = cache if cache is not None else MemoryCache(max_entries=max_entries)
        self._warned_key = False

    def _key(self, scope: dict) -> Optional[str]:
        # No NUL: it marks the key of a copy kept for a Vary header, which no request may name.
        key = self._request_key(scope)
        return None if key is None else key.replace("\x00", "%00")

    def _request_key(self, scope: dict) -> Optional[str]:
        if self.key_func is not None:
            try:
                return str(self.key_func(scope))
            except Exception as exc:
                # Without a key there is no telling whose reply it is, so it isn't cached.
                if not self._warned_key:
                    self._warned_key = True
                    log_event("response_cache.key_failed", level=30, path=scope.get("path", ""), error_kind=type(exc).__name__, error_message=str(exc))
                return None
        method = scope.get("method", "GET")
        # Quoted, so that a "?" in it can't pass for the start of the query.
        path = quote(scope.get("path", ""), safe=_PATH_SAFE, errors="surrogatepass")
        query = scope.get("query_string", b"").decode("latin1")
        headers = _headers_to_map(scope.get("headers"))
        accept = (headers.get("accept") or [""])[-1]
        # The host, for apps that answer by host name, and the encodings, so that a client that
        # takes no gzip isn't sent a compressed copy.
        host = (headers.get("host") or [""])[-1].lower()
        encoding = ",".join(headers.get("accept-encoding") or []).lower()
        root = scope.get("root_path") or ""
        if "|" in query or "|" in accept or "|" in host or "|" in encoding:  # it separates them
            query, accept, host, encoding = (part.replace("|", "%7C") for part in (query, accept, host, encoding))
        key = f"{method}:{path}?{query}|accept={accept}|host={host}|accept-encoding={encoding}"
        return f"{key}|root={root}" if root else key  # mounted apps may share one cache

    @staticmethod
    def _variant(key: str, names, headers_map: dict) -> str:
        """The key of the copy for a request with these values of the headers a reply varies on."""
        return key + "\x00vary=" + repr([(name, headers_map.get(name)) for name in names])

    def __call__(self, app: ASGIApp):
        async def wrapped(scope, receive, send):
            if scope.get("type") != "http":
                await app(scope, receive, send)
                return
            method = str(scope.get("method", "GET")).upper()
            if method not in self.methods:
                await app(scope, receive, send)
                return
            headers_map = _headers_to_map(scope.get("headers"))
            private = api_key_headers() if self.private_headers is None else self.private_headers
            agent_call = scope.get("cheema.mcp_call") or {}
            if agent_call.get("borrowed_path") or (agent_call.get("signed_in") and self.private_headers != ()):
                await app(scope, receive, send)
                return
            left_out: dict[str, Any] = agent_call.get("left_out", {})  # headers that the tool call doesn't pass on
            if "authorization" in headers_map or "cookie" in headers_map or any(h in headers_map for h in private):
                # A response to a signed-in request may be personal: don't serve it to others.
                await app(scope, receive, send)
                return
            cache_key = self._key(scope)
            if left_out and self.key_func is not None and self._key({**scope, "headers": [*scope["headers"], *left_out.values()]}) != cache_key:
                cache_key = None
            if cache_key is None:
                await app(scope, receive, send)
                return
            cached = await self.cache.get(cache_key)
            if cached is not None and cached[0] == "vary":  # this address has a copy per header value
                if not left_out.keys().isdisjoint(cached[1]):
                    await app(scope, receive, send)
                    return
                cached = await self.cache.get(self._variant(cache_key, cached[1], headers_map))
            if cached is not None:
                status, headers, body = cached
                await send({"type": "http.response.start", "status": status, "headers": list(headers)})
                await send({"type": "http.response.body", "body": body})
                return

            start_msg: Optional[dict[str, Any]] = None
            streaming = False
            session_before = _session_changes(scope)

            async def capture_send(msg):
                nonlocal start_msg, streaming
                typ = msg.get("type")
                if typ == "http.response.start":
                    start_msg = dict(msg)
                    return
                if typ == "http.response.body":
                    if not streaming and not msg.get("more_body"):
                        # The whole reply: send it now, since background tasks may still run before the app returns.
                        streaming = True
                        body = bytes(msg.get("body", b""))
                        await store(start_msg, body)
                        await send(start_msg)
                        await send({"type": "http.response.body", "body": body, "more_body": False})
                        return
                    if not streaming:  # a stream isn't stored, so don't hold it back
                        streaming = True
                        await send(start_msg)
                await send(msg)

            async def store(start_msg: dict[str, Any], body: bytes):
                status = int(start_msg.get("status", 200))
                headers = list(start_msg.get("headers", []))
                header_map = {k.lower(): v for k, v in headers}
                # A header may be repeated, so read every copy of these two.
                cache_control = b",".join(v for k, v in headers if k.lower() == b"cache-control").decode("latin1").lower()
                vary = sorted({
                    name.strip().lower()
                    for k, v in headers if k.lower() == b"vary"
                    for name in v.decode("latin1").split(",") if name.strip()
                })
                should_cache = (
                    status in self.cache_statuses
                    and "no-store" not in cache_control
                    and "private" not in cache_control
                    and "no-cache" not in cache_control  # would have to be checked again before reuse
                    and "*" not in vary
                    and left_out.keys().isdisjoint(vary)
                    and b"set-cookie" not in header_map
                    # A SessionMiddleware or CSRFMiddleware around this one adds its cookie later.
                    and _session_changes(scope) == session_before
                    and not (scope.get("cheema.session_state") or {}).get("csrf_read")
                )
                if should_cache:
                    key = cache_key
                    if vary:
                        await self.cache.set(cache_key, ("vary", vary), ttl=self.ttl_seconds)
                        key = self._variant(cache_key, vary, headers_map)
                    await self.cache.set(key, (status, headers, body), ttl=self.ttl_seconds)

            await app(scope, receive, capture_send)
            if not streaming and start_msg is not None:  # the app sent no body at all
                await send(start_msg)
                await send({"type": "http.response.body", "body": b"", "more_body": False})

        return wrapped


class TrustedHostMiddleware:
    def __init__(self, allowed_hosts: list[str]):
        self.allowed_hosts = _host_patterns(allowed_hosts)

    def _host_ok(self, host: str) -> bool:
        if "*" in self.allowed_hosts:
            return True
        m = _HOST_NAME.fullmatch(host)  # all of it: url_for() builds links from the whole header
        if m is None and host:
            return False
        name = m.group(1).lower() if m else ""
        return any(_match_host(pattern, name) for pattern in self.allowed_hosts)

    def __call__(self, app: ASGIApp):
        async def wrapped(scope, receive, send):
            if scope.get("type") not in ("http", "websocket"):
                await app(scope, receive, send)
                return

            headers = _headers_to_map(scope.get("headers"))
            if not self._host_ok((headers.get("host") or [""])[-1].strip()):
                if scope.get("type") == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                content_type, error_body = raw_error_body(scope, 400, "Invalid Host header")
                await send(
                    {
                        "type": "http.response.start",
                        "status": 400,
                        "headers": [(b"content-type", content_type)],
                    }
                )
                await send({"type": "http.response.body", "body": error_body})
                return

            await app(scope, receive, send)

        return wrapped


class SecurityHeadersMiddleware:
    """Add browser security headers to every HTTP response that doesn't set them already.

    ``X-Content-Type-Options: nosniff``, ``X-Frame-Options: DENY``, ``Referrer-Policy``,
    ``Cross-Origin-Opener-Policy``, ``Permissions-Policy`` and, on JSON responses, a
    ``Content-Security-Policy`` that lets nothing load or frame them. ``Strict-Transport-Security``
    is sent only on HTTPS requests (put ``ProxyHeadersMiddleware`` first behind a TLS proxy).
    Responses to requests with an ``Authorization`` header get ``Cache-Control: no-store``
    unless they set their own, so a shared cache never keeps one user's reply. A header the
    route or an inner middleware set is left as it is; pass ``None`` to leave one out.
    ``SecurityPolicy(headers=True)`` adds it in production mode (see ``docs/production.md``).
    """

    def __init__(
        self,
        *,
        hsts_max_age: Optional[int] = 31_536_000,
        hsts_include_subdomains: bool = False,
        frame_options: Optional[str] = "DENY",
        referrer_policy: Optional[str] = "strict-origin-when-cross-origin",
        content_type_options: Optional[str] = "nosniff",
        cross_origin_opener_policy: Optional[str] = "same-origin",
        permissions_policy: Optional[str] = "camera=(), microphone=(), geolocation=(), payment=()",
        json_csp: Optional[str] = "default-src 'none'; frame-ancestors 'none'",
        no_store_when_authorized: bool = True,
    ):
        fixed: list[tuple[bytes, bytes]] = []
        for name, value in (
            (b"x-content-type-options", content_type_options),
            (b"x-frame-options", frame_options),
            (b"referrer-policy", referrer_policy),
            (b"cross-origin-opener-policy", cross_origin_opener_policy),
            (b"permissions-policy", permissions_policy),
        ):
            if value:
                fixed.append((name, value.encode("latin1")))
        self._fixed = fixed
        self._hsts: Optional[bytes] = None
        if hsts_max_age is not None and int(hsts_max_age) >= 0:
            self._hsts = f"max-age={int(hsts_max_age)}{'; includeSubDomains' if hsts_include_subdomains else ''}".encode("ascii")
        self._json_csp = json_csp.encode("latin1") if json_csp else None
        self.no_store_when_authorized = bool(no_store_when_authorized)

    def __call__(self, app: ASGIApp):
        async def wrapped(scope, receive, send):
            if scope.get("type") != "http":
                await app(scope, receive, send)
                return
            https = scope.get("scheme") == "https"
            authorized = self.no_store_when_authorized and any(k.lower() == b"authorization" for k, _ in scope.get("headers") or [])

            async def send_wrapper(msg):
                if msg.get("type") == "http.response.start":
                    headers = list(msg.get("headers", []))
                    present = {k.lower() for k, _ in headers}
                    for name, value in self._fixed:
                        if name not in present:
                            headers.append((name, value))
                    if https and self._hsts is not None and b"strict-transport-security" not in present:
                        headers.append((b"strict-transport-security", self._hsts))
                    if self._json_csp is not None and b"content-security-policy" not in present:
                        content_type = next((v for k, v in headers if k.lower() == b"content-type"), b"").lower()
                        if b"json" in content_type:
                            headers.append((b"content-security-policy", self._json_csp))
                    if authorized and b"cache-control" not in present:
                        headers.append((b"cache-control", b"no-store"))
                    msg = dict(msg)
                    msg["headers"] = headers
                await send(msg)

            await app(scope, receive, send_wrapper)

        return wrapped


class MemorySessionBackend:
    def __init__(self):
        self._store: dict[str, tuple[dict[str, Any], Optional[float]]] = {}
        self._next_sweep = 0.0

    def get(self, session_id: str):
        item = self._store.get(session_id)
        if item is None:
            return None
        data, exp = item
        if exp is not None and exp <= time.time():
            self._store.pop(session_id, None)
            return None
        return dict(data)

    def set(self, session_id: str, data: dict[str, Any], max_age: int):
        now = time.time()
        exp = now + int(max_age) if max_age > 0 else None
        self._store[session_id] = (dict(data), exp)
        # Most visitors never come back with their cookie, so their expired sessions are looked for, once a minute at most.
        if now >= self._next_sweep:
            self._store = {k: v for k, v in self._store.items() if v[1] is None or v[1] > now}
            self._next_sweep = now + (min(60, int(max_age)) if max_age > 0 else 60)

    def delete(self, session_id: str):
        self._store.pop(session_id, None)


class SessionMiddleware:
    def __init__(
        self,
        secret_key: str,
        cookie_name: str = "session",
        max_age: int = 14 * 24 * 3600,
        same_site: str = "Lax",
        https_only: bool = False,
        path: str = "/",
        domain: Optional[str] = None,
        http_only: bool = True,
        partitioned: bool = False,
        signer_salt: str = "cheema.session",
        signer_digest: str = "sha256",
        secret_key_fallbacks: Optional[list[str]] = None,
        backend: Optional[Any] = None,
        session_id_bytes: int = 24,
    ):
        if not secret_key:
            raise ValueError("secret_key required")
        if same_site.lower() not in ("lax", "strict", "none"):
            raise ValueError("same_site must be one of: Lax, Strict, None")
        if same_site.lower() == "none" and not https_only:
            raise ValueError("SameSite=None requires https_only=True")
        if signer_digest.lower() not in hashlib.algorithms_available:
            raise ValueError(f"unsupported signer_digest: {signer_digest}")

        self.cookie_name = cookie_name
        self.max_age = int(max_age)
        self.same_site = same_site
        self.https_only = https_only
        self.path = path
        self.domain = domain
        self.http_only = bool(http_only)
        self.partitioned = bool(partitioned)
        self.signer_salt = signer_salt
        self.signer_digest = signer_digest.lower()
        self.backend = backend
        self.session_id_bytes = int(session_id_bytes)
        self._keys = [secret_key.encode("utf-8")] + [k.encode("utf-8") for k in (secret_key_fallbacks or [])]
        try:
            self._sign("", self._keys[0])
        except (TypeError, ValueError) as exc:  # known by name, but it can't sign here, such as shake_128
            raise ValueError(f"unsupported signer_digest: {signer_digest}") from exc
        from .production import _note_secret

        _note_secret(self, secret_key, "SessionMiddleware secret_key")

    def _sign(self, value: str, key: bytes) -> str:
        msg = f"{self.signer_salt}.{value}".encode("utf-8")
        return hmac.new(key, msg, getattr(hashlib, self.signer_digest, self.signer_digest)).hexdigest()

    def _encode_token(self, value: str) -> str:
        signed = f"{value}.{int(time.time()):x}"
        return f"{signed}.{self._sign(signed, self._keys[0])}"

    def _decode_token(self, token: str) -> Optional[str]:
        parts = token.rsplit(".", 2)
        if len(parts) != 3:
            return None
        value, issued, sig = parts
        signed = f"{value}.{issued}"
        sig_bytes = sig.encode("utf-8", "surrogateescape")
        if not any(hmac.compare_digest(self._sign(signed, key).encode("ascii"), sig_bytes) for key in self._keys):
            return None
        try:
            issued_at = int(issued, 16)
        except ValueError:
            return None
        # The browser drops the cookie after Max-Age, but a copied cookie would otherwise
        # work forever: check the signed issue time too.
        if self.max_age > 0 and time.time() - issued_at > self.max_age:
            return None
        return value

    def _encode_payload(self, data: dict[str, Any]) -> str:
        try:
            payload = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        except UnicodeEncodeError:  # half of a surrogate pair: only its JSON escape can be stored
            payload = json.dumps(data, separators=(",", ":")).encode("ascii")
        b64 = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
        return self._encode_token(b64)

    def _decode_payload(self, token: str) -> dict[str, Any]:
        b64 = self._decode_token(token)
        if not b64:
            return {}
        pad = "=" * (-len(b64) % 4)
        try:
            data = json.loads(base64.urlsafe_b64decode((b64 + pad).encode("ascii")).decode("utf-8"))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _cookie_value(self, scope_headers: list[tuple[bytes, bytes]] | None) -> str:
        headers = _headers_to_map(scope_headers)
        raw = "; ".join(headers.get("cookie") or [])  # HTTP/2 clients may send several lines
        for item in raw.split(";"):
            item = item.strip()
            if not item or "=" not in item:
                continue
            key, value = item.split("=", 1)
            if key.strip() == self.cookie_name:
                return value.strip()
        return ""

    def _build_set_cookie(self, value: str, *, clear: bool = False) -> bytes:
        bits = [f"{self.cookie_name}={value}", f"Path={self.path}", f"SameSite={self.same_site}"]
        if self.http_only:
            bits.append("HttpOnly")
        if self.domain:
            bits.append(f"Domain={self.domain}")
        if clear:
            bits.append("Max-Age=0")
        elif self.max_age > 0:  # otherwise the cookie lasts until the browser is closed
            bits.append(f"Max-Age={self.max_age}")
        if self.https_only:
            bits.append("Secure")
        if self.partitioned:
            bits.append("Partitioned")
        return "; ".join(bits).encode("latin1")

    def __call__(self, app: ASGIApp):
        # How many more sessions to check for a change that is lost, which is said once. Checking takes
        # time that grows with the session, so it ends after a while, and after one that is large.
        looks = 1000

        async def load(scope) -> bool:
            """Put the session into the scope. Says whether the backend had one for the cookie."""
            token = self._cookie_value(scope.get("headers"))
            loaded = None
            if self.backend is None:
                data = self._decode_payload(token) if token else {}
            else:
                session_id = self._decode_token(token) if token else None
                scope["cheema.session_id"] = session_id
                if session_id:
                    loaded = await _call_maybe_await(self.backend.get, session_id)
                data = dict(loaded or {})
            state = scope.get("cheema.session_state")
            if state is None or "data" in state:  # CSRFMiddleware makes an empty one, when it runs first
                state = scope["cheema.session_state"] = {}
            state.update(data=data, dirty=False, clear=False, rotate=False, csrf_new=False, changes=0, look_for_changes=looks > 0)
            share_session(scope, state)
            return bool(loaded)

        async def save(scope, state, had_data: bool) -> Optional[str]:
            """Save a changed session and return the cookie value to send, or ``None`` to send none."""
            if self.backend is None:
                return self._encode_payload(state["data"])
            sid = scope.get("cheema.session_id")
            if sid and state["rotate"]:
                await _call_maybe_await(self.backend.delete, sid)
                sid = None
            elif sid and had_data and not await _call_maybe_await(self.backend.get, sid):
                # Signed out, or moved to a new id, by another request while this one ran: saving
                # would make the old cookie work again.
                return None
            if not sid:
                sid = secrets.token_urlsafe(self.session_id_bytes)
                scope["cheema.session_id"] = sid
            await _call_maybe_await(self.backend.set, sid, state["data"], self.max_age)
            return self._encode_token(sid)

        async def wrapped(scope, receive, send):
            scope_type = scope.get("type")
            if scope_type == "websocket":
                # A WebSocket can't set cookies, so its session is read-only: handlers and
                # login gates on mounted apps can still see who is signed in.
                await load(scope)
                await app(scope, receive, send)
                return
            if scope_type != "http":
                await app(scope, receive, send)
                return

            had_data = await load(scope)

            async def send_wrapper(msg):
                nonlocal looks
                if msg.get("type") == "http.response.start":
                    headers = list(msg.get("headers", []))
                    state = session_state(scope)
                    if state["clear"]:
                        sid = scope.get("cheema.session_id")
                        if self.backend is not None and sid:
                            await _call_maybe_await(self.backend.delete, sid)
                        headers.append((b"set-cookie", self._build_set_cookie("", clear=True)))
                    elif state["dirty"] or state["csrf_new"]:
                        cookie_val = await save(scope, state, had_data)
                        if cookie_val is not None:
                            headers.append((b"set-cookie", self._build_set_cookie(cookie_val, clear=False)))
                    elif looks > 0 and "before" in state:
                        looks = looks - 1 if len(state["before"] or "") < 20_000 else 0
                        if session_as_text(state["data"]) != state["before"]:
                            looks = 0
                            log_event(
                                "session.change_lost", level=30, route=scope.get("cheema.route"),
                                message="request.session was changed in place, which isn't saved: use set_session_value() or set_session()",
                            )
                    msg = dict(msg)
                    msg["headers"] = headers
                await send(msg)

            await app(scope, receive, send_wrapper)

        return wrapped


class CSRFMiddleware:
    def __init__(
        self,
        *,
        cookie_name: str = "csrftoken",
        header_name: str = "x-csrf-token",
        safe_methods: Optional[list[str]] = None,
        exempt_paths: Optional[list[str]] = None,
        use_session: bool = True,
        session_key: str = "csrf_token",
        same_site: str = "Lax",
        https_only: bool = False,
        path: str = "/",
        domain: Optional[str] = None,
    ):
        if same_site.lower() not in ("lax", "strict", "none"):
            raise ValueError("same_site must be one of: Lax, Strict, None")
        if same_site.lower() == "none" and not https_only:
            raise ValueError("SameSite=None requires https_only=True")
        self.cookie_name = cookie_name
        self.header_name = header_name.lower()
        self.safe_methods = {m.upper() for m in (safe_methods or ["GET", "HEAD", "OPTIONS", "TRACE"])}
        self.exempt_paths = set(exempt_paths or [])
        self.use_session = bool(use_session)
        self.session_key = session_key
        self.same_site = same_site
        self.https_only = bool(https_only)
        self.path = path
        self.domain = domain

    def _cookie_value(self, scope_headers: list[tuple[bytes, bytes]] | None) -> str:
        headers = _headers_to_map(scope_headers)
        raw = "; ".join(headers.get("cookie") or [])  # HTTP/2 clients may send several lines
        for item in raw.split(";"):
            item = item.strip()
            if not item or "=" not in item:
                continue
            key, value = item.split("=", 1)
            if key.strip() == self.cookie_name:
                return value.strip()
        return ""

    def _build_set_cookie(self, token: str) -> bytes:
        bits = [f"{self.cookie_name}={token}", f"Path={self.path}", f"SameSite={self.same_site}"]
        if self.domain:
            bits.append(f"Domain={self.domain}")
        if self.https_only:
            bits.append("Secure")
        return "; ".join(bits).encode("latin1")

    def __call__(self, app: ASGIApp):
        async def wrapped(scope, receive, send):
            if scope.get("type") != "http":
                await app(scope, receive, send)
                return

            headers = _headers_to_map(scope.get("headers"))
            method = scope.get("method", "GET").upper()
            path = scope.get("path", "")

            state = session_state(scope)
            session = (state["data"] if state is not None else scope.get("cheema.session")) if self.use_session else None
            session_token = None
            if isinstance(session, dict):
                raw = session.get(self.session_key)
                if isinstance(raw, str) and raw:
                    session_token = raw

            cookie_token = self._cookie_value(scope.get("headers"))
            token = session_token or cookie_token
            new_token = False
            if not token:
                token = secrets.token_urlsafe(32)
                new_token = True

            if isinstance(session, dict):
                if session.get(self.session_key) != token:
                    session[self.session_key] = token
                    if state is not None:
                        # Not "dirty": a cached reply is kept from others only when the app changed the session.
                        state.update(csrf_new=True, clear=False)
                        share_session(scope, state)
                    else:
                        scope["cheema.session"] = session
                        scope["cheema.session_dirty"] = True
                        scope["cheema.session_clear"] = False
            scope["cheema.csrf_token"] = token
            scope.setdefault("cheema.session_state", {})["csrf_read"] = False

            # A tool call the app's MCP endpoint makes to itself carries "cheema.mcp_call" in its
            # scope, which no HTTP client can set; it was checked when it reached the endpoint.
            if method not in self.safe_methods and path not in self.exempt_paths and "cheema.mcp_call" not in scope:
                provided = (headers.get(self.header_name) or [""])[-1].strip()
                if not provided:
                    log_event("csrf.rejected", level=30, reason="missing", method=method, path=path)
                    content_type, error_body = raw_error_body(scope, 403, "CSRF token missing")
                    await send(
                        {
                            "type": "http.response.start",
                            "status": 403,
                            "headers": [(b"content-type", content_type)],
                        }
                    )
                    await send({"type": "http.response.body", "body": error_body})
                    return
                if not hmac.compare_digest(provided.encode("utf-8", "surrogateescape"), token.encode("utf-8", "surrogateescape")):
                    log_event("csrf.rejected", level=30, reason="invalid", method=method, path=path)
                    content_type, error_body = raw_error_body(scope, 403, "CSRF token invalid")
                    await send(
                        {
                            "type": "http.response.start",
                            "status": 403,
                            "headers": [(b"content-type", content_type)],
                        }
                    )
                    await send({"type": "http.response.body", "body": error_body})
                    return

            async def send_wrapper(msg):
                if msg.get("type") == "http.response.start":
                    response_headers = list(msg.get("headers", []))
                    if new_token or cookie_token != token:
                        response_headers.append((b"set-cookie", self._build_set_cookie(token)))
                    msg = dict(msg)
                    msg["headers"] = response_headers
                await send(msg)

            await app(scope, receive, send_wrapper)

        return wrapped


class MiddlewareStack:
    def __init__(self):
        self._http_mws: list[HTTPMiddleware] = []
        self._asgi_mws: list[Callable[..., Any]] = []

    def add(self, mw: HTTPMiddleware):
        self._http_mws.append(mw)

    def add_asgi(self, mw: Callable[..., Any]):
        self._asgi_mws.append(mw)

    def build_http(self, final_handler):
        handler = final_handler
        for mw in reversed(self._http_mws):
            nxt = handler

            async def wrapped(req, receive, send, _mw=mw, _next=nxt):
                return await _mw(req, lambda r=req: _next(r, receive, send))

            handler = wrapped
        return handler

    def build_asgi(self, final_app: ASGIApp):
        app = final_app
        for mw in reversed(self._asgi_mws):
            try:
                param_count = len(signature(mw).parameters)
            except (TypeError, ValueError):
                param_count = 1
            if param_count == 1:
                app = mw(app)
            else:
                nxt = app

                async def wrapped(scope, receive, send, _mw=mw, _next=nxt):
                    return await _mw(scope, receive, send, _next)

                app = wrapped
        return app
