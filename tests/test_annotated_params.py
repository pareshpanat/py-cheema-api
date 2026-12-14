"""Annotated-style parameters and dependencies (1.0.5)."""
from __future__ import annotations

from typing import Annotated, Optional

from cheema import (
    Body,
    Cheema,
    Cookie,
    Depends,
    Form,
    Header,
    Model,
    Path,
    Query,
    Request,
    TestClient,
    api_key_auth,
)


class User:
    def __init__(self, name: str):
        self.name = name


async def get_user(x_user: Annotated[str, Header(alias="x-user")]) -> User:
    return User(name=x_user)


CurrentUser = Annotated[User, Depends(get_user)]


class Item(Model):
    title: str
    qty: int = 1


def make_app() -> Cheema:
    app = Cheema()

    @app.get("/items/{item_id}")
    async def read_item(
        item_id: Annotated[int, Path(ge=1, description="The item")],
        q: Annotated[Optional[str], Query(max_length=5)] = None,
        page: Annotated[int, Query(ge=1)] = 1,
        session: Annotated[Optional[str], Cookie()] = None,
        trace: Annotated[Optional[str], Header(alias="x-trace")] = None,
    ):
        return {"item_id": item_id, "q": q, "page": page, "session": session, "trace": trace}

    @app.get("/me")
    async def me(user: CurrentUser):
        return {"name": user.name}

    @app.post("/items")
    async def create(item: Annotated[Item, Body()], user: CurrentUser):
        return {"title": item.title, "qty": item.qty, "by": user.name}

    @app.post("/login")
    async def login(username: Annotated[str, Form()], remember: Annotated[bool, Form()] = False):
        return {"username": username, "remember": remember}

    return app


def test_annotated_query_path_header_cookie():
    c = TestClient(make_app())
    r = c.get("/items/3?q=abc&page=2", headers={"x-trace": "t1", "cookie": "session=s1"})
    assert r.status_code == 200
    assert r.json() == {"item_id": 3, "q": "abc", "page": 2, "session": "s1", "trace": "t1"}
    assert c.get("/items/3").json() == {"item_id": 3, "q": None, "page": 1, "session": None, "trace": None}


def test_annotated_constraints_and_defaults():
    c = TestClient(make_app())
    r = c.get("/items/0")
    assert r.status_code == 422
    assert r.json()["detail"]["errors"][0]["loc"] == ["path", "item_id"]
    assert c.get("/items/1?q=toolong").status_code == 422
    assert c.get("/items/1?page=0").status_code == 422


def test_annotated_dependency_alias_and_body():
    c = TestClient(make_app())
    assert c.get("/me", headers={"x-user": "ann"}).json() == {"name": "ann"}
    assert c.get("/me").status_code == 422
    r = c.post("/items", json={"title": "pen"}, headers={"x-user": "ann"})
    assert r.json() == {"title": "pen", "qty": 1, "by": "ann"}


def test_annotated_form():
    c = TestClient(make_app())
    r = c.post("/login", data={"username": "ann", "remember": "true"})
    assert r.json() == {"username": "ann", "remember": True}


def test_annotated_alias_in_route_dependencies_list():
    app = Cheema()
    seen = []

    async def audit(req: Request):
        seen.append(req.path)

    Audit = Annotated[None, Depends(audit)]

    @app.get("/a", dependencies=[Audit])
    async def a():
        return {}

    assert TestClient(app).get("/a").status_code == 200
    assert seen == ["/a"]


def test_depends_without_callable_uses_annotation_class():
    app = Cheema()

    class Pager:
        def __init__(self, limit: Annotated[int, Query(le=50)] = 10):
            self.limit = limit

    @app.get("/list")
    async def lst(pager: Annotated[Pager, Depends()]):
        return {"limit": pager.limit}

    c = TestClient(app)
    assert c.get("/list").json() == {"limit": 10}
    assert c.get("/list?limit=20").json() == {"limit": 20}
    assert c.get("/list?limit=99").status_code == 422


def test_annotated_nested_dependency_params_and_cache():
    app = Cheema()
    calls = []

    def token(authorization: Annotated[str, Header()]):
        calls.append(1)
        return authorization

    Token = Annotated[str, Depends(token)]

    def user(t: Token):
        return t.upper()

    @app.get("/u")
    async def u(name: Annotated[str, Depends(user)], t: Token):
        return {"name": name, "t": t}

    r = TestClient(app).get("/u", headers={"authorization": "abc"})
    assert r.json() == {"name": "ABC", "t": "abc"}
    assert calls == [1]


def test_annotated_security_dependency_shows_in_openapi():
    app = Cheema()
    key = api_key_auth(header_name="x-api-key")

    @app.get("/secure")
    async def secure(principal: Annotated[str, Depends(key)]):
        return {"ok": True}

    c = TestClient(app)
    assert c.get("/secure").status_code == 401
    assert c.get("/secure", headers={"x-api-key": "k"}).status_code == 200
    op = app.openapi()["paths"]["/secure"]["get"]
    assert op.get("security")


def test_annotated_params_in_openapi():
    doc = make_app().openapi()
    params = {p["name"]: p for p in doc["paths"]["/items/{item_id}"]["get"]["parameters"]}
    assert params["item_id"]["in"] == "path" and params["item_id"]["required"] is True
    assert params["item_id"]["schema"] == {"type": "integer", "minimum": 1}
    assert params["item_id"]["description"] == "The item"
    assert params["q"]["schema"]["maxLength"] == 5
    assert params["x-trace"]["in"] == "header"
    assert params["session"]["in"] == "cookie"


def test_python_default_beats_marker_default_and_last_marker_wins():
    app = Cheema()

    @app.get("/d")
    async def d(n: Annotated[int, Query(alias="ignored"), Query(alias="num")] = 7):
        return {"n": n}

    c = TestClient(app)
    assert c.get("/d").json() == {"n": 7}
    assert c.get("/d?num=3").json() == {"n": 3}
