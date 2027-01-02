"""Streaming replies when the client leaves, and event stream pings."""
from __future__ import annotations

import asyncio
import signal
import threading
import time

import pytest

from cheema import (
    AsyncTestClient,
    BackgroundTask,
    Cheema,
    Depends,
    EventSourceResponse,
    GZipMiddleware,
    Model,
    NDJSONResponse,
    Request,
    ResponseCacheMiddleware,
    StreamingResponse,
    TestClient,
)


async def _call(app, path, *, leave_after=None, method="GET", headers=(), body=b""):
    """Call ``app`` as a server does; the client leaves ``leave_after`` seconds after the request."""
    sent: list = []
    left = asyncio.Event()
    events = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        if events:
            return events.pop(0)
        await left.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)  # like uvicorn: no error, and no pause, once the client has left

    scope = {"type": "http", "method": method, "path": path, "query_string": b"", "headers": list(headers)}
    if leave_after is not None:
        asyncio.get_running_loop().call_later(leave_after, left.set)
    await asyncio.wait_for(app(scope, receive, send), 5)
    return b"".join(m.get("body", b"") for m in sent)


def _endless(log):
    async def gen():
        try:
            while True:
                yield "x"
                await asyncio.sleep(0.01)
        finally:
            log.append("closed")

    return gen()


@pytest.mark.parametrize("kind", ["plain", "events", "rows", "returned"])
def test_an_endless_stream_stops_when_the_client_leaves(kind):
    log: list = []
    app = Cheema(stop_streams_on_disconnect=True)

    async def resource():
        try:
            yield "r"
        finally:
            log.append("released")

    @app.get("/s")
    async def stream(r: str = Depends(resource)):
        done = BackgroundTask(lambda: log.append("background"))
        if kind == "plain":
            return StreamingResponse(_endless(log), background=done)
        if kind == "events":
            return EventSourceResponse(_endless(log), background=done)
        if kind == "rows":
            return NDJSONResponse(_endless(log), batch_size=1, background=done)
        return _endless(log)

    async def main():
        body = await _call(app, "/s", leave_after=0.1)
        await asyncio.sleep(0.05)  # a generator inside another one is closed on the next turn
        return body

    assert asyncio.run(main())
    assert "closed" in log and "released" in log
    assert ("background" in log) is (kind != "returned")
    assert app._inflight_http == 0 and app._sem._value == 200


def test_a_generator_running_in_a_thread_is_closed_once_its_step_ends(caplog):
    closed = threading.Event()
    app = Cheema(stop_streams_on_disconnect=True)

    @app.get("/s")
    def stream():
        def gen():
            try:
                while True:
                    time.sleep(0.05)
                    yield {"n": 1}
            finally:
                closed.set()

        return gen()

    async def main():
        await _call(app, "/s", leave_after=0.12)
        await asyncio.sleep(0.15)

    asyncio.run(main())
    assert closed.is_set()
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_without_the_setting_a_stream_runs_to_its_end():
    seen: list = []
    app = Cheema()

    @app.get("/s")
    async def stream():
        async def gen():
            for n in range(5):
                await asyncio.sleep(0.02)
                yield str(n)
            seen.append("finished")  # work after the last chunk still happens

        return StreamingResponse(gen())

    assert asyncio.run(_call(app, "/s", leave_after=0.01)) == b"01234"
    assert seen == ["finished"]


@pytest.mark.parametrize("app_setting, own, stops", [(False, True, True), (True, False, False)])
def test_one_reply_can_choose_for_itself(app_setting, own, stops):
    log: list = []
    app = Cheema(stop_streams_on_disconnect=app_setting)

    @app.get("/s")
    async def stream():
        async def gen():
            for _ in range(20):
                await asyncio.sleep(0.01)
                yield "x"
            log.append("finished")

        response = StreamingResponse(gen())
        response.stop_on_disconnect = own
        return response

    body = asyncio.run(_call(app, "/s", leave_after=0.05))
    assert (log == []) is stops and (len(body) < 20) is stops


def test_content_that_never_waits_does_not_hold_up_the_server():
    app = Cheema()
    produced = []

    @app.get("/s")
    async def stream():
        def gen():
            while len(produced) < 2000:
                produced.append(1)
                yield "x"

        return StreamingResponse(gen())

    @app.get("/count")
    async def count():
        return len(produced)

    async def main():
        streaming = asyncio.create_task(_call(app, "/s"))
        await asyncio.sleep(0)
        seen = int(await _call(app, "/count"))
        await streaming
        return seen

    assert asyncio.run(main()) < 2000


def test_an_error_in_the_content_is_still_raised():
    app = Cheema(stop_streams_on_disconnect=True)

    @app.get("/s")
    async def stream():
        async def gen():
            yield "x"
            raise ValueError("boom")

        return StreamingResponse(gen())

    with pytest.raises(ValueError, match="boom"):
        asyncio.run(_call(app, "/s"))
    assert app._inflight_http == 0


class Ask(Model):
    words: int


