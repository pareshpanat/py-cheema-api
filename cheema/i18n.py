"""Translations: messages in several languages, picked per request.

Put one file per language in a folder, ``locales/en.json``, ``locales/fr.json``,
``locales/pt-BR.toml``, with plain or nested keys::

    {"greeting": "Hello, {name}!", "cart": {"items": {"one": "{count} item", "other": "{count} items"}}}

``Translations("locales")`` loads them. ``use_translator()`` gives a handler a ``Translator``
for the request's language, chosen from ``?lang=``, a ``lang`` cookie or ``Accept-Language``.
Standard library only.
"""

from __future__ import annotations

import json
import os
import re
import threading
from typing import Any, Iterable, Mapping, Optional, Union

from .logs import log_event

__all__ = ["Translations", "Translator", "use_translator", "normalize_locale", "parse_accept_language"]

_PLURAL_KEYS = frozenset({"zero", "one", "two", "few", "many", "other"})
_LOCALE = re.compile(r"^[A-Za-z]{2,8}([-_][A-Za-z0-9]{1,8})*$")


def normalize_locale(value: str) -> str:
    """``pt_br`` -> ``pt-BR``, ``EN`` -> ``en``, ``zh-hant-tw`` -> ``zh-Hant-TW``."""
    parts = re.split(r"[-_]", value.strip())
    out = [parts[0].lower()]
    for part in parts[1:]:
        if len(part) == 4 and part.isalpha():
            out.append(part.title())
        elif len(part) in (2, 3):
            out.append(part.upper())
        else:
            out.append(part.lower())
    return "-".join(out)


def parse_accept_language(header: Optional[str]) -> list[str]:
    """Languages from an ``Accept-Language`` header, best first, without ``*`` and ``q=0``."""
    if not header:
        return []
    ranked: list[tuple[float, int, str]] = []
    for index, item in enumerate(header.split(",")):
        piece = item.strip()
        if not piece:
            continue
        lang, _, params = piece.partition(";")
        lang = lang.strip()
        q = 1.0
        for param in params.split(";"):
            key, _, val = param.strip().partition("=")
            if key.strip().lower() == "q":
                try:
                    q = float(val)
                except ValueError:
                    q = 0.0
        if lang == "*" or q <= 0 or not _LOCALE.match(lang):
            continue
        ranked.append((-q, index, normalize_locale(lang)))
    return [lang for _, _, lang in sorted(ranked)]


