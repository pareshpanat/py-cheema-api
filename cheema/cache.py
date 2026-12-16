from __future__ import annotations

import asyncio
import functools
import hashlib
import heapq
import inspect
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional, Protocol, Union, runtime_checkable

_MISSING = object()


class MemoryCache:
    """In-process key-value cache with per-entry TTL and least-recently-used eviction.

    Default backend for ResponseCacheMiddleware, and usable directly by app code.

    - When the cache is full, expired entries go first; after that the entry that was
      read or written longest ago is evicted. No operation scans the whole cache.
    - Expired entries are removed when they are read, when the cache is full, by
      :meth:`sweep`, and every ``sweep_interval`` seconds during writes if you set one.
    - :meth:`get_or_set` runs the factory once per key even when many callers ask for
      the same missing key at the same time; the others wait for that result.
    - :meth:`stats` reports hits, misses, sets, evictions, expirations and size.
    - Entries can carry tags (``set(..., tags=["products"])``); :meth:`invalidate` removes
      every entry with a tag, or every key that starts with a prefix.
    """

    def __init__(self, *, max_entries: int = 1024, sweep_interval: Optional[float] = None, clock: Callable[[], float] = time.monotonic):
        self.max_entries = int(max_entries)
        self.sweep_interval = sweep_interval
        self._clock = clock
        self._store: OrderedDict[str, tuple[Optional[float], Any]] = OrderedDict()
        self._expiry_heap: list[tuple[float, int, str]] = []
        self._seq = 0
        self._last_sweep = clock()
        self._inflight: dict[str, asyncio.Future] = {}
        self._hits = 0
        self._misses = 0
        self._sets = 0
        self._evictions = 0
        self._expirations = 0
        self._tags: dict[str, set[str]] = {}
        self._key_tags: dict[str, tuple[str, ...]] = {}

    def _forget_tags(self, key: str) -> None:
        tags = self._key_tags.pop(key, None)
        if not tags:
            return
        for tag in tags:
            keys = self._tags.get(tag)
            if keys is not None:
                keys.discard(key)
                if not keys:
                    del self._tags[tag]

    def _remove(self, key: str) -> bool:
        if self._store.pop(key, None) is None:
            return False
        if self._key_tags:
            self._forget_tags(key)
        return True

    def _lookup(self, key: str) -> Any:
        entry = self._store.get(key)
        if entry is None:
            return _MISSING
        expires_at, value = entry
        if expires_at is not None and expires_at <= self._clock():
            self._remove(key)
            self._expirations += 1
            return _MISSING
        self._store.move_to_end(key)
        return value

    async def get(self, key: str, default: Any = None) -> Any:
        value = self._lookup(key)
        if value is _MISSING:
            self._misses += 1
            return default
        self._hits += 1
        return value

    async def set(self, key: str, value: Any, *, ttl: Optional[float] = None, tags: Optional[Iterable[str]] = None) -> None:
        now = self._clock()
        expires_at = (now + ttl) if ttl is not None else None
        self._store[key] = (expires_at, value)
        self._store.move_to_end(key)
        self._sets += 1
        if self._key_tags:
            self._forget_tags(key)
        if tags:
            tag_tuple = tuple(dict.fromkeys(str(t) for t in tags))
            self._key_tags[key] = tag_tuple
            for tag in tag_tuple:
                self._tags.setdefault(tag, set()).add(key)
        if expires_at is not None:
            self._seq += 1
            heapq.heappush(self._expiry_heap, (expires_at, self._seq, key))
            if len(self._expiry_heap) > 2 * len(self._store) + 64:
                self._rebuild_heap()
        if self.sweep_interval is not None and now - self._last_sweep >= self.sweep_interval:
            self._sweep_expired(now)
        self._prune()

    async def delete(self, key: str) -> None:
        self._remove(key)

    async def clear(self) -> None:
        self._store.clear()
        self._expiry_heap.clear()
        self._tags.clear()
        self._key_tags.clear()

    async def invalidate(self, *, tag: Optional[str] = None, tags: Optional[Iterable[str]] = None, prefix: Optional[str] = None) -> int:
        """Remove every entry that has ``tag`` (or any of ``tags``), or whose key starts with ``prefix``.

        Returns how many entries were removed. A prefix scans the keys; tags do not.
        """
        wanted = [*(tags or ()), *([tag] if tag is not None else [])]
        keys: set[str] = set()
        for t in wanted:
            keys |= self._tags.get(str(t), set())
        if prefix is not None:
            keys |= {k for k in self._store if k.startswith(prefix)}
        removed = 0
        for key in list(keys):
            if self._remove(key):
                removed += 1
        return removed

    async def get_or_set(self, key: str, factory: Callable[[], Any], *, ttl: Optional[float] = None, tags: Optional[Iterable[str]] = None) -> Any:
        while True:
            value = self._lookup(key)
            if value is not _MISSING:
                self._hits += 1
                return value
            pending = self._inflight.get(key)
            if pending is None:
                break
            try:
                return await asyncio.shield(pending)
            except asyncio.CancelledError:
                if not pending.cancelled():
                    raise
                # The caller computing the value was cancelled; look again and maybe compute it here.
        self._misses += 1
        future = asyncio.get_running_loop().create_future()
        self._inflight[key] = future
        try:
            value = factory()
            if inspect.isawaitable(value):
                value = await value
            await self.set(key, value, ttl=ttl, tags=tags)
        except asyncio.CancelledError:
            future.cancel()
            raise
        except BaseException as exc:
            future.set_exception(exc)
            future.exception()  # mark as retrieved, so an unwatched failure logs no warning
            raise
        else:
            future.set_result(value)
            return value
        finally:
            if self._inflight.get(key) is future:
                del self._inflight[key]

    async def sweep(self) -> int:
        """Remove every expired entry now. Returns how many were removed."""
        return self._sweep_expired(self._clock())

    def stats(self) -> dict[str, int]:
        """Counters since the cache was created (hits, misses, sets, evictions, expirations), plus size, max_entries and tags in use."""
        return {
            "hits": self._hits,
            "misses": self._misses,
            "sets": self._sets,
            "evictions": self._evictions,
            "expirations": self._expirations,
            "size": len(self._store),
            "max_entries": self.max_entries,
            "tags": len(self._tags),
        }

    def _rebuild_heap(self):
        self._expiry_heap = [(exp, i, k) for i, (k, (exp, _v)) in enumerate(self._store.items()) if exp is not None]
        heapq.heapify(self._expiry_heap)
        self._seq = len(self._store)

    def _sweep_expired(self, now: float, limit: Optional[int] = None) -> int:
        self._last_sweep = now
        removed = 0
        heap = self._expiry_heap
        while heap and heap[0][0] <= now:
            expires_at, _seq, key = heapq.heappop(heap)
            entry = self._store.get(key)
            if entry is not None and entry[0] == expires_at:
                self._remove(key)
                self._expirations += 1
                removed += 1
                if limit is not None and removed >= limit:
                    break
        return removed

    def _prune(self):
        excess = len(self._store) - self.max_entries
        if excess <= 0:
            return
        excess -= self._sweep_expired(self._clock(), limit=excess)
        while excess > 0 and self._store:
            key, _entry = self._store.popitem(last=False)
            if self._key_tags:
                self._forget_tags(key)
            self._evictions += 1
            excess -= 1


