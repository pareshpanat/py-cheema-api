from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import date
from enum import Enum
from typing import TypedDict
from uuid import UUID

import pytest

from cheema import (
    Cheema,
    HTTPError,
    Model,
    TestClient,
    field_validator,
    model_validator,
    type_validator,
)
from cheema.models import _TYPE_VALIDATORS, compile_model_validator


def _message(model, value):
    with pytest.raises(HTTPError) as refused:
        compile_model_validator(model)(value)
    assert refused.value.status == 422
    return refused.value.detail["errors"][0]["msg"]


def test_validators_in_either_order_with_classmethod():
    class M(Model):
        a: str
        b: str
        c: str

        @field_validator("a")
        @classmethod
        def outside(cls, v):
            return v + cls.__name__

        @classmethod
        @field_validator("b")
        def inside(cls, v):
            return v + cls.__name__

        @field_validator("c", mode="before")
        @staticmethod
        def static(v):
            return v + "s"

        @model_validator(mode="before")
        @classmethod
        def rename(cls, data):
            return {"a" if k == "old" else k: v for k, v in data.items()}

        @model_validator()
        @classmethod
        def whole(cls, data):
            if data["a"] == data["b"] == "xM":
                raise ValueError("same")
            return data

    check = compile_model_validator(M)
    assert check({"old": "1", "b": "2", "c": "3"}) == {"a": "1M", "b": "2M", "c": "3s"}
    assert _message(M, {"a": "x", "b": "x", "c": ""}) == "same"


def test_validators_written_with_and_without_cls():
    class M(Model):
        a: int
        b: int

        @field_validator("a")
        def with_cls(cls, v):
            return (cls.__name__, v)

        @field_validator("b")
        def without(v):
            return ("none", v)

    assert compile_model_validator(M)({"a": 1, "b": 2}) == {"a": ("M", 1), "b": ("none", 2)}


def test_a_type_error_inside_a_validator_is_reported_as_it_is():
    class M(Model):
        x: object

        @field_validator("x")
        def check(cls, v):
            return v > 5

    assert "not supported between" in _message(M, {"x": "a"})


def test_an_inherited_validator_runs_once():
    ran = []

    class Base(Model):
        model_config = {"inherit_fields": True}
        price: int

        @field_validator("price")
        def to_cents(cls, v):
            return v * 100

        @model_validator()
        def whole(cls, data):
            ran.append(cls.__name__)

    class Child(Base):
        name: str = "n"

        @field_validator("price")
        def half(cls, v):
            return v // 2

    class Grandchild(Child):
        pass

    class Own(Base):
        @field_validator("price")
        def to_cents(cls, v):
            return v

    class Plain(Base):
        def to_cents(cls, v):  # not marked as a validator: the parent's still counts
            return v

    prices = [compile_model_validator(m)({"price": 5})["price"] for m in (Base, Child, Grandchild, Own, Plain)]
    assert prices == [500, 250, 250, 5, 500]
    assert ran == ["Base", "Child", "Grandchild", "Own", "Plain"]


class Color(Enum):
    RED = "red"


@dataclass
class Point:
    x: int


class Box(TypedDict):
    x: int


class Slug(str):
    pass


@pytest.mark.parametrize("tp, value, parsed", [
    (Slug, "a", "a"), (Color, "red", Color.RED), (Point, {"x": 1}, Point(1)), (Box, {"x": 1}, {"x": 1}),
    (str, "a", "a"), (bool, True, True), (bytes, "a", b"a"), (date, "2024-01-01", date(2024, 1, 1)),
    (UUID, "0" * 32, UUID(int=0)), (int, 3, 3),
])
def test_type_validators_run_for_every_type(tp, value, parsed):
    seen = []

    class M(Model):
        f: tp  # type: ignore[valid-type]
        many: list[tp] = []  # type: ignore[valid-type]

    try:
        @type_validator(tp, mode="before")
        def first(v):
            seen.append("before")
            return v

        @type_validator(tp)
        def last(v):
            if "refuse" in seen:
                raise ValueError("refused")
            seen.append(v)
            return v

        check = compile_model_validator(M)
        assert check({"f": value, "many": [value]}) == {"f": parsed, "many": [parsed]}
        assert seen == ["before", parsed] * 2
        seen.append("refuse")
        assert _message(M, {"f": value}) == "refused"
    finally:
        _TYPE_VALIDATORS.pop(tp)


def test_a_dataclass_that_sets_or_checks_its_own_fields():
    @dataclass
    class Order:
        qty: int
        total: int = dataclass_field(init=False, default=0)

        def __post_init__(self):
            if self.qty < 0:
                raise ValueError("negative")
            if self.qty == 99:
                raise RuntimeError("a bug")
            self.total = self.qty * 2

    app = Cheema()

    @app.post("/")
    def h(o: Order):
        return [o.qty, o.total]

    client = TestClient(app)
    assert client.post("/", json={"qty": 2}).json() == [2, 4]
    assert client.post("/", json={"qty": 2, "total": 9}).json() == [2, 4]
    refused = client.post("/", json={"qty": -1})
    assert refused.status_code == 422
    assert refused.json()["detail"]["errors"] == [{"loc": ["body"], "msg": "negative", "type": "value_error"}]
    assert client.post("/", json={"qty": 99}).status_code == 500


def test_a_validator_with_the_value_first_and_an_option_after_it():
    def positive(value, allow_zero=False):
        if value < 0 or (value == 0 and not allow_zero):
            raise ValueError("must be positive")
        return value

    class Item(Model):
        qty: int
        check = field_validator("qty")(positive)

        @field_validator("qty")
        def double(cls, value=None):
            return value * 2

    check = compile_model_validator(Item)
    assert check({"qty": 2})["qty"] == 4
    with pytest.raises(HTTPError) as refused:
        check({"qty": 0})
    assert refused.value.detail["errors"][0]["msg"] == "must be positive"
