import asyncio
import contextlib
import gc
import json
import time
import warnings

import pytest

from cheema import (
    BulkheadFullError,
    Cheema,
    CircuitBreaker,
    CircuitOpenError,
    Depends,
    StreamingResponse,
    TestClient,
    bulkhead,
    retry,
)


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


def calls(breaker):
    return {k: v for k, v in breaker.info()["calls"].items() if v}


# -- bulkhead on functions with yield -------------------------------------------------------------


def test_bulkhead_holds_its_slot_for_an_async_stream():
    @bulkhead(1, name="export")
    async def export():
        yield 1
        yield 2

    async def scenario():
        first = export()
        assert await anext(first) == 1
        with pytest.raises(BulkheadFullError):  # at the call, so a route can still answer 503
            export()
        assert [x async for x in first] == [2]
        assert [x async for x in export()] == [1, 2]
        stopped = export()
        await anext(stopped)
        await stopped.aclose()
        export()  # never started: its slot comes back with it
        gc.collect()
        assert export.bulkhead.active == 0

    asyncio.run(scenario())


def test_bulkhead_holds_its_slot_for_a_plain_stream():
    @bulkhead(1)
    def rows():
        got = yield 1
        yield got
        return "end"

    stream = rows()
    assert next(stream) == 1 and stream.send("x") == "x"
    with pytest.raises(BulkheadFullError):
        rows()
    with pytest.raises(StopIteration) as stop:
        next(stream)
    assert stop.value.value == "end"
    del stream, stop
    assert list(rows()) == [1, None]
    rows()
    gc.collect()
    assert rows.bulkhead.active == 0


def test_waiting_for_a_slot_on_the_loop_lets_the_running_stream_finish():
    @bulkhead(1, max_wait=2)
    async def export():
        yield 1
        await asyncio.sleep(0.05)
        yield 2

    async def read():
        return [x async for x in export()]

    async def scenario():
        return await asyncio.gather(read(), read())

    assert asyncio.run(scenario()) == [[1, 2], [1, 2]]
    assert export.bulkhead.info()["peak"] == 1 and export.bulkhead.active == 0


def test_a_guarded_generator_passes_exceptions_in_and_out():
    seen = []

    @contextlib.asynccontextmanager
    @bulkhead(1)
    async def session():
        try:
            yield "s"
        except ValueError as exc:
            seen.append(exc)
            raise
        finally:
            seen.append("closed")

    async def scenario():
        for _ in range(2):
            with pytest.raises(ValueError, match="in the block"):
                async with session():
                    raise ValueError("in the block")
        async with session() as s:
            assert s == "s"

    asyncio.run(scenario())
    assert [x for x in seen if x == "closed"] == ["closed"] * 3


def test_bulkhead_limits_a_streaming_route():
    gate = {}

    @bulkhead(1)
    async def numbers():
        yield "1"
        await gate["open"].wait()
        yield "2"

    app = Cheema()

    @app.get("/n")
    async def n():
        return StreamingResponse(numbers())

    async def call(sent):
        async def send(message):
            sent.append(message)

        events = [{"type": "http.request", "body": b"", "more_body": False}]

        async def receive():
            if events:
                return events.pop()
            await asyncio.sleep(5)
            return {"type": "http.disconnect"}

        await app({"type": "http", "method": "GET", "path": "/n", "headers": [], "query_string": b""}, receive, send)

    async def scenario():
        gate["open"] = asyncio.Event()
        a, b, c = [], [], []
        running = asyncio.ensure_future(call(a))
        while len(a) < 2:
            await asyncio.sleep(0)
        await call(b)
        gate["open"].set()
        await running
        await call(c)
        return a[0]["status"], b[0]["status"], c[0]["status"]

    assert asyncio.run(scenario()) == (200, 503, 200)


# -- circuit breaker ------------------------------------------------------------------------------