def test_a_body_that_was_read_does_not_stop_the_watching():
    log: list = []
    app = Cheema(stop_streams_on_disconnect=True)

    @app.post("/s")
    async def stream(body: Ask):
        return StreamingResponse(_endless(log))

    headers = [(b"content-type", b"application/json"), (b"content-length", b"11")]
    asyncio.run(_call(app, "/s", method="POST", headers=headers, body=b'{"words":1}', leave_after=0.05))
    assert log == ["closed"]


def test_a_body_left_for_the_content_to_read_stays_there():
    app = Cheema(stop_streams_on_disconnect=True)

    @app.post("/echo")
    async def echo(request: Request):
        async def gen():
            await asyncio.sleep(0.02)
            yield await request.body(request.scope["cheema.receive"])

        return StreamingResponse(gen())

    assert TestClient(app).post("/echo", content=b"hello").content == b"hello"


@pytest.mark.parametrize("gzip", [False, True])
def test_the_test_clients_get_the_whole_stream(gzip):
    app = Cheema(stop_streams_on_disconnect=True)
    if gzip:
        app.use_asgi(GZipMiddleware(minimum_size=1))

    async def gen():
        for n in range(3):
            await asyncio.sleep(0.01)
            yield str(n)

    @app.get("/s")
    async def stream():
        return StreamingResponse(gen(), media_type="text/plain")

    assert TestClient(app).get("/s").text == "012"

    async def main():
        return (await AsyncTestClient(app).get("/s")).text

    assert asyncio.run(main()) == "012"


@pytest.mark.parametrize("stops", [False, True])
def test_a_quiet_event_stream_outlives_its_pings(stops):
    app = Cheema(stop_streams_on_disconnect=stops)

    @app.get("/s")
    async def stream():
        async def gen():
            yield "first"
            await asyncio.sleep(0.2)
            yield "second"

        return EventSourceResponse(gen(), ping_interval=0.05)

    text = TestClient(app).get("/s").text
    assert text.index("data: first") < text.index("event: ping") < text.index("data: second")


def _quiet_app(closed, **kwargs):
    app = Cheema(**kwargs)

    @app.get("/s")
    async def stream():
        async def gen():
            try:
                yield "first"
                await asyncio.sleep(3600)
            finally:
                closed.append(True)

        return EventSourceResponse(gen(), ping_interval=0.05)

    return app


def test_a_quiet_event_stream_ends_once_its_client_has_left():
    # Without the setting: nothing else would ever free the request slot.
    closed: list = []
    app = _quiet_app(closed, max_concurrency=2)

    async def main():
        for _ in range(5):
            await _call(app, "/s", leave_after=0.01)

    asyncio.run(main())
    assert closed == [True] * 5


def test_a_quiet_event_stream_stays_while_its_client_does():
    closed: list = []
    app = _quiet_app(closed)

    async def main():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(_call(app, "/s"), 0.4)

    asyncio.run(main())


@pytest.mark.parametrize("stops", [False, True])
def test_a_quiet_event_stream_whose_body_was_not_read_stays_while_its_client_does(stops):
    closed: list = []
    app = _quiet_app(closed, stop_streams_on_disconnect=stops)
    headers = [(b"content-length", b"1")]
    body = asyncio.run(_call(app, "/s", headers=headers, body=b"x", leave_after=0.4))
    assert body.count(b"event: ping") >= 3 and closed == [True]


@pytest.mark.parametrize("stops", [False, True])
def test_a_client_gone_before_the_stream_starts_is_not_an_error(stops):
    closed: list = []
    app = _quiet_app(closed, stop_streams_on_disconnect=stops)
    ran: list = []

    @app.get("/b")
    async def with_background():
        async def gen():
            await asyncio.sleep(3600)
            yield "never"

        return EventSourceResponse(gen(), ping_interval=0.05, background=BackgroundTask(ran.append, True))

    async def main(path):
        async def receive():
            return {"type": "http.disconnect"}

        async def send(message):
            pass

        scope = {"type": "http", "method": "GET", "path": path, "query_string": b"", "headers": []}
        await asyncio.wait_for(app(scope, receive, send), 5)

    asyncio.run(main("/s"))
    asyncio.run(main("/b"))
    assert ran == [True]


def test_content_that_watches_for_the_disconnect_still_hears_of_it():
    # hypercorn tells of a disconnect once, and the framework's watcher is the one that reads it.
    app = Cheema()
    heard: list = []

    @app.get("/s")
    async def stream(request: Request):
        before = request.scope["cheema.receive"]

        async def gen():
            told = asyncio.ensure_future(before())
            while not told.done():  # busy, so only the content itself can end it
                yield "x"
                await asyncio.sleep(0.01)
            heard.append(told.result()["type"])

        return EventSourceResponse(gen(), ping_interval=0.5)

    async def main():
        left = asyncio.Event()
        messages = [{"type": "http.disconnect"}, {"type": "http.request", "body": b"", "more_body": False}]

        async def receive():
            if len(messages) == 2:
                return messages.pop()
            await left.wait()
            if messages:
                return messages.pop()
            await asyncio.Event().wait()  # never says it again

        async def send(message):
            pass

        asyncio.get_running_loop().call_later(0.05, left.set)
        scope = {"type": "http", "method": "GET", "path": "/s", "query_string": b"", "headers": []}
        await asyncio.wait_for(app(scope, receive, send), 3)

    asyncio.run(main())
    assert heard == ["http.disconnect"]


