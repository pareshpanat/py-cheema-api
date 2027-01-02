"""Tables and rows as CSV, NDJSON and JSON: column picking, missing values, numbers, encoders."""

import asyncio
import collections
import json
import sqlite3
import time
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from enum import Enum

import pytest

from cheema import (
    Cheema,
    CSVResponse,
    JSONArrayResponse,
    NDJSONResponse,
    Request,
    iter_rows,
    table_response,
)
from cheema.data import table_columns, table_kind
from cheema.response import APP_ENCODERS
from cheema.testing import TestClient


def text(response):
    async def read():
        return "".join([chunk async for chunk in response.content])

    return asyncio.run(read())


def cursor():
    return sqlite3.connect(":memory:").execute("select 1 as id, 9999 as salary, 'ann' as name")


class Relation2:
    """What a DuckDB 2 relation looks like: ``iter_rows()`` without ``named``, and no ``fetchmany``."""

    columns = ["a", "b"]
    description = [("a",), ("b",)]

    def iter_rows(self):
        return iter([(1, "x"), (2, "y")])

    def fetchall(self):
        return list(self.iter_rows())


def test_duckdb_2_relations():
    assert table_kind(Relation2()) == "duckdb"
    assert json.loads(text(JSONArrayResponse(Relation2()))) == [{"a": 1, "b": "x"}, {"a": 2, "b": "y"}]
    app = Cheema()
    app.get("/")(lambda: Relation2())
    assert TestClient(app).get("/", headers={"accept": "text/csv"}).text == "a,b\r\n1,x\r\n2,y\r\n"


def test_real_duckdb_relation():
    duckdb = pytest.importorskip("duckdb")
    app = Cheema()
    app.get("/")(lambda: duckdb.sql("select 1 as a, -2.50::decimal(5,2) as b"))
    client = TestClient(app)
    assert client.get("/").json() == [{"a": 1, "b": "-2.50"}]
    assert client.get("/", headers={"accept": "text/csv"}).text == "a,b\r\n1,-2.50\r\n"


def test_columns_pick_a_tables_columns_by_name():
    assert json.loads(text(JSONArrayResponse(cursor(), columns=["id", "name"]))) == [{"id": 1, "name": "ann"}]
    assert text(NDJSONResponse(cursor(), columns=["name"])) == '{"name":"ann"}\n'
    assert text(CSVResponse(cursor(), columns=["id", "name"])) == "id,name\r\n1,ann\r\n"
    assert text(CSVResponse(cursor(), columns=["name", "id", "salary"])) == "name,id,salary\r\nann,1,9999\r\n"
    assert text(CSVResponse(cursor(), columns=iter(["name"]))) == "name\r\nann\r\n"


def test_columns_the_table_does_not_have_still_rename_in_order():
    assert json.loads(text(JSONArrayResponse(cursor(), columns=["nr", "pay", "who"]))) == [{"nr": 1, "pay": 9999, "who": "ann"}]
    assert text(CSVResponse(cursor(), columns=["nr", "pay", "who"])) == "nr,pay,who\r\n1,9999,ann\r\n"
    # Rows that are no table have no names to go by.
    assert json.loads(text(JSONArrayResponse([(1, 2)], columns=["b", "a"]))) == [{"b": 1, "a": 2}]


def test_repeated_column_names():
    def both():
        return sqlite3.connect(":memory:").execute("select 1 as id, 2 as id, 3 as x")

    assert text(CSVResponse(both(), columns=["id", "id"])) == "id,id\r\n1,2\r\n"
    assert text(CSVResponse(both(), columns=["x", "id"])) == "x,id\r\n3,1\r\n"


class Kind(Enum):
    LOW = Decimal("-1")
    BAD = "=1+1"


@dataclass
class Booking:
    amount: Decimal
    note: str


