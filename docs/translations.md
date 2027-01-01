# Translations

Answer each request in its user's language. Messages live in one file per language and the
language is picked from the request. Standard library only.

```
locales/
    en.json
    fr.json
    pt-BR.toml
```

```json
{
  "greeting": "Hello, {name}!",
  "cart": {"items": {"zero": "Your cart is empty", "one": "{count} item", "other": "{count} items"}}
}
```

```python
from cheema import Cheema, Translator, use_translator

app = Cheema()
app.add_translations("locales", default="en")


@app.get("/hello")
async def hello(name: str, t: Translator = use_translator()):
    return {"message": t("greeting", name=name), "cart": t("cart.items", count=3), "locale": t.locale}
```

The reply depends on the visitor's language. Behind a cache (`ResponseCacheMiddleware`, a CDN) say
so with `response.headers["vary"] = "accept-language, cookie"` on the injected `Response`, and on a
route with `cache=` use `RouteCache(vary=("accept-language",))`.

## How the language is picked

1. `?lang=fr` in the query string.
2. A `lang` cookie.
3. The `Accept-Language` header, in the order of its `q` values.
4. The default language.

A wanted language that has no file falls back to its base language (`fr-CA` uses `fr`), and any
message missing from a language comes from the default one. Pass `param=None` or `cookie=None`
to `add_translations` to ignore the query string or the cookie.

## Messages

- Nested keys are reached with dots: `cart.items`.
- `{name}` placeholders are filled from keyword arguments. One you don't pass stays as it is.
- A message with `zero`, `one` and `other` forms is picked with `count=`: `zero` for 0 when it
  exists, `one` for 1 and `other` for everything else. That covers English, French, Spanish,
  German and many more. Languages with more plural forms, such as Polish or Arabic, need their
  own choice before calling `t()`.
- A missing key returns the key itself (or `default=`) and is logged once as `i18n.missing`.

`app.translations.missing()` lists the keys each language lacks compared with the default, which
makes a good test:

```python
def test_every_language_is_complete():
    assert app.translations.missing() == {}
```

## Outside a request, and in templates

```python
from cheema import Translations

messages = Translations("locales")
messages.t("greeting", "fr", name="Ana")          # "Bonjour, Ana !"
messages.translator("de").t("greeting", name="Jo")
```

`messages.install(templates)` adds `t()` to Jinja2 templates. It uses the `locale` or the
`request` in the template's context: `{{ t("greeting", name=user.name) }}`.

Messages can also be given in code: `Translations(messages={"en": {...}, "fr": {...}})`.
`reload()` reads the files again.
