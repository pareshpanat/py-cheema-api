import pytest

pytest.importorskip("jinja2")

from cheema import Cheema, Jinja2Templates, Request, TestClient  # noqa: E402
from cheema.templating import _TemplateResponse  # noqa: E402


def _templates(tmp_path, **kwargs):
    (tmp_path / "item.html").write_text(
        "<h1>{{ title }}</h1><a href=\"{{ url_for('read_item', item_id=item_id) }}\">self</a>"
        "<link href=\"{{ url_path_for('static', path='app.css') }}\">{{ site }}"
    )
    (tmp_path / "raw.html").write_text("{{ snippet }}")
    return Jinja2Templates(directory=str(tmp_path), **kwargs)


def test_template_response_renders_with_url_for(tmp_path):
    templates = _templates(tmp_path, context_processors=[lambda req: {"site": "cheema"}])
    app = Cheema()
    app.mount_static("/static", str(tmp_path), name="static")

    @app.get("/items/{item_id:int}")
    async def read_item(item_id: int, req: Request):
        return templates.TemplateResponse(req, "item.html", {"title": "Item", "item_id": item_id})

    r = TestClient(app).get("/items/5", headers={"host": "shop.test"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert r.text == '<h1>Item</h1><a href="http://shop.test/items/5">self</a><link href="/static/app.css">cheema'


def test_template_autoescapes_html(tmp_path):
    templates = _templates(tmp_path)
    html = templates.render("raw.html", {"snippet": "<script>x</script>"})
    assert html == "&lt;script&gt;x&lt;/script&gt;"


def test_template_response_keeps_template_and_context(tmp_path):
    templates = _templates(tmp_path)
    resp = templates.TemplateResponse(None, "raw.html", {"snippet": "hi"}, status_code=201, headers={"X-Extra": "1"}, media_type="text/plain")
    assert isinstance(resp, _TemplateResponse)
    assert resp.status == 201
    assert resp.template.name == "raw.html"
    assert resp.context["snippet"] == "hi"
    headers = dict(resp.headers)
    assert headers[b"x-extra"] == b"1"
    assert headers[b"content-type"] == b"text/plain; charset=utf-8"


def test_url_for_without_request_errors(tmp_path):
    templates = _templates(tmp_path)
    with pytest.raises(RuntimeError, match="request"):
        templates.render("item.html", {"title": "x", "item_id": 1})


def test_custom_env_and_directory_validation(tmp_path):
    import jinja2

    env = jinja2.Environment(loader=jinja2.DictLoader({"a.html": "{{ 1 + 1 }}"}))
    templates = Jinja2Templates(env=env)
    assert templates.render("a.html") == "2"
    assert "url_for" in env.globals
    with pytest.raises(ValueError):
        Jinja2Templates()
    with pytest.raises(ValueError):
        Jinja2Templates(directory=str(tmp_path), env=env)


def test_async_environment(tmp_path):
    import asyncio

    import jinja2

    env = jinja2.Environment(loader=jinja2.DictLoader({"a.html": "{{ name }}"}), enable_async=True)
    templates = Jinja2Templates(env=env)
    resp = asyncio.run(templates.TemplateResponseAsync(None, "a.html", {"name": "async"}))
    assert bytes(resp.body) == b"async"
    with pytest.raises(RuntimeError, match="TemplateResponseAsync"):
        templates.TemplateResponse(None, "a.html", {"name": "x"})
