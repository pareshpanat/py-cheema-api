"""Streams whose clients have left: they give their request slot back and don't run for good."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Annotated, Any

import pytest

import cheema.app as app_module
from cheema import (
    BackgroundTask,
    Cheema,
    CSVResponse,
    EventSourceResponse,
    FileResponse,
    JSONResponse,
    Request,
    SQLiteDatabase,
    StreamingResponse,
    bulkhead,
    use_database,
)


@pytest.fixture(autouse=True)
def look_soon(monkeypatch):
    monkeypatch.setattr(app_module, "_LOOK_AFTER", 0.02)


async def call(app, path, *, leave_after=None, leave_at=None, method="GET", headers=(), body=b"", out=None):
    """Call ``app`` as a server does. Once the client has left, sending neither fails nor waits."""
    sent = [] if out is None else out
    left = asyncio.Event()
    events = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        if events:
            return events.pop(0)
        await left.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if len(sent) == leave_at:
            left.set()

    scope = {"type": "http", "method": method, "path": path, "query_string": b"", "headers": list(headers)}
    if leave_after is not None:
        asyncio.get_running_loop().call_later(leave_after, left.set)
    await app(scope, receive, send)
    return b"".join(m.get("body", b"") for m in sent)


def streams_app(log, *, slots=2, **options):
    """An app with two request slots and every kind of endless stream."""
    app = Cheema(max_concurrency=slots, **options)
    child = Cheema(max_concurrency=slots, **options)

    async def endless(item="x", wait=0.005):
        try:
            while True:
                yield item
                await asyncio.sleep(wait)
        finally:
            log.append("closed")

    def endless_sync():
        try:
            while True:
                yield "x"
        finally:
            log.append("closed")

    class Own(StreamingResponse):
        async def send(self, send):
            await super().send(send)

    async def unread(req: Request):
        return StreamingResponse(endless())

    async def unread_events(req: Request):
        return EventSourceResponse(endless())

    app.get("/events")(lambda: EventSourceResponse(endless()))
    app.get("/events-without-pings")(lambda: EventSourceResponse(endless(), ping_interval=None))
    app.get("/stream")(lambda: StreamingResponse(endless()))
    app.get("/never-waits")(lambda: StreamingResponse(endless(wait=0)))
    app.get("/plain-generator")(lambda: StreamingResponse(endless_sync()))
    app.get("/own-class")(lambda: Own(endless()))
    app.post("/unread-body")(unread)
    app.post("/unread-body-events")(unread_events)
    child.get("/stream")(lambda: StreamingResponse(endless()))

    @app.get("/silent")
    async def silent():
        async def nothing():
            try:
                await asyncio.Event().wait()
                yield "never"
            finally:
                log.append("closed")

        return StreamingResponse(nothing())

    @app.get("/handler")
    async def handler():
        try:
            while True:
                yield {"n": 1}
                await asyncio.sleep(0.005)
        finally:
            log.append("closed")

    @app.get("/ok")
    async def ok():
        return "ok"

    child.get("/ok")(ok)
    app.mount("/child", child)
    app.state.child = child
    return app


KINDS = [
    "/events", "/events-without-pings", "/stream", "/never-waits", "/plain-generator", "/own-class", "/silent",
    "/handler", "/child/stream", "/unread-body", "/unread-body-events",
]


async def leave(app, path, count, after=0.01):
    method, body = ("POST", b"z" * 50) if "unread" in path else ("GET", b"")
    headers = [(b"content-length", b"50")] if body else []
    return [asyncio.ensure_future(call(app, path, leave_after=after, method=method, headers=headers, body=body)) for _ in range(count)]


@pytest.mark.parametrize("path", KINDS)
def test_clients_that_leave_do_not_use_up_the_request_slots(path):
    log: list = []
    app = streams_app(log)
    ok = "/child/ok" if path.startswith("/child") else "/ok"

    async def main():
        tasks = await leave(app, path, 6)
        try:
            return await asyncio.wait_for(call(app, ok), 3)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    assert asyncio.run(main()) == b"ok"


@pytest.mark.parametrize("path", KINDS)
def test_a_stream_without_a_client_is_stopped_after_a_while(path, caplog):
    log: list = []
    app = streams_app(log, abandoned_stream_timeout=0.1)

    async def main():
        tasks = await leave(app, path, 2)
        await asyncio.wait_for(asyncio.gather(*tasks), 3)

    with caplog.at_level(logging.WARNING):
        asyncio.run(main())
    assert log == ["closed"] * 2
    assert not app._abandoned and not app.state.child._abandoned
    assert app._sem._value == 2 and app.state.child._sem._value == 2  # each slot given back once
    assert sum(getattr(r, "event", "") == "stream.stopped" for r in caplog.records) == 1


@pytest.mark.parametrize("limit", [None, 0])
def test_the_time_can_be_turned_off(limit):
    log: list = []
    app = streams_app(log, abandoned_stream_timeout=limit)

    async def main():
        task, = await leave(app, "/stream", 1)
        await asyncio.sleep(0.3)
        assert not task.done() and not log and len(app._abandoned) == 1
        assert app._abandoned and next(iter(app._abandoned.values())).timer is None
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(main())


@pytest.mark.parametrize("path", ["/stream", "/events", "/silent"])
def test_only_so_many_run_on_and_the_oldest_stop_first(path, monkeypatch):
    monkeypatch.setattr(app_module, "_MIN_ABANDONED", 3)
    log: list = []
    app = streams_app(log)

    async def main():
        tasks = []
        for _ in range(8):
            tasks += await leave(app, path, 1)
            await asyncio.sleep(0.06)
        await asyncio.sleep(0.1)
        assert [t.done() for t in tasks] == [True] * 5 + [False] * 3
        assert len(app._abandoned) == 3
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(main())
    assert log == ["closed"] * 8 and not app._abandoned


def test_a_stream_with_an_end_still_finishes_its_work():
    saved: list = []
    app = Cheema(max_concurrency=1)

    @app.get("/chat")
    async def chat():
        async def words():
            text = ""
            for n in range(20):
                await asyncio.sleep(0.01)
                text += str(n)
                yield str(n)
            saved.append(text)

        return StreamingResponse(words(), background=BackgroundTask(saved.append, "background"))

    asyncio.run(call(app, "/chat", leave_after=0.05))
    assert saved == ["".join(str(n) for n in range(20)), "background"]


@pytest.mark.parametrize("own", [False, True])
def test_a_stopped_stream_runs_its_cleanup_and_its_background_task_once(own):
    log: list = []

    class Own(StreamingResponse):
        async def send(self, send):
            await super().send(send)

    app = Cheema(abandoned_stream_timeout=0.05)

    @app.get("/s")
    async def stream():
        async def gen():
            try:
                while True:
                    yield "x"
                    await asyncio.sleep(0.005)
            except asyncio.CancelledError:
                log.append("cancelled")
                return  # even if it takes the cancelling for an end
            finally:
                log.append("closed")

        return (Own if own else StreamingResponse)(gen(), background=BackgroundTask(log.append, "background"))

    asyncio.run(call(app, "/s", leave_after=0.01))
    assert log in (["cancelled", "closed", "background"], ["closed", "background"])  # waiting, or paused at ``yield``


@pytest.mark.parametrize("own", [False, True])
def test_a_long_background_task_is_not_part_of_the_stream(own):
    log: list = []

    class Own(StreamingResponse):
        async def send(self, send):
            await super().send(send)

    app = Cheema(abandoned_stream_timeout=0.05)

    async def work():
        await asyncio.sleep(0.3)
        log.append("worked")

    @app.get("/s")
    async def stream():
        async def gen():
            for _ in range(5):
                yield "x"
                await asyncio.sleep(0.015)

        return (Own if own else StreamingResponse)(gen(), background=BackgroundTask(work))

    asyncio.run(call(app, "/s", leave_after=0.01))
    assert log == ["worked"]


def test_an_error_in_the_content_of_an_abandoned_stream_is_raised():
    app = Cheema()

    @app.get("/s")
    async def stream():
        async def gen():
            yield "x"
            await asyncio.sleep(0.1)
            raise TimeoutError("its own")

        return StreamingResponse(gen())

    with pytest.raises(TimeoutError, match="its own"):
        asyncio.run(call(app, "/s", leave_after=0.01))
    assert app._sem._value == 200 and not app._abandoned


@pytest.mark.parametrize("where", ["app", "reply"])
def test_an_explicit_false_still_runs_on_in_its_slot(where):
    app = Cheema(max_concurrency=1, abandoned_stream_timeout=0.05, **({"stop_streams_on_disconnect": False} if where == "app" else {}))
    done: list = []

    @app.get("/s")
    async def stream():
        async def gen():
            for _ in range(20):
                yield "x"
                await asyncio.sleep(0.01)
            done.append(app._sem._value)

        reply = StreamingResponse(gen())
        if where == "reply":
            reply.stop_on_disconnect = False
        return reply

    assert asyncio.run(call(app, "/s", leave_after=0.01)) == b"x" * 20
    assert done == [0]


def test_a_reply_that_never_waits_leaves_time_for_others():
    app = streams_app([], slots=100)

    async def main():
        tasks = []
        for path in ("/never-waits", "/plain-generator"):
            for _ in range(40):
                tasks += await leave(app, path, 1, after=0)
        await asyncio.sleep(0.5)
        started = time.perf_counter()
        for _ in range(20):
            await asyncio.wait_for(call(app, "/ok"), 3)
        took = time.perf_counter() - started
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        return took

    assert asyncio.run(main()) < 2


def test_a_bulkhead_slot_is_given_back_at_once_also_with_an_unread_body():
    app = Cheema()

    @bulkhead(1)
    async def busy():
        while True:
            yield "x"
            await asyncio.sleep(0.005)

    @app.post("/s")
    async def stream(req: Request):
        return StreamingResponse(busy())

    async def main():
        headers = [(b"content-length", b"5")]
        for _ in range(3):  # each finds the slot free again
            out: list = []
            await asyncio.wait_for(call(app, "/s", method="POST", headers=headers, body=b"abcde", leave_after=0.03, out=out), 3)
            assert out[0]["status"] == 200 and len(out) > 2

    asyncio.run(main())


def test_an_unread_body_is_kept_only_up_to_the_limit():
    app = Cheema(max_body_bytes=1000)
    result: list = []

    @app.post("/s")
    async def stream(req: Request):
        async def gen():
            yield "x"
            await asyncio.sleep(0.2)
            watch = req.scope["cheema.client_watch"]
            result.append(sum(len(e["body"]) for e in watch._events))
            try:
                await req.body()
            except Exception as exc:
                result.append(getattr(exc, "status", None))

        return StreamingResponse(gen())

    async def main():
        async def receive():
            await asyncio.sleep(0)
            return {"type": "http.request", "body": b"y" * 300, "more_body": True}

        async def send(message):
            pass

        scope = {"type": "http", "method": "POST", "path": "/s", "query_string": b"", "headers": [(b"transfer-encoding", b"chunked")]}
        await asyncio.wait_for(app(scope, receive, send), 5)

    asyncio.run(main())
    assert result == [1200, 413]


def test_a_body_read_later_by_the_content_keeps_its_order_while_it_is_awaited():
    # The content waits for the body when the app starts to look for the client, which takes none of it.
    app = Cheema()

    @app.post("/echo")
    async def echo(req: Request):
        return StreamingResponse(req.stream())

    async def main():
        chunks = [b"a", b"b", b"c", b""]

        async def receive():
            await asyncio.sleep(0.05)
            if not chunks:
                await asyncio.Event().wait()
            chunk = chunks.pop(0)
            return {"type": "http.request", "body": chunk, "more_body": bool(chunks)}

        sent = []

        async def send(message):
            sent.append(message.get("body", b""))

        scope = {"type": "http", "method": "POST", "path": "/echo", "query_string": b"", "headers": [(b"transfer-encoding", b"chunked")]}
        await asyncio.wait_for(app(scope, receive, send), 5)
        return b"".join(sent)

    assert asyncio.run(main()) == b"abc"


@pytest.mark.parametrize("static", [False, True])
def test_a_big_file_is_not_read_on_for_a_client_that_left(tmp_path, static, monkeypatch):
    monkeypatch.setattr(app_module, "_LOOK_AFTER", 0)
    (tmp_path / "big.bin").write_bytes(b"\0" * 40_000_000)
    ran: list = []
    app = Cheema()
    app.mount_static("/files", str(tmp_path))

    @app.get("/file")
    async def file():
        return FileResponse(str(tmp_path / "big.bin"), background=BackgroundTask(ran.append, 1))

    whole = asyncio.run(call(app, "/files/big.bin" if static else "/file"))
    assert len(whole) == 40_000_000
    part = asyncio.run(call(app, "/files/big.bin" if static else "/file", leave_at=100))
    assert len(part) < 20_000_000
    assert ran == ([] if static else [1, 1])


def test_replies_that_are_not_streams_are_sent_as_before():
    app = Cheema()

    @app.get("/j")
    async def j():
        return JSONResponse({"a": 1})

    assert asyncio.run(call(app, "/j", leave_after=0)) == b'{"a":1}'


@pytest.mark.parametrize("cleanup", [False, True])
def test_a_stream_that_keeps_a_database_connection_gives_it_back_sooner(monkeypatch, cleanup):
    monkeypatch.setattr(app_module, "_KEEPS_CONNECTION", 0.1)
    app = Cheema(dependency_cleanup=cleanup)
    db = SQLiteDatabase(":memory:")
    app.add_database(db)

    @app.get("/live")
    async def live(conn: Annotated[Any, use_database()]):
        rows = conn.iterate("SELECT 1 AS n")
        await anext(rows)  # from here on the reply keeps the connection

        async def endless():
            while True:
                yield "1"
                await asyncio.sleep(0.005)
                assert rows is not None

        return StreamingResponse(endless())

    async def main():
        await app._run_startup()
        try:
            out = await asyncio.wait_for(call(app, "/live", leave_after=0.01), 3)
            return out, await call(app, "/live", leave_after=0.01)
        finally:
            await app._run_shutdown()

    first, second = asyncio.run(main())
    assert set(first) == set(second) == {ord("1")}


@pytest.mark.parametrize("timeout", [0.05, None])
def test_an_exception_handler_that_never_ends_does_not_keep_its_slot(monkeypatch, timeout):
    monkeypatch.setattr(app_module, "_ERROR_HANDLER_TIMEOUT", 0.1)
    app = Cheema(max_concurrency=1, request_timeout=timeout)

    @app.exception_handler(ValueError)
    async def handler(req, exc):
        await asyncio.sleep(3600 if timeout else 0.2)
        return JSONResponse({"handled": True}, status=400)

    @app.get("/x")
    async def x():
        raise ValueError("x")

    async def main():
        for _ in range(2):
            out: list = []
            await asyncio.wait_for(call(app, "/x", out=out), 3)
            assert out[0]["status"] == (500 if timeout else 400)

    asyncio.run(main())


def test_plain_content_that_blocks_leaves_most_of_the_time_to_others_once_its_client_left():
    app = Cheema()

    def slow():
        while True:
            time.sleep(0.02)
            yield "x"

    app.get("/slow")(lambda: StreamingResponse(slow()))

    async def main():
        task = asyncio.ensure_future(call(app, "/slow", leave_after=0))
        await asyncio.sleep(0.3)
        free = 0.0
        for _ in range(50):
            started = time.perf_counter()
            await asyncio.sleep(0.01)
            free += 0.01 if time.perf_counter() - started < 0.018 else 0.0
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return free

    assert asyncio.run(main()) > 0.3


@pytest.mark.parametrize("pause", ["sleep", "queue"])
def test_many_streams_that_wait_for_their_content_finish_as_soon_as_with_a_client(pause):
    """Such as the words of a language model: they come in bursts, a few milliseconds apart."""
    app = Cheema()
    done: list = []

    @app.get("/chat")
    async def chat():
        async def words():
            loop = asyncio.get_running_loop()
            queue: asyncio.Queue = asyncio.Queue()
            for n in range(60):
                if pause == "queue":
                    loop.call_later(0.002, queue.put_nowait, n)
                    await queue.get()
                else:
                    await asyncio.sleep(0.002)
                yield str(n)
            done.append(1)

        return StreamingResponse(words())

    async def main():
        started = time.perf_counter()
        await asyncio.wait_for(asyncio.gather(*(call(app, "/chat", leave_after=0) for _ in range(50))), 20)
        return time.perf_counter() - started

    assert asyncio.run(main()) < 3  # held up, each of the 3000 chunks would wait a good part of a second
    assert len(done) == 50


class Server:
    """``receive`` and ``send`` as a server has them: it says "disconnect" as soon as the reply is complete."""

    def __init__(self):
        self.complete = asyncio.Event()
        self.body = [{"type": "http.request", "body": b"", "more_body": False}]
        self.sent = b""

    async def receive(self):
        if self.body:
            return self.body.pop()
        await self.complete.wait()
        return {"type": "http.disconnect"}

    async def send(self, message):
        self.sent += message.get("body", b"")
        if message["type"] == "http.response.body" and not message.get("more_body"):
            self.complete.set()


@pytest.mark.parametrize("path, stops", [("/rows", None), ("/file", None), ("/busy", None), ("/stream", None), ("/stream", True), ("/events", True)])
def test_work_of_a_middleware_after_the_last_message_is_not_cancelled(tmp_path, monkeypatch, path, stops):
    monkeypatch.setattr(app_module, "_LOOK_AFTER", 0)
    (tmp_path / "big.bin").write_bytes(b"\0" * 5_000_000)
    app = Cheema(stop_streams_on_disconnect=stops)
    db = SQLiteDatabase(":memory:")
    app.add_database(db)
    log: list = []

    async def items():
        for _ in range(3):
            yield "x"
            await asyncio.sleep(0.01)

    @app.get("/rows")
    async def rows(conn: Annotated[Any, use_database()]):
        return CSVResponse(conn.iterate("SELECT 1 AS n"))

    app.get("/file")(lambda: FileResponse(str(tmp_path / "big.bin")))
    app.get("/busy")(lambda: StreamingResponse(bulkhead(2)(items)()))
    app.get("/stream")(lambda: StreamingResponse(items()))
    app.get("/events")(lambda: EventSourceResponse(items()))

    async def audited(scope, receive, send):
        async def record(message):
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body"):
                await asyncio.sleep(0.05)  # writes it down somewhere
                log.append(path)

        await app(scope, receive, record)

    async def main():
        await app._run_startup()
        server = Server()
        try:
            await asyncio.wait_for(audited({"type": "http", "method": "GET", "path": path, "query_string": b"", "headers": []}, server.receive, server.send), 5)
        finally:
            await app._run_shutdown()
        return server.sent

    assert asyncio.run(main())
    assert log == [path]


@pytest.mark.parametrize("reads_after", [0, 0.1])  # before and after receive() has failed
def test_content_that_reads_the_body_gets_an_error_of_receive(reads_after):
    app = Cheema()
    got: list = []

    @app.post("/s")
    async def stream(req: Request):
        async def gen():
            yield "a"
            await asyncio.sleep(0.04 + reads_after)
            try:
                await req.body()
            except PermissionError as exc:
                got.append(str(exc))
            yield "b"

        return StreamingResponse(gen())

    async def receive():  # a middleware that limits the body
        await asyncio.sleep(0.08)
        raise PermissionError("too much")

    async def send(message):
        pass

    scope = {"type": "http", "method": "POST", "path": "/s", "query_string": b"", "headers": [(b"content-length", b"9")]}
    asyncio.run(asyncio.wait_for(app(scope, receive, send), 3))
    assert got == ["too much"]


def test_a_file_is_sent_whole_if_a_middleware_says_disconnect_straight_after_the_body(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "_LOOK_AFTER", 0)
    (tmp_path / "big.bin").write_bytes(b"\0" * 5_000_000)
    app = Cheema()
    app.get("/file")(lambda: FileResponse(str(tmp_path / "big.bin")))
    body = [{"type": "http.request", "body": b"", "more_body": False}]
    size = 0

    async def receive():
        return body.pop() if body else {"type": "http.disconnect"}

    async def send(message):
        nonlocal size
        size += len(message.get("body", b""))

    asyncio.run(app({"type": "http", "method": "GET", "path": "/file", "query_string": b"", "headers": []}, receive, send))
    assert size == 5_000_000
    assert app._sem._value == 200 and not app._abandoned


def test_the_log_names_the_route_whose_stream_was_stopped(monkeypatch, caplog):
    monkeypatch.setattr(app_module, "_MIN_ABANDONED", 1)
    app = streams_app([], slots=1)

    async def main():
        first, = await leave(app, "/stream", 1)
        await asyncio.sleep(0.06)
        second, = await leave(app, "/silent", 1)
        await asyncio.wait_for(first, 3)
        second.cancel()
        await asyncio.gather(second, return_exceptions=True)

    with caplog.at_level(logging.WARNING):
        asyncio.run(main())
    assert [r.route for r in caplog.records if getattr(r, "event", "") == "stream.stopped"] == ["/stream"]
    assert app._sem._value == 1


def test_a_reply_that_asks_to_be_stopped_but_sends_its_own_way_gives_its_slot_back():
    app = Cheema(max_concurrency=1, abandoned_stream_timeout=0.1)
    closed: list = []

    class Own(StreamingResponse):
        stop_on_disconnect = True

        async def send(self, send):
            await super().send(send)

    async def endless():
        try:
            while True:
                yield "x"
                await asyncio.sleep(0.005)
        finally:
            closed.append(app._sem._value)

    app.get("/own")(lambda: Own(endless()))
    asyncio.run(asyncio.wait_for(call(app, "/own", leave_after=0.01), 3))
    assert closed == [1]