def test_breaker_counts_a_stream_when_it_ends():
    clock = Clock()
    breaker = CircuitBreaker("feed", failure_threshold=2, reset_timeout=10, clock=clock)
    broken = True

    @breaker
    async def feed():
        yield 1
        if broken:
            raise ConnectionError("down")
        yield 2

    async def read():
        return [x async for x in feed()]

    async def scenario():
        nonlocal broken
        for _ in range(2):
            with pytest.raises(ConnectionError):
                await read()
        with pytest.raises(CircuitOpenError):
            feed()
        clock.now = 11
        broken = False
        trial = feed()
        assert await anext(trial) == 1
        assert breaker.state == "closed"  # a long trial stream doesn't keep others out
        assert await read() == [1, 2]
        assert [x async for x in trial] == [2]
        assert calls(breaker) == {"successful": 2, "failed": 2, "rejected": 1}
        early = feed()
        await anext(early)
        await early.aclose()
        assert calls(breaker)["successful"] == 3
        feed()
        gc.collect()
        assert calls(breaker)["ignored"] == 1

    asyncio.run(scenario())


def test_breaker_gives_a_trial_back_when_the_stream_never_starts():
    clock = Clock()
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout=1, clock=clock)

    @breaker
    def rows(fail=False):
        if fail:
            raise ConnectionError()
        yield 1

    with pytest.raises(ConnectionError):
        list(rows(True))
    clock.now = 2
    rows()
    gc.collect()
    assert list(rows()) == [1] and breaker.state == "closed"


def test_breaker_sees_through_a_lambda_that_returns_a_coroutine():
    breaker = CircuitBreaker("lambda", failure_threshold=2)

    async def down(result=None):
        await asyncio.sleep(0)
        if result is None:
            raise ConnectionError("down")
        return result

    async def scenario():
        assert await breaker.call(lambda: down("ok")) == "ok"
        task = breaker.call(asyncio.ensure_future, down("task"))
        assert isinstance(task, asyncio.Task) and await task == "task"
        for _ in range(2):
            with pytest.raises(ConnectionError):
                await breaker.call(lambda: down())
        with pytest.raises(CircuitOpenError):
            breaker.call(lambda: down())

    asyncio.run(scenario())
    assert calls(breaker) == {"successful": 2, "failed": 2, "rejected": 1}


def test_guards_leave_ordinary_results_alone():
    class Request:  # awaitable and a context manager, as some HTTP clients return
        def __await__(self):
            return iter(())

    made = Request()
    breaker = CircuitBreaker()
    assert breaker.call(lambda: made) is made
    values = iter([1])
    assert bulkhead(1)(lambda: values)() is values

    def helper():
        return (x for x in "ab")

    limited = bulkhead(1)(helper)
    assert [list(limited()), list(limited())] == [["a", "b"]] * 2
    assert limited.bulkhead.active == 0


def test_stacked_guards_all_cover_the_stream():
    breaker = CircuitBreaker(failure_threshold=1)

    @bulkhead(1)
    @breaker
    async def feed():
        yield 1
        raise ConnectionError

    async def scenario():
        stream = feed()
        await anext(stream)
        assert feed.bulkhead.active == 1
        with pytest.raises(ConnectionError):
            await anext(stream)
        with pytest.raises(CircuitOpenError):
            feed()
        assert feed.bulkhead.active == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("plain", [True, False])
def test_with_breaker_works_in_yield_dependencies(plain):
    breaker = CircuitBreaker(failure_threshold=2)
    broken = []

    def conn():
        with breaker:
            if broken:
                raise ConnectionError("down")
            yield "conn"

    async def aconn():
        async with breaker:
            if broken:
                raise ConnectionError("down")
            yield "conn"

    app = Cheema()

    @app.get("/")
    async def root(c=Depends(conn if plain else aconn)):
        return c

    with TestClient(app) as client:
        for fail, status in ((0, 200), (1, 500), (0, 200), (1, 500), (1, 500), (0, 503)):
            broken[:] = [1] * fail
            assert client.get("/").status_code == status
    assert breaker._entered == []


