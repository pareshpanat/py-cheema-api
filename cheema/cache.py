from __future__ import annotations

import asyncio
import functools
import hashlib
import heapq
import inspect
import itertools
import os
import secrets
import time
import weakref
from collections import OrderedDict, deque
from dataclasses import dataclass, field, is_dataclass
from dataclasses import fields as dataclass_fields
from datetime import date, timedelta
from datetime import time as clock_time
from decimal import Decimal
from enum import Enum
from typing import Any, Callable, Iterable, Optional, Protocol, Union, runtime_checkable
from uuid import UUID

_MISSING = object()


class _Load:
    """A value being worked out, and what was cleared in the meantime."""

    __slots__ = ("key", "tags", "future", "cleared", "cleared_keys", "cleared_tags", "cleared_prefixes", "__weakref__")

    def __init__(self, key: Optional[str] = None, tags: Iterable[str] = (), future: Any = None):
        self.key = key
        self.tags = tags
        self.future = future
        self.cleared = False
        self.cleared_keys: set[str] = set()
        self.cleared_tags: set[str] = set()
        self.cleared_prefixes: set[str] = set()

    def outdated(self, key: str, tags: Iterable[str]) -> bool:
        return (
            self.cleared
            or key in self.cleared_keys
            or any(t in self.cleared_tags for t in tags)
            or any(key.startswith(p) for p in self.cleared_prefixes)
        )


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
      every entry with a tag, or every key that starts with a prefix. A value that was being
      worked out at that moment is not stored either, since it may be out of date.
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
        self._loads: "weakref.WeakSet[_Load]" = weakref.WeakSet()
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

    def _begin_load(self, key: Optional[str] = None, tags: Iterable[str] = (), future: Any = None) -> _Load:
        load = _Load(key, tags, future)
        self._loads.add(load)
        return load

    def _mark_loads(self, *, keys: Iterable[str] = (), tags: Iterable[str] = (), prefix: Optional[str] = None, everything: bool = False) -> None:
        """Tell the loads that are running what has been cleared, so they don't store it again."""
        for load in list(self._loads):
            load.cleared = load.cleared or everything
            load.cleared_keys.update(keys)
            load.cleared_tags.update(tags)
            if prefix is not None:
                load.cleared_prefixes.add(prefix)
            if load.key is not None and self._inflight.get(load.key) is load.future and load.outdated(load.key, load.tags):
                del self._inflight[load.key]  # whoever asks from now on gets a new value

    async def delete(self, key: str) -> None:
        self._remove(key)
        if self._loads:
            self._mark_loads(keys=(key,))

    async def clear(self) -> None:
        if self._loads:
            self._mark_loads(everything=True)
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
        if self._loads:
            self._mark_loads(tags=[str(t) for t in wanted], prefix=prefix)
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
        tags = tuple(str(t) for t in tags or ())
        load = self._begin_load(key, tags, future)
        try:
            value = factory()
            if inspect.isawaitable(value):
                value = await value
            if not load.outdated(key, tags):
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
            self._loads.discard(load)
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
      method, the host, the path and the query string with its parameters sorted by name.
    - ``vary``: request headers that change the response, such as ``["accept-language"]``.
      Headers named in a response's own ``Vary`` header are added automatically, and a
      response with ``Vary: *`` is not cached.
    - ``tags``: tags for the stored response (or a function of the request that returns
      them), so ``await app.cache.invalidate(tag="products")`` can clear it after a write.
    - ``cache_control``: a ``Cache-Control`` value to add when the response has none.
      ``True`` means ``max-age=<ttl>``.
    - ``etag``: add an ``ETag`` to cached responses and answer a matching ``If-None-Match``
      with ``304 Not Modified`` (for 2xx responses).
    - ``statuses``: which status codes are stored (``200`` by default). Only responses that the
      handler returns count: an error that it raises is not stored.
    - ``skip_authorized``: don't cache requests that send an ``Authorization`` or
      ``Cookie`` header, since their responses are usually per user. Pass ``False``
      with a ``key`` or ``vary`` that includes the user if you want them cached.
    - ``backend``: a cache to use instead of ``app.cache``.

    Only ``GET`` and ``HEAD`` requests are cached. Streamed and file responses, responses
    with a background task, and responses that set cookies or send ``Cache-Control:
    no-store`` or ``private`` are never stored. Nor are those whose handler changed the
    session, or that hold the visitor's CSRF token.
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


