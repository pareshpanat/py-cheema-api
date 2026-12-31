"""The shortcuts taken for speed give the same results as the general code."""
from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import decimal
import enum
import json
import uuid
from typing import Any, Literal, Optional

import pytest

from cheema import (
    Cheema,
    Cookie,
    Depends,
    Header,
    Model,
    TestClient,
    field,
    register_json_encoder,
)
from cheema.models import _fast_model, _Slow, compile_model_validator
from cheema.response import _JSON_ENCODERS, _json_ready, dumps_json, to_jsonable
from cheema.utils import is_async_callable


class StrColor(str, enum.Enum):
    RED = "red"


class Number(enum.IntEnum):
    TWO = 2


class Printed(str):
    def __str__(self):
        return "printed"


@dataclasses.dataclass
class Point:
    x: int


def _general(value: Any) -> str:
    return json.dumps(to_jsonable(value), separators=(",", ":"), ensure_ascii=False)


@pytest.mark.parametrize("value", [
    None, True, 0, 1.5, float("nan"), float("inf"), "é", [], {}, (1, 2),
    {"a": [1, {"b": None}]},
    # keys that ``json`` alone would write differently, or refuse
    {True: 1, None: 2, 3: 4, 2.5: 5}, {StrColor.RED: 1}, {Printed("k"): 1}, {(1, 2): 3}, {1: "a", "1": "b"},
    # values ``json`` alone can't send
    [dt.date(2026, 1, 2)], {"at": dt.datetime(2026, 1, 2, 3, 4)}, {"d": decimal.Decimal("1.10")}, {"u": uuid.UUID(int=1)},
    {"s": {1}}, {"b": b"x"}, {"p": Point(1)}, {"c": StrColor.RED, "n": Number.TWO, "nested": ([{"p": Point(2)}],)},
])
def test_dumps_json_matches_to_jsonable(value):
    assert dumps_json(value) == _general(value)


def test_plain_data_is_not_copied():
    rows = [{"id": 1, "tags": ["a"], "score": 1.5, "gone": None, "on": True}]
    assert _json_ready(rows) is rows


def test_converting_a_value_leaves_the_reply_data_alone():
    day = dt.date(2026, 1, 2)
    rows = [{"when": day, "inner": [day]}]
    assert dumps_json(rows) == '[{"when":"2026-01-02","inner":["2026-01-02"]}]'
    assert rows == [{"when": day, "inner": [day]}] and rows[0]["inner"][0] is day


def test_a_registered_encoder_still_reaches_plain_values():
    before = dict(_JSON_ENCODERS)
    register_json_encoder(str, lambda value: value.upper())
    try:
        assert dumps_json({"a": ["b"]}) == '{"a":["B"]}'
    finally:
        _JSON_ENCODERS.clear()
        _JSON_ENCODERS.update(before)


class Line(Model):
    sku: str
    qty: int
    price: float
    paid: bool = False
    note: Optional[str] = None
    tags: list[str]
    weights: list[float]
    extra: Any = None
    kind: Literal["a", "b"] = "a"


class Order(Model):
    number: int = field(alias="Number")
    lines: list[Line]


def test_generated_validator_matches_the_general_one():
    raw = {"Number": 7, "lines": [{"sku": "s", "qty": 1, "price": 2, "tags": ["t"], "weights": [1, 2.5], "unknown": 1}]}
    fast = _fast_model(Order)
    out = fast(raw)
    assert out == compile_model_validator(Order)(raw)
    line = out["lines"][0]
    assert type(line["price"]) is float and [type(w) for w in line["weights"]] == [float, float]
    assert list(line) == ["sku", "qty", "price", "paid", "note", "tags", "weights", "extra", "kind"]
    assert line["tags"] == ["t"] and line["tags"] is not raw["lines"][0]["tags"]  # still a copy
    assert out.number == 7


def test_generated_validator_accepts_subclasses_as_before():
    line = {"sku": Printed("s"), "qty": Number.TWO, "price": 1.0, "tags": [Printed("t")], "weights": []}
    out = _fast_model(Line)(line)
    assert out["sku"] is line["sku"] and out["qty"] is Number.TWO and out["tags"][0] is line["tags"][0]


@pytest.mark.parametrize("change", [
    {"sku": 1}, {"sku": None}, {"qty": True}, {"qty": 1.0}, {"qty": "1"}, {"price": "1"}, {"price": False},
    {"paid": 1}, {"note": 1}, {"tags": "t"}, {"tags": [1]}, {"weights": [None]}, {"kind": "c"},
])
def test_generated_validator_refuses_bad_values(change):
    good = {"sku": "s", "qty": 1, "price": 1.0, "tags": [], "weights": []}
    with pytest.raises(_Slow):
        _fast_model(Line)({**good, **change})


def test_field_names_never_become_code():
    odd = type("Odd", (Model,), {"__annotations__": {"a'] or boom() #": int}})
    assert _fast_model(odd)({"a'] or boom() #": 1}) == {"a'] or boom() #": 1}


def test_headers_and_cookies_are_still_read_when_asked_for():
    app = Cheema()

    async def token(x_token: str = Header()):
        return x_token

    @app.get("/plain")
    async def plain():
        return {}

    @app.get("/both")
    async def both(sid: str = Cookie(), user_agent: str = Header(), t: str = Depends(token)):
        return [sid, user_agent, t]

    @app.get("/cookie")
    async def cookie(sid: str = Cookie()):
        return sid

    client = TestClient(app)
    assert client.get("/plain").status_code == 200
    assert client.get("/plain?" + "&".join(["a=1"] * 2049)).status_code == 413
    reply = client.get("/both", headers={"cookie": "sid=1", "user-agent": "me", "x-token": "t"})
    assert reply.json() == ["1", "me", "t"]
    assert client.get("/cookie", headers={"cookie": "sid=2"}).text == "2"


def test_async_callables_are_still_recognised():
    async def one():
        return 1

    def two():
        return 2

    class Three:
        async def __call__(self):
            return 3

    assert is_async_callable(one) and is_async_callable(Three()) and not is_async_callable(two)
    assert asyncio.run(one()) == 1
