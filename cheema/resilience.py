"""Retry, timeout, circuit breaker and concurrency limits, with the standard library only.

These guard calls to things that can be slow or down: another HTTP service, a
database, a broker. Each works on plain functions and ``async def`` functions. On a function
with ``yield`` a breaker or bulkhead covers the whole stream, from the call to its end::

    from cheema import CircuitBreaker, bulkhead, retry, timeout

    payments = CircuitBreaker("payments", failure_threshold=5, reset_timeout=30)

    @payments
    @retry(attempts=3, on=ConnectionError)
    @timeout(2.0)
    async def charge(order_id: str) -> dict: ...

Errors map to HTTP responses when they reach a route: an open circuit or a full
bulkhead becomes ``503`` with ``Retry-After``, and a timeout becomes ``504``.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import math
import random
import threading
import time
import types
import warnings
import weakref
from typing import Any, Awaitable, Callable, Optional, TypeVar, Union

from .errors import HTTPError
from .logs import log_event

__all__ = [
    "Bulkhead",
    "BulkheadFullError",
    "CircuitBreaker",
    "CircuitOpenError",
    "TimeLimitError",
    "bulkhead",
    "bulkheads",
    "circuit_breakers",
    "retry",
    "timeout",
]

F = TypeVar("F", bound=Callable[..., Any])
ExcTypes = Union[type[BaseException], tuple[type[BaseException], ...]]

_POLL_INTERVAL = 0.01
_GOES_ON = (types.CoroutineType, types.GeneratorType, types.AsyncGeneratorType)
_LONGEST_WAIT = 2**31 - 1  # seconds named for a circuit that stays open until reset()


def _as_tuple(types: ExcTypes) -> tuple[type[BaseException], ...]:
    if isinstance(types, tuple):
        return types
    return (types,)


def _func_name(func: Callable[..., Any]) -> str:
    return getattr(func, "__qualname__", None) or getattr(func, "__name__", None) or repr(func)


def _is_async(func: Callable[..., Any]) -> bool:
    return inspect.iscoroutinefunction(func) or inspect.iscoroutinefunction(getattr(func, "__call__", None))


def _yields(func: Callable[..., Any]) -> Optional[str]:
    """``"async"`` or ``"plain"`` for a function with ``yield``, also when it is guarded here already."""
    if inspect.isasyncgenfunction(func):
        return "async"
    if inspect.isgeneratorfunction(func):
        return "plain"
    return getattr(func, "_cheema_yields", None)


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _relay(gen: Any, first: Callable[[], None], end: Callable[[Optional[BaseException]], None]) -> Any:
    """Pass everything on to ``gen`` and back, and report its first item and its end."""
    outcome: Optional[BaseException] = None
    try:
        item = next(gen)
        first()
        while True:
            try:
                sent = yield item
            except GeneratorExit:
                raise
            except BaseException as exc:
                item = gen.throw(exc)
            else:
                item = gen.send(sent)
    except StopIteration as stop:
        return stop.value
    except BaseException as exc:
        outcome = exc
        raise
    finally:
        try:
            gen.close()
        finally:
            end(outcome)
            outcome = None  # don't keep the traceback, and this frame, alive


async def _relay_async(gen: Any, begin: Optional[Callable[[], Awaitable[None]]], first: Callable[[], None], end: Callable[[Optional[BaseException]], None]) -> Any:
    outcome: Optional[BaseException] = None
    try:
        if begin is not None:
            await begin()
        item = await anext(gen)
        first()
        while True:
            try:
                sent = yield item
            except GeneratorExit:
                raise
            except BaseException as exc:
                item = await gen.athrow(exc)
            else:
                item = await gen.asend(sent)
    except StopAsyncIteration:
        return
    except BaseException as exc:
        outcome = exc
        raise
    finally:
        try:
            await gen.aclose()
        finally:
            end(outcome)
            outcome = None


async def _relay_result(coro: Any, end: Callable[[Optional[BaseException]], None]) -> Any:
    try:
        result = await coro
    except BaseException as exc:
        end(exc)
        raise
    end(None)
    return result


def _goes_on(result: Any) -> bool:
    return isinstance(result, _GOES_ON) or asyncio.isfuture(result)


def _until_done(
    func: Callable[..., Any],
    result: Any,
    end: Callable[[Optional[BaseException]], None],
    *,
    first: Callable[[], None] = lambda: None,
    begin: Optional[Callable[[], Awaitable[None]]] = None,
) -> Any:
    """Call ``end`` (once) when what ``func`` returned is over: at once for an ordinary value, and for
    a generator, coroutine or future when that ends. ``end`` gets the exception, or ``None``."""
    if asyncio.isfuture(result):
        result.add_done_callback(lambda f: end(asyncio.CancelledError() if f.cancelled() else f.exception()))
        return result
    ended = False

    def once(exc: Optional[BaseException]) -> None:
        nonlocal ended
        if not ended:
            ended = True
            end(exc)

    if inspect.iscoroutine(result):
        guarded: Any = _relay_result(result, once)
    elif inspect.isasyncgen(result) and _yields(func):
        guarded = _relay_async(result, begin, first, once)
    elif inspect.isgenerator(result) and _yields(func):
        guarded = _relay(result, first, once)
    else:
        once(None)
        return result
    # One that is dropped before it starts never runs its own ``finally``.
    weakref.finalize(guarded, once, GeneratorExit()).atexit = False
    return guarded


# --------------------------------------------------------------------------- errors


class CircuitOpenError(HTTPError):
    """Raised instead of calling through an open circuit breaker. Becomes ``503``."""

    def __init__(self, name: str, retry_after: float):
        self.circuit = name
        self.retry_after = max(0.0, float(retry_after))
        seconds = max(1, math.ceil(min(self.retry_after, _LONGEST_WAIT)))
        super().__init__(
            503,
            "Service Unavailable",
            {"circuit": name, "retry_after": seconds},
            headers={"Retry-After": str(seconds)},
        )

    def __str__(self) -> str:
        return f"circuit {self.circuit!r} is open; retry in {self.retry_after:.1f}s"


class BulkheadFullError(HTTPError):
    """Raised when a bulkhead has no free slot. Becomes ``503``."""

    def __init__(self, name: str, max_concurrent: int):
        self.bulkhead = name
        self.max_concurrent = max_concurrent
        super().__init__(
            503,
            "Service Unavailable",
            {"bulkhead": name, "max_concurrent": max_concurrent},
            headers={"Retry-After": "1"},
        )

    def __str__(self) -> str:
        return f"bulkhead {self.bulkhead!r} is full ({self.max_concurrent} running)"


class TimeLimitError(HTTPError, TimeoutError):
    """Raised by ``timeout()`` when the time runs out. Becomes ``504``.

    It is a ``TimeoutError`` too, so ``except TimeoutError`` still catches it.
    """

    def __init__(self, seconds: float, name: Optional[str] = None):
        self.seconds = float(seconds)
        self.name = name
        detail: dict[str, Any] = {"seconds": self.seconds}
        if name:
            detail["call"] = name
        super().__init__(504, "Gateway Timeout", detail)

    def __str__(self) -> str:
        what = f"{self.name} " if self.name else ""
        return f"{what}took longer than {self.seconds:g}s"


# --------------------------------------------------------------------------- retry


def _backoff_delay(attempt: int, backoff: float, multiplier: float, max_backoff: float, jitter: bool) -> float:
    try:
        delay = min(max_backoff, backoff * (multiplier ** (attempt - 1)))
    except OverflowError:  # after about a thousand retries
        delay = max_backoff if backoff else 0.0
    if jitter and delay > 0:
        delay = random.uniform(delay / 2, delay)
    return max(0.0, delay)


def _run_callback(callback: Awaitable[Any], name: str) -> None:
    """Finish an async ``on_retry`` for a plain function, which can't await it."""

    async def finish() -> None:
        await callback

    if not _on_event_loop():
        try:
            asyncio.run(finish())
        except Exception as exc:  # it may use something that belongs to the app's own event loop
            log_event("retry.callback_failed", level=40, call=name, error_kind=type(exc).__name__, error_message=str(exc)[:200])
        return
    if inspect.iscoroutine(callback):
        callback.close()
    warnings.warn(f"on_retry of {name} is async, and {name} is a plain function called on the event loop, so on_retry didn't run; use a plain on_retry or an async function", RuntimeWarning, stacklevel=3)


