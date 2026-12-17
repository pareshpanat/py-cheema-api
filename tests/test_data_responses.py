import asyncio
import json
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum

import pytest

from cheema import (
    Cheema,
    CSVResponse,
    JSONArrayResponse,
    NDJSONResponse,
    Request,
    is_table,
    iter_rows,
    table_response,
)
from cheema.data import pick_format, table_columns, table_kind
from cheema.testing import TestClient


class Color(Enum):
    RED = "red"


@dataclass
class Point:
    x: int
    y: int


def _client(handler, path="/rows"):
    app = Cheema()
    app.get(path)(handler)
    return TestClient(app)


async def _body(resp) -> str:
    chunks = []

    async def send(msg):
        if msg["type"] == "http.response.body":
            chunks.append(msg.get("body", b""))

    await resp.send(send)
    return b"".join(chunks).decode("utf-8")


def test_csv_from_dicts_infers_header_and_formats_cells():
    rows = [
        {"id": 1, "name": "Ann", "joined": date(2026, 1, 2), "active": True, "note": None, "color": Color.RED},
        {"id": 2, "name": 'Bo "B"', "joined": datetime(2026, 2, 3, 4, 5), "active": False, "note": "a,b", "color": Color.RED},
    ]
    client = _client(lambda: CSVResponse(rows, filename="people.csv"))
    resp = client.get("/rows")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "text/csv; charset=utf-8"
    assert resp.headers["content-disposition"] == 'attachment; filename="people.csv"'
    lines = resp.text.split("\r\n")
    assert lines[0] == "id,name,joined,active,note,color"
    assert lines[1] == "1,Ann,2026-01-02,true,,red"
    assert lines[2] == '2,"Bo ""B""",2026-02-03T04:05:00,false,"a,b",red'
    assert lines[3] == ""


def test_csv_from_tuples_with_columns_and_generator_in_batches():
    def gen():
        for i in range(5):
            yield (i, i * i)

    resp = CSVResponse(gen(), columns=["n", "square"], batch_size=2)
    body = asyncio.run(_body(resp))
    assert body.split("\r\n")[:6] == ["n,square", "0,0", "1,1", "2,4", "3,9", "4,16"]


def test_csv_from_async_generator_dataclasses_and_no_header():
    async def agen():
        for i in range(3):
            yield Point(i, -i)

    body = asyncio.run(_body(CSVResponse(agen(), header=False)))
    assert body == "0,0\r\n1,-1\r\n2,-2\r\n"


def test_csv_tuples_without_columns_have_no_header_and_columns_pick_order():
    assert asyncio.run(_body(CSVResponse([(1, "a"), (2, "b")]))) == "1,a\r\n2,b\r\n"
    body = asyncio.run(_body(CSVResponse([{"a": 1, "b": 2}], columns=["b", "a", "c"], delimiter=";")))
    assert body == "b;a;c\r\n2;1;\r\n"


def test_csv_nested_values_become_json():
    body = asyncio.run(_body(CSVResponse([{"tags": ["x", "y"], "meta": {"k": 1}}])))
    assert body.split("\r\n")[1] == '"[""x"",""y""]","{""k"":1}"'


def test_ndjson_and_json_array_stream_rows():
    rows = [{"a": 1}, (2, 3), Point(4, 5)]
    nd = asyncio.run(_body(NDJSONResponse(rows, batch_size=2)))
    assert [json.loads(x) for x in nd.splitlines()] == [{"a": 1}, [2, 3], {"x": 4, "y": 5}]
    arr = asyncio.run(_body(JSONArrayResponse(rows, batch_size=2)))
    assert json.loads(arr) == [{"a": 1}, [2, 3], {"x": 4, "y": 5}]
    named = asyncio.run(_body(NDJSONResponse([(1, 2)], columns=["a", "b"])))
    assert json.loads(named) == {"a": 1, "b": 2}


