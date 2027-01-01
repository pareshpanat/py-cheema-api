"""Config files, profiles and typed settings.

``load_config()`` reads ``app.toml``, then ``app-<profile>.toml`` for each active profile, then
environment variables with a prefix (``APP_DATABASE__URL`` sets ``database.url``). ``.env`` and
``.env.<profile>`` fill in environment variables that aren't set yet. ``Config.bind()`` turns a
section into a dataclass, converting types and reporting every problem at once.

Standard library only (``tomllib``).
"""

from __future__ import annotations

import copy
import dataclasses
import datetime as _dt
import enum
import os
import re
import sys
import types
import typing
from pathlib import Path
from typing import (
    Any,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    MutableMapping,
    Optional,
    Union,
)

__all__ = ["Config", "ConfigError", "active_profiles", "load_config", "load_dotenv", "parse_dotenv", "bind_settings", "use_settings"]

PROFILE_VAR = "CHEEMA_PROFILE"
_PLACEHOLDER = re.compile(r"\$\{([^}:]+)(?::-([^}]*))?\}")
_DURATION = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h|d)?\s*$", re.I)
_DURATION_UNITS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
_TRUE = {"1", "true", "yes", "on", "y"}
_FALSE = {"0", "false", "no", "off", "n"}
_MISSING = object()


class ConfigError(ValueError):
    """A config file couldn't be read, or settings didn't match their class. ``errors`` lists each problem."""

    def __init__(self, errors: Union[str, Iterable[str]]):
        self.errors = [errors] if isinstance(errors, str) else list(errors)
        super().__init__("; ".join(self.errors) if len(self.errors) <= 1 else "invalid configuration:\n  - " + "\n  - ".join(self.errors))


def _fill_placeholders(text: str, fill: Callable[[str, Optional[str]], str]) -> str:
    """Replace each ``${name}`` and ``${name:-default}``; a default may hold placeholders itself."""
    out: list[str] = []
    pos = 0
    while (match := _PLACEHOLDER.search(text, pos)) is not None:
        default, end = match.group(2), match.end()
        if default is not None and "${" in default:
            depth = 1
            for brace in re.finditer(r"\$\{|\}", text[match.start(2):]):
                depth += 1 if brace.group() == "${" else -1
                if depth == 0:
                    default = text[match.start(2):match.start(2) + brace.start()]
                    end = match.start(2) + brace.end()
                    break
        out += (text[pos:match.start()], fill(match.group(1).strip(), default))
        pos = end
    return "".join(out) + text[pos:]


# -- .env files ------------------------------------------------------------------------------------
def _expand(value: str, env: Mapping[str, str]) -> str:
    def fill(name: str, default: Optional[str]) -> str:
        found = env.get(name)
        if found is None or (found == "" and default is not None):
            return _expand(default, env) if default is not None else ""
        return found

    return _fill_placeholders(value, fill)


def parse_dotenv(text: str, *, environ: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """Parse ``.env`` text: ``KEY=value`` lines, ``export``, comments, quotes and ``${VAR:-default}``.

    Single-quoted values are taken as they are. Double-quoted values may span lines and take
    ``\\n``, ``\\t``, ``\\"`` and ``\\\\``. ``${VAR}`` looks in keys defined above it, then ``environ``.
    """
    base = dict(environ if environ is not None else os.environ)
    out: dict[str, str] = {}
    lines = text.removeprefix("\ufeff").replace("\r\n", "\n").split("\n")  # some editors write a byte order mark
    i = 0
    while i < len(lines):
        raw = lines[i]
        i += 1
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.\-]*", key):
            raise ConfigError(f".env line {i}: expected KEY=value")
        if re.match(r"\s+#", value):  # ``KEY=  # not set yet``
            value = ""
        value = value.lstrip()
        scope = {**base, **out}
        if value.startswith("'"):
            end = value.find("'", 1)
            while end == -1 and i < len(lines):
                value += "\n" + lines[i]
                i += 1
                end = value.find("'", 1)
            if end == -1:
                raise ConfigError(f".env: unclosed quote for {key}")
            out[key] = value[1:end]
        elif value.startswith('"'):
            body = value[1:]
            while True:
                end = _closing_quote(body)
                if end != -1 or i >= len(lines):
                    break
                body += "\n" + lines[i]
                i += 1
            if end == -1:
                raise ConfigError(f".env: unclosed quote for {key}")
            text_value = body[:end]
            text_value = re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t", "r": "\r"}.get(m.group(1), m.group(1)), text_value)
            out[key] = _expand(text_value, scope)
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
            out[key] = _expand(value, scope)
    return out