@runtime_checkable
class CacheBackend(Protocol):
    """What route caching and :func:`cached` need from a cache. :class:`MemoryCache` is one."""

    async def get(self, key: str, default: Any = None) -> Any: ...

    async def set(self, key: str, value: Any, *, ttl: Optional[float] = None, tags: Optional[Iterable[str]] = None) -> None: ...

    async def delete(self, key: str) -> None: ...

    async def invalidate(self, *, tag: Optional[str] = None, tags: Optional[Iterable[str]] = None, prefix: Optional[str] = None) -> int: ...


default_cache = MemoryCache(max_entries=4096)
"""The process-wide cache used by ``@cached`` and by route caching unless you pass another one.

``Cheema()`` uses it as ``app.cache`` too, so ``await app.cache.invalidate(tag="products")``
clears route responses and ``@cached`` results that share the tag.
"""


def make_etag(data: Union[bytes, bytearray, memoryview, str], *, weak: bool = False) -> str:
    """A strong (or weak) entity tag for a response body: a quoted hash of its bytes."""
    raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    digest = hashlib.blake2b(raw, digest_size=16).hexdigest()
    return f'W/"{digest}"' if weak else f'"{digest}"'


def etag_matches(if_none_match: Optional[str], etag: Optional[str]) -> bool:
    """Whether an ``If-None-Match`` header matches ``etag``, using the weak comparison RFC 9110 asks for."""
    if not if_none_match or not etag:
        return False
    value = if_none_match.strip()
    if value == "*":
        return True
    target = etag[2:] if etag.startswith("W/") else etag
    for candidate in value.split(","):
        candidate = candidate.strip()
        if candidate.startswith("W/"):
            candidate = candidate[2:]
        if candidate == target:
            return True
    return False