def test_json_array_empty_and_exact_batches():
    assert asyncio.run(_body(JSONArrayResponse([]))) == "[]"
    assert asyncio.run(_body(NDJSONResponse([]))) == ""
    assert json.loads(asyncio.run(_body(JSONArrayResponse([{"i": i} for i in range(4)], batch_size=2)))) == [{"i": i} for i in range(4)]


def test_table_response_negotiates_format():
    rows = [{"id": 1}, {"id": 2}]

    def handler(req: Request):
        return table_response(req, rows, filename="ids")

    client = _client(handler)
    as_json = client.get("/rows")
    assert as_json.headers["content-type"] == "application/json"
    assert as_json.json() == rows
    assert as_json.headers["content-disposition"] == 'attachment; filename="ids.json"'

    as_csv = client.get("/rows", params={"format": "csv"})
    assert as_csv.text == "id\r\n1\r\n2\r\n"
    assert as_csv.headers["content-disposition"] == 'attachment; filename="ids.csv"'

    by_accept = client.get("/rows", headers={"accept": "application/x-ndjson"})
    assert by_accept.headers["content-type"] == "application/x-ndjson"
    assert by_accept.text == '{"id":1}\n{"id":2}\n'

    alias = client.get("/rows", params={"format": "jsonl"})
    assert alias.headers["content-type"] == "application/x-ndjson"

    assert client.get("/rows", params={"format": "xml"}).status_code == 400
    assert client.get("/rows", headers={"accept": "text/html"}).status_code == 406
    assert client.get("/rows", headers={"accept": "text/html,*/*;q=0.8"}).headers["content-type"] == "application/json"


def test_table_response_formats_and_forced_format():
    def handler(req: Request):
        return table_response(req, [{"a": 1}], formats=("csv", "ndjson"), default="csv")

    client = _client(handler)
    assert client.get("/rows").headers["content-type"] == "text/csv; charset=utf-8"
    assert client.get("/rows", params={"format": "json"}).status_code == 400
    forced = asyncio.run(_body(table_response(None, [{"a": 1}], format="ndjson")))
    assert forced == '{"a":1}\n'
    with pytest.raises(ValueError):
        pick_format(None, formats=("json", "xml"))
    with pytest.raises(ValueError):
        pick_format(None, formats=("csv",), default="json")
    assert pick_format(None) == "json"


# ---------------------------------------------------------------- tables, by duck typing


class FakePandas:
    columns = ["id", "name"]

    def itertuples(self, index=True, name="Pandas"):
        assert index is False and name is None
        return iter([(1, "a"), (2, "b")])


class FakePolars:
    columns = ["id", "name"]

    def iter_rows(self, named=False):
        assert named is False
        return iter([(1, "a"), (2, "b")])


class FakeBatch:
    def __init__(self, rows):
        self.rows = rows

    def to_pylist(self):
        return list(self.rows)


class FakeSchema:
    names = ["id", "name"]


class FakeArrowTable:
    schema = FakeSchema()
    column_names = ["id", "name"]

    def __init__(self):
        self.chunk = None

    def to_batches(self, max_chunksize=None):
        self.chunk = max_chunksize
        return [FakeBatch([{"id": 1, "name": "a"}]), FakeBatch([{"id": 2, "name": "b"}])]


class FakeArrowReader:
    schema = FakeSchema()

    def __init__(self):
        self.batches = [FakeBatch([{"id": 1, "name": "a"}, {"id": 2, "name": "b"}])]

    def read_next_batch(self):
        if not self.batches:
            raise StopIteration
        return self.batches.pop(0)


class FakeDuckRelation:
    columns = ["id", "name"]

    def __init__(self):
        self.rows = [(1, "a"), (2, "b")]

    def fetchmany(self, size=1):
        out, self.rows = self.rows[:size], self.rows[size:]
        return out


