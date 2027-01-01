import json
import time
from dataclasses import dataclass
from typing import Literal, Optional, Union

import pytest

from cheema import Cheema, HTTPError, Model, TestClient, field, field_validator
from cheema.models import compile_type_validator


class Not(Model):
    op: Literal["not"]
    arg: "Not | Neg | Lit"


class Neg(Model):
    op: Literal["neg"]
    arg: "Not | Neg | Lit"


class Lit(Model):
    op: Literal["lit"]
    value: int


class Plus(Model):
    left: "Plus | Minus | Num"
    right: "Plus | Minus | Num"
    plus: bool

    @field_validator("left")
    def same(cls, v):
        return v


class Minus(Model):
    left: "Plus | Minus | Num"
    right: "Plus | Minus | Num"
    minus: bool


class Num(Model):
    n: int


def _chain(leaf, depth, **more):
    for _ in range(depth):
        leaf = {**more, "arg": leaf}
    return leaf


def test_a_recursive_union_takes_time_in_line_with_its_size():
    check = compile_type_validator(Union[Not, Neg, Lit])
    started = time.perf_counter()
    good = _chain({"op": "lit", "value": 1}, 60, op="neg")
    assert check(good) == good
    with pytest.raises(HTTPError) as refused:
        check(_chain({"op": "lit", "value": "x"}, 60, op="neg"))
    assert time.perf_counter() - started < 2
    assert len(json.dumps(refused.value.detail)) < 100_000


def test_validators_do_not_bring_the_repeated_work_back():
    value = {"n": 1}
    for i in range(40):
        value = {"left": value, "right": {"n": 2}, "minus" if i % 2 else "plus": True}
    started = time.perf_counter()
    assert compile_type_validator(Union[Plus, Minus, Num])(value) == value
    assert compile_type_validator(list[Union[Plus, Minus, Num]])([value] * 20) == [value] * 20
    assert time.perf_counter() - started < 3


def test_short_unions_report_every_member():
    with pytest.raises(HTTPError) as refused:
        compile_type_validator(Union[Not, Neg, Lit])(_chain({"op": "lit", "value": "x"}, 2, op="neg"))
    error = refused.value.detail["errors"][0]
    for _ in range(2):  # the member that nearly fits, level by level
        assert [v["variant"] for v in error["ctx"]["variants"]] == [0, 1, 2]
        error = next(e for e in error["ctx"]["variants"][1]["errors"] if e["type"] == "value_error.union")
    assert error["ctx"]["variants"][2]["errors"][0]["msg"] == "Input should be a valid integer"


def test_the_first_member_that_fits_is_chosen():
    class A(Model):
        x: int
        y: Optional[str] = None

    class B(Model):
        x: int

    assert compile_type_validator(Union[A, B])({"x": 1}) == {"x": 1, "y": None}
    assert compile_type_validator(Union[B, A])({"x": 1}) == {"x": 1}

    class Holder(Model):
        both: list[Union[A, B]]
        other: list[Union[B, A]]

    value = {"x": 1}
    assert compile_type_validator(Union[Holder, A])({"both": [value], "other": [value]}) == {
        "both": [{"x": 1, "y": None}], "other": [{"x": 1}],
    }


def test_the_order_of_members_counts_at_every_level():
    class C(Model):
        x: int

    class D(Model):
        x: int
        y: int = 0

    class A(Model):
        inner: Union[C, D]
        a: int

    class B(Model):
        inner: Union[D, C]

    assert compile_type_validator(Union[A, B])({"inner": {"x": 1}}) == {"inner": {"x": 1, "y": 0}}


def test_a_member_that_changes_its_input_and_fails_leaves_no_trace():
    class Inner(Model):
        k: int

    class Other(Model):
        z: int

    class First(Model):
        inner: Union[Inner, Other]
        missing: int

        @field_validator("inner")
        def mark(cls, v):
            v["marked"] = True
            return v

    class Second(Model):
        inner: Union[Inner, Other]

    assert compile_type_validator(Union[First, Second])({"inner": {"k": 1}}) == {"inner": {"k": 1}}


def test_unions_of_lists_and_dataclasses():
    @dataclass
    class P:
        x: int

    check = compile_type_validator(Union[list[int], P, dict[str, int]])
    assert check([1, 2]) == [1, 2]
    assert check({"x": 1}) == P(1)
    assert check({"a": 1}) == {"a": 1}


@pytest.mark.parametrize("tag", [["cat"], {"a": 1}, None, 5])
def test_a_tag_that_cannot_be_one_is_a_422(tag):
    class Cat(Model):
        kind: Literal["cat"]

    class Dog(Model):
        kind: Literal["dog"]

    class Owner(Model):
        pet: Cat | Dog = field(discriminator="kind")

    app = Cheema()

    @app.post("/")
    def h(o: Owner):
        return o

    client = TestClient(app)
    answer = client.post("/", json={"pet": {"kind": tag}})
    assert answer.status_code == 422
    assert answer.json()["detail"]["errors"][0]["type"] == "value_error.discriminator.invalid"
    assert client.post("/", json={"pet": {"kind": "dog"}}).json() == {"pet": {"kind": "dog"}}