def _closing_quote(body: str) -> int:
    escaped = False
    for pos, ch in enumerate(body):
        if escaped:
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == '"':
            return pos
    return -1


def load_dotenv(path: Union[str, os.PathLike] = ".env", *, override: bool = False, environ: Optional[MutableMapping[str, str]] = None) -> dict[str, str]:
    """Read a ``.env`` file into ``os.environ`` (or ``environ``), keeping variables already set unless ``override``.

    Returns what the file defines. A missing file returns ``{}``.
    """
    target = os.environ if environ is None else environ
    p = Path(path)
    if not p.is_file():
        return {}
    values = parse_dotenv(p.read_text(encoding="utf-8"), environ=target)
    for key, value in values.items():
        if override or key not in target:
            target[key] = value
    return values


def active_profiles(profiles: Union[str, Iterable[str], None] = None, *, environ: Optional[Mapping[str, str]] = None) -> tuple[str, ...]:
    """Profiles from ``profiles`` or, when ``None``, the comma-separated ``CHEEMA_PROFILE`` variable."""
    if profiles is None:
        profiles = (environ if environ is not None else os.environ).get(PROFILE_VAR, "")
    if isinstance(profiles, str):
        profiles = re.split(r"[,\s]+", profiles)
    out = []
    for name in profiles:
        name = str(name).strip()
        if not name:
            continue
        if not re.fullmatch(r"[A-Za-z0-9_.\-]+", name):
            raise ConfigError(f"invalid profile name {name!r}")
        out.append(name)
    return tuple(dict.fromkeys(out))


# -- the config mapping ----------------------------------------------------------------------------
def _deep_merge(base: dict[str, Any], other: Mapping[str, Any], sources: dict[str, str], source: str, prefix: str = "") -> None:
    for key, value in other.items():
        path = f"{prefix}{key}"
        if isinstance(value, Mapping) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value, sources, source, path + ".")
        else:
            base[key] = copy.deepcopy(dict(value)) if isinstance(value, Mapping) else copy.deepcopy(value)
            for stale in [k for k in sources if k == path or k.startswith(path + ".")]:
                del sources[stale]
            _record_sources(base[key], sources, source, path)


def _record_sources(value: Any, sources: dict[str, str], source: str, path: str) -> None:
    if isinstance(value, dict) and value:
        for k, v in value.items():
            _record_sources(v, sources, source, f"{path}.{k}")
    else:
        sources[path] = source


def _set_path(data: dict[str, Any], path: list[str], value: Any) -> None:
    node = data
    for part in path[:-1]:
        nxt = node.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            node[part] = nxt
        node = nxt
    node[path[-1]] = value


def _match_keys(data: dict[str, Any], parts: list[str], *, hyphens: bool = False) -> list[str]:
    """Spell each part of an environment key the way the files already spell it, so
    ``APP__DB__POOLSIZE`` overrides ``[db] poolSize`` instead of adding ``poolsize``. With
    ``hyphens``, ``POOL_SIZE`` also finds ``pool-size``, which no variable can be named after."""
    out: list[str] = []
    node: Any = data
    for part in parts:
        found = part
        if isinstance(node, dict) and part not in node:
            for existing in node:
                if isinstance(existing, str) and existing.lower() == part:
                    found = existing
                    break
            else:
                if hyphens:
                    found = next((k for k in node if isinstance(k, str) and "-" in k and k.lower().replace("-", "_") == part), part)
        out.append(found)
        node = node.get(found) if isinstance(node, dict) else None
    return out


