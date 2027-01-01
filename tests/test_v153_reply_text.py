"""What replies do with odd text, the app's encoders, ``Accept`` and line breaks in events."""
import contextvars
import json

import pytest

from cheema import (
    Body,
    Cheema,
    EventSourceResponse,
    HTMLResponse,
    JSONResponse,
    Model,
    NDJSONResponse,
    NegotiatedResponse,
    StreamingResponse,
    TestClient,
    TextResponse,
    encode_sse_event,
    negotiate_content_type,
)
from cheema.problem import ProblemDetailsResponse, raw_error_body
from cheema.response import APP_ENCODERS

HALF = "a\ud800b\u65e5"


def test_half_a_surrogate_pair_is_sent_back():
    class Named(Model):
        name: str

    app = Cheema()

    @app.post("/echo")
    def echo(b: Named):
        return b

    @app.post("/rows")
    def rows(b: Named):
        return NDJSONResponse([b])

    c = TestClient(app)
    for path in ("/echo", "/rows"):
        reply = c.post(path, content=json.dumps({"name": HALF}), headers={"content-type": "application/json"})
        assert (reply.status_code, json.loads(reply.content)) == (200, {"name": HALF})


def test_an_error_that_repeats_half_a_surrogate_pair_is_answered():
    app = Cheema()

    @app.post("/key")
    def key(x: dict[str, int]):
        return 1

    @app.post("/value")
    def value(x: str = Body(max_length=1)):
        return 1

    c = TestClient(app)
    for path, body in (("/key", {HALF: "x"}), ("/value", HALF)):
        reply = c.post(path, content=json.dumps(body), headers={"content-type": "application/json"})
        assert reply.status_code == 422 and json.loads(reply.content)["detail"]["errors"]
    assert app._inflight_http == 0


def test_half_a_surrogate_pair_in_every_kind_of_reply():
    for body in (
        JSONResponse({HALF: [HALF]}).body,
        JSONResponse({HALF: [HALF]}, dumps=lambda v: json.dumps(v, ensure_ascii=False)).body,
        NegotiatedResponse("", {"application/json": {HALF: [HALF]}}).body,
        encode_sse_event({HALF: [HALF]}).removeprefix(b"data: "),
    ):
        assert json.loads(bytes(body)) == {HALF: [HALF]}
    assert json.loads(ProblemDetailsResponse(400, detail=HALF).body)["detail"] == HALF
    assert json.loads(raw_error_body({}, 400, HALF)[1])["error"] == HALF
    for body in (TextResponse(HALF).body, HTMLResponse(HALF).body, NegotiatedResponse("", {"text/plain": HALF}).body, encode_sse_event(HALF)):
        assert "a\\ud800b\u65e5" in body.decode("utf-8")
    app = Cheema()
    app.get("/s")(lambda: StreamingResponse(iter([HALF])))
    assert TestClient(app).get("/s").content.decode("utf-8") == "a\\ud800b\u65e5"


def test_text_without_one_is_sent_as_before():
    assert JSONResponse({"a": "\u65e5\U0001f600"}).body == '{"a":"\u65e5\U0001f600"}'.encode("utf-8")


class Money:
    def __init__(self, cents):
        self.cents = cents


def in_app(make):
    """Build a reply as a request of an app with encoders does."""
    def run():
        APP_ENCODERS.set({Money: lambda m: m.cents / 100, float: lambda f: f if f == f else None})
        return make()

    return contextvars.copy_context().run(run)


def test_replies_built_by_hand_use_the_encoders_of_the_app():
    row = lambda: {"n": float("nan"), "m": Money(5)}  # noqa: E731
    expected = {"n": None, "m": 0.05}
    assert json.loads(in_app(lambda: JSONResponse(row())).body) == expected
    assert json.loads(in_app(lambda: NegotiatedResponse("", {"application/json": row()})).body) == expected
    assert json.loads(in_app(lambda: ProblemDetailsResponse(400, extra=row())).body)["extra"] == expected
    assert json.loads(in_app(lambda: encode_sse_event(row())).removeprefix(b"data: ")) == expected
    # The events are sent after the request's own context has gone.
    app = Cheema()
    app.get("/e")(lambda: in_app(lambda: EventSourceResponse([row()])))
    assert json.loads(TestClient(app).get("/e").content.removeprefix(b"data: ")) == expected


def test_encoders_given_win_over_those_of_the_app():
    mine = {Money: lambda m: f"{m.cents}c"}
    assert in_app(lambda: JSONResponse(Money(5), encoders=mine)).body == b'"5c"'
    assert in_app(lambda: JSONResponse([float("nan")], encoders={})).body == b"[NaN]"
    assert JSONResponse([float("nan")]).body == b"[NaN]"  # no app, no encoders


@pytest.mark.parametrize("text", ["Hello\n", "\n", "a\n\n", "a\nb", "a\r\n", "", "a"])
def test_events_keep_their_last_line_break(text):
    lines = encode_sse_event(text).decode()[:-2].split("\n")
    assert all(line.startswith("data: ") for line in lines)
    assert "\n".join(line[6:] for line in lines) == text.replace("\r\n", "\n")


def test_a_comment_gets_no_empty_line():
    assert encode_sse_event({"data": 1, "comment": "note\n"}) == b": note\ndata: 1\n\n"


@pytest.mark.parametrize(
    "accept, available, default, chosen",
    [
        ("application/json;q=0, */*", ["application/json", "text/csv"], None, "text/csv"),
        ("application/json;q=0, */*", ["application/json", "text/csv"], "application/json", "text/csv"),
        ("application/json;q=0", ["application/json"], None, None),
        ("text/*;q=0.9, text/html;q=0.1, application/json;q=0.5", ["text/html", "application/json"], None, "application/json"),
        ("text/html;Q=0.1, text/plain;q=0.5", ["text/html", "text/plain"], None, "text/plain"),
        ("*/*;q=0", ["text/html"], None, None),
        # As before.
        ("", ["text/html", "text/csv"], "text/csv", "text/csv"),
        ("text/csv, application/json", ["application/json", "text/csv"], None, "text/csv"),
        ("text/html,*/*;q=0.8", ["application/json", "text/csv"], "text/csv", "text/csv"),
        ("application/json, text/plain, */*", ["text/csv", "application/json"], None, "application/json"),
        ("text/*", ["application/json", "text/csv", "text/html"], "text/html", "text/csv"),
        ("text/csv", ["text/csv; charset=utf-8", "text/csv"], None, "text/csv"),
        ("text/csv", ["text/csv; charset=utf-8"], None, "text/csv; charset=utf-8"),
        ("image/png", ["text/csv"], "text/csv", "text/csv"),
        ("image/png", ["text/csv"], None, None),
        ("text/html;q=oops", ["text/html"], None, None),
        ("*/*", ["text/csv"], "text/other", "text/other"),
    ],
)
def test_accept(accept, available, default, chosen):
    assert negotiate_content_type(accept, available, default) == chosen
