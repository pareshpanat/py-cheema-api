"""``headers=`` on every response class, download names, redirects, cookies and ``Content-Type``."""
from datetime import datetime, timedelta, timezone
from http.cookies import CookieError

import pytest

from cheema import (
    Cheema,
    CSVResponse,
    EventSourceResponse,
    FileResponse,
    HTMLResponse,
    JSONResponse,
    NDJSONResponse,
    NegotiatedResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
    TestClient,
    TextResponse,
    with_cache_headers,
)
from cheema.problem import ProblemDetailsResponse
from cheema.response import MutableHeaders, content_disposition

MAKERS = {
    "base": lambda f, h: Response(headers=h),
    "json": lambda f, h: JSONResponse({}, headers=h),
    "text": lambda f, h: TextResponse("a", headers=h),
    "html": lambda f, h: HTMLResponse("a", headers=h),
    "redirect": lambda f, h: RedirectResponse("/", headers=h),
    "stream": lambda f, h: StreamingResponse(["a"], headers=h),
    "events": lambda f, h: EventSourceResponse(["a"], headers=h),
    "csv": lambda f, h: CSVResponse([{"a": 1}], headers=h),
    "ndjson": lambda f, h: NDJSONResponse([{"a": 1}], headers=h),
    "negotiated": lambda f, h: NegotiatedResponse("", {"text/plain": "a"}, headers=h),
    "file": lambda f, h: FileResponse(f, headers=h),
    "problem": lambda f, h: ProblemDetailsResponse(400, headers=h),
}


def sent(response, name):
    return [v.decode("latin-1") for k, v in response.headers if k.lower() == name.encode()]


@pytest.fixture
def path(tmp_path):
    file = tmp_path / "a.txt"
    file.write_text("hello")
    return str(file)


@pytest.mark.parametrize("make", MAKERS.values(), ids=MAKERS)
@pytest.mark.parametrize(
    "headers",
    [{"X-Total": "3"}, {"X-Total": 3}, [("x-total", "3")], [(b"x-total", b"3")], {b"x-total": b"3"}],
    ids=["dict", "number", "pairs", "bytes", "byte dict"],
)
def test_headers_may_be_a_dict_or_pairs(make, headers, path):
    response = make(path, headers)
    assert all(type(k) is bytes and type(v) is bytes for k, v in response.headers)
    assert sent(response, "x-total") == ["3"]
    response.set_cookie("a", "1")
    response.set_cookie("b", "2")
    assert len(sent(response, "set-cookie")) == 2
    reply = TestClient(_app(response)).get("/")
    assert reply.headers["x-total"] == "3"


def _app(response):
    app = Cheema()
    app.get("/")(lambda: response)
    return app


def test_byte_pairs_are_kept_as_they_are():
    pairs = [(b"X-Case", b"a"), (b"link", b"1"), (b"link", b"2")]
    assert JSONResponse(1, headers=pairs).headers[:3] == pairs
    assert pairs == [(b"X-Case", b"a"), (b"link", b"1"), (b"link", b"2")]


def test_a_cookie_does_not_end_up_in_a_shared_list():
    common = [(b"x-a", b"1")]
    Response(headers=common).set_cookie("session", "secret")
    assert common == [(b"x-a", b"1")]


@pytest.mark.parametrize("bad", ["a\r\nset-cookie: x=1", "a\nb", "a\rb", "a\x00b"])
def test_text_with_a_line_break_is_refused(bad):
    with pytest.raises(ValueError, match="line break"):
        JSONResponse({}, headers={"x-a": bad})
    with pytest.raises(ValueError, match="line break"):
        MutableHeaders()["x-a"] = bad
    with pytest.raises(ValueError, match="line break"):
        with_cache_headers(etag=bad)
    with pytest.raises((ValueError, CookieError)):  # newer Pythons refuse it themselves
        Response().set_cookie("a", "1", path=bad)
    with pytest.raises(ValueError, match="header name"):
        JSONResponse({}, headers={bad: "1"})