class _Keep(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def _flatten(data: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in data.items():
        name = f"{prefix}{key}"
        if isinstance(value, Mapping):
            if value and set(value) <= _PLURAL_KEYS and all(isinstance(v, str) for v in value.values()):
                out[name] = dict(value)
            else:
                out.update(_flatten(value, name + "."))
        elif isinstance(value, str):
            out[name] = value
        else:
            raise ValueError(f"translation {name!r} must be text or a table, got {type(value).__name__}")
    return out


class Translations:
    """Messages for each language.

    - ``directory``: a folder of ``<locale>.json`` / ``<locale>.toml`` files.
    - ``messages``: ``{"en": {...}, "fr": {...}}`` given in code (added after the files).
    - ``default``: the language used when nothing else matches, and the last fallback for a key.
    - ``param`` / ``cookie``: the query parameter and cookie that pick a language (``None`` to ignore).
    """

    def __init__(
        self,
        directory: Union[str, os.PathLike[str], None] = None,
        *,
        messages: Optional[Mapping[str, Mapping[str, Any]]] = None,
        default: str = "en",
        param: Optional[str] = "lang",
        cookie: Optional[str] = "lang",
    ):
        self.directory = os.fspath(directory) if directory is not None else None
        self.default = normalize_locale(default)
        self.param = param
        self.cookie = cookie
        self._extra = {normalize_locale(k): dict(v) for k, v in (messages or {}).items()}
        self._catalogs: dict[str, dict[str, Any]] = {}
        self._warned: set[tuple[str, str]] = set()
        self._lock = threading.Lock()
        self.reload()

    # -- loading -----------------------------------------------------------------------------
    def reload(self) -> None:
        """Read the files again."""
        catalogs: dict[str, dict[str, Any]] = {}
        if self.directory is not None:
            if not os.path.isdir(self.directory):
                raise FileNotFoundError(f"translations folder not found: {self.directory}")
            for entry in sorted(os.listdir(self.directory)):
                stem, ext = os.path.splitext(entry)
                if ext not in (".json", ".toml") or not _LOCALE.match(stem):
                    continue
                path = os.path.join(self.directory, entry)
                try:
                    if ext == ".json":
                        with open(path, encoding="utf-8") as fh:
                            data = json.load(fh)
                    else:
                        import tomllib

                        with open(path, "rb") as fh:
                            data = tomllib.load(fh)
                except (ValueError, OSError) as exc:
                    raise ValueError(f"{path}: {exc}") from None
                if not isinstance(data, Mapping):
                    raise ValueError(f"{path}: expected an object of messages")
                catalogs.setdefault(normalize_locale(stem), {}).update(_flatten(data))
        for locale, data in self._extra.items():
            catalogs.setdefault(locale, {}).update(_flatten(data))
        with self._lock:
            self._catalogs = catalogs
            self._warned.clear()

    @property
    def locales(self) -> list[str]:
        """Every language with messages, sorted."""
        return sorted(self._catalogs)

    def keys(self, locale: Optional[str] = None) -> list[str]:
        return sorted(self._catalogs.get(normalize_locale(locale) if locale else self.default, {}))

    def missing(self) -> dict[str, list[str]]:
        """Keys the default language has and each other language lacks: handy as a test."""
        base = set(self._catalogs.get(self.default, {}))
        return {loc: sorted(base - set(msgs)) for loc, msgs in self._catalogs.items() if loc != self.default and base - set(msgs)}

    # -- choosing a language -----------------------------------------------------------------
    def _chain(self, locale: Optional[str]) -> list[str]:
        chain: list[str] = []
        if locale:
            parts = normalize_locale(locale).split("-")
            for i in range(len(parts), 0, -1):
                chain.append("-".join(parts[:i]))
        if self.default not in chain:
            chain.append(self.default)
        return chain

    def best_match(self, wanted: Iterable[str]) -> str:
        """The first of ``wanted`` that has messages (or whose base language does), else ``default``."""
        available = self._catalogs
        for lang in wanted:
            lang = normalize_locale(lang)
            if lang in available:
                return lang
            parts = lang.split("-")
            for length in range(len(parts) - 1, 0, -1):  # zh-Hant-TW, then zh-Hant, then zh
                shorter = "-".join(parts[:length])
                if shorter in available:
                    return shorter
            base = parts[0]
            for loc in available:
                if loc.split("-")[0] == base:
                    return loc
        return self.default

    def locale_for(self, request: Any) -> str:
        """The request's language: ``?lang=``, then the ``lang`` cookie, then ``Accept-Language``."""
        wanted: list[str] = []
        if self.param:
            value = request.query_params.get(self.param) if hasattr(request, "query_params") else None
            if value and _LOCALE.match(value):
                wanted.append(value)
        if self.cookie:
            cookies = getattr(request, "cookies", None) or {}
            value = cookies.get(self.cookie)
            if value and _LOCALE.match(value):
                wanted.append(value)
        headers = getattr(request, "headers", None) or {}
        wanted.extend(parse_accept_language(headers.get("accept-language")))
        return self.best_match(wanted)

    # -- looking up --------------------------------------------------------------------------
    def gettext(self, key: str, locale: Optional[str] = None, *, count: Optional[float] = None, default: Optional[str] = None, **values: Any) -> str:
        """The message ``key`` in ``locale`` (falling back to its base language, then ``default``),
        with ``{name}`` placeholders filled from ``values``. With ``count`` a plural message picks
        ``zero`` (when present and count is 0), ``one`` (count is 1) or ``other``.

        A missing key returns ``default`` or the key itself, and is logged once as ``i18n.missing``.
        """
        message: Any = None
        catalogs = self._catalogs
        for loc in self._chain(locale):
            message = catalogs.get(loc, {}).get(key)
            if message is not None:
                break
        if message is None:
            marker = (str(locale), key)
            if marker not in self._warned:
                self._warned.add(marker)
                log_event("i18n.missing", level=30, key=key, locale=locale or self.default)
            message = default if default is not None else key
        if isinstance(message, dict):
            if count is None:
                message = message.get("other") or next(iter(message.values()))
            elif count == 0 and "zero" in message:
                message = message["zero"]
            elif count == 1 and "one" in message:
                message = message["one"]
            else:
                message = message.get("other") or message.get("many") or next(iter(message.values()))
        if count is not None:
            values.setdefault("count", count)
        if not values:
            return message
        try:
            return message.format_map(_Keep(values))
        except (ValueError, IndexError, AttributeError, KeyError):
            return message

    t = gettext

    def translator(self, locale: Optional[str] = None) -> "Translator":
        return Translator(self, self.best_match([locale]) if locale else self.default)

    def install(self, templates: Any) -> None:
        """Add ``t(key, **values)`` to Jinja2 templates; it uses the ``locale`` or ``request`` in the template's context."""
        env = getattr(templates, "env", templates)
        try:
            from jinja2 import pass_context
        except ImportError as exc:  # pragma: no cover - templates need jinja2 anyway
            raise RuntimeError("install() needs the [templates] extra") from exc

        translations = self

        @pass_context
        def t(context: Any, key: str, **values: Any) -> str:
            locale = context.get("locale")
            if not locale and context.get("request") is not None:
                locale = translations.locale_for(context["request"])
            count = values.pop("count", None)
            return translations.gettext(key, locale, count=count, **values)

        env.globals["t"] = t


class Translator:
    """Messages in one language: ``t("greeting", name="Ana")``, ``t("cart.items", count=3)``."""

    __slots__ = ("translations", "locale")

    def __init__(self, translations: Translations, locale: str):
        self.translations = translations
        self.locale = locale

    def gettext(self, key: str, *, count: Optional[float] = None, default: Optional[str] = None, **values: Any) -> str:
        return self.translations.gettext(key, self.locale, count=count, default=default, **values)

    t = gettext
    __call__ = gettext

    def __repr__(self) -> str:
        return f"<Translator {self.locale}>"


def use_translator(translations: Optional[Translations] = None) -> Any:
    """A dependency giving a ``Translator`` for the request's language.

    Uses ``translations``, or the app's own from ``app.add_translations(...)``.
    """
    from .deps import Depends
    from .request import Request

    def _dep(req: Request) -> Translator:
        source = translations
        if source is None:
            app = req.scope.get("app")
            source = getattr(app, "_translations", None)
            if source is None:
                raise RuntimeError("no translations: pass them to use_translator() or call app.add_translations()")
        locale = source.locale_for(req)
        return Translator(source, locale)

    return Depends(_dep)
