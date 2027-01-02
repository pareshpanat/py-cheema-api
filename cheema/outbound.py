"""Outbound HTTP that refuses private, loopback and cloud metadata addresses.

When a user or an agent gives your app a URL to fetch (a webhook target, an image, a page to
read), an attacker can give ``http://169.254.169.254/`` or ``http://localhost:6379/`` instead and
make your server reach places they can't. ``fetch()`` stops that server-side request forgery:

- the host name is resolved once, every address it resolves to is checked, and the connection
  goes to the checked address, so DNS can't switch it to a private one in between;
- private, loopback, link-local (cloud metadata), multicast and reserved addresses are refused,
  in IPv4, IPv6 and IPv4-mapped forms;
- each redirect is checked the same way before it is followed, and ``Authorization`` and cookies
  aren't sent on to another host, port or scheme (``http`` to ``https`` on the usual ports aside);
- user names in the URL are refused, and so are replies over ``max_bytes``;
- the whole call, redirects included, has ``total_timeout`` seconds, so a server that sends a
  byte at a time can't hold it.

Standard library only. ``afetch()`` runs it in a worker thread for async code.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import http.client
import io
import ipaddress
import os
import re
import socket
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional, Union
from urllib.parse import quote, urljoin, urlsplit

__all__ = ["OutboundBlocked", "OutboundResponse", "fetch", "afetch", "check_address"]

_SENSITIVE = {"authorization", "cookie", "proxy-authorization"}
_NOT_IN_A_PATH = re.compile(r"[^\x21-\x7e]")
# afetch() has threads of its own: slow addresses must not use up those that other requests need.
_MAX_THREADS = 32
_pool: Optional[tuple[int, ThreadPoolExecutor]] = None  # (process id, pool): threads don't survive a fork


class OutboundBlocked(ValueError):
    """``fetch()`` refused a URL, an address it resolved to, or a redirect. ``reason`` says why."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


class _CutShort(OutboundBlocked, http.client.IncompleteRead):
    """The server closed the connection before the end of the reply."""

    def __init__(self, partial: bytes, expected: Optional[int] = None):
        http.client.IncompleteRead.__init__(self, partial, expected)
        self.reason = "the reply ended too early"

    def __str__(self) -> str:
        return self.reason


@dataclass
class OutboundResponse:
    status: int
    headers: dict[str, str]
    body: bytes
    url: str
    redirects: list[str] = field(default_factory=list)

    def text(self, encoding: str = "utf-8") -> str:
        return self.body.decode(encoding, "replace")

    def json(self) -> Any:
        import json

        return json.loads(self.body)


def check_address(ip: Union[str, ipaddress.IPv4Address, ipaddress.IPv6Address]) -> None:
    """Raise ``OutboundBlocked`` unless ``ip`` is a public internet address."""
    addr = ipaddress.ip_address(ip) if isinstance(ip, str) else ip
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        elif addr.sixtofour is not None:
            addr = addr.sixtofour
        elif addr.teredo is not None:
            addr = addr.teredo[1]
    if getattr(addr, "is_site_local", False) or not addr.is_global or addr.is_multicast or addr.is_reserved or addr.is_loopback or addr.is_link_local or addr.is_private:
        raise OutboundBlocked(f"the address {addr} is private, local or reserved")


def _host_allowed(host: str, patterns: Iterable[str]) -> bool:
    for pattern in patterns:
        pattern = pattern.lower()
        if pattern.startswith("*.") and host.endswith(pattern[1:]) and host != pattern[2:]:
            return True
        if host == pattern:
            return True
    return False


def _resolve(host: str, port: int, allow_private: bool) -> list[str]:
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not allow_private:
            check_address(literal)
        return [str(literal)]
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, ValueError) as exc:  # ValueError: not a host name at all, such as "a..b"
        raise OutboundBlocked(f"the host {host!r} can't be resolved: {exc}") from None
    addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
    if not addresses:
        raise OutboundBlocked(f"the host {host!r} has no address")
    if not allow_private:
        for a in addresses:  # every address, so a mixed answer can't slip a private one in
            check_address(a.split("%", 1)[0])
    return addresses


class _Clock:
    """How long one step may still wait: ``timeout``, or less when the whole call is almost out of time."""

    def __init__(self, timeout: Optional[float], total: Optional[float]):
        self.timeout = timeout
        self.total = total
        self._end = None if total is None else time.monotonic() + total

    def left(self) -> Optional[float]:
        if self._end is None:
            return self.timeout
        rest = self._end - time.monotonic()
        if rest <= 0:
            raise TimeoutError(f"the request took longer than {self.total:g} seconds")
        return rest if self.timeout is None else min(self.timeout, rest)