def test_breaker_that_stays_open_until_reset():
    breaker = CircuitBreaker("forever", failure_threshold=1, reset_timeout=float("inf"))
    with pytest.raises(ConnectionError), breaker:
        raise ConnectionError
    with pytest.raises(CircuitOpenError) as caught:
        breaker.call(print)
    assert int(dict(caught.value.headers)["Retry-After"]) > 10**9
    app = Cheema()
    app.add_actuator(include=["circuitbreakers"], public=["circuitbreakers"])
    with TestClient(app) as client:
        reply = client.get("/actuator/circuitbreakers")
    assert reply.status_code == 200 and json.loads(reply.text)["circuitBreakers"]["forever"]["state"] == "open"
    breaker.reset()
    assert breaker.call(lambda: 1) == 1


# -- retry ----------------------------------------------------------------------------------------


def test_very_many_attempts():
    tries = []

    @retry(attempts=1100, backoff=0)
    def down():
        tries.append(1)
        raise ConnectionError("down")

    with pytest.raises(ConnectionError):
        down()
    assert len(tries) == 1100
    from cheema.resilience import _backoff_delay

    assert _backoff_delay(5000, 0.2, 2.0, 10.0, False) == 10.0


def _flaky(on_retry):
    tries = []

    @retry(backoff=0, on_retry=on_retry)
    def flaky():
        tries.append(1)
        if len(tries) < 2:
            raise ConnectionError
        return "ok"

    return flaky


def test_an_async_on_retry_runs_for_a_plain_function(caplog):
    got = []

    async def note(attempt, exc, delay):
        await asyncio.sleep(0)
        got.append(attempt)

    async def broken(attempt, exc, delay):
        raise RuntimeError("other loop")

    assert _flaky(note)() == "ok" and got == [1]
    with caplog.at_level(20, "cheema.events"):
        assert _flaky(broken)() == "ok"  # as before, when it never ran
    assert "retry.callback_failed" in [r.event for r in caplog.records]

    async def on_the_loop():
        return _flaky(note)()

    with pytest.warns(RuntimeWarning, match="on_retry"):
        assert asyncio.run(on_the_loop()) == "ok"


def test_retry_warns_about_functions_with_yield():
    async def stream():
        yield 1

    def rows():
        yield 1

    for fn in (stream, rows):
        with pytest.warns(RuntimeWarning, match="does nothing") as caught:
            retry(fn)
            retry(attempts=2)(fn)
        assert [w.filename for w in caught] == [__file__] * 2
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        retry(lambda: 1)


@pytest.mark.parametrize("kind, wrapped", [("async", False), ("async", True), ("plain", False)])
def test_an_endless_reply_gives_its_slot_back_when_the_client_leaves(kind, wrapped):
    from cheema import StreamingResponse

    app = Cheema()
    guard = bulkhead(1, name=f"endless-{kind}-{wrapped}")

    if kind == "async":
        async def ticks():
            while True:
                yield {"n": 1} if not wrapped else b"x"
                await asyncio.sleep(0.01)
    else:
        def ticks():
            while True:
                yield {"n": 1}
                time.sleep(0.01)
    guarded = guard(ticks)
    if wrapped:
        @app.get("/ticks")
        async def page():
            return StreamingResponse(guarded())
    else:
        app.get("/ticks")(guarded)

    async def visit(stay):
        gone = asyncio.Event()
        sent = []
        asked = False

        async def receive():
            nonlocal asked
            if not asked:
                asked = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await gone.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "method": "GET", "path": "/ticks", "query_string": b"", "headers": [], "http_version": "1.1"}
        task = asyncio.create_task(app(scope, receive, send))
        await asyncio.sleep(stay)
        active = guard.active
        gone.set()
        await asyncio.wait_for(task, 5)
        return sent[0]["status"], active

    async def main():
        for _ in range(3):
            assert await visit(0.1) == (200, 1)
            for _ in range(100):  # a plain generator first finishes the step it is in
                if guard.active == 0:
                    break
                await asyncio.sleep(0.02)
            assert guard.active == 0

    asyncio.run(main())