class Config(Mapping[str, Any]):
    """Merged settings: ``config["database"]["url"]``, ``config.get("database.url")``, ``config.bind(DbSettings, "database")``.

    ``profiles`` are the active profiles, ``files`` the files that were read, and ``sources``
    maps each dotted key to where its value came from.
    """

    def __init__(self, data: Optional[Mapping[str, Any]] = None, *, profiles: Iterable[str] = (), files: Iterable[str] = (), sources: Optional[Mapping[str, str]] = None):
        self._data: dict[str, Any] = copy.deepcopy(dict(data or {}))
        self.profiles = tuple(profiles)
        self.files = tuple(files)
        if sources is None:
            built: dict[str, str] = {}
            for k, v in self._data.items():
                _record_sources(v, built, "code", k)
            sources = built
        self.sources = dict(sources)

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __repr__(self) -> str:
        return f"Config(profiles={list(self.profiles)!r}, keys={sorted(self._data)!r})"

    def get(self, key: str, default: Any = None) -> Any:
        """A value by dotted path (``"database.pool.size"``), or ``default``."""
        node: Any = self._data
        for part in key.split(".") if key else []:
            if not isinstance(node, Mapping) or part not in node:
                return default
            node = node[part]
        return copy.deepcopy(node)

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and self.get(key, _MISSING) is not _MISSING

    def section(self, prefix: str) -> "Config":
        """The part of the config under ``prefix``, as its own ``Config``."""
        value = self.get(prefix, {}) if prefix else self.as_dict()
        if not isinstance(value, dict):
            raise ConfigError(f"{prefix}: expected a table, got {type(value).__name__}")
        cut = prefix + "." if prefix else ""
        return Config(value, profiles=self.profiles, files=self.files, sources={k[len(cut):]: v for k, v in self.sources.items() if k.startswith(cut)})

    def as_dict(self) -> dict[str, Any]:
        return copy.deepcopy(self._data)

    def flat(self) -> dict[str, Any]:
        """Every leaf value by dotted key."""
        out: dict[str, Any] = {}

        def walk(node: Any, path: str) -> None:
            if isinstance(node, dict) and node:
                for k, v in node.items():
                    walk(v, f"{path}.{k}" if path else str(k))
            else:
                out[path] = node

        walk(self._data, "")
        return out

    def require(self, *keys: str) -> None:
        """Raise ``ConfigError`` naming every key that isn't set."""
        missing = [k for k in keys if self.get(k, _MISSING) in (_MISSING, None, "")]
        if missing:
            raise ConfigError([f"{k}: missing" for k in missing])

    def bind(self, cls: Any, prefix: str = "", *, strict: bool = False) -> Any:
        """Build ``cls`` (a dataclass, or a pydantic model) from the section at ``prefix``."""
        return bind_settings(cls, self.get(prefix, {}) if prefix else self._data, prefix=prefix, strict=strict)


def _resolve_placeholders(data: dict[str, Any], environ: Mapping[str, str]) -> None:
    def lookup(path: str) -> Any:
        node: Any = data
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                return _MISSING
            node = node[part]
        return node

    def resolve(value: str, where: str, depth: int = 0) -> str:
        if depth > 10:
            raise ConfigError(f"{where}: placeholders nest too deeply")

        def fill(name: str, default: Optional[str]) -> str:
            found = lookup(name)
            from_env = found is _MISSING or found is None
            if from_env:
                found = environ.get(name, _MISSING)
            if found is _MISSING or found == "":
                if default is not None:
                    return resolve(default, where, depth + 1) if "${" in default else default
                if found == "":
                    return ""
                raise ConfigError(f"{where}: ${{{name}}} isn't set")
            if isinstance(found, (dict, list)):
                raise ConfigError(f"{where}: ${{{name}}} is a table or list, not a value")
            text = str(found).lower() if isinstance(found, bool) else str(found)
            # an environment variable's value is used as is; only config values refer onward
            return resolve(text, where, depth + 1) if "${" in text and not from_env else text

        return _fill_placeholders(value, fill)

    errors: list[str] = []

    def walk(node: Any, path: str) -> Any:
        if isinstance(node, dict):
            for k in list(node):
                node[k] = walk(node[k], f"{path}.{k}" if path else k)
            return node
        if isinstance(node, list):
            return [walk(v, f"{path}[{n}]") for n, v in enumerate(node)]
        if isinstance(node, str) and "${" in node:
            try:
                return resolve(node, path)
            except ConfigError as exc:
                errors.extend(exc.errors)
        return node

    walk(data, "")
    if errors:
        raise ConfigError(errors)


