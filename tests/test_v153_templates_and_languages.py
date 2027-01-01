"""Which templates escape, and the language picked for a visitor."""
import pytest

from cheema import (
    Cheema,
    Request,
    Response,
    ResponseCacheMiddleware,
    TestClient,
    Translations,
    use_translator,
)
from cheema.templating import Jinja2Templates

jinja2 = pytest.importorskip("jinja2")

ESCAPED = ["a.html", "a.HTML", "a.html.j2", "a.html.jinja", "a.html.jinja2", "a.htm.j2", "a.xhtml", "a.xml.j2", "a.svg", "a.j2", "a.jinja", "a.jinja2", "page"]
PLAIN = ["a.txt", "a.md", "a.csv", "a.json", "a.js", "a.css", "a.txt.j2", "a.json.jinja", "a.js.jinja2", "a.yaml.j2", "a.prompt", "a.tex", "a.conf.j2"]


@pytest.mark.parametrize("name", ESCAPED + PLAIN)
def test_templates_escape_unless_plain_text(tmp_path, name):
    (tmp_path / name).write_text("{{ q }}{{ q|safe }}")
    templates = Jinja2Templates(tmp_path)
    app = Cheema()

    @app.get("/")
    def page(req: Request):
        return templates.TemplateResponse(req, name, {"q": "<b>"})

    assert TestClient(app).get("/").text == ("&lt;b&gt;<b>" if name in ESCAPED else "<b><b>")


def test_your_own_choice_wins(tmp_path):
    (tmp_path / "a.j2").write_text("{{ q }}")
    assert Jinja2Templates(tmp_path, autoescape=False).render("a.j2", {"q": "<"}) == "<"
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(tmp_path))
    assert Jinja2Templates(env=env).render("a.j2", {"q": "<"}) == "<"


def test_template_headers_and_media_type(tmp_path):
    (tmp_path / "a.xml").write_text("<a/>")
    reply = Jinja2Templates(tmp_path).TemplateResponse(None, "a.xml", headers={"X-A": 1, "content-type": "text/css"}, media_type="text/xml")
    assert reply.headers == [(b"x-a", b"1"), (b"content-type", b"text/xml; charset=utf-8")]


@pytest.mark.parametrize(
    "locales, wanted, found",
    [
        (["zh", "zh-Hant", "en"], "zh-Hant-TW", "zh-Hant"),
        (["zh-Hans", "zh-Hant", "en"], "zh-Hant-TW", "zh-Hant"),
        (["sr-Cyrl", "sr-Latn", "en"], "sr-Latn-RS", "sr-Latn"),
        (["fr", "en"], "fr-CA", "fr"),
        (["pt-BR", "en"], "pt", "pt-BR"),
        (["en"], "de-AT", "en"),
    ],
)
def test_language_with_a_script(locales, wanted, found):
    assert Translations(messages={loc: {"a": "b"} for loc in locales}).best_match([wanted]) == found


def test_a_translated_page_behind_a_cache_names_what_it_depends_on():
    app = Cheema()
    app.use_asgi(ResponseCacheMiddleware(ttl_seconds=30))
    app.add_translations(Translations(messages={"en": {"hi": "Hello"}, "fr": {"hi": "Bonjour"}}))

    @app.get("/hi")
    def hi(response: Response, t=use_translator()):
        response.headers["vary"] = "accept-language, cookie"
        return t("hi")

    client = TestClient(app)
    for _ in range(2):
        assert [client.get("/hi", headers={"accept-language": tag}).text for tag in ("fr", "en")] == ["Bonjour", "Hello"]