def retry(
    attempts: Union[int, Callable[..., Any]] = 3,
    *,
    on: ExcTypes = Exception,
    backoff: float = 0.2,
    multiplier: float = 2.0,
    max_backoff: float = 10.0,
    jitter: bool = True,
    retry_if: Optional[Callable[[BaseException], bool]] = None,
    on_retry: Optional[Callable[[int, BaseException, float], Any]] = None,
) -> Any:
    """Call the function again when it raises, waiting longer each time.

    ``attempts`` counts the first call, so ``attempts=3`` means up to two
    retries. The wait before retry ``n`` is ``backoff * multiplier ** (n - 1)``
    seconds, capped at ``max_backoff``; ``jitter`` picks a random point in the
    upper half of that wait so many callers don't retry at the same moment.

    Only exceptions matching ``on`` are retried, and only when ``retry_if``
    (if given) returns true. ``CircuitOpenError`` and ``BulkheadFullError`` are
    never retried unless you name them in ``on``, since retrying straight away
    can't help. ``on_retry(attempt, exc, delay)`` runs before each wait. With an async
    ``on_retry``, decorate an async function: for a plain one it runs on an event loop of its
    own, and not at all when that plain function was called on the event loop.

    A stream can't be taken back once it has started, so a function with ``yield`` is not
    retried: put ``@retry`` on a function that opens the connection, and call that in it.

    Use it bare (``@retry``) or with options (``@retry(attempts=5)``).
    """
    if callable(attempts):
        return retry()(attempts, 3)
    if not isinstance(attempts, int) or attempts < 1:
        raise ValueError("attempts must be a whole number of at least 1")
    if backoff < 0 or max_backoff < 0 or multiplier < 1:
        raise ValueError("backoff and max_backoff must be 0 or more, and multiplier at least 1")
    types = _as_tuple(on)
    named_open = any(issubclass(t, CircuitOpenError) for t in types)
    named_full = any(issubclass(t, BulkheadFullError) for t in types)

    def should_retry(exc: BaseException) -> bool:
        if not isinstance(exc, types):
            return False
        if isinstance(exc, CircuitOpenError) and not named_open:
            return False
        if isinstance(exc, BulkheadFullError) and not named_full:
            return False
        return retry_if is None or bool(retry_if(exc))

    def note(name: str, attempt: int, exc: BaseException, delay: float) -> None:
        log_event(
            "retry.attempt",
            level=30,
            call=name,
            attempt=attempt,
            attempts=attempts,
            delay=round(delay, 3),
            error_kind=type(exc).__name__,
            error_message=str(exc)[:200],
        )

    def decorate(func: F, stacklevel: int = 2) -> F:
        name = _func_name(func)
        yields = _yields(func)
        if yields:
            warnings.warn(f"@retry does nothing for {name}: a function with yield can't be retried once its stream has started", RuntimeWarning, stacklevel=stacklevel)
        if _is_async(func):

            @functools.wraps(func)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                attempt = 1
                while True:
                    try:
                        return await func(*args, **kwargs)
                    except Exception as exc:
                        if attempt >= attempts or not should_retry(exc):
                            raise
                        delay = _backoff_delay(attempt, backoff, multiplier, max_backoff, jitter)
                        note(name, attempt, exc, delay)
                        if on_retry is not None:
                            res = on_retry(attempt, exc, delay)
                            if inspect.isawaitable(res):
                                await res
                        await asyncio.sleep(delay)
                        attempt += 1

            return async_wrapper  # type: ignore[return-value]

        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            attempt = 1
            while True:
                try:
                    return func(*args, **kwargs)
                except Exception as exc:
                    if attempt >= attempts or not should_retry(exc):
                        raise
                    delay = _backoff_delay(attempt, backoff, multiplier, max_backoff, jitter)
                    note(name, attempt, exc, delay)
                    if on_retry is not None:
                        res = on_retry(attempt, exc, delay)
                        if inspect.isawaitable(res):
                            _run_callback(res, name)
                    time.sleep(delay)
                    attempt += 1

        if yields:
            wrapper._cheema_yields = yields  # type: ignore[attr-defined]
        return wrapper  # type: ignore[return-value]

    return decorate


