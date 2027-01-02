"""Body parameters: extra ``Annotated`` metadata, aliases and declared defaults."""

import typing
from dataclasses import dataclass
from typing import Annotated, Literal, Optional, TypedDict, Union

import pytest

from cheema import (
    Body,
    Cheema,
    Model,
    field,
)
from cheema.testing import TestClient


class Item(Model):
    name: str


class Cat(Model):
    kind: Literal["cat"]


class Dog(Model):
    kind: Literal["dog"]


@dataclass
class Rec:
    name: str


class Typed(TypedDict):
    name: str


def post(annotation, body, default=None, **options):
    app = Cheema()

    def handler(item):
        return {"got": item}

    handler.__annotations__["item"] = annotation
    if default is not None:
        handler.__defaults__ = (default,)
    app.post("/", **options)(handler)
    return TestClient(app).post("/", json=body)


BAD = {"name": 1, "is_admin": True}
CASES = [
    (Item, BAD, {"name": "a"}),
    (Rec, BAD, {"name": "a"}),
    (Typed, BAD, {"name": "a"}),
    (Cat | Dog, {"kind": "cow"}, {"kind": "cat"}),
    (Optional[Item], BAD, {"name": "a"}),
    (list[Item], [BAD], [{"name": "a"}]),
    (dict[str, int], {"a": "x"}, {"a": 1}),
]


@pytest.mark.parametrize("annotation, bad, good", CASES, ids=[str(c[0]) for c in CASES])
def test_extra_metadata_does_not_turn_validation_off(annotation, bad, good):
    for described in (Annotated[annotation, "doc"], Annotated[annotation, Body(), "doc"], Annotated[annotation, "doc", Body()]):
        refused = post(described, bad)
        assert refused.status_code == 422
        assert refused.json() == post(annotation, bad).json()
        assert post(described, good).json() == {"got": good}
    assert post(Annotated[annotation, "doc"], bad, Body()).status_code == 422


def test_undeclared_keys_do_not_reach_the_handler():
    assert post(Annotated[Item, "doc"], {"name": "a", "is_admin": True}).json() == {"got": {"name": "a"}}


def test_field_limits_and_discriminators_on_a_parameter():
    pet = Annotated[Union[Cat, Dog], field(discriminator="kind")]
    assert post(pet, {"kind": "cat"}).json() == {"got": {"kind": "cat"}}
    assert post(pet, {"kind": "cow"}).json()["detail"]["errors"][0]["type"] == "value_error.discriminator.invalid"
    amount = Annotated[int, field(ge=1), Body()]
    assert [post(amount, n).status_code for n in (1, 0, "x")] == [200, 422, 422]


def test_type_aliases():
    if not hasattr(typing, "TypeAliasType"):
        pytest.skip("Python 3.12")
    alias = typing.TypeAliasType("alias", Item)
    described = typing.TypeAliasType("described", Annotated[Item, "doc"])
    for annotation in (alias, described, Optional[alias], Annotated[alias, "doc"]):
        assert post(annotation, BAD).status_code == 422
        assert post(annotation, {"name": "a"}).json() == {"got": {"name": "a"}}


@pytest.mark.parametrize("annotation", [list[Annotated[Item, "doc"]], Optional[Annotated[Item, "doc"]], dict[str, Annotated[int, "doc"]]], ids=str)
def test_annotated_inside_a_container_is_as_before(annotation):
    body = {"list": [BAD], "dict": {"a": "x"}}.get(getattr(annotation, "__name__", ""), BAD)
    assert post(annotation, body).json() == {"got": body}


def test_pydantic_with_metadata():
    pydantic = pytest.importorskip("pydantic")

    class Person(pydantic.BaseModel):
        name: str

    assert post(Annotated[Person, "doc"], BAD).status_code == 422
    assert post(Annotated[Person, "doc"], {"name": "a"}).json() == {"got": {"name": "a"}}


# --- defaults


def make():
    app = Cheema()

    @app.post("/multi")
    def multi(item: Item, note: str = Body(default="none"), copies: Annotated[int, Body(ge=1)] = 3):
        return [note, copies]

    @app.post("/embed")
    def embed(n: int = Body(default=7, embed=True), tags: list = Body(default=[])):
        tags.append(n)
        return tags

    @app.post("/single")
    def single(n: int = Body(default=7)):
        return n

    @app.post("/optional")
    def optional(item: Item = Body(required=False)):
        return [item]

    @app.post("/plain")
    def plain(item: Item = None):
        return [item]

    @app.post("/required")
    def required(a: int = Body(), b: int = Body(default=2)):
        return [a, b]

    return TestClient(app)


def test_declared_defaults_are_used():
    client = make()
    assert client.post("/multi", json={"item": {"name": "a"}}).json() == ["none", 3]
    assert client.post("/multi", json={"item": {"name": "a"}, "note": "x", "copies": 1}).json() == ["x", 1]
    assert client.post("/single").json() == 7
    assert client.post("/optional").json() == [None]
    assert client.post("/plain").json() == [None]
    # Each request gets a list of its own.
    assert client.post("/embed", json={}).json() == [7]
    assert client.post("/embed").json() == [7]
    assert client.post("/embed", json={"n": 1, "tags": [5]}).json() == [5, 1]


def test_what_is_sent_is_still_checked():
    client = make()
    assert client.post("/single", json="x").status_code == 422
    assert client.request("POST", "/single", content=b"null").status_code == 422
    assert client.post("/optional", json={}).status_code == 422
    assert client.post("/required").status_code == 422
    assert client.post("/required", json={"b": 1}).status_code == 422
    assert client.post("/required", json={"a": 1}).json() == [1, 2]