def load_config(
    name: str = "app",
    *,
    directory: Union[str, os.PathLike] = ".",
    profiles: Union[str, Iterable[str], None] = None,
    env_prefix: Optional[str] = "APP_",
    dotenv: bool = True,
    defaults: Optional[Mapping[str, Any]] = None,
    environ: Optional[MutableMapping[str, str]] = None,
    required: bool = False,
) -> Config:
    """Read ``<name>.toml`` and ``<name>-<profile>.toml`` from ``directory``, then environment overrides.

    Order, later wins: ``defaults``, ``<name>.toml``, each ``<name>-<profile>.toml`` in profile
    order, then variables starting with ``env_prefix`` (``APP_DATABASE__URL`` sets
    ``database.url``; ``__`` separates levels; pass ``None`` to skip). With ``dotenv``,
    ``.env`` and then ``.env.<profile>`` fill in variables that aren't already set, before
    profiles are worked out, so ``.env`` may set ``CHEEMA_PROFILE``. ``${name}`` and
    ``${name:-default}`` in string values refer to other keys or environment variables.
    ``required=True`` raises when ``<name>.toml`` is missing.
    """
    env: MutableMapping[str, str] = os.environ if environ is None else environ
    folder = Path(directory)
    if dotenv:
        load_dotenv(folder / ".env", environ=env)
    active = active_profiles(profiles, environ=env)
    if dotenv:
        for profile in active:
            load_dotenv(folder / f".env.{profile}", environ=env)

    data: dict[str, Any] = {}
    sources: dict[str, str] = {}
    files: list[str] = []
    if defaults:
        _deep_merge(data, defaults, sources, "defaults")
    candidates = [(folder / f"{name}.toml", required)] + [(folder / f"{name}-{p}.toml", False) for p in active]
    for path, must_exist in candidates:
        if not path.is_file():
            if must_exist:
                raise ConfigError(f"{path}: not found")
            continue
        import tomllib

        try:
            loaded = tomllib.loads(path.read_bytes().decode("utf-8").removeprefix("\ufeff"))
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{path}: {exc}") from None
        _deep_merge(data, loaded, sources, path.name)
        files.append(str(path))
    if env_prefix:
        upper = env_prefix.upper()
        for key in sorted(env):
            if not key.upper().startswith(upper) or len(key) <= len(env_prefix):
                continue
            parts = [p.lower() for p in key[len(env_prefix):].split("__") if p]
            if not parts:
                continue
            # A key the files spell with hyphens is set under both spellings: code may read either.
            for spelled in (_match_keys(data, parts, hyphens=True), _match_keys(data, parts)):
                _set_path(data, spelled, env[key])
                dotted = ".".join(spelled)
                for stale in [k for k in sources if k == dotted or k.startswith(dotted + ".")]:
                    del sources[stale]
                sources[dotted] = f"env:{key}"
    _resolve_placeholders(data, env)
    return Config(data, profiles=active, files=files, sources=sources)


# -- binding ---------------------------------------------------------------------------------------
def _type_name(tp: Any) -> str:
    return getattr(tp, "__name__", None) or str(tp).replace("typing.", "")


def _shown(value: Any, where: str) -> str:
    """A refused value for an error message, which ends up in logs: never a secret."""
    from .actuator import _mask_setting

    return repr(_mask_setting(where, value, ()))


def _model_names(field: Any) -> set[str]:
    """The names a pydantic field is read from besides its own."""
    names: set[str] = set()
    for alias in (field.alias, field.validation_alias):
        for choice in getattr(alias, "choices", None) or (alias,):
            choice = getattr(choice, "path", (choice,))[0]
            if isinstance(choice, str):
                names.add(choice)
    return names