# --------------------------------------------------------------------------- timeout


class timeout:
    """Stop an async call that runs longer than ``seconds``.

    Works as a decorator on ``async def`` functions and as ``async with``::

        @timeout(2.0)
        async def fetch(): ...

        async with timeout(0.5):
            await slow()

    When time runs out the call is cancelled and ``TimeLimitError`` (a
    ``TimeoutError`` that becomes ``504``) is raised. A ``TimeoutError`` the
    call raises itself passes through unchanged. Plain functions can't be
    stopped safely from outside, so decorating one raises ``TypeError``.
    """

    def __init__(self, seconds: float, *, name: Optional[str] = None):
        if seconds is None or not seconds > 0:
            raise ValueError("timeout seconds must be more than 0")
        self.seconds = float(seconds)
        self.name = name
        self._cms: contextvars.ContextVar[tuple[Any, ...]] = contextvars.ContextVar("cheema_timeout", default=())

    def __call__(self, func: F) -> F:
        if not _is_async(func):
            raise TypeError(f"timeout() needs an async function; {_func_name(func)} is not one")
        name = self.name or _func_name(func)
        seconds = self.seconds

        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            cm = asyncio.timeout(seconds)
            try:
                async with cm:
                    return await func(*args, **kwargs)
            except TimeoutError:
                if cm.expired():
                    raise TimeLimitError(seconds, name) from None
                raise

        return wrapper  # type: ignore[return-value]

    async def __aenter__(self) -> "timeout":
        cm = asyncio.timeout(self.seconds)
        await cm.__aenter__()
        self._cms.set(self._cms.get() + (cm,))
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        stack = self._cms.get()
        cm = stack[-1]
        self._cms.set(stack[:-1])
        try:
            await cm.__aexit__(exc_type, exc, tb)
        except TimeoutError:
            if cm.expired():
                raise TimeLimitError(self.seconds, self.name) from None
            raise


