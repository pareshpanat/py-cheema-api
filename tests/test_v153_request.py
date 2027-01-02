"""Reading a request: cookies, forms, bodies and ``request.state``."""
from __future__ import annotations

import asyncio
import copy
import gc
import json
import pickle
import sys
import weakref

import pytest

from cheema import (
    Cheema,
    Cookie,
    CSRFMiddleware,
    Depends,
    File,
    HTTPError,
    Request,
    Response,
    SessionMiddleware,
    UploadFile,
)
from cheema.request import State, _cookie_value, _parse_content_type, _parse_disposition
from cheema.testing import MCPTestClient, TestClient

B = "X"


def part(disposition: str, data: bytes = b"v", *more: str) -> bytes:
    lines = [f"--{B}", *([f"Content-Disposition: {disposition}"] if disposition else []), *more]
    return "\r\n".join(lines).encode() + b"\r\n\r\n" + data + b"\r\n"


END = f"--{B}--\r\n".encode()


def form(body: bytes, *, step: int = 0, app=None, content_type=f"multipart/form-data; boundary={B}"):
    """The parsed form, with the body arriving ``step`` bytes at a time."""
    chunks = [body] if not step else [body[i : i + step] for i in range(0, len(body), step)]
    events = [{"type": "http.request", "body": c, "more_body": i < len(chunks) - 1} for i, c in enumerate(chunks)]

    async def receive():
        return events.pop(0)

    async def main():
        req = Request({"type": "http", "headers": [(b"content-type", content_type.encode())]})
        out = {}
        for name, values in (await req.form_multi(receive)).items():
            out[name] = [(v.filename, await v.read()) if isinstance(v, UploadFile) else v for v in values]
        return out

    return asyncio.run(main())


@pytest.mark.parametrize("step", [0, 1, 7])
def test_names_may_hold_any_character(step):
    body = (
        part('form-data; name="a;b"')
        + part('form-data; name="f"; filename="report;final.pdf"', b"1")
        + part('form-data; name="f"; filename="a; b=c; \\"d\\".txt"', b"2")
        + part('form-data; name="f"; filename="ends in \\"', b"3")
        + part('form-data; name=plain; filename=x.txt', b"4")
        + part("FORM-DATA; NAME=\"g\" ; x ; filename=\"C:\\dir\\f.txt\"", b"5")
        + END
    )
    assert form(body, step=step) == {
        "a;b": ["v"],
        # escapes are handed on as they came, as they always were
        "f": [("report;final.pdf", b"1"), ('a; b=c; \\"d\\".txt', b"2"), ("ends in \\", b"3")],
        "plain": [("x.txt", b"4")],
        "g": [("C:\\dir\\f.txt", b"5")],
    }


def test_header_parameters():
    assert _parse_content_type('multipart/form-data; boundary="a;b=c"; charset=utf-8') == ("multipart/form-data", {"boundary": "a;b=c", "charset": "utf-8"})
    assert _parse_content_type("") == ("", {})
    assert _parse_disposition('form-data; filename="x\\"; name="n"')[1]["name"] == "n"  # an old browser's trailing backslash


@pytest.mark.parametrize("step", [0, 1, 5])
def test_a_part_without_a_name_is_left_out_and_the_rest_kept(step):
    body = part('form-data; name="a"') + part("form-data") + part("") + part('attachment; name="no"') + part('form-data; filename="x"') + part('form-data; name="b"', b"w") + END
    assert form(body, step=step) == {"a": ["v"], "b": ["w"]}


def test_a_body_without_its_last_boundary_is_still_taken():
    assert form(part('form-data; name="a"') + part('form-data; name="b"', b"w")[:-2]) == {"a": ["v"], "b": ["w"]}


@pytest.mark.parametrize("step", [0, 1000])
def test_text_outside_the_parts_is_limited(step):
    fine = b"p" * 60_000 + b"\r\n" + part('form-data; name="a"', b"v", "X-Long: " + "h" * 60_000) + END + b"e" * 200_000
    assert form(fine, step=step) == {"a": ["v"]}
    for body in (b"p" * 70_000 + b"\r\n" + part('form-data; name="a"') + END, part('form-data; name="a"', b"v", "X-Long: " + "h" * 70_000) + END):
        with pytest.raises(HTTPError) as exc:
            form(body, step=step)
        assert exc.value.status == 413


def cookie_app():
    app = Cheema()

    @app.get("/set")
    async def set_(response: Response):
        response.set_cookie("name", 'Ada "L", PhD; é')
        return 1

    @app.get("/read")
    async def read(req: Request, name: str = Cookie(default="")):
        return [name, req.cookies]

    return app


def test_a_cookie_comes_back_as_it_was_set():
    client = TestClient(cookie_app())
    client.get("/set")
    assert client.get("/read").json()[0] == 'Ada "L", PhD; é'


def test_other_quoted_cookies_are_left_alone():
    for raw in ('"abc"', '"', '""x', "a%20b", '"{\\"a\\":1}', "plain"):  # set_cookie() would have written none of these
        assert _cookie_value(raw) == raw


