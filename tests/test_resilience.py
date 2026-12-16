import asyncio
import threading
import time

import pytest

from cheema import (
    Bulkhead,
    BulkheadFullError,
    Cheema,
    CircuitBreaker,
    CircuitOpenError,
    HTTPError,
    Request,
    TestClient,
    TimeLimitError,
    bulkhead,
    bulkheads,
    circuit_breakers,
    retry,
    timeout,
)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


# --------------------------------------------------------------------------- retry


def test_retry_sync_until_success():
    calls = []

    @retry(attempts=3, backoff=0)
    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise ConnectionError("down")
        return "ok"

    assert flaky() == "ok"
    assert len(calls) == 3


def test_retry_gives_up_and_reraises_last_error():
    calls = []

    @retry(attempts=2, backoff=0)
    def always():
        calls.append(1)
        raise ConnectionError(f"try {len(calls)}")

    with pytest.raises(ConnectionError, match="try 2"):
        always()
    assert len(calls) == 2


def test_retry_bare_decorator_and_wraps():
    calls = []

    @retry
    def fn():
        """doc"""
        calls.append(1)
        return 1

    assert fn() == 1 and fn.__name__ == "fn" and fn.__doc__ == "doc"


def test_retry_only_on_listed_errors():
    calls = []

    @retry(attempts=5, on=ConnectionError, backoff=0)
    def fn():
        calls.append(1)
        raise ValueError("bad input")

    with pytest.raises(ValueError):
        fn()
    assert len(calls) == 1


def test_retry_if_predicate():
    calls = []

    @retry(attempts=5, on=HTTPError, retry_if=lambda e: e.status >= 500, backoff=0)
    def fn():
        calls.append(1)
        raise HTTPError(404, "Not Found")

    with pytest.raises(HTTPError):
        fn()
    assert len(calls) == 1


def test_retry_skips_open_circuit_unless_named():
    calls = []

    @retry(attempts=3, backoff=0)
    def fn():
        calls.append(1)
        raise CircuitOpenError("x", 5)

    with pytest.raises(CircuitOpenError):
        fn()
    assert len(calls) == 1

    calls.clear()

    @retry(attempts=3, on=CircuitOpenError, backoff=0)
    def fn2():
        calls.append(1)
        raise CircuitOpenError("x", 5)

    with pytest.raises(CircuitOpenError):
        fn2()
    assert len(calls) == 3


def test_retry_backoff_and_on_retry(monkeypatch):
    slept = []
    monkeypatch.setattr("cheema.resilience.time.sleep", lambda s: slept.append(s))
    seen = []

    @retry(attempts=4, backoff=1, multiplier=2, max_backoff=3, jitter=False, on_retry=lambda a, e, d: seen.append((a, type(e).__name__, d)))
    def fn():
        raise OSError("x")

    with pytest.raises(OSError):
        fn()
    assert slept == [1, 2, 3]
    assert seen == [(1, "OSError", 1), (2, "OSError", 2), (3, "OSError", 3)]


def test_retry_jitter_stays_in_upper_half(monkeypatch):
    slept = []
    monkeypatch.setattr("cheema.resilience.time.sleep", lambda s: slept.append(s))

    @retry(attempts=30, backoff=1, multiplier=1)
    def fn():
        raise OSError("x")

    with pytest.raises(OSError):
        fn()
    assert all(0.5 <= s <= 1 for s in slept)


def test_retry_async_and_async_callback():
    calls = []
    seen = []

    async def cb(attempt, exc, delay):
        seen.append(attempt)

    @retry(attempts=3, backoff=0, on_retry=cb)
    async def fn():
        calls.append(1)
        if len(calls) < 3:
            raise TimeoutError("slow")
        return "done"

    assert asyncio.run(fn()) == "done"
    assert seen == [1, 2]


def test_retry_rejects_bad_options():
    with pytest.raises(ValueError):
        retry(attempts=0)
    with pytest.raises(ValueError):
        retry(multiplier=0.5)


