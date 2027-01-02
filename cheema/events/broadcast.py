"""Publish and subscribe across workers, for WebSockets and server-sent events.

``Broadcast()`` keeps messages inside one process. ``Broadcast("redis://...")`` (Redis Pub/Sub,
``[redis]`` extra) and ``Broadcast("postgresql://...")`` (Postgres LISTEN/NOTIFY, ``[postgres]``
extra) reach every worker and every server that uses the same Redis or Postgres.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Optional, Protocol

from .._handlers import json_default
from ..databases.extras import _maybe_await, _need
from ..logs import log_event
from ..response import SSEEvent

__all__ = [
    "Broadcast",
    "BroadcastBackend",
    "BroadcastMessage",
    "MemoryBroadcast",
    "PostgresBroadcast",
    "RedisBroadcast",
    "Subscriber",
]


@dataclass(slots=True, frozen=True)
class BroadcastMessage:
    """A message received on ``channel``. ``data`` is the text that was published."""

    channel: str
    data: str

    def json(self) -> Any:
        return json.loads(self.data)


class BroadcastBackend(Protocol):
    """What ``Broadcast`` needs from a transport. ``deliver(channel, text)`` is set by ``Broadcast``."""

    kind: str

    def bind(self, deliver) -> None: ...

    async def connect(self) -> None: ...

    async def disconnect(self) -> None: ...

    async def subscribe(self, channel: str) -> None: ...

    async def unsubscribe(self, channel: str) -> None: ...

    async def publish(self, channel: str, message: str) -> None: ...


class MemoryBroadcast:
    """Delivers messages to subscribers in this process only. Good for one worker and for tests."""

    kind = "memory"

    def __init__(self) -> None:
        self._deliver: Any = None

    def bind(self, deliver) -> None:
        self._deliver = deliver

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        return None

    async def subscribe(self, channel: str) -> None:
        return None

    async def unsubscribe(self, channel: str) -> None:
        return None

    async def publish(self, channel: str, message: str) -> None:
        self._deliver(channel, message)


class RedisBroadcast:
    """Redis Pub/Sub (``pip install 'py-cheema-api[redis]'``).

    Pass a ``url``, a redis-py asyncio ``client``, or a ``RedisDatabase`` added with
    ``app.add_database()`` (its client is used once it's connected). ``prefix`` is put in front of
    every channel name on the Redis side, so several apps can share one Redis.
    """

    kind = "redis"

    def __init__(self, url: Optional[str] = None, *, client: Any = None, database: Any = None, prefix: str = "", poll_timeout: float = 1.0):
        if url is None and client is None and database is None:
            raise TypeError("RedisBroadcast needs a url, a client or a database")
        self.url = url
        self.prefix = prefix
        self.poll_timeout = float(poll_timeout)
        self._given_client = client
        self._database = database
        self._client: Any = None
        self._owns_client = False
        self._pubsub: Any = None
        self._reader: Optional[asyncio.Task] = None
        self._channels: set[str] = set()
        self._deliver: Any = None

    def bind(self, deliver) -> None:
        self._deliver = deliver

    def _remote(self, channel: str) -> str:
        return f"{self.prefix}{channel}"

    async def connect(self) -> None:
        if self._given_client is not None:
            self._client = self._given_client
        elif self._database is not None:
            self._client = getattr(self._database, "client", None)
            if self._client is None:
                raise RuntimeError("the Redis database isn't connected yet: add it with app.add_database() before the broadcast")
        else:
            redis_asyncio = _need("redis.asyncio", "redis", "RedisBroadcast")
            self._client = redis_asyncio.from_url(self.url)
            self._owns_client = True
        self._pubsub = self._client.pubsub()
        self._reader = asyncio.ensure_future(self._read())

    async def disconnect(self) -> None:
        reader, self._reader = self._reader, None
        if reader is not None:
            reader.cancel()
            try:
                await reader
            except BaseException:
                pass
        pubsub, self._pubsub = self._pubsub, None
        if pubsub is not None:
            closer = getattr(pubsub, "aclose", None) or getattr(pubsub, "close", None)
            if closer is not None:
                await _maybe_await(closer())
        client, self._client = self._client, None
        if client is not None and self._owns_client:
            closer = getattr(client, "aclose", None) or getattr(client, "close", None)
            if closer is not None:
                await _maybe_await(closer())
        self._owns_client = False
        self._channels.clear()

    async def subscribe(self, channel: str) -> None:
        self._channels.add(channel)
        try:
            await _maybe_await(self._pubsub.subscribe(self._remote(channel)))
        except BaseException:
            self._channels.discard(channel)
            raise

    async def unsubscribe(self, channel: str) -> None:
        self._channels.discard(channel)
        await _maybe_await(self._pubsub.unsubscribe(self._remote(channel)))

    async def publish(self, channel: str, message: str) -> None:
        await _maybe_await(self._client.publish(self._remote(channel), message))

    async def _read(self) -> None:
        while True:
            if not self._channels:
                await asyncio.sleep(min(self.poll_timeout, 0.1))
                continue
            try:
                msg = await self._pubsub.get_message(ignore_subscribe_messages=True, timeout=self.poll_timeout)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_event("broadcast.read_failed", level=40, backend="redis", error_kind=type(exc).__name__, error_message=str(exc))
                await asyncio.sleep(self.poll_timeout)
                continue
            if not msg or msg.get("type") != "message":
                continue
            channel = msg.get("channel")
            data = msg.get("data")
            if isinstance(channel, bytes):
                channel = channel.decode("utf-8", "replace")
            if isinstance(data, bytes):
                data = data.decode("utf-8", "replace")
            channel = str(channel)
            if self.prefix and channel.startswith(self.prefix):
                channel = channel[len(self.prefix):]
            self._deliver(channel, str(data))


class PostgresBroadcast:
    """Postgres LISTEN/NOTIFY (``pip install 'py-cheema-api[postgres]'``).

    Pass a ``dsn``, or a ``PostgresDatabase`` to reuse its URL. Listening needs a connection of its
    own, so this opens one dedicated asyncpg connection. When that is lost it connects again by itself
    and listens to the same channels; what is published in between doesn't arrive. Postgres limits a
    message to 8000 bytes. A channel name over 63 bytes is sent as a hash, since Postgres can't hold it.
    """

    kind = "postgres"
    MAX_PAYLOAD = 7999
    MAX_CHANNEL = 63

    def __init__(self, dsn: Optional[str] = None, *, database: Any = None, connect_kwargs: Optional[dict[str, Any]] = None):
        if dsn is None and database is None:
            raise TypeError("PostgresBroadcast needs a dsn or a database")
        self.dsn = dsn
        self._database = database
        self.connect_kwargs = dict(connect_kwargs or {})
        self._conn: Any = None
        self._lock = asyncio.Lock()
        self._deliver: Any = None
        self._channels: dict[str, str] = {}  # the name Postgres listens to -> the channel's own name
        self._restoring: Optional[asyncio.Task] = None
        self._back = asyncio.Event()
        self._hurry = asyncio.Event()
        self._lost_at = 0.0

    def bind(self, deliver) -> None:
        self._deliver = deliver

    @property
    def connected(self) -> bool:
        """Whether the connection is up right now."""
        return self._conn is not None and not _is_closed(self._conn)

    def _remote(self, channel: str) -> str:
        """The channel's name in Postgres. Raises ``ValueError`` for a name it can't have.

        Checked here because the driver finds out while it writes to the shared connection, and closes it.
        """
        try:
            raw = channel.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("a Postgres channel name must be valid text") from None
        if not raw or b"\0" in raw:
            raise ValueError("a Postgres channel name can't be empty or hold a null character")
        if len(raw) <= self.MAX_CHANNEL:
            return channel
        return f"cheema:{hashlib.sha256(raw).hexdigest()[:48]}"

    def _on_notify(self, _connection: Any, _pid: Any, channel: str, payload: str) -> None:
        self._deliver(self._channels.get(channel, channel), payload)

    async def _open(self) -> Any:
        asyncpg = _need("asyncpg", "postgres", "PostgresBroadcast")
        dsn = self.dsn or getattr(self._database, "url", None)
        if not dsn:
            raise RuntimeError("PostgresBroadcast couldn't find a connection URL on the database")
        conn = await asyncpg.connect(dsn, **self.connect_kwargs)
        watch = getattr(conn, "add_termination_listener", None)
        if watch is not None:
            watch(self._on_lost)
        return conn

    async def connect(self) -> None:
        self._back, self._hurry = asyncio.Event(), asyncio.Event()
        self._conn = await self._open()

    async def disconnect(self) -> None:
        restoring, self._restoring = self._restoring, None
        if restoring is not None:
            restoring.cancel()
            try:
                await restoring
            except BaseException:
                pass
        conn, self._conn = self._conn, None
        self._channels.clear()
        if conn is not None:
            await _maybe_await(conn.close())

    def _on_lost(self, connection: Any) -> None:
        """The connection ended and not by our ``disconnect()``: get a new one in the background."""
        if self._conn is None or connection is not self._conn or (self._restoring is not None and not self._restoring.done()):
            return
        self._lost_at = time.monotonic()
        self._back.clear()
        log_event("broadcast.connection_lost", level=30, backend=self.kind, channels=len(self._channels))
        self._restoring = asyncio.ensure_future(self._restore())

    async def _restore(self) -> None:
        delay = 0.25
        while True:
            conn = None
            try:
                conn = await self._open()
                async with self._lock:
                    for remote in list(self._channels):
                        await conn.add_listener(remote, self._on_notify)
                    if _is_closed(conn):
                        raise ConnectionError("the new connection was closed")
                    self._conn = conn
                self._back.set()
                log_event("broadcast.reconnected", backend=self.kind, channels=len(self._channels), seconds=round(time.monotonic() - self._lost_at, 3))
                return
            except BaseException as exc:
                if conn is not None and conn is not self._conn:
                    _terminate(conn)
                if not isinstance(exc, Exception):
                    raise
                log_event("broadcast.reconnect_failed", level=30, backend=self.kind, error_kind=type(exc).__name__, error_message=str(exc))
            self._hurry.clear()
            await asyncio.sleep(0.25)
            try:  # somebody who publishes or subscribes doesn't wait out a long delay
                await asyncio.wait_for(self._hurry.wait(), delay)
            except TimeoutError:
                pass
            delay = min(delay * 2, 10.0)

    async def _ready(self) -> None:
        """Wait a moment for a lost connection to come back, and raise ``ConnectionError`` if it doesn't."""
        if self._conn is None or not _is_closed(self._conn):
            return
        self._on_lost(self._conn)
        self._hurry.set()
        # Counted from the loss, so a longer outage fails fast rather than holding every caller.
        remaining = self._lost_at + 2.0 - time.monotonic()
        if remaining > 0:
            try:
                await asyncio.wait_for(self._back.wait(), remaining)
            except TimeoutError:
                pass
        if _is_closed(self._conn):
            raise ConnectionError("PostgresBroadcast lost its connection to Postgres and is reconnecting")

    async def subscribe(self, channel: str) -> None:
        remote = self._remote(channel)
        await self._ready()
        async with self._lock:
            self._channels[remote] = channel
            try:
                await self._conn.add_listener(remote, self._on_notify)
            except BaseException:
                self._channels.pop(remote, None)
                raise

    async def unsubscribe(self, channel: str) -> None:
        remote = self._remote(channel)
        async with self._lock:
            self._channels.pop(remote, None)
            if self.connected:
                await self._conn.remove_listener(remote, self._on_notify)

    async def publish(self, channel: str, message: str) -> None:
        if len(message.encode("utf-8")) > self.MAX_PAYLOAD:
            raise ValueError("Postgres NOTIFY messages must be under 8000 bytes")
        remote = self._remote(channel)
        await self._ready()
        async with self._lock:
            await self._conn.execute("SELECT pg_notify($1, $2)", remote, message)


def _is_closed(conn: Any) -> bool:
    check = getattr(conn, "is_closed", None)
    return bool(check()) if check is not None else False


def _terminate(conn: Any) -> None:
    end = getattr(conn, "terminate", None)
    if end is not None:
        end()


def _backend_from_url(url: str) -> Any:
    scheme = url.split(":", 1)[0].lower()
    if scheme in ("memory", ""):
        return MemoryBroadcast()
    if scheme in ("redis", "rediss", "unix"):
        return RedisBroadcast(url)
    if scheme in ("postgres", "postgresql"):
        return PostgresBroadcast(url)
    raise ValueError(f"unsupported broadcast URL scheme {scheme!r}: use memory://, redis:// or postgresql://")


class Subscriber:
    """Messages for one subscription, in order. Iterate with ``async for message in subscriber``."""

    def __init__(self, channel: str, max_queue: int):
        self.channel = channel
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=max(1, int(max_queue)))
        self.dropped = 0

    def _put(self, message: BroadcastMessage) -> bool:
        try:
            self._queue.put_nowait(message)
            return True
        except asyncio.QueueFull:
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            self._queue.put_nowait(message)
            self.dropped += 1
            return False

    async def get(self, timeout: Optional[float] = None) -> BroadcastMessage:
        if timeout is None:
            return await self._queue.get()
        return await asyncio.wait_for(self._queue.get(), timeout)

    def __aiter__(self) -> "Subscriber":
        return self

    async def __anext__(self) -> BroadcastMessage:
        return await self._queue.get()


