"""``response_class`` and ``default_response_class`` with the app's encoders, streams, redirects and files."""

import json
from datetime import date

import pytest

from cheema import (
    BackgroundTasks,
    Cheema,
    CSVResponse,
    FileResponse,
    HTMLResponse,
    JSONArrayResponse,
    JSONResponse,
    NDJSONResponse,
    RedirectResponse,
    Response,
    TextResponse,
)
from cheema.testing import TestClient


class Money:
    def __init__(self, cents):
        self.cents = cents


class Mine(JSONResponse):
    pass


class Loud(JSONResponse):
    def __init__(self, data, status=200):
        super().__init__({"loud": data}, status=status)


class Own(JSONResponse):
    def __init__(self, data, status=200, encoders={Money: lambda m: "own"}):
        super().__init__(data, status=status, encoders=encoders)


@pytest.mark.parametrize("as_default", [False, True])
@pytest.mark.parametrize("response_class", [Mine, JSONArrayResponse, NDJSONResponse])
def test_the_apps_encoders_reach_every_json_class(response_class, as_default):
    app = Cheema(strict_json=True, default_response_class=response_class if as_default else None)
    app.json_encoder(Money, lambda m: m.cents / 100)
    app.get("/", **({} if as_default else {"response_class": response_class}))(lambda: [{"m": Money(5), "n": float("nan")}])
    found = json.loads(TestClient(app).get("/").text)
    assert found in ({"m": 0.05, "n": None}, [{"m": 0.05, "n": None}])


def test_classes_with_their_own_constructor_still_work():
    app = Cheema()
    app.json_encoder(Money, lambda m: m.cents)
    app.get("/loud", response_class=Loud)(lambda: 1)
    app.get("/own", response_class=Own, status_code=201)(lambda: {"m": Money(5)})
    client = TestClient(app)
    assert client.get("/loud").json() == {"loud": 1}
    assert client.get("/own").json() == {"m": "own"}
    assert client.get("/own").status_code == 201


class Frame:
    columns = ["a", "b"]

    def itertuples(self, index=True, name="Pandas"):
        return iter([(Money(5), date(2026, 1, 2))])


def test_the_apps_encoders_reach_rows_but_not_csv_dates():
    app = Cheema(strict_json=True)
    app.json_encoder(Money, lambda m: m.cents / 100)
    app.json_encoder(date, lambda d: "a date")
    row = {"m": Money(5), "d": date(2026, 1, 2)}

    @app.get("/csv", response_class=CSVResponse)
    def as_csv():
        return [row]

    @app.get("/table")
    def table():
        return Frame()

    client = TestClient(app)
    assert client.get("/csv").text == "m,d\r\n0.05,2026-01-02\r\n"
    assert client.get("/table", headers={"accept": "text/csv"}).text == "a,b\r\n0.05,2026-01-02\r\n"
    assert client.get("/table").json() == [{"a": 0.05, "b": "a date"}]


@pytest.mark.parametrize("default", [JSONResponse, Mine, TextResponse, HTMLResponse, Loud])
def test_a_default_class_leaves_streams_alone(default):
    app = Cheema(default_response_class=default)

    @app.get("/async")
    async def rows():
        yield {"a": 1}

    @app.get("/plain")
    def plain():
        yield {"a": 1}

    client = TestClient(app)
    for path in ("/async", "/plain"):
        assert client.get(path).content == b'{"a":1}\n'
        assert client.get(path).headers["content-type"] == "application/x-ndjson"


def test_a_default_class_leaves_bytes_and_tables_alone():
    import sqlite3

    app = Cheema(default_response_class=JSONResponse)
    app.get("/bytes")(lambda: b"x")
    app.get("/table")(lambda: sqlite3.connect(":memory:", check_same_thread=False).execute("select 1 as id"))
    app.get("/dict")(lambda: {"a": 1})
    client = TestClient(app)
    assert client.get("/bytes").content == b"x"
    assert client.get("/table").json() == [{"id": 1}]
    assert client.get("/dict").json() == {"a": 1}


def test_a_default_class_that_knows_what_to_do_gets_everything():
    class Picture(Response):
        def __init__(self, data, status=200):
            super().__init__(status=status, headers=[(b"content-type", b"image/png")], body=data)

    app = Cheema(default_response_class=Picture)
    app.get("/")(lambda: b"png")
    assert TestClient(app).get("/").headers["content-type"] == "image/png"

    app = Cheema(default_response_class=CSVResponse)

    @app.get("/")
    def rows():
        yield {"a": 1}

    assert TestClient(app).get("/").text == "a\r\n1\r\n"


@pytest.mark.parametrize("default", [HTMLResponse, TextResponse, RedirectResponse, Loud])
def test_the_status_route_is_always_json(default):
    app = Cheema(title="Shop", default_response_class=default)
    app.add_status_route()
    assert TestClient(app).get("/admin/status").json()["title"] == "Shop"


def test_redirect_class_redirects():
    class SeeOther(RedirectResponse):
        def __init__(self, url, status=303):
            super().__init__(url, status=status)

    app = Cheema()
    app.get("/a", response_class=RedirectResponse)(lambda: "/there")
    app.get("/b", response_class=RedirectResponse, status_code=301)(lambda: "/there")
    app.get("/c", response_class=SeeOther)(lambda: "/there")
    client = TestClient(app)
    assert [client.get(p).status_code for p in ("/a", "/b", "/c")] == [307, 301, 303]
    assert client.get("/a").headers["location"] == "/there"


def test_file_class_sends_a_files_headers(tmp_path):
    path = tmp_path / "a.txt"
    path.write_text("hello")
    app = Cheema()

    @app.get("/f", response_class=FileResponse)
    def f(tasks: BackgroundTasks):
        return str(path)

    client = TestClient(app)
    whole = client.get("/f")
    assert whole.headers["content-type"].startswith("text/plain")
    assert whole.headers["content-length"] == "5"
    assert client.get("/f", headers={"range": "bytes=0-1"}).content == b"he"
    assert client.get("/f", headers={"if-none-match": whole.headers["etag"]}).status_code == 304