def test_retry_logs_event(caplog):
    @retry(attempts=2, backoff=0)
    def fn():
        raise OSError("x")

    with caplog.at_level("WARNING", logger="cheema.events"), pytest.raises(OSError):
        fn()
    rec = [r for r in caplog.records if getattr(r, "event", "") == "retry.attempt"]
    assert rec and rec[0].attempt == 1 and rec[0].error_kind == "OSError"


# --------------------------------------------------------------------------- timeout


def test_timeout_decorator_raises_time_limit_error():
    @timeout(0.05)
    async def slow():
        await asyncio.sleep(1)

    with pytest.raises(TimeLimitError) as info:
        asyncio.run(slow())
    err = info.value
    assert isinstance(err, TimeoutError) and isinstance(err, HTTPError)
    assert err.status == 504 and err.seconds == 0.05
    assert "slow" in str(err)


def test_timeout_passes_fast_calls_and_own_timeouts():
    @timeout(1)
    async def fast():
        return 7

    @timeout(5)
    async def raises_own():
        raise TimeoutError("inner")

    assert asyncio.run(fast()) == 7
    with pytest.raises(TimeoutError) as info:
        asyncio.run(raises_own())
    assert not isinstance(info.value, TimeLimitError)


def test_timeout_context_manager_and_nesting():
    t = timeout(0.05, name="block")

    async def main():
        async with t:
            await asyncio.sleep(1)

    with pytest.raises(TimeLimitError, match="block"):
        asyncio.run(main())

    async def ok():
        async with t:
            async with t:
                return 1

    assert asyncio.run(ok()) == 1


def test_timeout_rejects_sync_and_bad_seconds():
    with pytest.raises(TypeError):
        timeout(1)(lambda: None)
    with pytest.raises(ValueError):
        timeout(0)


# --------------------------------------------------------------------------- circuit breaker


def test_breaker_opens_after_threshold_then_half_opens_and_closes():
    clock = Clock()
    cb = CircuitBreaker("t-basic", failure_threshold=2, reset_timeout=10, clock=clock)
    fail = True

    @cb
    def call():
        if fail:
            raise ConnectionError("down")
        return "ok"

    for _ in range(2):
        with pytest.raises(ConnectionError):
            call()
    assert cb.state == "open"
    with pytest.raises(CircuitOpenError) as info:
        call()
    assert info.value.status == 503 and info.value.headers == {"Retry-After": "10"}
    assert cb.info()["calls"]["rejected"] == 1

    clock.now += 10
    assert cb.state == "half_open"
    fail = False
    assert call() == "ok"
    assert cb.state == "closed"
    assert cb.info()["consecutive_failures"] == 0


def test_breaker_half_open_failure_reopens():
    clock = Clock()
    cb = CircuitBreaker("t-reopen", failure_threshold=1, reset_timeout=5, clock=clock)

    def boom():
        raise OSError("x")

    with pytest.raises(OSError):
        cb.call(boom)
    clock.now += 5
    with pytest.raises(OSError):
        cb.call(boom)
    assert cb.state == "open"
    assert cb.retry_after() == 5


def test_breaker_success_resets_failure_count():
    cb = CircuitBreaker("t-reset", failure_threshold=3)
    with pytest.raises(OSError):
        cb.call(lambda: (_ for _ in ()).throw(OSError("x")))
    cb.call(lambda: 1)
    assert cb.info()["consecutive_failures"] == 0


def test_breaker_excluded_and_unlisted_errors_are_ignored():
    cb = CircuitBreaker("t-exclude", failure_threshold=1, on=OSError, exclude=FileNotFoundError)

    def missing():
        raise FileNotFoundError("no")

    def bad():
        raise ValueError("no")

    for fn in (missing, bad):
        with pytest.raises(Exception):
            cb.call(fn)
    assert cb.state == "closed"
    assert cb.info()["calls"]["ignored"] == 2