def test_a_number_as_header_value():
    app = Cheema()

    @app.get("/x")
    def x(response: Response):
        response.headers["x-total"] = 3
        response.headers.append(("link", "a"))
        response.headers.append((b"link", b"b"))
        return []

    reply = TestClient(app).get("/x")
    assert reply.headers["x-total"] == "3"
    headers = MutableHeaders([(b"a", b"1")])
    headers["big"] = 10**12
    assert headers["big"] == "1000000000000"
    with pytest.raises(TypeError):
        headers["none"] = None


def test_numbers_in_a_stream():
    assert TestClient(_app(StreamingResponse([1, "a", b"b", bytearray(b"c")]))).get("/").content == b"1abc"


def test_one_content_type(path):
    for headers in ({"Content-Type": "application/vnd.api+json"}, [(b"content-type", b"application/vnd.api+json")]):
        for name, make in MAKERS.items():
            if name == "redirect":
                continue
            expected = "text/plain" if name == "negotiated" else "application/vnd.api+json"  # that one picks the type itself
            assert sent(make(path, headers), "content-type") == [expected]
        assert TestClient(_app(FileResponse(path, headers=headers))).get("/").headers["content-type"] == "application/vnd.api+json"
    assert sent(JSONResponse({}), "content-type") == ["application/json; charset=utf-8"]
    assert TestClient(_app(FileResponse(path))).get("/").headers["content-type"] == "text/plain"


NAMES = {
    "people.csv": b'attachment; filename="people.csv"',
    "my file (1).pdf": b'attachment; filename="my file (1).pdf"',
    'a"; filename="b.exe': b'attachment; filename="a\\"; filename=\\"b.exe"',
    "a\\b.pdf": b'attachment; filename="a\\\\b.pdf"',
    "a\r\nx-evil: 1\x00.pdf": b'attachment; filename="ax-evil: 1.pdf"',
    "\u5831\u544a.pdf": b"attachment; filename=\".pdf\"; filename*=UTF-8''%E5%A0%B1%E5%91%8A.pdf",
    "caf\u00e9.pdf": "attachment; filename=\"caf\u00e9.pdf\"; filename*=UTF-8''caf%C3%A9.pdf".encode("latin-1"),
}


@pytest.mark.parametrize("name", NAMES)
def test_download_names(name, path):
    assert content_disposition(name) == NAMES[name]
    assert dict(FileResponse(path, filename=name).headers)[b"content-disposition"] == NAMES[name]
    assert dict(CSVResponse([], filename=name).headers)[b"content-disposition"] == NAMES[name]


def test_filename_replaces_a_disposition_given_as_header(path):
    assert sent(FileResponse(path, filename="b.txt", headers={"content-disposition": "inline"}), "content-disposition") == ['attachment; filename="b.txt"']
    assert sent(FileResponse(path, headers={"content-disposition": "inline"}), "content-disposition") == ["inline"]


@pytest.mark.parametrize(
    "url, location",
    [
        ("/a?b=c&d=%20#e", "/a?b=c&d=%20#e"),
        ("https://x.example/a%2Fb?q=a+b|{c}", "https://x.example/a%2Fb?q=a+b|{c}"),
        ("/\u65e5", "/%E6%97%A5"),
        ("/caf\u00e9", "/caf%C3%A9"),
        ("/a b", "/a%20b"),
        ("/a\r\nset-cookie: x=1", "/a%0D%0Aset-cookie:%20x=1"),
        ("/100%", "/100%"),
        ("/\ud800", "/%ED%A0%80"),
    ],
)
def test_redirect_url(url, location):
    assert sent(RedirectResponse(url), "location") == [location]


def test_cookie_expires_takes_any_datetime():
    def expires(value):
        response = Response()
        response.set_cookie("a", "1", expires=value)
        return sent(response, "set-cookie")[0].split("expires=")[1].split(";")[0]

    assert expires(datetime(2030, 1, 1, tzinfo=timezone.utc)) == "Tue, 01 Jan 2030 00:00:00 GMT"
    assert expires(datetime(2030, 1, 1)) == "Tue, 01 Jan 2030 00:00:00 GMT"
    assert expires(datetime(2030, 1, 1, 2, tzinfo=timezone(timedelta(hours=2)))) == "Tue, 01 Jan 2030 00:00:00 GMT"