class FakeAsyncCursor:
    description = (("id", None), ("name", None))

    def __init__(self):
        self.rows = [(1, "a"), (2, "b")]

    async def fetchmany(self, size=1):
        out, self.rows = self.rows[:size], self.rows[size:]
        return out


_CONNECTIONS: list = []


@pytest.fixture(autouse=True)
def _close_sqlite():
    yield
    while _CONNECTIONS:
        _CONNECTIONS.pop().close()


def _sqlite_cursor():
    conn = sqlite3.connect(":memory:")
    _CONNECTIONS.append(conn)
    conn.execute("create table t (id integer, name text)")
    conn.executemany("insert into t values (?, ?)", [(1, "a"), (2, "b")])
    return conn.execute("select id, name from t order by id")


TABLES = {
    "pandas": FakePandas,
    "polars": FakePolars,
    "pyarrow": FakeArrowTable,
    "pyarrow-reader": FakeArrowReader,
    "duckdb": FakeDuckRelation,
    "cursor": _sqlite_cursor,
    "async-cursor": FakeAsyncCursor,
}


@pytest.mark.parametrize("kind", list(TABLES))
def test_handlers_can_return_tables(kind):
    make = TABLES[kind]

    async def handler():
        # async, so a sqlite3 cursor is made on the thread that streams it
        return make()

    client = _client(handler)
    expected = [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}]
    resp = client.get("/rows")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/json"
    assert resp.json() == expected
    csv_resp = client.get("/rows", headers={"accept": "text/csv"})
    assert csv_resp.text == "id,name\r\n1,a\r\n2,b\r\n"
    nd = client.get("/rows", headers={"accept": "application/x-ndjson"})
    assert [json.loads(x) for x in nd.text.splitlines()] == expected
    # Auto-returned tables ignore ?format= (it may be the handler's own parameter)
    # and fall back to JSON when Accept names none of the formats.
    assert client.get("/rows", params={"format": "csv"}).headers["content-type"] == "application/json"
    assert client.get("/rows", headers={"accept": "text/html"}).headers["content-type"] == "application/json"


def test_table_kind_detection_and_columns():
    assert table_kind(FakePandas()) == "pandas"
    assert table_kind(FakePolars()) == "polars"
    assert table_kind(FakeArrowTable()) == "pyarrow"
    assert table_kind(FakeArrowReader()) == "pyarrow"
    assert table_kind(FakeDuckRelation()) == "duckdb"
    assert table_kind(_sqlite_cursor()) == "cursor"
    for value in (None, {"a": 1}, [1], "text", b"x", Point(1, 2), FakePandas, 3):
        assert not is_table(value)
    assert table_columns(FakeArrowReader()) == ["id", "name"]
    assert table_columns(_sqlite_cursor()) == ["id", "name"]
    assert table_columns([{"a": 1}]) is None
    arrow = FakeArrowTable()
    asyncio.run(_body(CSVResponse(arrow, batch_size=7)))
    assert arrow.chunk == 7


def test_iter_rows_reads_every_kind():
    async def collect(data):
        return [row async for row in iter_rows(data, batch_size=1)]

    assert asyncio.run(collect(FakeDuckRelation())) == [(1, "a"), (2, "b")]
    assert asyncio.run(collect([1, 2])) == [1, 2]

    async def agen():
        yield "x"

    assert asyncio.run(collect(agen())) == ["x"]


def test_csv_escapes_cells_that_look_like_formulas_unless_turned_off():
    rows = [{"name": "=HYPERLINK(1)", "n": -5, "note": "-ok", "at": "@x", "plain": "fine"}]
    plain = asyncio.run(_body(CSVResponse(rows, escape_formulas=False)))
    safe = asyncio.run(_body(CSVResponse(rows)))
    assert plain.split("\r\n")[1] == "=HYPERLINK(1),-5,-ok,@x,fine"
    assert safe.split("\r\n")[1] == "'=HYPERLINK(1),-5,'-ok,'@x,fine"
