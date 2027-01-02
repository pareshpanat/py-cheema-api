"""A handler may return the same response object for every request; nothing of one request may stay in it."""
import asyncio
import logging

import pytest

from cheema import (
    Cheema,
    Depends,
    FileResponse,
    HTMLResponse,
    JSONResponse,
    Request,
    Response,
    TestClient,
)


def cookies_for(app, user):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "GET", "path": "/", "query_string": b"", "headers": [(b"x-user", user)]}
    asyncio.run(app(scope, receive, send))
    return [value for name, value in sent[0]["headers"] if name == b"set-cookie"]


@pytest.mark.parametrize("make", [
    lambda path: JSONResponse({"a": 1}),
    lambda path: HTMLResponse("<p>a"),
    lambda path: Response(body=b"a"),
    lambda path: FileResponse(str(path)),
])
def test_the_next_visitor_gets_no_cookie_of_the_last_one(make, tmp_path):
    (tmp_path / "a.txt").write_text("a")
    shared = make(tmp_path / "a.txt")
    app = Cheema()

    def sign_in(req: Request, response: Response):
        response.set_cookie("session", req.headers.get("x-user"))

    @app.get("/", dependencies=[Depends(sign_in)])
    def page():
        return shared

    for user in (b"ann", b"bob", b"cid"):
        (cookie,) = cookies_for(app, user)
        assert cookie.startswith(b"session=" + user)


def test_background_tasks_of_one_request_do_not_run_again_for_the_next():
    ran = []
    shared = JSONResponse({})
    app = Cheema()

    from cheema import BackgroundTasks

    @app.get("/{name}")
    def page(name: str, tasks: BackgroundTasks):
        tasks.add_task(ran.append, name)
        return shared

    client = TestClient(app)
    client.get("/a")
    client.get("/b")
    assert ran == ["a", "b"] and shared.background is None


def test_an_error_line_cannot_be_forged_through_the_path(caplog):
    app = Cheema()

    @app.get("/{name}")
    def fail(name: str):
        raise RuntimeError("no")

    with caplog.at_level(logging.ERROR, logger="cheema.error"):
        assert TestClient(app).get("/a%0AERROR%20made-up").status_code == 500
    (record,) = [r for r in caplog.records if r.name == "cheema.error"]
    assert record.getMessage() == "Unhandled RuntimeError in GET /a\\x0aERROR made-up"