# --------------------------------------------------------------------------- circuit breaker

_breakers: "weakref.WeakValueDictionary[str, CircuitBreaker]" = weakref.WeakValueDictionary()
_bulkheads: "weakref.WeakValueDictionary[str, Bulkhead]" = weakref.WeakValueDictionary()
_registry_lock = threading.Lock()


def circuit_breakers() -> dict[str, "CircuitBreaker"]:
    """The named circuit breakers still in use, by name."""
    with _registry_lock:
        return dict(sorted(_breakers.items()))


def bulkheads() -> dict[str, "Bulkhead"]:
    """The named bulkheads still in use, by name."""
    with _registry_lock:
        return dict(sorted(_bulkheads.items()))


class CircuitBreaker:
    """Stop calling something that keeps failing, then try it again later.

    The breaker starts ``closed`` and lets calls through. After
    ``failure_threshold`` failures in a row it ``open``s and rejects calls with
    ``CircuitOpenError`` for ``reset_timeout`` seconds. Then it goes
    ``half_open``: up to ``half_open_calls`` trial calls go through; if they all
    succeed it closes again, and if one fails it opens again.

    Only exceptions matching ``on`` count as failures. Exceptions in ``exclude``
    (for example a 404 you raise on purpose) count as neither success nor
    failure. Use the breaker as a decorator, with ``with`` / ``async with``, or
    through ``call()``. It is safe to share across threads and event loops.

    A function with ``yield`` counts once, when its stream ends: as a failure if it raised, and as a
    success if it ran to the end or the caller stopped early. In a trial call the first item already
    counts as the success, so an endless stream can't keep the breaker ``half_open``.
    """

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"

    def __init__(
        self,
        name: Optional[str] = None,
        *,
        failure_threshold: int = 5,
        reset_timeout: float = 30.0,
        half_open_calls: int = 1,
        on: ExcTypes = Exception,
        exclude: ExcTypes = (),
        on_state_change: Optional[Callable[[str, str, str], Any]] = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be at least 1")
        if reset_timeout < 0:
            raise ValueError("reset_timeout must be 0 or more")
        if half_open_calls < 1:
            raise ValueError("half_open_calls must be at least 1")
        self.failure_threshold = int(failure_threshold)
        self.reset_timeout = float(reset_timeout)
        self.half_open_calls = int(half_open_calls)
        self.on = _as_tuple(on)
        self.exclude = _as_tuple(exclude) if exclude else ()
        self.on_state_change = on_state_change
        self._clock = clock
        self._lock = threading.RLock()  # a dropped stream is recorded wherever it gets collected
        self._state = self.CLOSED
        self._generation = 0
        self._failures = 0
        self._opened_at = 0.0
        self._trials = 0
        self._trial_successes = 0
        self._counts = {"successful": 0, "failed": 0, "rejected": 0, "ignored": 0}
        self._last_error: Optional[str] = None
        self._tokens: contextvars.ContextVar[tuple[Any, ...]] = contextvars.ContextVar("cheema_breaker", default=())
        self._entered: list[tuple[int, bool]] = []  # the same tokens, for an exit in another context
        self.name: Optional[str] = None
        if name:
            self._set_name(name)

    def _set_name(self, name: str) -> None:
        self.name = name
        with _registry_lock:
            _breakers[name] = self

    # -- state ---------------------------------------------------------------

    def _move(self, new: str) -> Optional[tuple[str, str]]:
        old = self._state
        if old == new:
            return None
        self._state = new
        self._generation += 1
        if new == self.OPEN:
            self._opened_at = self._clock()
        if new in (self.HALF_OPEN, self.CLOSED):
            self._trials = 0
            self._trial_successes = 0
        if new == self.CLOSED:
            self._failures = 0
        return (old, new)

    def _announce(self, change: Optional[tuple[str, str]]) -> None:
        if change is None:
            return
        old, new = change
        log_event(
            f"circuit.{new}",
            level=30 if new == self.OPEN else 20,
            circuit=self.name,
            previous=old,
            failures=self._failures,
        )
        if self.on_state_change is not None:
            try:
                self.on_state_change(self.name or "", old, new)
            except Exception as exc:  # a broken callback must not break calls
                log_event("circuit.callback_failed", level=40, circuit=self.name, error_kind=type(exc).__name__, error_message=str(exc)[:200])

    def _refresh(self) -> Optional[tuple[str, str]]:
        if self._state == self.OPEN and self._clock() - self._opened_at >= self.reset_timeout:
            return self._move(self.HALF_OPEN)
        return None

    @property
    def state(self) -> str:
        """``closed``, ``open`` or ``half_open``."""
        with self._lock:
            change = self._refresh()
            state = self._state
        self._announce(change)
        return state

    def retry_after(self) -> float:
        """Seconds until an open breaker lets a trial call through (0 otherwise)."""
        with self._lock:
            if self._state != self.OPEN:
                return 0.0
            return max(0.0, self.reset_timeout - (self._clock() - self._opened_at))

    # -- calls ---------------------------------------------------------------

    def _acquire(self) -> tuple[int, bool]:
        with self._lock:
            change = self._refresh()
            if self._state == self.OPEN:
                wait = max(0.0, self.reset_timeout - (self._clock() - self._opened_at))
                self._counts["rejected"] += 1
                error: Optional[CircuitOpenError] = CircuitOpenError(self.name or "", wait)
                token = (self._generation, False)
            elif self._state == self.HALF_OPEN:
                if self._trials >= self.half_open_calls:
                    self._counts["rejected"] += 1
                    error = CircuitOpenError(self.name or "", 0.0)
                else:
                    self._trials += 1
                    error = None
                token = (self._generation, True)
            else:
                error = None
                token = (self._generation, False)
        self._announce(change)
        if error is not None:
            raise error
        return token

    def _counts_as_failure(self, exc: BaseException) -> Optional[bool]:
        """True for a failure, False for a success, None for neither."""
        if self.exclude and isinstance(exc, self.exclude):
            return None
        if isinstance(exc, self.on):
            return True
        return None

    def _record(self, token: tuple[int, bool], exc: Optional[BaseException]) -> None:
        generation, trial = token
        outcome: Optional[bool] = False if exc is None else self._counts_as_failure(exc)
        change = None
        with self._lock:
            if outcome is None:
                self._counts["ignored"] += 1
                if trial and generation == self._generation and self._state == self.HALF_OPEN:
                    self._trials = max(0, self._trials - 1)
            elif outcome:
                self._counts["failed"] += 1
                self._last_error = type(exc).__name__
                if generation != self._generation:
                    pass  # the breaker moved on while this call ran
                elif self._state == self.HALF_OPEN:
                    change = self._move(self.OPEN)
                elif self._state == self.CLOSED:
                    self._failures += 1
                    if self._failures >= self.failure_threshold:
                        change = self._move(self.OPEN)
            else:
                self._counts["successful"] += 1
                if generation != self._generation:
                    pass
                elif self._state == self.HALF_OPEN:
                    self._trial_successes += 1
                    if self._trial_successes >= self.half_open_calls:
                        change = self._move(self.CLOSED)
                elif self._state == self.CLOSED:
                    self._failures = 0
        self._announce(change)

    def __call__(self, func: F) -> F:
        if self.name is None:
            self._set_name(_func_name(func))
        if _is_async(func):

            @functools.wraps(func)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                token = self._acquire()
                try:
                    result = await func(*args, **kwargs)
                except BaseException as exc:
                    self._record(token, exc)
                    raise
                self._record(token, None)
                return result

            async_wrapper.circuit_breaker = self  # type: ignore[attr-defined]
            return async_wrapper  # type: ignore[return-value]

        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            return self._plain_call(func, args, kwargs)

        wrapper.circuit_breaker = self  # type: ignore[attr-defined]
        if _yields(func):
            wrapper._cheema_yields = _yields(func)  # type: ignore[attr-defined]
        return wrapper  # type: ignore[return-value]

    def call(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Call ``func`` through the breaker. For an async ``func``, or one that returns a
        coroutine (``lambda: client.get(url)``), await the result."""
        if _is_async(func):
            return self._acall(func, *args, **kwargs)
        return self._plain_call(func, args, kwargs)

    def _plain_call(self, func: Callable[..., Any], args: Any, kwargs: Any) -> Any:
        token = self._acquire()
        try:
            result = func(*args, **kwargs)
        except BaseException as exc:
            self._record(token, exc)
            raise
        if not _goes_on(result):
            self._record(token, None)
            return result
        started = settled = False

        def first() -> None:
            nonlocal token, started, settled
            started = True
            if token[1]:
                self._record(token, None)
                token, settled = (self._generation, False), True

        def end(exc: Optional[BaseException]) -> None:
            if started and isinstance(exc, GeneratorExit):
                exc = None  # the caller had what it wanted
            if exc is not None or not settled:
                self._record(token, exc)

        return _until_done(func, result, end, first=first)

    async def _acall(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        token = self._acquire()
        try:
            result = await func(*args, **kwargs)
        except BaseException as exc:
            self._record(token, exc)
            raise
        self._record(token, None)
        return result

    def __enter__(self) -> "CircuitBreaker":
        token = self._acquire()
        self._tokens.set(self._tokens.get() + (token,))
        with self._lock:
            self._entered.append(token)
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        stack = self._tokens.get()
        with self._lock:
            if stack:
                token = stack[-1]
                self._tokens.set(stack[:-1])
                if token in self._entered:
                    self._entered.remove(token)
            else:  # a plain yield dependency runs each half in its own thread and context
                token = self._entered.pop()
        # A yield dependency is closed at its ``yield`` when the request is over: nothing failed.
        self._record(token, None if isinstance(exc, GeneratorExit) else exc)

    async def __aenter__(self) -> "CircuitBreaker":
        return self.__enter__()

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.__exit__(exc_type, exc, tb)

    # -- control -------------------------------------------------------------

    def reset(self) -> None:
        """Close the breaker and forget past failures."""
        with self._lock:
            change = self._move(self.CLOSED)
            self._failures = 0
        self._announce(change)

    def info(self) -> dict[str, Any]:
        with self._lock:
            change = self._refresh()
            retry_after = 0.0
            if self._state == self.OPEN:
                retry_after = max(0.0, self.reset_timeout - (self._clock() - self._opened_at))
            data = {
                "name": self.name,
                "state": self._state,
                "failure_threshold": self.failure_threshold,
                "reset_timeout": self.reset_timeout,
                "half_open_calls": self.half_open_calls,
                "consecutive_failures": self._failures,
                "retry_after": round(retry_after, 3),
                "calls": dict(self._counts),
                "last_error": self._last_error,
            }
        self._announce(change)
        return data

    def __repr__(self) -> str:
        return f"<CircuitBreaker {self.name!r} {self._state}>"


# --------------------------------------------------------------------------- bulkhead


# Streams that hold a slot until they end.
_holding: "weakref.WeakSet[Any]" = weakref.WeakSet()


def holds_slot(stream: Any) -> bool:
    """Whether ``stream`` came from a ``@bulkhead`` function with ``yield``. The app stops such a
    stream once its client has left, as an endless one would keep its slot for good."""
    return isinstance(stream, (types.GeneratorType, types.AsyncGeneratorType)) and stream in _holding


class Bulkhead:
    """Let at most ``max_concurrent`` calls run at once.

    A call that finds no free slot waits up to ``max_wait`` seconds for one,
    then fails with ``BulkheadFullError`` (``503``). The default ``max_wait``
    of 0 fails straight away, which keeps a slow dependency from tying up
    every worker. Use it as a decorator, with ``with`` / ``async with``, or via
    ``bulkhead()``. It is safe to share across threads and event loops. A function
    with ``yield`` holds its slot until its stream ends; as a reply, that is also when the client leaves.
    """

    def __init__(self, max_concurrent: int, *, max_wait: float = 0.0, name: Optional[str] = None):
        if not isinstance(max_concurrent, int) or max_concurrent < 1:
            raise ValueError("max_concurrent must be a whole number of at least 1")
        if max_wait < 0:
            raise ValueError("max_wait must be 0 or more")
        self.max_concurrent = max_concurrent
        self.max_wait = float(max_wait)
        self._lock = threading.RLock()  # a dropped stream gives its slot back wherever it gets collected
        self._active = 0
        self._peak = 0
        self._accepted = 0
        self._rejected = 0
        self.name: Optional[str] = None
        if name:
            self._set_name(name)

    def _set_name(self, name: str) -> None:
        self.name = name
        with _registry_lock:
            _bulkheads[name] = self

    def _try(self) -> bool:
        with self._lock:
            if self._active < self.max_concurrent:
                self._active += 1
                self._accepted += 1
                if self._active > self._peak:
                    self._peak = self._active
                return True
            return False

    def _reject(self) -> BulkheadFullError:
        with self._lock:
            self._rejected += 1
        log_event("bulkhead.rejected", level=30, bulkhead=self.name, max_concurrent=self.max_concurrent)
        return BulkheadFullError(self.name or "", self.max_concurrent)

    def acquire(self) -> None:
        """Take a slot, waiting up to ``max_wait`` seconds. Pair with ``release()``."""
        if self._try():
            return
        deadline = time.monotonic() + self.max_wait
        while time.monotonic() < deadline:
            time.sleep(min(_POLL_INTERVAL, max(0.0, deadline - time.monotonic())))
            if self._try():
                return
        raise self._reject()

    async def acquire_async(self) -> None:
        """Like ``acquire()``, but waits without blocking the event loop."""
        if self._try():
            return
        deadline = time.monotonic() + self.max_wait
        while time.monotonic() < deadline:
            await asyncio.sleep(min(_POLL_INTERVAL, max(0.0, deadline - time.monotonic())))
            if self._try():
                return
        raise self._reject()

    def release(self) -> None:
        with self._lock:
            if self._active > 0:
                self._active -= 1

    @property
    def active(self) -> int:
        """Calls running now."""
        return self._active

    def __call__(self, func: F) -> F:
        if self.name is None:
            self._set_name(_func_name(func))
        if _is_async(func):

            @functools.wraps(func)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                await self.acquire_async()
                try:
                    return await func(*args, **kwargs)
                finally:
                    self.release()

            async_wrapper.bulkhead = self  # type: ignore[attr-defined]
            return async_wrapper  # type: ignore[return-value]

        yields = _yields(func)

        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            held = True
            if yields == "async" and self.max_wait and _on_event_loop():
                # Waiting here would stop the loop, and with it the stream that holds the slot.
                held = self._try()
            else:
                self.acquire()
            try:
                result = func(*args, **kwargs)
            except BaseException:
                if held:
                    self.release()
                raise
            if not _goes_on(result):
                if held:
                    self.release()
                return result

            async def begin() -> None:
                nonlocal held
                await self.acquire_async()
                held = True

            def end(exc: Optional[BaseException]) -> None:
                if held:
                    self.release()

            guarded = _until_done(func, result, end, begin=None if held else begin)
            if yields:
                _holding.add(guarded)
            return guarded

        wrapper.bulkhead = self  # type: ignore[attr-defined]
        if yields:
            wrapper._cheema_yields = yields  # type: ignore[attr-defined]
        return wrapper  # type: ignore[return-value]

    def __enter__(self) -> "Bulkhead":
        self.acquire()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.release()

    async def __aenter__(self) -> "Bulkhead":
        await self.acquire_async()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self.release()

    def info(self) -> dict[str, Any]:
        with self._lock:
            return {
                "name": self.name,
                "max_concurrent": self.max_concurrent,
                "max_wait": self.max_wait,
                "active": self._active,
                "available": self.max_concurrent - self._active,
                "peak": self._peak,
                "calls": {"accepted": self._accepted, "rejected": self._rejected},
            }

    def __repr__(self) -> str:
        return f"<Bulkhead {self.name!r} {self._active}/{self.max_concurrent}>"


def bulkhead(max_concurrent: int, *, max_wait: float = 0.0, name: Optional[str] = None) -> Bulkhead:
    """Limit how many calls of a function run at once: ``@bulkhead(10)``."""
    return Bulkhead(max_concurrent, max_wait=max_wait, name=name)