def test_breaker_half_open_allows_limited_trials():
    clock = Clock()
    cb = CircuitBreaker("t-trials", failure_threshold=1, reset_timeout=1, half_open_calls=2, clock=clock)
    with pytest.raises(OSError):
        with cb:
            raise OSError("x")
    clock.now += 1
    with cb:
        with cb:
            with pytest.raises(CircuitOpenError):
                with cb:
                    pass
    assert cb.state == "closed"


def test_breaker_async_decorator_and_context_manager():
    clock = Clock()
    cb = CircuitBreaker("t-async", failure_threshold=1, reset_timeout=3, clock=clock)

    @cb
    async def fn(x):
        if x:
            raise ConnectionError("x")
        return "ok"

    async def main():
        with pytest.raises(ConnectionError):
            await fn(True)
        with pytest.raises(CircuitOpenError):
            await fn(False)
        clock.now += 3
        async with cb:
            pass
        return await fn(False)

    assert asyncio.run(main()) == "ok"
    assert fn.circuit_breaker is cb


def test_breaker_call_with_async_function():
    cb = CircuitBreaker("t-call-async")

    async def fn():
        return 5

    assert asyncio.run(cb.call(fn)) == 5


def test_breaker_state_change_callback_and_events(caplog):
    changes = []
    cb = CircuitBreaker("t-cb", failure_threshold=1, on_state_change=lambda n, a, b: changes.append((n, a, b)))
    with caplog.at_level("INFO", logger="cheema.events"):
        with pytest.raises(OSError):
            cb.call(lambda: (_ for _ in ()).throw(OSError("x")))
        cb.reset()
    assert changes == [("t-cb", "closed", "open"), ("t-cb", "open", "closed")]
    names = [getattr(r, "event", "") for r in caplog.records]
    assert "circuit.open" in names and "circuit.closed" in names


def test_breaker_broken_callback_does_not_break_calls():
    def bad(*a):
        raise RuntimeError("cb")

    cb = CircuitBreaker("t-badcb", failure_threshold=1, on_state_change=bad)
    with pytest.raises(OSError):
        cb.call(lambda: (_ for _ in ()).throw(OSError("x")))
    assert cb.state == "open"


def test_breaker_name_defaults_to_function_and_registry():
    cb = CircuitBreaker()

    @cb
    def some_named_call():
        return 1

    assert cb.name.endswith("some_named_call")
    assert circuit_breakers()[cb.name] is cb


def test_breaker_threads_open_once():
    cb = CircuitBreaker("t-threads", failure_threshold=50, reset_timeout=60)
    changes = []
    cb.on_state_change = lambda *a: changes.append(a)

    def worker():
        for _ in range(20):
            try:
                cb.call(lambda: (_ for _ in ()).throw(OSError("x")))
            except (OSError, CircuitOpenError):
                pass

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    info = cb.info()
    assert info["state"] == "open"
    assert len(changes) == 1
    assert info["calls"]["failed"] + info["calls"]["rejected"] == 160


def test_breaker_rejects_bad_options():
    with pytest.raises(ValueError):
        CircuitBreaker(failure_threshold=0)
    with pytest.raises(ValueError):
        CircuitBreaker(half_open_calls=0)


# --------------------------------------------------------------------------- bulkhead


def test_bulkhead_rejects_when_full_sync():
    bh = Bulkhead(1, name="t-bh-sync")
    started = threading.Event()
    release = threading.Event()

    @bh
    def hold():
        started.set()
        release.wait(5)

    t = threading.Thread(target=hold)
    t.start()
    started.wait(5)
    with pytest.raises(BulkheadFullError) as info:
        hold()
    assert info.value.status == 503 and info.value.headers == {"Retry-After": "1"}
    release.set()
    t.join()
    data = bh.info()
    assert data["active"] == 0 and data["peak"] == 1 and data["calls"] == {"accepted": 1, "rejected": 1}