def test_numbers_are_not_escaped_and_text_is():
    row = {"d": Decimal("-1.50"), "f": -1.5, "i": -1, "t": timedelta(hours=-1), "k": Kind.LOW, "s": "-1.50", "b": Kind.BAD, "y": b"+1"}
    lines = text(CSVResponse([row])).split("\r\n")
    assert lines[1] == "-1.50,-1.5,-1,\"-1 day, 23:00:00\",-1,'-1.50,'=1+1,'+1"
    # Rows that are objects, and rows without a header.
    assert text(CSVResponse([Booking(Decimal("-2.5"), "-2.5")])).split("\r\n")[1] == "-2.5,'-2.5"
    assert text(CSVResponse([(Decimal("-2.5"), "@x")])) == "-2.5,'@x\r\n"
    assert text(CSVResponse([row], escape_formulas=False)).split("\r\n")[1].endswith("-1.50,=1+1,+1")


def test_a_value_that_prints_as_a_formula_is_still_escaped():
    class Tag:
        def __str__(self):
            return "=cmd"

    assert text(CSVResponse([{"a": Tag()}])) == "a\r\n'=cmd\r\n"


def test_header_cells_are_escaped_too():
    assert text(CSVResponse([{"=1+1": "x", "ok": 1}])) == "'=1+1,ok\r\nx,1\r\n"
    assert text(CSVResponse([(1,)], columns=["@a"])) == "'@a\r\n1\r\n"
    assert text(CSVResponse([{"=1+1": "x"}], escape_formulas=False)) == "=1+1\r\nx\r\n"


def test_rows_with_keys_that_are_not_text():
    assert text(CSVResponse([{2025: 10, 2026: 20}, {2026: 2}])) == "2025,2026\r\n10,20\r\n,2\r\n"
    assert text(CSVResponse([{1: "a"}, {"1": "b"}])) == "1\r\na\r\nb\r\n"
    assert text(CSVResponse([{2025: 10}], columns=[2025])) == "2025\r\n10\r\n"
    # A missing key stays empty, also where the row would make one up.
    assert text(CSVResponse([collections.Counter("aa")], columns=["a", "b"])) == "a,b\r\n2,\r\n"


@pytest.mark.parametrize("size", [0, -5])
def test_batch_size_below_one(size):
    assert text(CSVResponse(cursor(), batch_size=size)) == "id,salary,name\r\n1,9999,ann\r\n"

    async def read():
        return [row async for row in iter_rows(cursor(), batch_size=size)]

    assert asyncio.run(read()) == [(1, 9999, "ann")]


class NAType:
    def __bool__(self):
        raise TypeError("boolean value of NA is ambiguous")

    def __ne__(self, other):
        return self

    __hash__ = None


class Frame:
    """Just enough of a DataFrame."""

    columns = ["a", "b"]

    def __init__(self, *rows):
        self.rows = rows

    def itertuples(self, index=True, name="Pandas"):
        return iter(self.rows)


def test_missing_values_of_a_table_are_null_and_empty():
    def frame():
        return Frame((1, "x"), (float("nan"), NAType()), (Decimal("NaN"), 2.5))

    assert text(JSONArrayResponse(frame())) == '[{"a":1,"b":"x"},{"a":null,"b":null},{"a":null,"b":2.5}]'
    assert text(CSVResponse(frame())) == "a,b\r\n1,x\r\n,\r\n,2.5\r\n"
    # Only tables: rows a handler builds are sent as they are, as before.
    assert text(NDJSONResponse([{"a": float("nan")}])) == '{"a":NaN}\n'
    assert text(CSVResponse([{"a": float("nan")}])) == "a\r\nnan\r\n"


def test_an_encoder_decides_about_missing_values():
    frame = Frame((NAType(), 1))
    assert text(NDJSONResponse(frame, encoders={NAType: lambda _: "n/a"})) == '{"a":"n/a","b":1}\n'