class Broadcast:
    """Pub/sub channels shared by every worker that uses the same backend.

    ``Broadcast()`` or ``Broadcast("memory://")`` stays in this process; ``"redis://..."`` and
    ``"postgresql://..."`` reach other workers, or pass a backend object. Add it to the app with
    ``app.add_broadcast(broadcast)`` so it connects at startup.

    - ``await broadcast.publish("chat", {"text": "hi"})``: text is sent as is, anything else as JSON.
    - ``async with broadcast.subscribe("chat") as sub: async for message in sub: ...``
    - ``broadcast.relay("chat", manager, group="room-1")``: forward a channel to WebSocket clients.
    - ``EventSourceResponse(broadcast.sse("chat"))``: stream a channel as server-sent events.

    Each subscriber keeps up to ``max_queue`` messages; when a slow client falls behind, the oldest
    are dropped and counted.
    """

    def __init__(self, backend: Any = None, *, max_queue: int = 1000):
        if backend is None:
            backend = MemoryBroadcast()
        elif isinstance(backend, str):
            backend = _backend_from_url(backend)
        self.backend = backend
        self.max_queue = int(max_queue)
        self._subscribers: dict[str, set[Subscriber]] = {}
        self._remote: set[str] = set()
        self._lock = asyncio.Lock()
        self._relays: set[asyncio.Task] = set()
        self._connected = False
        self.published = 0
        self.delivered = 0
        self.dropped = 0
        backend.bind(self._deliver)

    @property
    def kind(self) -> str:
        return str(getattr(self.backend, "kind", type(self.backend).__name__))

    @property
    def connected(self) -> bool:
        return self._connected and bool(getattr(self.backend, "connected", True))

    async def connect(self) -> None:
        if self._connected:
            return
        await self.backend.connect()
        self._connected = True
        for channel in list(self._subscribers):
            await self.backend.subscribe(channel)
            self._remote.add(channel)

    async def disconnect(self) -> None:
        relays = list(self._relays)
        for task in relays:
            task.cancel()
        for task in relays:
            try:
                await task
            except BaseException:
                pass
        self._relays.clear()
        if self._connected:
            self._connected = False
            self._remote.clear()
            await self.backend.disconnect()

    async def __aenter__(self) -> "Broadcast":
        await self.connect()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.disconnect()

    def _deliver(self, channel: str, text: str) -> None:
        subscribers = self._subscribers.get(channel)
        if not subscribers:
            return
        message = BroadcastMessage(channel=channel, data=text)
        for sub in list(subscribers):
            if not sub._put(message):
                self.dropped += 1
            self.delivered += 1

    async def publish(self, channel: str, message: Any) -> None:
        if not self._connected:
            raise RuntimeError("broadcast isn't connected: add it with app.add_broadcast() or call connect()")
        text = message if isinstance(message, str) else json.dumps(message, separators=(",", ":"), ensure_ascii=False, default=json_default)
        self.published += 1
        await self.backend.publish(channel, text)

    @asynccontextmanager
    async def subscribe(self, channel: str, *, max_queue: Optional[int] = None) -> AsyncIterator[Subscriber]:
        sub = Subscriber(channel, self.max_queue if max_queue is None else max_queue)
        async with self._lock:
            members = self._subscribers.setdefault(channel, set())
            members.add(sub)
            try:
                if self._connected and channel not in self._remote:
                    await self.backend.subscribe(channel)
                    self._remote.add(channel)
            except BaseException:
                # Nobody will read this subscriber, so it mustn't stay behind and collect messages.
                members.discard(sub)
                if not members:
                    self._subscribers.pop(channel, None)
                raise
        try:
            yield sub
        finally:
            async with self._lock:
                current = self._subscribers.get(channel)
                if current is not None:
                    current.discard(sub)
                    if not current:
                        self._subscribers.pop(channel, None)
                        if self._connected and channel in self._remote:
                            self._remote.discard(channel)
                            try:
                                await self.backend.unsubscribe(channel)
                            except Exception as exc:
                                log_event("broadcast.unsubscribe_failed", level=30, channel=channel, error_kind=type(exc).__name__)

    def relay(self, channel: str, manager: Any, *, group: Optional[str] = None) -> asyncio.Task:
        """Forward every message on ``channel`` to the WebSocket clients of a ``ConnectionManager``.

        Runs until the broadcast disconnects (or you cancel the returned task). Pair it with
        ``broadcast.publish()`` in place of ``manager.broadcast_text()`` so clients on every
        worker get the message.
        """

        async def _run() -> None:
            async with self.subscribe(channel) as sub:
                async for message in sub:
                    await manager.broadcast_text(message.data, group=group)

        task = asyncio.ensure_future(_run())
        self._relays.add(task)
        task.add_done_callback(self._relays.discard)
        return task

    async def sse(self, channel: str, *, event: Optional[str] = None, json_data: bool = False) -> AsyncIterator[SSEEvent]:
        """Server-sent events for ``channel``: ``return EventSourceResponse(broadcast.sse("news"))``.

        ``event`` sets the SSE event name (default: none). With ``json_data=True`` the message is
        parsed as JSON before it's sent, so dicts arrive as JSON objects either way.
        """
        async with self.subscribe(channel) as sub:
            async for message in sub:
                yield SSEEvent(data=message.json() if json_data else message.data, event=event)

    def info(self) -> dict[str, Any]:
        return {
            "backend": self.kind,
            "connected": self.connected,
            "channels": sorted(self._subscribers),
            "subscribers": sum(len(v) for v in self._subscribers.values()),
            "published": self.published,
            "delivered": self.delivered,
            "dropped": self.dropped,
            "relays": len(self._relays),
        }