def test_bulkhead_async_waits_for_slot():
    bh = bulkhead(2, max_wait=1.0, name="t-bh-async")
    running = 0
    most = 0

    @bh
    async def work():
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.02)
        running -= 1
        return 1

    async def main():
        return await asyncio.gather(*(work() for _ in range(6)))

    assert asyncio.run(main()) == [1] * 6
    assert most == 2
    assert bh.info()["calls"]["rejected"] == 0


def test_bulkhead_async_rejects_without_wait():
    bh = Bulkhead(1, name="t-bh-reject")

    async def main():
        async with bh:
            with pytest.raises(BulkheadFullError):
                async with bh:
                    pass
        assert bh.active == 0

    asyncio.run(main())


def test_bulkhead_sync_wait_times_out():
    bh = Bulkhead(1, max_wait=0.05, name="t-bh-wait")
    with bh:
        start = time.monotonic()
        with pytest.raises(BulkheadFullError):
            bh.acquire()
        assert time.monotonic() - start >= 0.04
    assert bulkheads()["t-bh-wait"] is bh


def test_bulkhead_rejects_bad_options():
    with pytest.raises(ValueError):
        Bulkhead(0)
    with pytest.raises(ValueError):
        Bulkhead(1, max_wait=-1)


# --------------------------------------------------------------------------- HTTP


def test_errors_become_http_responses_with_headers():
    app = Cheema()
    clock = Clock()
    cb = CircuitBreaker("t-http", failure_threshold=1, reset_timeout=30, clock=clock)

    @app.get("/pay")
    @cb
    async def pay(req: Request):
        raise ConnectionError("upstream down")

    @app.get("/slow")
    @timeout(0.02)
    async def slow(req: Request):
        await asyncio.sleep(1)

    @app.get("/teapot")
    async def teapot(req: Request):
        raise HTTPError(429, "Slow down", headers={"Retry-After": "7", "X-Bad": "a\r\nb"})

    client = TestClient(app)
    first = client.get("/pay")
    assert first.status_code == 500
    second = client.get("/pay")
    assert second.status_code == 503
    assert second.headers.get("retry-after") == "30"
    assert second.json()["detail"]["circuit"] == "t-http"
    r = client.get("/slow")
    assert r.status_code == 504
    r = client.get("/teapot")
    assert r.status_code == 429 and r.headers.get("retry-after") == "7" and r.headers.get("x-bad") is None


def test_problem_details_keep_headers():
    app = Cheema(problem_details=True)

    @app.get("/x")
    async def x(req: Request):
        raise HTTPError(503, "Down", headers={"Retry-After": "3"})

    r = TestClient(app).get("/x")
    assert r.status_code == 503 and r.headers.get("retry-after") == "3"
    assert r.headers.get("content-type", "").startswith("application/problem+json")


# --------------------------------------------------------------------------- actuator


def test_actuator_circuitbreakers_endpoint_and_prometheus():
    app = Cheema()
    cb = CircuitBreaker("t-act", failure_threshold=1)
    bh = Bulkhead(3, name="t-act-bh")
    with pytest.raises(OSError):
        cb.call(lambda: (_ for _ in ()).throw(OSError("x")))
    eps = ["circuitbreakers", "prometheus", "metrics"]
    app.add_actuator(include=eps, public=eps)
    client = TestClient(app)
    data = client.get("/actuator/circuitbreakers").json()
    assert data["circuitBreakers"]["t-act"]["state"] == "open"
    assert data["bulkheads"]["t-act-bh"]["max_concurrent"] == 3
    text = client.get("/actuator/prometheus").text
    assert 'cheema_circuit_breaker_state{name="t-act",state="open"} 1' in text
    assert 'cheema_circuit_breaker_calls_total{name="t-act",outcome="failed"} 1' in text
    assert 'cheema_bulkhead_max_concurrent{name="t-act-bh"} 3' in text
    metrics = client.get("/actuator/metrics").json()
    assert "t-act" in metrics["circuit_breakers"]
    assert bh.info()["active"] == 0
