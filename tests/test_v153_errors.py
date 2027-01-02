import asyncio
import logging

import pytest

from cheema import (
    AsyncTestClient,
    BackgroundTasks,
    Cheema,
    Depends,
    HTTPError,
    JSONResponse,
    NDJSONResponse,
    Request,
    TextResponse,
    WebSocket,
)
from cheema.testing import TestClient


@pytest.fixture
def errors(caplog):
    caplog.set_level(logging.ERROR, logger="cheema.error")
    return lambda: [(r.getMessage(), r.exc_info[0].__name__) for r in caplog.records if r.name == "cheema.error"]


def raises(app, path, exc):
    async def route():
        raise exc

    app.get(path, name=path)(route)


@pytest.mark.parametrize("problem_details", [False, True])
def test_an_exception_handler_that_raises_is_answered(problem_details, errors):
    app = Cheema(problem_details=problem_details)
    raises(app, "/key", KeyError("k"))
    raises(app, "/value", ValueError("v"))
    raises(app, "/teapot", HTTPError(418, "Teapot"))
    raises(app, "/gone", HTTPError(410, "Gone"))

    @app.exception_handler(KeyError)
    async def key(req, exc):
        raise HTTPError(404, "No such thing", headers={"x-a": "1"})

    @app.exception_handler(ValueError)
    async def value(req, exc):
        raise RuntimeError("broken handler")

    @app.exception_handler(418)
    async def teapot(req, exc):
        raise exc

    @app.exception_handler(410)
    async def gone(req, exc):
        raise LookupError("broken too")

    c = TestClient(app)
    r = c.get("/key")
    assert (r.status_code, r.headers["x-a"]) == (404, "1")
    assert c.get("/teapot").status_code == 418
    assert errors() == []
    for path in ("/value", "/gone"):
        r = c.get(path)
        assert r.status_code == 500 and ("problem" in r.headers["content-type"]) is problem_details
    assert [name for _msg, name in errors()] == ["RuntimeError", "LookupError"]
    assert app._inflight_http == 0 and app._drain_event.is_set()


def test_a_cleanup_that_fails_after_a_streamed_reply_does_not_count_for_ever():
    app = Cheema(dependency_cleanup=True)

    async def broken():
        yield 1
        raise RuntimeError("cleanup failed")

    @app.get("/rows", dependencies=[Depends(broken)])
    async def rows():
        return NDJSONResponse(iter([{"a": 1}]))

    try:
        TestClient(app).get("/rows")
    except RuntimeError:
        pass
    assert app._inflight_http == 0 and app._drain_event.is_set()


def test_the_handler_for_another_status_answers_the_error_a_handler_raised():
    app = Cheema()
    raises(app, "/key", KeyError("k"))

    @app.exception_handler(KeyError)
    async def key(req, exc):
        raise HTTPError(404, "No such thing")

    @app.exception_handler(404)
    async def missing(req, exc):
        return TextResponse(f"own {exc.message}", status=404)

    r = TestClient(app).get("/key")
    assert (r.status_code, r.text) == (404, "own No such thing")


def test_handlers_for_500_and_408(errors):
    app = Cheema(request_timeout=0.05)
    raises(app, "/boom", KeyError("k"))
    raises(app, "/db", TimeoutError("database"))

    @app.get("/slow")
    async def slow():
        await asyncio.sleep(5)

    c = TestClient(app)
    assert (c.get("/boom").status_code, c.get("/slow").status_code, c.get("/db").status_code) == (500, 408, 408)
    # The app's own timeout is logged; a request that took too long is not an error in the code.
    assert [msg for msg, _ in errors()] == ["Unhandled KeyError in GET /boom", "Unhandled TimeoutError in GET /db"]

    @app.exception_handler(500)
    async def broken(req, exc):
        return {"own": type(exc).__name__}

    @app.exception_handler(408)
    async def late(req, exc):
        return {"own": "late"}

    r = c.get("/boom")
    assert (r.status_code, r.json()) == (500, {"own": "KeyError"})
    assert len(errors()) == 3
    r = c.get("/slow")
    assert (r.status_code, r.json()) == (408, {"own": "late"})

    @app.exception_handler(Exception)
    async def anything(req, exc):
        return JSONResponse({"own": "any"}, status=503)

    assert (c.get("/boom").json(), c.get("/slow").json()) == ({"own": "any"}, {"own": "any"})


def test_the_404_handler_answers_every_missing_page(tmp_path):
    app = Cheema(redirect_slashes=False)
    (tmp_path / "pub").mkdir()
    (tmp_path / "secret").write_text("s")
    (tmp_path / "pub" / "link").symlink_to(tmp_path / "secret")
    app.mount_static("/static", str(tmp_path / "pub"))

    @app.get("/health")
    async def health():
        return 1

    paths = ("/health/", "//health", "/nope", "/static/nope", "/static/a\x00b")
    c = TestClient(app)
    plain = [c.get(p).json() for p in paths]
    assert plain == [{"error": "Not Found"}] * 5
    assert c.get("/static/link").json() == {"error": "Forbidden"}

    @app.exception_handler(404)
    async def missing(req, exc):
        return {"own": 404}

    @app.exception_handler(403)
    async def forbidden(req, exc):
        return {"own": 403}

    for p in paths:
        r = c.get(p)
        assert (r.status_code, r.json()) == (404, {"own": 404}), p
    assert c.get("/static/link").json() == {"own": 403}