def _model_in(tp: Any) -> Any:
    """The one pydantic model inside ``Optional[M]``, ``list[M]`` and the like, or ``None``."""
    if isinstance(tp, type) and hasattr(tp, "model_fields"):
        return tp
    found = {m for m in (_model_in(a) for a in typing.get_args(tp)) if m is not None}
    return found.pop() if len(found) == 1 else None


def _fit_model(cls: Any, data: Any, where: str, errors: list[str], strict: bool) -> Any:
    """``data`` with hyphenated keys also under the field names a pydantic model has; with
    ``strict``, reports the keys it doesn't have."""
    if isinstance(data, list):
        return [_fit_model(cls, item, f"{where}[{n}]", errors, strict) for n, item in enumerate(data)]
    fields = getattr(cls, "model_fields", None)
    if not isinstance(data, Mapping) or not isinstance(fields, Mapping) or getattr(cls, "__pydantic_root_model__", False):
        return data
    extra = (getattr(cls, "model_config", None) or {}).get("extra")
    by_name = {name: field for field_name, field in fields.items() for name in (field_name, *_model_names(field))}
    out = dict(data)
    for key, value in data.items():
        name = key
        if name not in by_name and isinstance(key, str) and key.replace("-", "_") in by_name:
            name = key.replace("-", "_")
            if extra == "forbid":
                del out[key]
            if name in data:
                continue
        path = f"{where}.{key}" if where else str(key)
        if name not in by_name:
            if strict and extra not in ("allow", "forbid"):  # "forbid" is the model's own check
                errors.append(f"{path}: not a setting of {cls.__name__}")
            continue
        nested = _model_in(by_name[name].annotation)
        out[name] = _fit_model(nested, value, path, errors, strict) if nested is not None else value
    return out


def _bind_model(cls: Any, data: Any, where: str, errors: list[str], strict: bool) -> Any:
    first_error = len(errors)
    data = _fit_model(cls, data, where, errors, strict)
    try:
        return cls.model_validate(data) if len(errors) == first_error else None
    except Exception as exc:
        listed = getattr(exc, "errors", None)
        if not callable(listed):
            errors.append(f"{where or cls.__name__}: {exc}")
            return None
        for error in listed():  # pydantic's ValidationError; its own text repeats every refused value
            errors.append(_model_error(cls, error, where))
    return None


def _model_error(cls: Any, error: Mapping[str, Any], where: str) -> str:
    path, secret, model = where, False, cls
    for part in error.get("loc", ()):
        path += f"[{part}]" if isinstance(part, int) else f".{part}" if path else str(part)
        for name, field in (getattr(model, "model_fields", None) or {}).items():
            if part == name or part in _model_names(field):
                secret = secret or "Secret" in repr(field.annotation)
                model = _model_in(field.annotation)
                break
    message, value = str(error.get("msg", "not valid")), error.get("input")
    if error.get("type") in ("missing", "extra_forbidden") or isinstance(value, (Mapping, list, tuple, set)):
        return f"{path or cls.__name__}: {message}"
    shown = repr("******") if secret else _shown(value, path)
    if shown != repr(value) and str(value):
        message = message.replace(str(value), "******")
    return f"{path or cls.__name__}: {message}, got {shown}"