def test_reading_for_the_disconnect_after_a_stream_does_not_wait_for_ever():
    app = Cheema()
    heard: list = []

    @app.get("/s")
    async def stream(request: Request):
        async def later():
            heard.append((await request.scope["cheema.receive"]())["type"])

        async def gen():
            yield "x"

        return EventSourceResponse(gen(), ping_interval=0.5, background=BackgroundTask(later))

    assert "data: x" in TestClient(app).get("/s").text
    assert heard == ["http.disconnect"]


@pytest.fixture
def server_handler():
    """A SIGTERM handler such as a server installs, put back afterwards."""
    got: list = []
    before = {n: signal.getsignal(n) for n in (signal.SIGINT, signal.SIGTERM)}
    signal.signal(signal.SIGTERM, lambda number, frame: got.append(number))
    yield got
    for number, handler in before.items():
        signal.signal(number, handler)


@pytest.mark.parametrize("stops", [False, True])
def test_a_quiet_event_stream_does_not_hold_up_a_stopping_server(stops, server_handler):
    closed: list = []
    app = _quiet_app(closed, stop_streams_on_disconnect=stops)

    async def main():
        asyncio.get_running_loop().call_later(0.2, signal.raise_signal, signal.SIGTERM)
        return await _call(app, "/s")  # the client stays

    for run in range(2):  # a server started again in the same process is seen too
        assert b"data: first" in asyncio.run(main())
    assert closed == [True, True]
    assert server_handler == [signal.SIGTERM] * 2  # the server's own handler still runs


def test_a_stream_still_sending_events_is_not_cut_when_the_server_stops(server_handler):
    app = Cheema()

    @app.get("/s")
    async def stream():
        async def gen():
            for n in range(10):
                await asyncio.sleep(0.03)
                yield str(n)

        return EventSourceResponse(gen(), ping_interval=0.2)

    async def main():
        asyncio.get_running_loop().call_later(0.05, signal.raise_signal, signal.SIGTERM)
        return await _call(app, "/s")

    assert b"data: 9" in asyncio.run(main())


def test_one_reply_can_keep_a_quiet_stream_after_the_client_left():
    app = Cheema()
    done: list = []

    @app.get("/s")
    async def stream():
        async def gen():
            yield "first"
            await asyncio.sleep(0.2)
            done.append(True)
            yield "second"

        reply = EventSourceResponse(gen(), ping_interval=0.05)
        reply.stop_on_disconnect = False
        return reply

    assert b"second" in asyncio.run(_call(app, "/s", leave_after=0.01))
    assert done == [True]


def test_a_timeout_raised_by_the_content_is_not_taken_for_a_ping():
    async def gen():
        yield "first"
        raise TimeoutError("upstream")

    async def send(message):
        pass

    with pytest.raises(TimeoutError, match="upstream"):
        asyncio.run(EventSourceResponse(gen(), ping_interval=5).send(send))


def test_a_stream_stopped_before_its_first_chunk_is_not_cached():
    app = Cheema(stop_streams_on_disconnect=True)
    app.use_asgi(ResponseCacheMiddleware(ttl_seconds=60))

    @app.get("/s")
    async def stream():
        async def gen():
            await asyncio.sleep(0.1)
            yield "whole"

        return StreamingResponse(gen(), media_type="text/plain")

    async def main():
        await _call(app, "/s", leave_after=0.02)
        return await _call(app, "/s")

    assert asyncio.run(main()) == b"whole"


@pytest.mark.parametrize("headers", [[], [(b"content-length", b"20")], [(b"transfer-encoding", b"chunked")]])
@pytest.mark.parametrize("stops", [None, False, True])
@pytest.mark.parametrize("wait", [0, 0.4])  # before and after the app starts to look for the client
def test_a_body_left_unread_reaches_content_that_reads_it_later(headers, stops, wait):
    app = Cheema(stop_streams_on_disconnect=stops)

    @app.post("/s")
    async def stream(request: Request):
        async def gen():
            await asyncio.sleep(wait)
            async for chunk in request.stream():
                yield chunk
                await asyncio.sleep(wait)

        return StreamingResponse(gen())

    async def main():
        end = [{"type": "http.request", "body": b"", "more_body": False}]
        messages = end + [{"type": "http.request", "body": b"y" * 10, "more_body": True}, {"type": "http.request", "body": b"x" * 10, "more_body": True}]
        sent = []

        async def receive():
            if messages:
                return messages.pop()
            await asyncio.Event().wait()

        async def send(message):
            sent.append(message.get("body", b""))

        scope = {"type": "http", "method": "POST", "path": "/s", "query_string": b"", "headers": headers, "http_version": "2"}
        await asyncio.wait_for(app(scope, receive, send), 5)
        return b"".join(sent)

    assert asyncio.run(main()) == b"x" * 10 + b"y" * 10