def raw_get(app, path, headers, type_="http"):
    sent = []
    events = [{"type": "http.request", "body": b"", "more_body": False}]

    async def receive():
        return events.pop(0) if events else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    asyncio.run(app({"type": "http", "method": "GET", "path": path, "query_string": b"", "headers": headers}, receive, send))
    return sent[0]["status"], sent[1]["body"]


def test_cookies_do_not_use_the_slow_unquote_of_older_pythons(monkeypatch):
    def slow(value):
        raise AssertionError("quadratic before Python 3.11.10 and 3.12.6")

    monkeypatch.setattr("http.cookies._unquote", slow)
    assert _cookie_value('"a b\\"c\\\\d\\073"') == 'a b"c\\d;'
    assert len(_cookie_value('"' + '\\"' * 30_000 + '"')) == 30_000


def test_cookies_may_come_on_several_lines():
    app = cookie_app()
    app.use_asgi(SessionMiddleware("s" * 40))
    app.use_asgi(CSRFMiddleware())

    @app.post("/token")
    @app.get("/token")
    async def token(req: Request):
        req.set_session_value("user", "ada")
        return [req.csrf_token, req.session.get("user")]

    client = TestClient(app)
    first = client.get("/token").json()
    lines = [(b"cookie", f"{k}={v}".encode()) for k, v in client._cookies.items()] + [(b"cookie", b"theme=dark")]
    assert len(lines) == 3
    assert json.loads(raw_get(app, "/token", lines)[1]) == first
    assert set(json.loads(raw_get(app, "/read", lines)[1])[1]) == {"session", "csrftoken", "theme"}


def test_the_body_can_be_read_without_naming_receive():
    app = Cheema()

    @app.post("/json")
    async def as_json(req: Request):
        return [await req.json(), (await req.body()).decode()]

    @app.post("/form")
    async def as_form(req: Request):
        return [await req.form(), await req.form_multi()]

    @app.post("/stream")
    async def as_stream(req: Request):
        return [chunk.decode() async for chunk in req.stream()]

    @app.post("/payload")
    async def payload(req: Request):
        return [await req.parse_payload(), await req.json(req.scope["cheema.receive"])]

    client = TestClient(app)
    assert client.post("/json", json_body={"a": 1}).json() == [{"a": 1}, '{"a":1}']
    assert client.post("/form", data={"a": "1"}).json() == [{"a": "1"}, {"a": ["1"]}]
    assert client.post("/stream", content="hello").json() == ["hello"]
    assert client.post("/payload", json_body=[1]).json() == [[1], [1]]
    with pytest.raises(RuntimeError, match="receive"):
        asyncio.run(Request({"type": "http", "headers": []}).body())


def test_the_raw_body_after_a_multipart_form_is_an_error_not_a_wait():
    app = Cheema(request_timeout=0.4)
    errors = []

    @app.post("/after")
    async def after(req: Request, f: UploadFile = File()):
        try:
            await req.body()
        except RuntimeError as exc:
            errors.append(str(exc))
        return (await f.read()).decode()

    async def raw(req: Request):
        return await req.body()

    @app.post("/before")
    async def before(req: Request, body=Depends(raw), f: UploadFile = File()):
        return [len(body) > 3, (await f.read()).decode(), await req.body() == body]

    client = TestClient(app)
    assert client.post("/after", files={"f": b"abc"}).text == "abc"
    assert "multipart" in errors[0]


def test_uploaded_files_are_let_go_with_the_request():
    app = Cheema()
    seen, kept = [], []

    @app.post("/up")
    async def up(f: UploadFile = File(), keep: int = 0):
        seen.append(weakref.ref(f.file))
        if keep:
            kept.append(f)
        return f.size

    client = TestClient(app)
    gc.collect()
    gc.disable()
    try:
        assert client.post("/up", files={"f": b"abc"}).json() == 3
        assert client.post("/up?keep=1", files={"f": b"abc"}).json() == 3
        if sys.version_info[:2] == (3, 12):  # this version keeps the last traceback of a closed async generator for the collector
            gc.collect()
        assert [ref() is None for ref in seen] == [True, False]
    finally:
        gc.enable()
    assert asyncio.run(kept[0].read()) == b"abc"  # one the app still uses stays open


def test_state_can_be_copied_and_pickled():
    state = State()
    state.user = {"name": "ada"}
    for other in (copy.copy(state), copy.deepcopy(state), pickle.loads(pickle.dumps(state))):
        assert isinstance(other, State) and other.user == {"name": "ada"}
        other.extra = 1
        assert "extra" not in state and not hasattr(state, "extra")
    assert copy.copy(state).user is state.user
    assert not hasattr(State.__new__(State), "user")


def test_an_agent_can_call_a_tool_when_middleware_sets_the_state():
    app = Cheema()

    @app.use
    async def who(req, call_next):
        req.state.user = "ada"
        return await call_next()

    @app.get("/me", summary="Who am I")
    async def me(req: Request):
        req.state.other = 1
        return {"user": req.state.user}

    app.add_mcp(include=["me"])
    assert MCPTestClient(app).call_tool("me")["structuredContent"] == {"user": "ada"}