@dataclass(slots=True)
class RouteCache:
    """Per-route response caching options, for ``@app.get(path, cache=RouteCache(...))``.

    ``cache=60`` on a route is short for ``RouteCache(ttl=60)``, and ``cache=True`` for
    ``RouteCache()``.

    - ``ttl``: seconds to keep a response.
    - ``key``: a function of the request that returns the cache key. The default is the
      method, the path and the query string with its parameters sorted.
    - ``vary``: request headers that change the response, such as ``["accept-language"]``.
      Headers named in a response's own ``Vary`` header are added automatically, and a
      response with ``Vary: *`` is not cached.
    - ``tags``: tags for the stored response (or a function of the request that returns
      them), so ``await app.cache.invalidate(tag="products")`` can clear it after a write.
    - ``cache_control``: a ``Cache-Control`` value to add when the response has none.
      ``True`` means ``max-age=<ttl>``.
    - ``etag``: add an ``ETag`` to cached responses and answer a matching ``If-None-Match``
      with ``304 Not Modified``.
    - ``statuses``: which status codes are stored (``200`` by default).
    - ``skip_authorized``: don't cache requests that send an ``Authorization`` or
      ``Cookie`` header, since their responses are usually per user. Pass ``False``
      with a ``key`` or ``vary`` that includes the user if you want them cached.
    - ``backend``: a cache to use instead of ``app.cache``.

    Only ``GET`` and ``HEAD`` requests are cached. Streamed and file responses, responses
    with a background task, and responses that set cookies or send ``Cache-Control:
    no-store`` or ``private`` are never stored.
    """

    ttl: Optional[float] = 60.0
    key: Optional[Callable[[Any], str]] = None
    vary: tuple[str, ...] = ()
    tags: Union[Iterable[str], Callable[[Any], Iterable[str]]] = ()
    cache_control: Union[str, bool, None] = None
    etag: bool = True
    statuses: frozenset[int] = field(default_factory=lambda: frozenset({200}))
    skip_authorized: bool = True
    backend: Optional[CacheBackend] = None

    def __post_init__(self):
        self.vary = tuple(dict.fromkeys(str(h).lower() for h in (self.vary or ())))
        self.statuses = frozenset(int(s) for s in self.statuses)

    @classmethod
    def coerce(cls, value: Any) -> Optional["RouteCache"]:
        if value is None or value is False:
            return None
        if value is True:
            return cls()
        if isinstance(value, RouteCache):
            return value
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if value <= 0:
                raise ValueError("cache= must be a positive number of seconds")
            return cls(ttl=float(value))
        raise TypeError("cache= takes a number of seconds, True or a RouteCache(...)")

    def cache_control_value(self) -> Optional[str]:
        if self.cache_control is True:
            return f"max-age={int(self.ttl)}" if self.ttl is not None else None
        if isinstance(self.cache_control, str) and self.cache_control:
            return self.cache_control
        return None

    def tags_for(self, request: Any) -> tuple[str, ...]:
        tags = self.tags(request) if callable(self.tags) else self.tags
        return tuple(str(t) for t in (tags or ()))


def _cache_key_part(value: Any) -> str:
    text = repr(value)
    if len(text) > 200:
        return "h:" + hashlib.blake2b(text.encode("utf-8", "backslashreplace"), digest_size=16).hexdigest()
    return text


def cached(
    ttl: Optional[float] = 60.0,
    *,
    key: Optional[Callable[..., str]] = None,
    tags: Union[Iterable[str], Callable[..., Iterable[str]]] = (),
    cache: Optional[CacheBackend] = None,
    namespace: Optional[str] = None,
):
    """Cache the result of an async function, such as a slow lookup, for ``ttl`` seconds.

    The key is the function's module and name plus its arguments (their ``repr``), unless
    you pass ``key=``, a function that takes the same arguments and returns a string. With
    a :class:`MemoryCache` (the default is :data:`default_cache`) many callers asking for the
    same missing value at once run the function only once. Exceptions are not cached.

    The wrapped function gains ``await fn.invalidate(*args, **kwargs)`` for one set of
    arguments, and ``await fn.cache_clear()`` for all of them. ``tags`` (or a function of the
    arguments that returns tags) lets ``cache.invalidate(tag=...)`` clear results together
    with cached routes.
    """
    if callable(ttl) and not isinstance(ttl, (int, float)):
        raise TypeError("use @cached() or @cached(ttl=...), with parentheses")

    def deco(fn):
        if not inspect.iscoroutinefunction(fn):
            raise TypeError("@cached works on async functions")
        prefix = f"cheema:fn:{namespace or (fn.__module__ + '.' + fn.__qualname__)}:"

        def make_key(args, kwargs) -> str:
            if key is not None:
                return prefix + str(key(*args, **kwargs))
            parts = [_cache_key_part(a) for a in args]
            parts += [f"{k}={_cache_key_part(v)}" for k, v in sorted(kwargs.items())]
            return prefix + ",".join(parts)

        def backend() -> CacheBackend:
            return cache if cache is not None else default_cache

        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            store = backend()
            cache_key = make_key(args, kwargs)
            entry_tags = tuple(tags(*args, **kwargs) if callable(tags) else tags)
            if isinstance(store, MemoryCache):
                return await store.get_or_set(cache_key, lambda: fn(*args, **kwargs), ttl=ttl, tags=entry_tags)
            hit = await store.get(cache_key, _MISSING)
            if hit is not _MISSING:
                return hit
            value = await fn(*args, **kwargs)
            await store.set(cache_key, value, ttl=ttl, tags=entry_tags)
            return value

        async def invalidate(*args, **kwargs) -> None:
            await backend().delete(make_key(args, kwargs))

        async def cache_clear() -> int:
            return await backend().invalidate(prefix=prefix)

        wrapper.invalidate = invalidate  # type: ignore[attr-defined]
        wrapper.cache_clear = cache_clear  # type: ignore[attr-defined]
        wrapper.cache_key = lambda *a, **kw: make_key(a, kw)  # type: ignore[attr-defined]
        return wrapper

    return deco