def test_real_dataframes():
    pd = pytest.importorskip("pandas")
    frame = pd.DataFrame({"a": pd.array([-1, None], dtype="Int64"), "b": ["x", None], "t": [pd.Timestamp("2026-01-02"), None]})
    rows = json.loads(text(JSONArrayResponse(frame)))
    assert rows[1] == {"a": None, "b": None, "t": None}
    assert rows[0]["t"] == "2026-01-02T00:00:00"
    assert text(CSVResponse(frame)).split("\r\n")[1:3] == ["-1,x,2026-01-02T00:00:00", ",,"]
    clean = pd.DataFrame({"id": [1], "pay": [2], "who": ["ann"]})
    assert text(CSVResponse(clean, columns=["who", "id"])) == "who,id\r\nann,1\r\n"


def test_real_arrow_tables():
    pa = pytest.importorskip("pyarrow")
    table = pa.table({"id": [1, 2], "x": [1.5, float("nan")], "l": [[1.0, float("nan")], []]})
    assert json.loads(text(JSONArrayResponse(table))) == [{"id": 1, "x": 1.5, "l": [1.0, None]}, {"id": 2, "x": None, "l": []}]
    assert text(NDJSONResponse(table, columns=["id"])) == '{"id":1}\n{"id":2}\n'


def test_csv_follows_its_own_encoders_for_every_type():
    own = {date: lambda d: d.strftime("%d/%m/%Y"), float: lambda f: round(f, 1), str: str.upper}
    row = {"d": date(2026, 1, 31), "f": 1.26, "s": "a", "n": 1}
    assert text(CSVResponse([row], encoders=own)) == "d,f,s,n\r\n31/01/2026,1.3,A,1\r\n"
    assert text(CSVResponse([Booking(Decimal(1), "a")], encoders={str: lambda s: s + "!"})) == "amount,note\r\n1,a!\r\n"


class Money:
    def __init__(self, cents):
        self.cents = cents


def test_rows_built_by_a_handler_use_the_apps_encoders():
    encoders = {Money: lambda m: m.cents / 100, float: lambda f: f if f == f else None}
    rows = [{"m": Money(5), "n": float("nan")}]
    token = APP_ENCODERS.set(encoders)
    try:
        made = [JSONArrayResponse(rows), NDJSONResponse(rows), table_response(None, rows, format="json"), CSVResponse(rows)]
        plain = NDJSONResponse([{"n": float("nan")}], encoders={})
    finally:
        APP_ENCODERS.reset(token)
    # Read when it is made: the rows are written later, perhaps in another context.
    assert [text(r) for r in made] == ['[{"m":0.05,"n":null}]', '{"m":0.05,"n":null}\n', '[{"m":0.05,"n":null}]', "m,n\r\n0.05,nan\r\n"]
    assert text(plain) == '{"n":NaN}\n'


def test_half_a_surrogate_pair_does_not_break_a_stream():
    rows = [{"a": "x\ud800", "b": "é"}]
    app = Cheema()
    app.get("/t")(lambda: Frame(("\ud800", 1)))

    @app.get("/r")
    def r(req: Request):
        return table_response(req, rows)

    client = TestClient(app)
    assert client.get("/r?format=json").json() == rows
    assert json.loads(client.get("/r?format=ndjson").text) == rows[0]
    assert client.get("/r?format=csv").text == "a,b\r\nx?,é\r\n"
    assert client.get("/t").json() == [{"a": "\ud800", "b": 1}]


def test_table_columns_are_unchanged():
    assert table_columns(Relation2()) == ["a", "b"]
    assert table_columns(cursor()) == ["id", "salary", "name"]


@pytest.mark.parametrize("cls", [CSVResponse, NDJSONResponse, JSONArrayResponse])
def test_a_slow_plain_generator_lets_others_in_within_a_batch(cls):
    made, turns = [], []

    def rows():
        for i in range(20):
            time.sleep(0.01)
            made.append(i)
            yield {"i": i}

    async def others():
        while len(made) < 20:
            turns.append(len(made))
            await asyncio.sleep(0)

    async def main():
        sent = []

        async def send(message):
            if message.get("body"):
                sent.append(message["body"])

        await asyncio.gather(cls(rows()).send(send), others())
        return sent

    sent = asyncio.run(main())
    assert sum(1 for made_by_then in turns if 0 < made_by_then < 20) >= 3
    assert len(sent) <= 2  # still one batch
