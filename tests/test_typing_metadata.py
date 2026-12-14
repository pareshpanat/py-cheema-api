"""py.typed, app metadata in OpenAPI, ``app.openapi()`` and the ``cheema`` CLI additions (1.0.5)."""
import json
import os
import sys
import textwrap

import pytest

import cheema
from cheema import Cheema, TestClient
from cheema.cli import main


def test_package_ships_py_typed_marker():
    assert os.path.isfile(os.path.join(os.path.dirname(cheema.__file__), "py.typed"))


def test_app_metadata_in_openapi():
    app = Cheema(
        title="Shop",
        version="2.0",
        description="Sells things",
        summary="Shop API",
        terms_of_service="https://example.com/terms",
        contact={"name": "Team", "email": "team@example.com"},
        license_info={"name": "MIT"},
        openapi_tags=[{"name": "items", "description": "Item operations"}],
        servers=[{"url": "https://api.example.com"}],
    )

    @app.get("/items", tags=["items"])
    async def items():
        return []

    doc = TestClient(app).get("/openapi.json").json()
    info = doc["info"]
    assert info["title"] == "Shop" and info["version"] == "2.0"
    assert info["description"] == "Sells things"
    assert info["x-summary"] == "Shop API"  # OpenAPI 3.0.3 has no info.summary
    assert info["termsOfService"] == "https://example.com/terms"
    assert info["contact"]["email"] == "team@example.com"
    assert info["license"] == {"name": "MIT"}
    assert doc["tags"] == [{"name": "items", "description": "Item operations"}]
    assert doc["servers"] == [{"url": "https://api.example.com"}]


def test_openapi_method_is_public_cached_and_overridable():
    app = Cheema(title="A")

    @app.get("/x")
    async def x():
        return {}

    first = app.openapi()
    assert "/x" in first["paths"]
    assert app.openapi() is first
    app.openapi_schema = {"openapi": "3.0.3", "info": {"title": "custom", "version": "1"}, "paths": {}}
    assert TestClient(app).get("/openapi.json").json()["info"]["title"] == "custom"


def test_verb_helpers_take_route_options():
    app = Cheema()

    @app.patch("/p", status_code=202, tags=["t"], summary="Patch it")
    async def p():
        return {}

    @app.head("/h")
    async def h():
        return None

    @app.options("/o", include_in_schema=False)
    async def o():
        return {}

    c = TestClient(app)
    assert c.request("PATCH", "/p").status_code == 202
    doc = app.openapi()
    assert doc["paths"]["/p"]["patch"]["summary"] == "Patch it"
    assert "/o" not in doc["paths"]
    assert "RouteOptions" in dir(sys.modules["cheema.app"])


def test_cli_version(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"py-cheema-api {cheema.__version__}"


def _write_app(tmp_path, name="svc"):
    (tmp_path / f"{name}.py").write_text(textwrap.dedent("""
        from cheema import Cheema

        app = Cheema(title="CLI app", version="3.1")

        @app.get("/ping")
        async def ping():
            return {"pong": True}

        def create_app():
            return app
    """))


def test_cli_openapi_to_stdout_and_file(tmp_path, capsys, monkeypatch):
    _write_app(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        assert main(["openapi", "svc:app", "--app-dir", str(tmp_path)]) == 0
        doc = json.loads(capsys.readouterr().out)
        assert doc["info"]["title"] == "CLI app"
        assert "/ping" in doc["paths"]

        out = tmp_path / "openapi.json"
        assert main(["openapi", "svc:create_app", "--factory", "--app-dir", str(tmp_path), "-o", str(out), "--indent", "0"]) == 0
        assert json.loads(out.read_text())["info"]["version"] == "3.1"
    finally:
        sys.modules.pop("svc", None)


def test_cli_openapi_errors(tmp_path, capsys):
    (tmp_path / "notcheema.py").write_text("app = object()\n")
    try:
        assert main(["openapi", "notcheema:app", "--app-dir", str(tmp_path)]) == 1
        assert "not a Cheema app" in capsys.readouterr().err
        assert main(["openapi", "missing_module_xyz:app", "--app-dir", str(tmp_path)]) == 1
        assert "could not load" in capsys.readouterr().err
    finally:
        sys.modules.pop("notcheema", None)


def test_cli_openapi_auto_detects_main(tmp_path, capsys, monkeypatch):
    _write_app(tmp_path, name="main")
    monkeypatch.chdir(tmp_path)
    try:
        assert main(["openapi"]) == 0
        assert json.loads(capsys.readouterr().out)["info"]["title"] == "CLI app"
    finally:
        sys.modules.pop("main", None)
