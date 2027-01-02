import json
from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Any, Optional, Sequence, TypedDict, Union

import pytest

from cheema import Body, Cheema, HTTPError, Model, TestClient, field
from cheema.models import _REPLY, _fast_model, compile_model_validator


def _model(tp, **options):
    return type("M", (Model,), {"__annotations__": {"x": tp}, "__module__": __name__, "x": field(**options)})


def _errors(model, value):
    """The error types for ``{"x": value}``; an empty list when it is accepted."""
    try:
        compile_model_validator(model)({"x": value})
    except HTTPError as exc:
        assert exc.status == 422
        return [e["type"].rsplit(".", 1)[-1] for e in exc.detail["errors"]]
    return []


@pytest.mark.parametrize("tp, options, good, bad, error", [
    (Decimal, {"multiple_of": 5}, "15", "7", "multiple_of"),
    (Decimal, {"multiple_of": 0.01}, "0.07", "0.075", "multiple_of"),
    (Decimal, {"multiple_of": 0.1}, "1E+400", "1E-400", "multiple_of"),
    (Decimal, {"le": 100}, "100.00", "100.0000000000000000001", "not_le"),
    (Decimal, {"ge": 0.1}, "0.1", "0.0999999999999999999999", "not_ge"),
    (Decimal, {"gt": 0.1}, "0.10000000000000000001", "0.1", "not_gt"),
    (Decimal, {"lt": Decimal("0.1")}, "0.09", 0.1, "not_lt"),
    (Union[int, float], {"ge": 0}, 1.5, -1, "not_ge"),
    (Union[int, str], {"max_len": 2}, "ab", "abc", "max_length"),
    (Union[int, str], {"max_len": 2}, 12345, "abc", "max_length"),
    (Union[int, list[int]], {"max_items": 1}, [1], [1, 2], "max_items"),
    (bytes, {"max_len": 2}, "ab", "abc", "max_length"),
    (bytes, {"min_len": 2}, "é", "a", "min_length"),
    (dict[str, int], {"max_items": 1}, {"a": 1}, {"a": 1, "b": 2}, "max_items"),
    (dict, {"min_items": 1}, {"a": 1}, {}, "min_items"),
    (list, {"max_items": 1}, [1], [1, 2], "max_items"),
    (set[int], {"max_items": 1}, [1], [1, 2], "max_items"),
    (tuple[int, ...], {"min_items": 1}, [1], [], "min_items"),
    (Sequence[int], {"max_items": 1}, [1], [1, 2], "max_items"),
])
def test_field_limits_count_on_every_type_they_fit(tp, options, good, bad, error):
    for annotation in (tp, Optional[tp]):
        model = _model(annotation, **options)
        assert _errors(model, good) == []
        assert _errors(model, bad) == [error]


def test_limits_that_do_not_fit_the_type_are_still_ignored():
    class Color(Enum):
        RED = "red"

    assert _errors(_model(Any, max_items=1), [1, 2]) == []
    assert _errors(_model(Color, max_len=1), "red") == []
    assert _errors(_model(set[int], max_items=1), "text") == []  # its type isn't checked


@pytest.mark.parametrize("tp", [float, Decimal])
@pytest.mark.parametrize("options", [{"ge": 0}, {"le": 1}, {"gt": 0}, {"lt": 1}, {"ge": Decimal("0.5")}])
def test_nan_is_within_no_limit(tp, options):
    nan = float("nan") if tp is float else "NaN"
    assert len(_errors(_model(tp, **options), nan)) == 1
    assert _errors(_model(tp), nan) == []
    assert _errors(_model(tp, min_len=1), nan) == []


def test_signaling_nan_is_refused():
    assert _errors(_model(Decimal, ge=0), "sNaN") == ["decimal"]
    assert _errors(_model(Decimal), "sNaN") == ["decimal"]


def test_infinity_keeps_to_the_limits():
    assert _errors(_model(Decimal, ge=0), "Infinity") == []
    assert _errors(_model(Decimal, le=5), "Infinity") == ["not_le"]
    assert _errors(_model(float, ge=0), float("inf")) == []


def test_odd_values_are_a_422():
    assert _errors(_model(float), 10**400) == ["number"]
    assert _errors(_model(float, ge=0), 10**400) == ["number"]
    assert _errors(_model(int, multiple_of=0.5), 10**400) in ([], ["multiple_of"])
    assert _errors(_model(bytes), "\ud800") == ["bytes"]
    assert _errors(_model(float, multiple_of=Decimal("0.5")), 1.5) == []


def test_multiple_of_allows_for_binary_rounding():
    price = compile_model_validator(_model(float, multiple_of=0.01))
    for cents in range(3000):
        assert price({"x": cents / 100})["x"] == cents / 100
    for value in (0.075, 1.001, 0.0100001, 1e-9):
        assert _errors(_model(float, multiple_of=0.01), value) == ["multiple_of"]
    assert _errors(_model(float, multiple_of=1), 1000000000.5) == ["multiple_of"]
    assert _errors(_model(int, multiple_of=3), 10**30 + 1) == ["multiple_of"]
    assert _errors(_model(int, multiple_of=3.0), 10**17) == ["multiple_of"]
    assert _errors(_model(int, multiple_of=0.1), 1) == []


