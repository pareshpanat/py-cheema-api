"""Routing, HEAD, 405, routers and the newer route options."""

import pytest

from cheema import (
    APIRouter,
    Cheema,
    Depends,
    HTTPBasicCredentials,
    HTTPError,
    JSONResponse,
    Model,
    OAuth2PasswordRequestForm,
    TextResponse,
    api_key_cookie,
    api_key_query,
    basic_auth,
)
from cheema.testing import TestClient


def test_parameters_that_share_a_position():
    app = Cheema()
    app.get("/u/{user_id}")(lambda user_id: {"user": user_id})
    app.get("/u/{id}/posts")(lambda id: {"posts": id})
    app.get("/n/{n:int}")(lambda n: {"int": n})
    app.get("/n/{slug}")(lambda slug: {"str": slug})
    app.get("/f/{name}.{ext}", name="file")(lambda name, ext: {"name": name, "ext": ext})
    client = TestClient(app)
    assert client.get("/u/7").json() == {"user": "7"}
    assert client.get("/u/7/posts").json() == {"posts": "7"}
    assert "int" in client.get("/n/3").json()
    assert client.get("/n/abc").json() == {"str": "abc"}
    assert client.get("/f/a.b.txt").json() == {"name": "a", "ext": "b.txt"}
    assert client.get("/f/plain").status_code == 404
    assert app.url_path_for("file", **{"name": "r", "ext": "csv"}) == "/f/r.csv"
    assert "/f/{name}.{ext}" in app.openapi()["paths"]
    with pytest.raises(ValueError):
        app.get("/u/{other}")(lambda other: 1)


def test_head_uses_the_get_route():
    ran = []

    def guard():
        ran.append(1)

    app = Cheema()
    app.get("/x", dependencies=[guard])(lambda: {"a": 1})
    client = TestClient(app)
    reply = client.request("HEAD", "/x")
    assert (reply.status_code, reply.content, reply.headers["content-length"]) == (200, b"", "7")
    assert ran == [1]


def test_405_and_404_handlers():
    app = Cheema()
    app.get("/x")(lambda: {})
    assert TestClient(app).post("/x").status_code == 404

    app = Cheema(method_not_allowed=True)
    app.get("/x")(lambda: {})
    reply = TestClient(app).post("/x")
    assert (reply.status_code, reply.headers["allow"]) == (405, "GET, HEAD")

    @app.exception_handler(404)
    def missing(request, exc):
        return TextResponse("nothing here", status=404)

    assert TestClient(app).get("/nope").text == "nothing here"


def test_router_websockets_and_nesting():
    inner = APIRouter(prefix="/items", tags=["items"])
    inner.get("/{n}")(lambda n: {"n": n})

    @inner.websocket("/ws")
    async def ws(socket):
        await socket.accept()

    outer = APIRouter(prefix="/v1")
    outer.include_router(inner, prefix="/shop")
    app = Cheema()
    app.include_router(outer, prefix="/api")
    assert TestClient(app).get("/api/v1/shop/items/2").json() == {"n": "2"}
    assert app.router.match("WS", "/api/v1/shop/items/ws") is not None
    assert app.openapi()["paths"]["/api/v1/shop/items/{n}"]["get"]["tags"] == ["items"]


class User(Model):
    id: int
    name: str = "anon"
    nick: str | None = None


def test_response_model_trimming_and_default_response_class():
    app = Cheema()
    app.get("/a", response_model=User, response_model_exclude_unset=True)(lambda: {"id": 1})
    app.get("/b", response_model=list[User], response_model_exclude={"nick"})(lambda: [{"id": 1, "name": "n", "nick": "k"}])
    app.get("/c", response_model=User, response_model_include={"id"}, response_model_exclude_none=True)(lambda: {"id": 1})
    router = APIRouter()
    router.get("/d", response_model=User, response_model_exclude_none=True)(lambda: {"id": 1})
    app.include_router(router)
    client = TestClient(app)
    assert client.get("/a").json() == {"id": 1}
    assert client.get("/b").json() == [{"id": 1, "name": "n"}]
    assert client.get("/c").json() == {"id": 1}
    assert client.get("/d").json() == {"id": 1, "name": "anon"}

    class Loud(JSONResponse):
        def __init__(self, data, status=200):
            super().__init__({"loud": data}, status=status)

    app = Cheema(default_response_class=Loud)
    app.get("/x")(lambda: 1)
    assert TestClient(app).get("/x").json() == {"loud": 1}
    assert "paths" in TestClient(app).get("/openapi.json").json()


def test_require_content_type():
    app = Cheema(require_content_type=True)

    @app.post("/x")
    def x(user: User):
        return {}

    client = TestClient(app)
    assert client.post("/x", json={"id": 1}).status_code == 200
    assert client.request("POST", "/x", content=b'{"id":1}').status_code == 415
    assert client.post("/x", data={"id": "1"}).status_code == 415


def test_auth_helpers():
    app = Cheema()

    @app.get("/basic")
    def basic(who: HTTPBasicCredentials = Depends(basic_auth(realm="r"))):
        return {"user": who.username, "password": who.password}

    app.get("/query", dependencies=[api_key_query()])(lambda: {})
    app.get("/cookie", dependencies=[api_key_cookie()])(lambda: {})

    @app.post("/token")
    def token(form: OAuth2PasswordRequestForm = Depends()):
        if form.password != "p":
            raise HTTPError(400, "no")
        return {"user": form.username, "scopes": form.scopes}

    client = TestClient(app)
    missing = client.get("/basic")
    assert (missing.status_code, missing.headers["www-authenticate"]) == (401, 'Basic realm="r"')
    assert client.get("/basic", headers={"authorization": "Basic dTpwOnE="}).json() == {"user": "u", "password": "p:q"}
    assert client.get("/basic", headers={"authorization": "Basic !!"}).status_code == 401
    assert (client.get("/query").status_code, client.get("/query?api_key=k").status_code) == (401, 200)
    assert (client.get("/cookie").status_code, client.get("/cookie", headers={"cookie": "api_key=k"}).status_code) == (401, 200)
    assert client.post("/token", data={"username": "u", "password": "p", "scope": "a b"}).json() == {"user": "u", "scopes": ["a", "b"]}
    schemes = app.openapi()["components"]["securitySchemes"]
    assert {"BasicAuth", "ApiKeyQuery", "ApiKeyCookie"} <= set(schemes)


def test_test_client_redirects_and_openapi_31():
    app = Cheema(openapi_version="3.1.0")
    app.get("/x/", response_model=User | None)(lambda: {"id": 1})
    client = TestClient(app)
    assert client.get("/x").status_code == 307
    assert client.get("/x", follow_redirects=True).json()["id"] == 1
    doc = app.openapi()
    assert doc["openapi"] == "3.1.0"
    schema = doc["paths"]["/x/"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert schema == {"anyOf": [{"allOf": [{"$ref": "#/components/schemas/User"}]}, {"type": "null"}]}
