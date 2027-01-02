"""Path(), parameter constraints, ``response: Response`` and ``cheema.status`` (1.0.5)."""
from typing import Annotated, Optional

from cheema import (
    Cheema,
    Cookie,
    Depends,
    Form,
    Header,
    HTTPError,
    JSONResponse,
    Path,
    Query,
    Response,
    TestClient,
    status,
)


def errors(r):
    return r.json()["detail"]["errors"]


def make_app():
    app = Cheema()

    @app.get("/n/{n}")
    async def numbers(
        n: int = Path(gt=0, lt=100),
        f: float = Query(default=1.0, ge=0.5, le=2.5),
    ):
        return {"n": n, "f": f}

    @app.get("/s/{slug}")
    async def strings(
        slug: Annotated[str, Path(min_length=2, max_length=8, pattern=r"^[a-z-]+$")],
        tag: Annotated[Optional[list[str]], Query(min_length=1, max_length=2, pattern=r"^\w+$")] = None,
        token: Annotated[Optional[str], Header(alias="x-token", min_length=3)] = None,
        sid: Annotated[Optional[str], Cookie(max_length=4)] = None,
    ):
        return {"slug": slug, "tag": tag, "token": token, "sid": sid}

    @app.post("/form")
    async def form(code: Annotated[str, Form(pattern=r"^\d{4}$")]):
        return {"code": code}

    return app


def test_number_constraints():
    c = TestClient(make_app())
    assert c.get("/n/5?f=2.5").json() == {"n": 5, "f": 2.5}
    r = c.get("/n/0")
    assert r.status_code == 422
    assert errors(r)[0]["type"] == "value_error.number.not_gt"
    assert errors(r)[0]["loc"] == ["path", "n"]
    assert errors(c.get("/n/100"))[0]["type"] == "value_error.number.not_lt"
    assert errors(c.get("/n/5?f=0.1"))[0]["type"] == "value_error.number.not_ge"
    assert errors(c.get("/n/5?f=3"))[0]["type"] == "value_error.number.not_le"


def test_string_and_list_constraints():
    c = TestClient(make_app())
    assert c.get("/s/ab-c?tag=x&tag=y", headers={"x-token": "abc", "cookie": "sid=1234"}).json() == {
        "slug": "ab-c", "tag": ["x", "y"], "token": "abc", "sid": "1234"}
    assert errors(c.get("/s/a"))[0]["type"] == "value_error.min_length"
    assert errors(c.get("/s/abcdefghi"))[0]["type"] == "value_error.max_length"
    assert errors(c.get("/s/AB"))[0]["type"] == "value_error.string.pattern"
    assert errors(c.get("/s/ab?tag=a&tag=b&tag=c"))[0]["type"] == "value_error.max_length"
    assert errors(c.get("/s/ab?tag=a b"))[0]["type"] == "value_error.string.pattern"
    assert errors(c.get("/s/ab", headers={"x-token": "ab"}))[0]["loc"] == ["header", "x-token"]
    assert errors(c.get("/s/ab", headers={"cookie": "sid=12345"}))[0]["loc"] == ["cookie", "sid"]


def test_form_constraint():
    c = TestClient(make_app())
    assert c.post("/form", data={"code": "1234"}).json() == {"code": "1234"}
    assert c.post("/form", data={"code": "12a4"}).status_code == 422


def test_constraints_in_openapi():
    doc = make_app().openapi()
    n = {p["name"]: p["schema"] for p in doc["paths"]["/n/{n}"]["get"]["parameters"]}
    assert n["n"] == {"type": "integer", "minimum": 0, "exclusiveMinimum": True, "maximum": 100, "exclusiveMaximum": True}
    assert n["f"] == {"type": "number", "minimum": 0.5, "maximum": 2.5}
    s = {p["name"]: p["schema"] for p in doc["paths"]["/s/{slug}"]["get"]["parameters"]}
    assert s["slug"] == {"type": "string", "minLength": 2, "maxLength": 8, "pattern": "^[a-z-]+$"}
    assert s["tag"] == {"type": "array", "items": {"type": "string", "pattern": r"^\w+$"}, "minItems": 1, "maxItems": 2}
    assert s["x-token"]["minLength"] == 3
    form = doc["paths"]["/form"]["post"]["requestBody"]["content"]
    schema = next(iter(form.values()))["schema"]
    assert schema["properties"]["code"]["pattern"] == r"^\d{4}$"


def test_unconstrained_params_have_no_check():
    app = Cheema()

    @app.get("/plain")
    async def plain(q: str = Query(default="x"), h: Optional[str] = Header(default=None)):
        return {}

    route = next(r for r in app._routes if r.path == "/plain")
    assert all(s.check is None for s in route.param_specs)


def test_response_injection_sets_status_headers_and_cookies():
    app = Cheema()

    @app.post("/items")
    async def create(response: Response):
        response.status_code = status.HTTP_201_CREATED
        response.headers["x-item"] = "1"
        response.set_cookie("sid", "abc", max_age=60, httponly=True)
        return {"ok": True}

    r = TestClient(app).post("/items")
    assert r.status_code == 201
    assert r.json() == {"ok": True}
    assert r.headers["x-item"] == "1"
    cookie = r.headers["set-cookie"]
    assert "sid=abc" in cookie and "HttpOnly" in cookie and "Max-Age=60" in cookie


def test_response_injection_in_dependency_and_with_returned_response():
    app = Cheema()

    async def add_header(response: Response):
        response.headers["x-dep"] = "yes"

    @app.get("/dep")
    async def dep(_: None = Depends(add_header)):
        return {"ok": True}

    @app.get("/raw")
    async def raw(response: Response):
        response.status_code = 418  # ignored: the returned response sets its own status
        response.headers["x-extra"] = "1"
        response.delete_cookie("old")
        return JSONResponse({"raw": True}, status=202)

    c = TestClient(app)
    r = c.get("/dep")
    assert r.status_code == 200 and r.headers["x-dep"] == "yes"
    r = c.get("/raw")
    assert r.status_code == 202
    assert r.headers["x-extra"] == "1"
    assert "old=" in r.headers["set-cookie"] and "Max-Age=0" in r.headers["set-cookie"]


def test_response_injection_dropped_on_error():
    app = Cheema()

    @app.get("/err")
    async def err(response: Response):
        response.headers["x-lost"] = "1"
        raise HTTPError(400, "nope")

    r = TestClient(app).get("/err")
    assert r.status_code == 400
    assert "x-lost" not in r.headers


def test_status_module():
    assert status.HTTP_200_OK == 200
    assert status.HTTP_404_NOT_FOUND == 404
    assert status.HTTP_422_UNPROCESSABLE_ENTITY == 422
    assert status.HTTP_422_UNPROCESSABLE_CONTENT == 422
    assert status.WS_1008_POLICY_VIOLATION == 1008
    import cheema.status as status_module

    assert status_module is status
