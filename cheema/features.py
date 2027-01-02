"""Feature flags: turn code paths on and off without a deploy, with the standard library only.

```python
app.features.define("new_checkout", description="One-page checkout", rollout=25)

@app.get("/checkout", dependencies=[require_feature("new_checkout", key=lambda req: req.state.user_id)])
async def checkout(): ...

if app.features.enabled("new_checkout", key=user_id): ...
```

Where a flag's value comes from, first match wins:

1. a change made while the app runs (``features.set()`` or ``POST /actuator/features/{name}``)
2. an environment variable, ``FEATURE_NEW_CHECKOUT=true`` (or ``=25`` for a 25% rollout)
3. the ``[features]`` table of ``app.config``: ``new_checkout = true`` or
   ``new_checkout = { enabled = true, rollout = 25 }``
4. the ``default`` given to ``define()``

A value that can't be read turns the flag off, and is logged once as ``feature.bad_config``.
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Mapping, Optional, Union

from .errors import HTTPError
from .logs import log_event

__all__ = ["Feature", "FeatureFlags", "require_feature"]

_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_UNSET: Any = object()


@dataclass
class Feature:
    """A flag declared with ``define()``."""

    name: str
    default: bool = False
    description: str = ""
    rollout: Optional[float] = None


@dataclass
class _Value:
    enabled: bool
    rollout: Optional[float]
    source: str


@dataclass
class _Override:
    enabled: Optional[bool] = None
    rollout: Optional[float] = None
    extra: dict[str, Any] = field(default_factory=dict)


def _check_rollout(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("rollout must be a number from 0 to 100")
    if isinstance(value, str):
        value = value.strip().rstrip("%")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("rollout must be a number from 0 to 100") from None
    if not 0 <= number <= 100:
        raise ValueError("rollout must be a number from 0 to 100")
    return number


def _as_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _TRUE:
            return True
        if text in _FALSE:
            return False
    return None


def _parse_env(raw: str) -> Optional[tuple[bool, Optional[float]]]:
    text = raw.strip().lower()
    if text in _TRUE:
        return True, None
    if text in _FALSE:
        return False, None
    try:
        rollout = _check_rollout(text)
    except ValueError:
        return None
    return True, rollout


def _bucket(name: str, key: Any) -> float:
    digest = hashlib.sha256(f"{name}:{key}".encode("utf-8")).digest()
    return (int.from_bytes(digest[:8], "big") % 10000) / 100.0


class FeatureFlags:
    """A set of feature flags. ``app.features`` is one, reading ``app.config``.

    ``flags`` defines flags up front: ``{"new_checkout": False}`` or
    ``{"new_checkout": {"default": True, "rollout": 25, "description": "..."}}``.
    ``config`` is a mapping (or a function returning one) holding a ``section`` table;
    ``env_prefix`` names the environment variables (``None`` to ignore them).

    Changes made with ``set()`` stay in this process: with several workers, change
    the config or environment and restart to reach them all.
    """

    def __init__(
        self,
        flags: Optional[Mapping[str, Any]] = None,
        *,
        config: Union[Mapping[str, Any], Callable[[], Any], None] = None,
        section: str = "features",
        env_prefix: Optional[str] = "FEATURE_",
        environ: Optional[Mapping[str, str]] = None,
    ):
        self._lock = threading.Lock()
        self._defined: dict[str, Feature] = {}
        self._overrides: dict[str, _Override] = {}
        self._warned: set[str] = set()
        self._config = config
        self.section = section
        self.env_prefix = env_prefix
        self._environ = environ
        for name, spec in (flags or {}).items():
            if isinstance(spec, Mapping):
                self.define(name, **dict(spec))
            else:
                self.define(name, default=bool(spec))

    # -- declaring -------------------------------------------------------------

    def define(self, name: str, default: bool = False, *, description: str = "", rollout: Optional[float] = None) -> Feature:
        """Declare a flag, with its value when nothing else sets it. Returns the ``Feature``."""
        if not isinstance(name, str) or not _NAME.match(name):
            raise ValueError(f"feature names use letters, digits, '_', '.' and '-', starting with a letter or '_'; got {name!r}")
        feature = Feature(name, bool(default), str(description or ""), _check_rollout(rollout))
        with self._lock:
            self._defined[name] = feature
        return feature

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name in self.names()

    def __iter__(self) -> Iterator[str]:
        return iter(self.names())

    def __len__(self) -> int:
        return len(self.names())

    def names(self) -> list[str]:
        """Every flag that is defined, set, or named in the config table."""
        with self._lock:
            names = set(self._defined) | set(self._overrides)
        spelled = {n.replace("-", "_") for n in names}
        names |= {n for n in self._config_table() if n.replace("-", "_") not in spelled or n in names}
        return sorted(names)

    # -- reading ---------------------------------------------------------------

    def _env(self) -> Mapping[str, str]:
        return self._environ if self._environ is not None else os.environ

    def _config_table(self) -> Mapping[str, Any]:
        source = self._config
        if callable(source) and not isinstance(source, Mapping):
            source = source()
        if source is None:
            return {}
        raw = getattr(source, "_data", None)
        if isinstance(raw, Mapping):  # an app Config: read without the copy Config.get() makes
            source = raw
        try:
            table = source.get(self.section) if self.section else source
        except Exception:
            return {}
        return table if isinstance(table, Mapping) else {}

    def _resolve(self, name: str) -> Optional[_Value]:
        with self._lock:
            feature = self._defined.get(name)
            override = self._overrides.get(name)
        base_rollout = feature.rollout if feature else None
        value: Optional[_Value] = None
        if feature is not None:
            value = _Value(feature.default, base_rollout, "default")
        table = self._config_table()
        raw = table.get(name, _UNSET)
        if raw is _UNSET and table:  # APP_FEATURES__NEW_CHECKOUT can only be spelled with "_"
            raw = table.get(name.replace("-", "_"), _UNSET)
            if raw is _UNSET:
                raw = table.get(name.replace("_", "-"), _UNSET)
        if raw is not _UNSET:
            if isinstance(raw, Mapping):
                enabled = _as_bool(raw.get("enabled", value.enabled if value else True))
                try:
                    rollout = _check_rollout(raw.get("rollout", base_rollout))
                except ValueError:
                    enabled, rollout = None, None
                if enabled is None:
                    # A typo in the config turns the flag off rather than failing every request.
                    self._warn_bad(name, raw)
                    enabled = False
                value = _Value(enabled, rollout, "config")
            elif isinstance(raw, bool):
                value = _Value(raw, base_rollout, "config")
            elif raw is not None and raw != "":  # an empty ``${PAY:-}`` means not set, as in a variable
                parsed = _parse_env(str(raw)) if isinstance(raw, (int, float, str)) else None
                if parsed is None:
                    self._warn_bad(name, raw)
                    parsed = False, None
                value = _Value(parsed[0], parsed[1] if parsed[1] is not None else base_rollout, "config")
        if self.env_prefix is not None:
            env_name = self.env_prefix + re.sub(r"[^A-Za-z0-9]", "_", name).upper()
            raw_env = self._env().get(env_name)
            if raw_env is not None and raw_env.strip() != "":
                parsed = _parse_env(raw_env)
                if parsed is None:
                    self._warn_bad(name, raw_env, variable=env_name)
                    parsed = False, None
                value = _Value(parsed[0], parsed[1] if parsed[1] is not None else (value.rollout if value else base_rollout), "env")
        if override is not None:
            current = value or _Value(False, None, "default")
            enabled = current.enabled if override.enabled is None else override.enabled
            rollout = current.rollout if override.rollout is None else override.rollout
            value = _Value(enabled, rollout, "override")
        return value

    def _warn_bad(self, name: str, raw: Any, **where: str) -> None:
        if name in self._warned:
            return
        self._warned.add(name)
        log_event("feature.bad_config", level=30, feature=name, value=repr(dict(raw) if isinstance(raw, Mapping) else raw)[:200], **where)

    def enabled(self, name: str, key: Any = None) -> bool:
        """Whether ``name`` is on (for ``key``, when the flag rolls out to a share of keys).

        With a rollout below 100, the flag is on for a fixed share of keys (a user or
        tenant id, say): the same key always gets the same answer. With no key it is off.
        An unknown flag is off, and is logged once as ``feature.unknown``.
        """
        value = self._resolve(name)
        if value is None:
            if name not in self._warned:
                self._warned.add(name)
                log_event("feature.unknown", level=30, feature=name)
            return False
        if not value.enabled:
            return False
        if value.rollout is None or value.rollout >= 100:
            return True
        if key is None or value.rollout <= 0:
            return False
        return _bucket(name, key) < value.rollout

    def is_enabled(self, name: str, key: Any = None) -> bool:
        """Same as ``enabled()``."""
        return self.enabled(name, key)

    # -- changing --------------------------------------------------------------

    def set(self, name: str, enabled: Optional[bool] = _UNSET, *, rollout: Optional[float] = _UNSET) -> None:
        """Change a flag in this process until ``clear()``. ``enabled=None`` keeps the current on/off."""
        if not isinstance(name, str) or not _NAME.match(name):
            raise ValueError(f"invalid feature name {name!r}")
        if enabled is _UNSET and rollout is _UNSET:
            raise ValueError("set() needs enabled, rollout or both")
        checked = _check_rollout(rollout) if rollout is not _UNSET else None
        with self._lock:
            current = self._overrides.get(name) or _Override()
            if enabled is not _UNSET:
                current.enabled = None if enabled is None else bool(enabled)
            if rollout is not _UNSET:
                current.rollout = checked
            self._overrides[name] = current
        log_event("feature.changed", feature=name, enabled=current.enabled, rollout=current.rollout)

    def clear(self, name: Optional[str] = None) -> None:
        """Undo ``set()`` for ``name``, or for every flag."""
        with self._lock:
            if name is None:
                self._overrides.clear()
            else:
                self._overrides.pop(name, None)
        log_event("feature.cleared", feature=name or "*")

    # -- reporting -------------------------------------------------------------

    def info(self, name: Optional[str] = None) -> dict[str, Any]:
        """One flag's state, or every flag's by name when ``name`` is ``None``."""
        if name is not None:
            value = self._resolve(name)
            if value is None:
                raise KeyError(name)
            with self._lock:
                feature = self._defined.get(name)
            return {
                "name": name,
                "enabled": value.enabled,
                "rollout": value.rollout,
                "source": value.source,
                "default": feature.default if feature else None,
                "description": feature.description if feature else "",
            }
        return {n: self.info(n) for n in self.names()}

    def require(self, name: str, *, key: Optional[Callable[[Any], Any]] = None, status: int = 404) -> Callable[..., Any]:
        """A route dependency that answers ``status`` (404 by default) while ``name`` is off."""
        return require_feature(name, key=key, status=status, flags=self)

    def __repr__(self) -> str:
        return f"<FeatureFlags {len(self.names())} flags>"


def require_feature(name: str, *, key: Optional[Callable[[Any], Any]] = None, status: int = 404, flags: Optional[FeatureFlags] = None) -> Callable[..., Any]:
    """A dependency that refuses the request while a feature is off.

    ``key(request)`` picks the rollout key (a user id, say). The flags are the app's
    ``app.features`` unless ``flags`` is given. Put it in ``dependencies=[...]`` on a
    route, a router or the app.
    """
    from .request import Request

    async def feature_gate(req: Request) -> None:
        source = flags
        if source is None:
            app = req.app
            source = getattr(app, "features", None) if app is not None else None
        if source is None:
            raise HTTPError(status, "Not Found" if status == 404 else "Feature disabled")
        rollout_key = None
        if key is not None:
            rollout_key = key(req)
            if hasattr(rollout_key, "__await__"):
                rollout_key = await rollout_key
        if not source.enabled(name, rollout_key):
            raise HTTPError(status, "Not Found" if status == 404 else "Feature disabled", None if status == 404 else {"feature": name})

    feature_gate.__name__ = f"require_feature_{re.sub(r'[^A-Za-z0-9_]', '_', name)}"
    return feature_gate