# An object without a repr of its own shows its memory address, which Python gives to another
# object later. In a cache key such an object gets a token instead, which is never given again.
_PROCESS = secrets.token_hex(4)
_numbers = itertools.count(1)
_tokens: dict[int, tuple[Callable[[], Any], str]] = {}  # by id()
_held: OrderedDict[int, Any] = OrderedDict()  # objects that can't be weakly referenced
_HELD_LIMIT = 256
_gone: deque[str] = deque()  # tokens of objects that are no more
_token_stores: "weakref.WeakSet[MemoryCache]" = weakref.WeakSet()
_PLAIN_ARGUMENTS = frozenset((str, int, float, bool, bytes, type(None)))
_TOKEN_TAG = "cheema:object:"


def _object_token(value: Any) -> str:
    """A short name for this very object, as long as it lives."""
    place = id(value)
    known = _tokens.get(place)
    if known is not None and known[0]() is value:
        if place in _held:
            _held.move_to_end(place)
        return known[1]
    token = f"{_PROCESS}{os.getpid():x}.{next(_numbers)}"

    def forget(_ref: Any = None) -> None:
        # Can run in the middle of anything, so the cache entries are dropped later.
        found = _tokens.get(place)
        if found is not None and found[1] == token:
            del _tokens[place]
        _gone.append(token)

    try:
        _tokens[place] = (weakref.ref(value, forget), token)
    except TypeError:
        _tokens[place] = (lambda: value, token)
        _held[place] = value
        if len(_held) > _HELD_LIMIT:
            oldest, _value = _held.popitem(last=False)
            _gone.append(_tokens.pop(oldest)[1])
    return token


def _drop_gone() -> None:
    """Remove the results of objects that are gone: nobody can ask for them any more."""
    while _gone:
        try:
            tag = _TOKEN_TAG + _gone.popleft()
        except IndexError:  # another thread was faster
            return
        for store in list(_token_stores):
            for key in list(store._tags.get(tag, ())):
                store._remove(key)


def _cache_key_part(value: Any, tokens: Optional[list[str]] = None, depth: int = 0) -> str:
    """``value`` as text for a cache key. ``tokens`` collects those of the objects in it."""
    text = repr(value)
    if value.__class__ not in _PLAIN_ARGUMENTS and " at 0x" in text:
        text = _identity_text(value, tokens if tokens is not None else [], depth + 1)
    if len(text) > 200:
        return "h:" + hashlib.blake2b(text.encode("utf-8", "backslashreplace"), digest_size=16).hexdigest()
    return text


def _identity_text(value: Any, tokens: list[str], depth: int) -> str:
    cls = value.__class__
    if depth < 20:  # a list can hold itself
        if inspect.ismethod(value):
            return f"{_cache_key_part(value.__self__, tokens, depth)}.{_cache_key_part(value.__func__, tokens, depth)}"
        if cls in (list, tuple, set, frozenset):
            parts = [_cache_key_part(v, tokens, depth) for v in value]
            return f"{cls.__name__}({','.join(parts if cls in (list, tuple) else sorted(parts))})"
        if cls is dict:
            return f"dict({','.join(f'{_cache_key_part(k, tokens, depth)}:{_cache_key_part(v, tokens, depth)}' for k, v in value.items())})"
        if is_dataclass(value) and not isinstance(value, type):
            named = (f"{f.name}={_cache_key_part(getattr(value, f.name, None), tokens, depth)}" for f in dataclass_fields(value) if f.repr)
            return f"{cls.__module__}.{cls.__qualname__}({','.join(named)})"
    token = _object_token(value)
    tokens.append(token)
    return f"<{cls.__module__}.{cls.__qualname__} {token}>"


def _is_plain_value(value: Any) -> bool:
    if isinstance(value, (tuple, frozenset)):
        return all(_is_plain_value(v) for v in value)
    return value.__class__ in _PLAIN_ARGUMENTS or isinstance(value, (Decimal, UUID, date, clock_time, timedelta, Enum))


_first_closures: dict[str, list[str]] = {}


def _closure_text(fn: Any, name: str, wrapper: Any, tokens: list[str]) -> str:
    """What sets this function apart from others that the same code made, such as its tenant.

    Simple values count as they are. For other objects the first function keeps the plain name,
    so an app made once by a factory has the same keys in every worker.
    """
    parts: list[str] = []
    for variable, cell in zip(fn.__code__.co_freevars, fn.__closure__ or ()):
        try:
            value = cell.cell_contents
        except ValueError:  # not assigned yet
            continue
        if value is wrapper:
            continue
        if _is_plain_value(value):
            parts.append(f"{variable}={_cache_key_part(value)}")
        else:
            tokens.append(_object_token(value))
    if tokens and _first_closures.setdefault(name, list(tokens)) != tokens:
        parts.append("#" + ".".join(tokens))
    return f"[{','.join(parts)}]" if parts else ""