class _ClockedReader(io.RawIOBase):
    """The reading end of a connection, asking the clock before each wait."""

    def __init__(self, sock: socket.socket, raw: io.RawIOBase, clock: _Clock):
        self._sock = sock
        self._raw = raw
        self._clock = clock

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> Any:
        self._sock.settimeout(self._clock.left())
        return self._raw.readinto(buffer)

    def close(self) -> None:
        self._raw.close()
        super().close()


class _ClockedResponse(http.client.HTTPResponse):
    def __init__(self, sock: Any, *args: Any, clock: _Clock, **kwargs: Any):
        super().__init__(sock, *args, **kwargs)
        self.fp = io.BufferedReader(_ClockedReader(sock, self.fp.detach(), clock))


def _connect(ips: list[str], port: int, clock: _Clock) -> socket.socket:
    """Connect to the first checked address that answers (``localhost`` may be ``::1`` first)."""
    last: Optional[OSError] = None
    for ip in ips:
        try:
            return socket.create_connection((ip, port), clock.left())
        except OSError as exc:
            last = exc
    assert last is not None
    raise last


class _Pinned(http.client.HTTPConnection):
    """Connects to a checked IP address and keeps to the clock."""

    def __init__(self, host: str, ips: list[str], port: int, clock: _Clock, **kwargs: Any):
        super().__init__(host, port, timeout=clock.timeout, **kwargs)
        self._ips = ips
        self._clock = clock
        self.response_class = functools.partial(_ClockedResponse, clock=clock)  # type: ignore[assignment]

    def connect(self) -> None:
        self.sock = _connect(self._ips, self.port, self._clock)

    def send(self, data: Any) -> None:
        if self.sock is None:
            self.connect()
        if not isinstance(data, (bytes, bytearray)):
            self.sock.settimeout(self._clock.left())
            super().send(data)
            return
        for i in range(0, len(data), 65536):
            self.sock.settimeout(self._clock.left())
            super().send(data[i : i + 65536])


class _PinnedHTTPConnection(_Pinned):
    pass


class _PinnedHTTPSConnection(_Pinned, http.client.HTTPSConnection):
    """As above, while checking the certificate for the host name."""

    def __init__(self, host: str, ips: list[str], port: int, clock: _Clock, context: ssl.SSLContext):
        super().__init__(host, ips, port, clock, context=context)
        self._ctx = context

    def connect(self) -> None:
        sock = _connect(self._ips, self.port, self._clock)
        sock.settimeout(self._clock.left())
        self.sock = self._ctx.wrap_socket(sock, server_hostname=self.host)


def _hop(url: str, location: str) -> str:
    """Where a redirect from ``url`` leads. Header text arrives as latin-1, whatever its bytes were."""
    location = _NOT_IN_A_PATH.sub(lambda m: quote(m.group().encode("latin-1", "replace")), location.strip())
    try:
        return urljoin(url, location)
    except ValueError:
        raise OutboundBlocked("the redirect leads to an address that can't be read") from None


