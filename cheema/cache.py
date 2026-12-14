from __future__ import annotations

import asyncio
import heapq
import inspect
import time
from collections import OrderedDict
from typing import Any, Callable, Optional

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

    def _lookup(self, key: str) -> Any:
        entry = self._store.get(key)
        if entry is None:
            return _MISSING
        expires_at, value = entry
        if expires_at is not None and expires_at <= self._clock():
            del self._store[key]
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

    async def set(self, key: str, value: Any, *, ttl: Optional[float] = None) -> None:
        now = self._clock()
        expires_at = (now + ttl) if ttl is not None else None
        self._store[key] = (expires_at, value)
        self._store.move_to_end(key)
        self._sets += 1
        if expires_at is not None:
            self._seq += 1
            heapq.heappush(self._expiry_heap, (expires_at, self._seq, key))
            if len(self._expiry_heap) > 2 * len(self._store) + 64:
                self._rebuild_heap()
        if self.sweep_interval is not None and now - self._last_sweep >= self.sweep_interval:
            self._sweep_expired(now)
        self._prune()

    async def delete(self, key: str) -> None:
        self._store.pop(key, None)

    async def clear(self) -> None:
        self._store.clear()
        self._expiry_heap.clear()

    async def get_or_set(self, key: str, factory: Callable[[], Any], *, ttl: Optional[float] = None) -> Any:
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
            await self.set(key, value, ttl=ttl)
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
        """Counters since the cache was created: hits, misses, sets, evictions, expirations, size."""
        return {
            "hits": self._hits,
            "misses": self._misses,
            "sets": self._sets,
            "evictions": self._evictions,
            "expirations": self._expirations,
            "size": len(self._store),
            "max_entries": self.max_entries,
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
                del self._store[key]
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
            self._store.popitem(last=False)
            self._evictions += 1
            excess -= 1