def test_replies_keep_what_they_sent_before():
    """A reply that goes over a limit which was never enforced is still sent."""
    for tp, options, value in (
        (Decimal, {"multiple_of": 5}, 7), (Decimal, {"le": 100}, Decimal("100.0000000000000000001")),
        (float, {"ge": 0}, float("nan")), (dict[str, int], {"max_items": 1}, {"a": 1, "b": 2}),
        (bytes, {"max_len": 1}, b"abc"), (Union[int, float], {"ge": 0}, -1),
    ):
        check = compile_model_validator(_model(tp, **options))
        token = _REPLY.set(True)
        try:
            assert "x" in check({"x": value})
            with pytest.raises(HTTPError):  # and one that always was, is still refused
                compile_model_validator(_model(float, ge=0))({"x": -1.0})
        finally:
            _REPLY.reset(token)
        with pytest.raises(HTTPError):
            check({"x": value})


def test_null_inside_a_value_that_may_be_null():
    class TD(TypedDict):
        n: Optional[int]

    class M(Model):
        a: list[Optional[int]]
        b: dict[str, Optional[int]]
        c: TD

    app = Cheema()

    @app.post("/")
    def h(m: M):
        return m

    @app.post("/list")
    def many(items: list[Optional[M]]):
        return len(items)

    client = TestClient(app)
    body = {"a": [1, None], "b": {"k": None}, "c": {"n": None}}
    assert client.post("/", json=body).json() == body
    assert client.post("/", json={**body, "a": ["x"]}).status_code == 422
    assert client.post("/", json={"a": [], "b": {}, "c": {"n": "x"}}).status_code == 422
    assert client.post("/list", json=[None, body]).status_code == 200
    assert client.post("/list", json=None).status_code == 422


def test_a_field_with_a_parameter_marker_gives_its_default():
    from dataclasses import dataclass

    class M(Model):
        a: int = Body(ge=1)
        b: int = Body(default=5)
        c: list = Body(default=[])

    @dataclass
    class D:
        a: int = Body(ge=1)
        b: int = Body(default=5)
        c: int = field(ge=1)

    app = Cheema()

    @app.post("/m")
    def m(x: M):
        return dict(x)

    @app.post("/d")
    def d(x: D):
        return [x.a, x.b, x.c]

    client = TestClient(app)
    assert client.post("/m", json={}).json() == {"a": None, "b": 5, "c": []}
    assert client.post("/d", json={}).json() == [None, 5, None]
    assert client.post("/m", json={"a": 2}).json() == {"a": 2, "b": 5, "c": []}


def test_a_field_named_like_something_every_model_has():
    class M(Model):
        schema: str
        mro: int

    class Child(Model):
        schema: str = "own"

    app = Cheema()

    @app.post("/")
    def h(m: M):
        return [m["schema"], m["mro"]]

    client = TestClient(app)
    missing = client.post("/", json={})
    assert missing.status_code == 422
    assert [e["loc"][-1] for e in missing.json()["detail"]["errors"]] == ["schema", "mro"]
    assert client.post("/", json={"schema": "s", "mro": 1}).json() == ["s", 1]
    assert compile_model_validator(Child)({})["schema"] == "own"
    assert client.get("/openapi.json").status_code == 200


def test_a_body_nested_too_deeply_is_a_422():
    class Node(Model):
        kids: list["Node"] = []

    app = Cheema()

    @app.post("/one")
    def one(n: Node):
        return 1

    @app.post("/many")
    def many(n: list[Node]):
        return 1

    client = TestClient(app)
    deep = json.loads('{"kids":[' * 450 + "{}" + "]}" * 450)
    for path, body in (("/one", deep), ("/many", [deep])):
        answer = client.post(path, json=body)
        assert answer.status_code == 422, answer.text[:200]
        assert answer.json()["detail"]["errors"][0]["type"] == "value_error.nesting"
    shallow = json.loads('{"kids":[' * 100 + "{}" + "]}" * 100)
    assert client.post("/one", json=shallow).status_code == 200


def test_the_fast_path_and_the_general_one_agree():
    class M(Model):
        a: float = field(ge=0, le=Decimal("1.5"))
        b: bytes = field(max_len=2)
        c: dict[str, int] = field(max_items=1)
        d: date
        e: list = [1]

    general = compile_model_validator(M).inner
    assert _fast_model(M) is not None
    for a in (0, 1.5, 1.6, float("nan"), 10**400, "x"):
        for b in ("ab", "abc", "\ud800"):
            for c in ({}, {"a": 1}, {"a": 1, "b": 2}):
                raw = {"a": a, "b": b, "c": c, "d": "2024-01-02"}
                results = []
                for check in (compile_model_validator(M), lambda x: general(x, try_fast=False)):
                    try:
                        results.append(repr(check(raw)))
                    except HTTPError as exc:
                        results.append(repr(exc.detail))
                assert results[0].replace("'body', ", "") == results[1].replace("'body', ", "")