def fetch(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[Mapping[str, str]] = None,
    body: Optional[bytes] = None,
    timeout: float = 10.0,
    total_timeout: Optional[float] = None,
    max_bytes: int = 5_000_000,
    max_redirects: int = 5,
    allowed_hosts: Optional[Iterable[str]] = None,
    schemes: Iterable[str] = ("https", "http"),
    allow_private: bool = False,
    context: Optional[ssl.SSLContext] = None,
) -> OutboundResponse:
    """Send a request to ``url`` and return the reply, refusing internal addresses. Raises ``OutboundBlocked``.

    ``allowed_hosts`` limits the hosts (``"*.example.com"`` covers subdomains), and applies to
    redirects too. ``schemes`` defaults to ``https`` and ``http``; pass ``("https",)`` to require
    TLS. ``allow_private=True`` turns the address check off (for tests and trusted internal
    services). Replies over ``max_bytes`` raise ``OutboundBlocked``; any other status, 4xx and 5xx
    included, comes back as an ``OutboundResponse``.

    ``timeout`` is for each wait (to connect, for the next part of the reply); ``total_timeout`` is
    for the whole call, redirects and reply included. It defaults to 30 seconds, or three times
    ``timeout`` if that is more, and to longer when ``max_bytes`` allows more than 7.5 MB (a second
    for each 250 KB). Both raise ``TimeoutError``.
    """
    if total_timeout is None and timeout is not None:
        total_timeout = max(30.0, 3.0 * timeout, max_bytes / 250_000)
    clock = _Clock(timeout, total_timeout)
    allowed_schemes = {s.lower() for s in schemes}
    hosts = list(allowed_hosts) if allowed_hosts is not None else None
    send_headers = {str(k): str(v) for k, v in (headers or {}).items()}
    ctx = context or ssl.create_default_context()
    current = url
    redirects: list[str] = []
    previous: Optional[tuple[str, str, int]] = None
    verb = method.upper()
    payload = body
    for _ in range(max_redirects + 1):
        try:
            parts = urlsplit(current)
            host = (parts.hostname or "").rstrip(".").lower()
        except ValueError:
            raise OutboundBlocked("the URL can't be read") from None
        scheme = parts.scheme.lower()
        if scheme not in allowed_schemes:
            raise OutboundBlocked(f"the scheme {scheme or '(none)'!r} isn't allowed")
        if parts.username is not None or parts.password is not None:
            raise OutboundBlocked("user names and passwords aren't allowed in the URL")
        if not host:
            raise OutboundBlocked("the URL has no host")
        if hosts is not None and not _host_allowed(host, hosts):
            raise OutboundBlocked(f"the host {host!r} isn't one the app may reach")
        try:
            port = parts.port or (443 if scheme == "https" else 80)
        except ValueError:
            raise OutboundBlocked("the URL has an invalid port") from None
        ips = _resolve(host, port, allow_private)
        # Sign-in headers stay with the scheme, host and port they were meant for. The one
        # move that keeps them is the usual upgrade from http on port 80 to https on 443.
        origin = (scheme, host, port)
        if previous is not None and origin != previous and not (previous == ("http", host, 80) and origin == ("https", host, 443)):
            send_headers = {k: v for k, v in send_headers.items() if k.lower() not in _SENSITIVE}
        previous = origin
        conn: http.client.HTTPConnection
        if scheme == "https":
            conn = _PinnedHTTPSConnection(host, ips, port, clock, ctx)
        else:
            conn = _PinnedHTTPConnection(host, ips, port, clock)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        try:
            path = _NOT_IN_A_PATH.sub(lambda m: quote(m.group()), path)
            conn.request(verb, path, body=payload, headers=send_headers)
            resp = conn.getresponse()
            status = resp.status
            reply_headers = {k.lower(): v for k, v in resp.getheaders()}
            location = reply_headers.get("location")
            if status in (301, 302, 303, 307, 308) and location:
                resp.read(65536)
                redirects.append(current)
                current = _hop(current, location)
                if status == 303 or (status in (301, 302) and verb == "POST"):
                    verb, payload = "GET", None
                continue
            data = resp.read(max_bytes + 1)
            missing = getattr(resp, "length", None)
            if missing and len(data) <= max_bytes:
                raise _CutShort(data, missing)
        except ssl.SSLCertVerificationError as exc:
            raise OutboundBlocked(f"the certificate for {host} isn't valid: {exc.verify_message}") from None
        except http.client.IncompleteRead as exc:
            raise exc if isinstance(exc, _CutShort) else _CutShort(exc.partial, exc.expected) from None
        except (UnicodeError, http.client.InvalidURL) as exc:
            raise OutboundBlocked(f"the URL can't be used: {exc}") from None
        finally:
            conn.close()
        if len(data) > max_bytes:
            raise OutboundBlocked(f"the reply is larger than {max_bytes} bytes")
        return OutboundResponse(status=status, headers=reply_headers, body=data, url=current, redirects=redirects)
    raise OutboundBlocked(f"more than {max_redirects} redirects")


def _threads() -> ThreadPoolExecutor:
    global _pool
    if _pool is None or _pool[0] != os.getpid():
        _pool = (os.getpid(), ThreadPoolExecutor(max_workers=_MAX_THREADS, thread_name_prefix="cheema-fetch"))
    return _pool[1]


async def afetch(url: str, **kwargs: Any) -> OutboundResponse:
    """``fetch()`` in a worker thread, so it doesn't block the event loop.

    The threads are its own, at most 32 of them, so slow addresses don't hold up other requests.
    """
    call = functools.partial(contextvars.copy_context().run, fetch, url, **kwargs)
    return await asyncio.get_running_loop().run_in_executor(_threads(), call)