def _convert(value: Any, tp: Any, where: str, errors: list[str], strict: bool = False) -> Any:
    origin = typing.get_origin(tp)
    args = typing.get_args(tp)
    if tp is Any or tp is object:
        return value
    if origin is typing.Annotated:
        return _convert(value, args[0], where, errors, strict)
    if origin is Union or origin is types.UnionType:
        if value is None and type(None) in args:
            return None
        members = [a for a in args if a is not type(None)]
        if isinstance(value, str) and value == "" and type(None) in args:
            return None
        local: list[str] = []
        for member in members:
            attempt: list[str] = []
            out = _convert(value, member, where, attempt, strict)
            if not attempt:
                return out
            local.extend(attempt)
        errors.append(local[0] if len(members) == 1 else f"{where}: {_shown(value, where)} doesn't match {_type_name(tp)}")
        return None
    if origin is typing.Literal:
        for allowed in args:
            if value == allowed or (isinstance(value, str) and str(allowed) == value):
                return allowed
        errors.append(f"{where}: must be one of {', '.join(repr(a) for a in args)}, got {_shown(value, where)}")
        return None
    if value is None:
        errors.append(f"{where}: missing")
        return None
    if origin in (list, tuple, set, frozenset) or tp in (list, tuple, set, frozenset):
        items = value
        if isinstance(value, str):
            items = [v.strip() for v in value.split(",") if v.strip()]
        if not isinstance(items, (list, tuple, set, frozenset)):
            errors.append(f"{where}: expected a list, got {type(value).__name__}")
            return None
        container = origin or tp
        if container is tuple and args and not (len(args) == 2 and args[1] is Ellipsis):
            if len(items) != len(args):
                errors.append(f"{where}: expected {len(args)} items, got {len(items)}")
                return None
            return tuple(_convert(v, a, f"{where}[{n}]", errors, strict) for n, (v, a) in enumerate(zip(items, args)))
        item_tp = args[0] if args else Any
        converted = [_convert(v, item_tp, f"{where}[{n}]", errors, strict) for n, v in enumerate(items)]
        return container(converted)
    if origin in (dict, Mapping) or tp in (dict, Mapping):
        if not isinstance(value, Mapping):
            errors.append(f"{where}: expected a table, got {type(value).__name__}")
            return None
        k_tp, v_tp = (args + (Any, Any))[:2] if args else (Any, Any)
        return {_convert(k, k_tp, where, errors): _convert(v, v_tp, f"{where}.{k}", errors, strict) for k, v in value.items()}
    if dataclasses.is_dataclass(tp) and isinstance(tp, type):
        if not isinstance(value, Mapping):
            errors.append(f"{where}: expected a table, got {type(value).__name__}")
            return None
        return _bind_dataclass(tp, value, where, errors, strict=strict)
    if isinstance(tp, type) and hasattr(tp, "model_validate"):
        return _bind_model(tp, value, where, errors, strict)
    if tp is bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and value in (0, 1):
            return bool(value)
        if isinstance(value, str) and value.strip().lower() in _TRUE | _FALSE:
            return value.strip().lower() in _TRUE
        errors.append(f"{where}: expected true or false, got {_shown(value, where)}")
        return None
    if tp is int:
        if isinstance(value, bool):
            errors.append(f"{where}: expected a whole number, got {_shown(value, where)}")
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str):
            try:
                text = value.strip().replace("_", "")
                # Base 10, so "08080" is 8080; 0x, 0o and 0b prefixes still work.
                return int(text, 0) if text.lower().lstrip("+-")[:2] in ("0x", "0o", "0b") else int(text, 10)
            except ValueError:
                pass
        errors.append(f"{where}: expected a whole number, got {_shown(value, where)}")
        return None
    if tp is float:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value.strip())
            except ValueError:
                pass
        errors.append(f"{where}: expected a number, got {_shown(value, where)}")
        return None
    if tp is str:
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            return str(value)
        errors.append(f"{where}: expected text, got {type(value).__name__}")
        return None
    dec = sys.modules.get("decimal")  # a Decimal annotation means decimal is already imported
    if dec is not None and tp is dec.Decimal:
        try:
            return dec.Decimal(str(value))
        except dec.InvalidOperation:
            errors.append(f"{where}: expected a decimal, got {_shown(value, where)}")
            return None
    if tp is _dt.timedelta:
        if isinstance(value, _dt.timedelta):
            return value
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return _dt.timedelta(seconds=value)
        match = _DURATION.match(str(value))
        if match:
            return _dt.timedelta(seconds=float(match.group(1)) * _DURATION_UNITS[(match.group(2) or "s").lower()])
        errors.append(f"{where}: expected a duration like 30s, 5m, 2h or 1d, got {_shown(value, where)}")
        return None
    if tp in (_dt.datetime, _dt.date, _dt.time):
        if isinstance(value, tp) and not (tp is _dt.date and isinstance(value, _dt.datetime)):
            return value
        try:
            return tp.fromisoformat(str(value))
        except ValueError:
            errors.append(f"{where}: expected an ISO {tp.__name__}, got {_shown(value, where)}")
            return None
    if isinstance(tp, type) and issubclass(tp, enum.Enum):
        for member in tp:
            if value == member.value or (isinstance(value, str) and (value == str(member.value) or value.lower() == member.name.lower())):
                return member
        errors.append(f"{where}: must be one of {', '.join(m.name.lower() for m in tp)}, got {_shown(value, where)}")
        return None
    if isinstance(tp, type) and issubclass(tp, os.PathLike):
        path_type: Any = tp
        return path_type(str(value))
    if isinstance(tp, type):
        if isinstance(value, tp):
            return value
        try:
            return tp(value)
        except Exception as exc:
            shown = _shown(value, where)
            reason = exc if shown == repr(value) else type(exc).__name__  # the text may repeat the value
            errors.append(f"{where}: can't make {tp.__name__} from {shown} ({reason})")
            return None
    return value


