import json
import logging

import pytest

from cheema import Cheema, TestClient, Translations, Translator, use_translator
from cheema.i18n import normalize_locale, parse_accept_language


@pytest.fixture
def locales(tmp_path):
    d = tmp_path / "locales"
    d.mkdir()
    (d / "en.json").write_text(json.dumps({
        "greeting": "Hello, {name}!",
        "cart": {"items": {"zero": "Your cart is empty", "one": "{count} item", "other": "{count} items"}},
        "only_en": "English only",
    }))
    (d / "fr.json").write_text(json.dumps({"greeting": "Bonjour, {name} !", "cart": {"items": {"one": "{count} article", "other": "{count} articles"}}}))
    (d / "pt-BR.toml").write_text('greeting = "Olá, {name}!"\n')
    (d / "notes.txt").write_text("ignored")
    return d


def test_normalize_and_accept_language():
    assert normalize_locale("pt_br") == "pt-BR"
    assert normalize_locale("EN") == "en"
    assert normalize_locale("zh-hant-tw") == "zh-Hant-TW"
    assert parse_accept_language("fr-CH, fr;q=0.9, en;q=0.8, de;q=0.7, *;q=0.5") == ["fr-CH", "fr", "en", "de"]
    assert parse_accept_language("en;q=0, es") == ["es"]
    assert parse_accept_language(None) == []
    assert parse_accept_language("x;q=oops, ../../etc") == []


def test_lookup_plural_fallback_and_missing(locales, caplog):
    t = Translations(locales)
    assert t.locales == ["en", "fr", "pt-BR"]
    assert t.gettext("greeting", "fr", name="Ana") == "Bonjour, Ana !"
    assert t.t("greeting", "fr-CA", name="Ana") == "Bonjour, Ana !"
    assert t.t("greeting", "pt-BR", name="Ana") == "Olá, Ana!"
    assert t.t("only_en", "fr") == "English only"
    assert t.t("cart.items", "en", count=0) == "Your cart is empty"
    assert t.t("cart.items", "fr", count=0) == "0 articles"
    assert t.t("cart.items", "fr", count=1) == "1 article"
    assert t.t("cart.items", "en", count=3) == "3 items"
    assert t.t("greeting", "en") == "Hello, {name}!"
    with caplog.at_level(logging.WARNING, logger="cheema.events"):
        assert t.t("nope", "fr") == "nope"
        assert t.t("nope", "fr", default="Nope") == "Nope"
    assert len([r for r in caplog.records if "i18n.missing" in r.getMessage() or getattr(r, "event", "") == "i18n.missing"]) == 1
    assert t.missing() == {"fr": ["only_en"], "pt-BR": ["cart.items", "only_en"]}


def test_messages_in_code_and_bad_files(tmp_path):
    t = Translations(messages={"en": {"a": "A"}, "de": {"a": "Ä"}}, default="en")
    assert t.translator("de-AT").t("a") == "Ä"
    assert t.best_match(["es", "de"]) == "de"
    assert t.best_match(["es"]) == "en"
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "en.json").write_text('{"a": 1}')
    with pytest.raises(ValueError):
        Translations(bad)
    with pytest.raises(FileNotFoundError):
        Translations(tmp_path / "missing")


def test_translator_dependency_picks_language(locales):
    app = Cheema()
    app.add_translations(locales)

    @app.get("/hi")
    async def hi(t: Translator = use_translator()):
        return {"locale": t.locale, "text": t("greeting", name="Ana")}

    client = TestClient(app)
    assert client.get("/hi").json() == {"locale": "en", "text": "Hello, Ana!"}
    assert client.get("/hi", headers={"accept-language": "fr-CA,fr;q=0.9"}).json()["locale"] == "fr"
    assert client.get("/hi", headers={"accept-language": "pt-PT"}).json()["locale"] == "pt-BR"
    assert client.get("/hi?lang=pt-BR", headers={"accept-language": "fr"}).json()["text"] == "Olá, Ana!"
    assert client.get("/hi", headers={"cookie": "lang=fr", "accept-language": "en"}).json()["locale"] == "fr"
    assert client.get("/hi?lang=<script>").json()["locale"] == "en"


def test_use_translator_without_translations_errors():
    app = Cheema()

    @app.get("/x")
    async def x(t: Translator = use_translator()):
        return {}

    assert TestClient(app).get("/x").status_code == 500


def test_templates_helper(locales):
    jinja2 = pytest.importorskip("jinja2")
    t = Translations(locales)
    env = jinja2.Environment()
    t.install(env)
    tpl = env.from_string("{{ t('greeting', name='Bo') }} / {{ t('cart.items', count=2) }}")
    assert tpl.render(locale="fr") == "Bonjour, Bo ! / 2 articles"
    assert tpl.render() == "Hello, Bo! / 2 items"