def test_errors_in_a_mount_gate_are_handled_as_in_a_route(errors):
    class NotSignedIn(Exception):
        pass

    async def gate(req: Request):
        if req.path == "/a/broken":
            raise LookupError("gate")
        if req.path == "/a/no":
            return False
        raise NotSignedIn()

    app = Cheema(problem_details=True)
    app.mount("/a", Cheema(), auth=gate)

    @app.exception_handler(NotSignedIn)
    async def sign_in(req, exc):
        return TextResponse("sign in", status=401)

    c = TestClient(app)
    assert (c.get("/a/x").status_code, c.get("/a/x").text) == (401, "sign in")
    assert c.get("/a/broken").json()["status"] == 500
    assert [name for _msg, name in errors()] == ["LookupError"]
    r = c.get("/a/no")
    assert (r.status_code, r.json()["title"]) == (401, "Unauthorized")

    @app.exception_handler(401)
    async def own(req, exc):
        return {"own": 401}

    assert c.get("/a/no").json() == {"own": 401}


async def _talk(app, path, *, leave=False):
    async with AsyncTestClient(app) as c:
        ws = await c.websocket_connect(path)
        if leave:
            await ws.close()
        reply = None if leave else await ws.receive()
        await asyncio.wait_for(ws._task, 1)
        return reply


def test_websocket_errors_are_logged(errors):
    app = Cheema()

    @app.websocket("/broken/{n}")
    async def broken(ws: WebSocket, n: int):
        await ws.accept()
        raise KeyError("bug")

    @app.websocket("/refused")
    async def refused(ws: WebSocket):
        await ws.accept()
        raise HTTPError(403, "No")

    @app.websocket("/down")
    async def down(ws: WebSocket):
        await ws.accept()
        raise ConnectionRefusedError("database")

    assert asyncio.run(_talk(app, "/broken/1"))["code"] == 1011
    assert asyncio.run(_talk(app, "/refused"))["code"] == 1008
    asyncio.run(_talk(app, "/down"))
    assert errors() == [("Unhandled KeyError in WS /broken/1", "KeyError"), ("Unhandled ConnectionRefusedError in WS /down", "ConnectionRefusedError")]


def test_a_websocket_client_that_leaves_is_no_error(errors):
    app = Cheema()
    done = []

    async def dep():
        try:
            yield 1
        finally:
            done.append("closed")

    @app.websocket("/echo")
    async def echo(ws: WebSocket, tasks: BackgroundTasks, d=Depends(dep)):
        tasks.add_task(done.append, "task")
        await ws.accept()
        while True:
            await ws.send_text(await ws.receive_text())

    @app.websocket("/idle")
    async def idle(ws: WebSocket):
        await ws.accept()
        await ws.receive_with_idle_timeout(0.02)

    asyncio.run(_talk(app, "/echo", leave=True))
    assert asyncio.run(_talk(app, "/idle"))["code"] == 1001
    assert errors() == []
    assert done == ["closed", "task"]


def test_websocket_background_tasks_run_after_the_handler():
    app = Cheema()
    done = []

    @app.websocket("/ok")
    async def ok(ws: WebSocket, tasks: BackgroundTasks):
        tasks.add_task(done.append, ws.closed)
        await ws.accept()
        tasks.add_task(lambda: done.append(ws.closed))

    @app.websocket("/broken")
    async def broken(ws: WebSocket, tasks: BackgroundTasks):
        tasks.add_task(done.append, "never")
        await ws.accept()
        raise KeyError("bug")

    assert asyncio.run(_talk(app, "/ok"))["code"] == 1000
    asyncio.run(_talk(app, "/broken"))
    assert done == [False, True]


def _scope(path):
    return {"type": "http", "method": "GET", "path": path, "query_string": b"", "headers": []}


async def _no_message():
    await asyncio.sleep(5)


async def _ignore(message):
    pass


def test_a_request_cancelled_while_it_waits_for_a_slot_is_not_counted():
    async def main():
        app = Cheema(max_concurrency=1, request_timeout=0)
        entered, leave = asyncio.Event(), asyncio.Event()

        @app.get("/hold")
        async def hold():
            entered.set()
            await leave.wait()

        first = asyncio.ensure_future(app(_scope("/hold"), _no_message, _ignore))
        await entered.wait()
        second = asyncio.ensure_future(app(_scope("/hold"), _no_message, _ignore))
        await asyncio.sleep(0.01)
        assert app._inflight_http == 2
        second.cancel()
        await asyncio.gather(second, return_exceptions=True)
        assert app._inflight_http == 1
        leave.set()
        await first
        assert app._inflight_http == 0 and app._drain_event.is_set()

    asyncio.run(main())


def test_cleanups_run_when_a_request_is_cancelled_after_its_handler():
    async def main():
        closed = []
        app = Cheema(dependency_cleanup=True, request_timeout=0)

        async def resource():
            try:
                yield 1
            except BaseException as exc:
                closed.append(type(exc).__name__)
                raise
            finally:
                closed.append("closed")

        reached = asyncio.Event()

        @app.use
        async def wait(req, call_next):
            reply = await call_next(req)
            reached.set()
            await asyncio.sleep(5)
            return reply

        @app.get("/rows", dependencies=[Depends(resource)])
        async def rows():
            return NDJSONResponse(iter([1]))

        task = asyncio.ensure_future(app(_scope("/rows"), _no_message, _ignore))
        await reached.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert closed[-1] == "closed" and app._inflight_http == 0

    asyncio.run(main())