def _bind_dataclass(cls: type, data: Mapping[str, Any], where: str, errors: list[str], *, strict: bool) -> Any:
    try:
        hints = typing.get_type_hints(cls, include_extras=True)
    except Exception as exc:
        errors.append(f"{where or cls.__name__}: can't read the types of {cls.__name__} ({exc})")
        return None
    kwargs: dict[str, Any] = {}
    known = set()
    first_error = len(errors)
    for f in dataclasses.fields(cls):
        if not f.init:
            continue
        key = f.metadata.get("key", f.name) if f.metadata else f.name
        known.add(key)
        known.update((key.replace("_", "-"), key.replace("-", "_")))
        path = f"{where}.{key}" if where else key
        if key in data:
            raw = data[key]
        elif key.replace("_", "-") in data:
            raw = data[key.replace("_", "-")]
        elif key.replace("-", "_") in data:  # from an environment variable
            raw = data[key.replace("-", "_")]
        else:
            if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING:
                errors.append(f"{path}: missing")
            continue
        kwargs[f.name] = _convert(raw, hints.get(f.name, Any), path, errors, strict)
    if strict:
        for key in data:
            if key not in known:
                errors.append(f"{where + '.' if where else ''}{key}: not a setting of {cls.__name__}")
    if len(errors) > first_error:
        return None
    try:
        return cls(**kwargs)
    except (TypeError, ValueError) as exc:
        errors.append(f"{where or cls.__name__}: {exc}")
        return None


def bind_settings(cls: Any, data: Any, *, prefix: str = "", strict: bool = False) -> Any:
    """Build ``cls`` from a mapping, converting types; raise ``ConfigError`` listing every problem.

    ``cls`` is a dataclass (fields may be nested dataclasses, lists, dicts, ``Optional``,
    ``Literal``, enums, ``timedelta`` from ``"30s"``, ``Path``, ``Decimal``...) or a pydantic
    model. A field's ``metadata={"key": "other-name"}`` reads another key. ``strict`` also
    reports keys the class doesn't have.
    """
    if data is None:
        data = {}
    if not isinstance(data, Mapping):
        raise ConfigError(f"{prefix or cls.__name__}: expected a table, got {type(data).__name__}")
    errors: list[str] = []
    if dataclasses.is_dataclass(cls) and isinstance(cls, type):
        result = _bind_dataclass(cls, data, prefix, errors, strict=strict)
    elif isinstance(cls, type) and hasattr(cls, "model_validate"):
        result = _bind_model(cls, dict(data), prefix, errors, strict)
    else:
        raise TypeError("settings classes must be dataclasses or pydantic models")
    if errors:
        raise ConfigError(errors)
    return result


def use_settings(cls: Any):
    """A dependency that gives a handler the settings registered with ``app.add_settings(cls, ...)``."""
    from .deps import Depends
    from .request import Request

    async def _settings(req: Request):
        return req.app.get_settings(cls)

    _settings.__annotations__ = {"req": Request}
    return Depends(_settings)
