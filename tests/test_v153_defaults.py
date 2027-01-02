from dataclasses import dataclass, field
from typing import Annotated, Any, Optional

from cheema import Body, Cheema, Depends, Form, Header, Model, Query, TestClient
from cheema.models import compile_model_validator, default_copier


def test_each_request_gets_its_own_default():
    class Inner(Model):
        names: list[str] = []

    class Cart(Model):
        user: str
        tags: list[str] = []
        meta: dict[str, list[str]] = {"all": []}
        seen: set = {1}
        inner: Any = compile_model_validator(Inner)({})

    def use(x):
        x.append("mine")
        return list(x)

    def dep(d: list = Query(default=[])):
        return use(d)

    app = Cheema()

    @app.post("/model")
    def model(cart: Cart):
        cart.seen.add(len(cart.seen) + 1)
        return [use(cart.tags), use(cart.meta["all"]), len(cart.seen), use(cart.inner.names)]

    @app.post("/params")
    def params(
        a: list[str] = Query(default=[]), b: Annotated[Any, Header()] = [], c: list[str] = Form(default=[]),
        e: list = [], d=Depends(dep),
    ):
        return [use(a), use(b), use(c), use(e), d]

    client = TestClient(app)
    for _ in range(3):
        assert client.post("/model", json={"user": "a"}).json() == [["mine"], ["mine"], 2, ["mine"]]
        assert client.post("/params").json() == [["mine"]] * 5


def test_the_general_path_copies_too():
    from cheema import field_validator

    class M(Model):
        tags: list[str] = []
        other: int = 1

        @field_validator("other")
        def same(cls, v):
            return v

    check = compile_model_validator(M)
    check({})["tags"].append("x")
    assert check({}) == {"tags": [], "other": 1}


def test_what_is_copied_and_what_is_shared():
    class Service:
        pass

    @dataclass
    class Holder:
        service: Any
        rows: list = field(default_factory=list)

    service = Service()
    for shared in (None, 1, "a", (1, 2), frozenset({1}), service, Service, Holder, (service,)):
        assert default_copier(shared) is None

    copy = default_copier(Holder(service))()
    assert copy.service is service
    nested = {"service": service, "rows": [[1]], "pair": ([],)}
    made = default_copier(nested)()
    assert made == nested and made["service"] is service
    assert made["rows"][0] is not nested["rows"][0] and made["pair"][0] is not nested["pair"][0]
    loop: list = []
    loop.append(loop)
    assert default_copier(loop) is None  # can't be copied: shared, as before


def test_a_left_out_body_parameter_of_a_dependency():
    def dep(k: int = Body(default=4), n: Optional[Any] = Body(default=None)):
        return [k, n]

    for options in ({}, {"validate_dependency_bodies": True}):
        app = Cheema(**options)

        @app.post("/")
        def h(d=Depends(dep)):
            return d

        client = TestClient(app)
        assert client.post("/", json={"x": 1}).json() == [4, {"x": 1}]
        assert client.post("/", json={"k": 2, "n": 3}).json() == [2, 3]