def _argument_order(fn: Any) -> Callable[[tuple, dict], list[Any]]:
    """Puts the arguments of a call in the order of the signature, with defaults filled in, so that
    ``f("EUR")`` and ``f(currency="EUR")`` are one entry. Raises ``TypeError`` if they don't fit."""
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):
        def unknown(args: tuple, kwargs: dict) -> list[Any]:
            raise TypeError("no signature")
        return unknown
    params = list(signature.parameters.values())
    if any(p.kind not in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY) for p in params):
        def bound(args: tuple, kwargs: dict) -> list[Any]:
            found = signature.bind(*args, **kwargs)
            found.apply_defaults()
            return [sorted(found.arguments[p.name].items()) if p.kind is p.VAR_KEYWORD else found.arguments[p.name] for p in params]
        return bound
    names = [p.name for p in params]
    defaults = {p.name: p.default for p in params if p.default is not p.empty}
    positional = sum(p.kind is p.POSITIONAL_OR_KEYWORD for p in params)

    def ordered(args: tuple, kwargs: dict) -> list[Any]:
        values = list(args)
        if len(args) > positional:
            raise TypeError("too many arguments")
        named = 0
        for name in names[len(args):]:
            if name in kwargs:
                values.append(kwargs[name])
                named += 1
            elif name in defaults:
                values.append(defaults[name])
            else:
                raise TypeError("missing argument")
        if named != len(kwargs):
            raise TypeError("unexpected argument")
        return values

    return ordered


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
    you pass ``key=``, a function that takes the same arguments and returns a string. An
    object without a ``repr`` of its own, such as the ``self`` of most classes, has results of
    its own for as long as it lives. So has each function that a function makes, when it uses
    variables of that function, unless you name it with ``namespace=``. With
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
        name = f"cheema:fn:{namespace or (fn.__module__ + '.' + fn.__qualname__)}"
        order = _argument_order(fn)
        made_by_function = not namespace and bool(getattr(fn, "__closure__", None)) and "<locals>" in fn.__qualname__
        fixed: Optional[tuple[str, list[str]]] = None if made_by_function else (name + ":", [])

        def prefix() -> tuple[str, list[str]]:
            nonlocal fixed
            if fixed is None:  # at the first call, when the variables around the function are set
                tokens: list[str] = []
                fixed = (name + _closure_text(fn, name, wrapper, tokens) + ":", tokens)
            return fixed

        def make_key(args, kwargs) -> tuple[str, list[str]]:
            """The key, and the tokens of the objects it stands on."""
            start, tokens = prefix()
            if key is not None:
                return start + str(key(*args, **kwargs)), tokens
            tokens = list(tokens)
            try:
                parts = [_cache_key_part(a, tokens) for a in order(args, kwargs)]
            except TypeError:
                parts = [_cache_key_part(a, tokens) for a in args]
                parts += [f"{k}={_cache_key_part(v, tokens)}" for k, v in sorted(kwargs.items())]
            return start + ",".join(parts), tokens

        def backend() -> CacheBackend:
            return cache if cache is not None else default_cache

        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            store = backend()
            if _gone:
                _drop_gone()
            cache_key, tokens = make_key(args, kwargs)
            entry_tags = tuple(tags(*args, **kwargs) if callable(tags) else tags)
            if isinstance(store, MemoryCache):
                if tokens:
                    _token_stores.add(store)
                    entry_tags += tuple(_TOKEN_TAG + t for t in tokens)
                return await store.get_or_set(cache_key, lambda: fn(*args, **kwargs), ttl=ttl, tags=entry_tags)
            hit = await store.get(cache_key, _MISSING)
            if hit is not _MISSING:
                return hit
            value = await fn(*args, **kwargs)
            await store.set(cache_key, value, ttl=ttl, tags=entry_tags)
            return value

        async def invalidate(*args, **kwargs) -> None:
            await backend().delete(make_key(args, kwargs)[0])

        async def cache_clear() -> int:
            return await backend().invalidate(prefix=prefix()[0])

        wrapper.invalidate = invalidate  # type: ignore[attr-defined]
        wrapper.cache_clear = cache_clear  # type: ignore[attr-defined]
        wrapper.cache_key = lambda *a, **kw: make_key(a, kw)[0]  # type: ignore[attr-defined]
        return wrapper

    return deco
