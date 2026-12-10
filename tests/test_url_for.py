import uuid

import pytest

from cheema import APIRouter, Cheema, NoMatchFound, Request, TestClient


def _app():
    app = Cheema()

    @app.get("/items/{item_id:int}")
    async def read_item(item_id: int):
        return {"id": item_id}

    @app.get("/users/{name}", name="user_profile")
    async def profile(name: str):
        return {"name": name}

    @app.get("/files/{file_path:path}")
    async def read_file(file_path: str):
        return {"path": file_path}

    @app.get("/")
    async def home():
        return {}

    return app


def test_url_path_for_builds_paths():
    app = _app()
    assert app.url_path_for("read_item", item_id=42) == "/items/42"
    assert app.url_for("user_profile", name="Ana María") == "/users/Ana%20Mar%C3%ADa"
    assert app.url_path_for("read_file", file_path="a/b c.txt") == "/files/a/b%20c.txt"
    assert app.url_path_for("home") == "/"


def test_url_path_for_param_named_name():
    app = Cheema()

    @app.get("/tags/{name}")
    async def tag(name: str):
        return {}

    assert app.url_path_for("tag", name="x") == "/tags/x"


def test_url_path_for_errors():
    app = _app()
    with pytest.raises(NoMatchFound):
        app.url_path_for("nope")
    with pytest.raises(NoMatchFound, match="missing path param"):
        app.url_path_for("read_item")
    with pytest.raises(NoMatchFound, match="unexpected path params"):
        app.url_path_for("read_item", item_id=1, extra=2)
    with pytest.raises(NoMatchFound, match="converter"):
        app.url_path_for("read_item", item_id="abc")
    assert isinstance(NoMatchFound("x"), LookupError)


def test_url_path_for_uuid_converter():
    app = Cheema()

    @app.get("/orders/{order_id:uuid}")
    async def order(order_id: str):
        return {}

    oid = uuid.uuid4()
    assert app.url_path_for("order", order_id=oid) == f"/orders/{oid}"


def test_url_for_through_router_prefixes():
    app = Cheema()
    router = APIRouter(prefix="/users")

    @router.get("/{user_id:int}")
    async def get_user(user_id: int):
        return {}

    app.include_router(router, prefix="/api")
    assert app.url_path_for("get_user", user_id=7) == "/api/users/7"


def test_name_prefix_on_include_router():
    app = Cheema()
    router = APIRouter()

    @router.get("/ping")
    async def ping():
        return {}

    app.include_router(router, prefix="/admin", name_prefix="admin.")
    assert app.url_path_for("admin.ping") == "/admin/ping"
    with pytest.raises(NoMatchFound):
        app.url_path_for("ping")


def test_url_for_static_mount(tmp_path):
    app = Cheema()
    app.mount_static("/static", str(tmp_path), name="static")
    assert app.url_path_for("static", path="css/site.css") == "/static/css/site.css"
    assert app.url_path_for("static", path="/img/a b.png") == "/static/img/a%20b.png"
    with pytest.raises(NoMatchFound):
        app.url_path_for("static", file="x.css")


def test_url_for_mounted_sub_app():
    admin = Cheema(openapi_url=None, docs_url=None, redoc_url=None)

    @admin.get("/dashboard/{section}")
    async def dashboard(section: str, req: Request):
        return {"self": req.url_path_for("dashboard", section=section), "abs": req.url_for("dashboard", section=section)}

    app = Cheema()
    app.mount("/admin", admin, name="admin")
    assert app.url_path_for("admin:dashboard", section="users") == "/admin/dashboard/users"
    with pytest.raises(NoMatchFound):
        app.url_path_for("admin:missing")

    client = TestClient(app)
    r = client.get("/admin/dashboard/users", headers={"host": "example.com"})
    assert r.status_code == 200
    assert r.json() == {"self": "/admin/dashboard/users", "abs": "http://example.com/admin/dashboard/users"}


def test_request_url_for_is_absolute():
    app = _app()

    @app.get("/links")
    async def links(req: Request):
        return {"item": req.url_for("read_item", item_id=3), "path": req.url_path_for("read_item", item_id=3), "base": req.base_url}

    client = TestClient(app)
    r = client.get("/links", headers={"host": "api.example.com"})
    assert r.json() == {"item": "http://api.example.com/items/3", "path": "/items/3", "base": "http://api.example.com"}


def test_request_url_for_falls_back_to_server_and_scheme():
    from cheema.request import _origin_for_scope

    assert _origin_for_scope({"scheme": "https", "server": ("example.com", 443)}, None) == "https://example.com"
    assert _origin_for_scope({"scheme": "http", "server": ("10.0.0.1", 8000)}, "") == "http://10.0.0.1:8000"
    assert _origin_for_scope({}, None) == "http://localhost"


def test_route_names_refresh_after_new_routes():
    app = Cheema()
    with pytest.raises(NoMatchFound):
        app.url_path_for("late")

    @app.get("/late")
    async def late():
        return {}

    assert app.url_path_for("late") == "/late"


def test_same_handler_on_two_paths_serves_both():
    app = Cheema()

    async def shared():
        return {"ok": True}

    app.get("/a")(shared)
    app.get("/b", name="shared_b")(shared)
    client = TestClient(app)
    assert client.get("/a").status_code == 200
    assert client.get("/b").status_code == 200
