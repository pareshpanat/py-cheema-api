"""Production mode: a startup security check, with stricter protections you can opt into.

An app is in production when ``Cheema(production=True)`` is set, or, when that is left as
``None``, when ``CHEEMA_ENV`` is ``production`` or ``prod``, or an active config profile is
``prod`` or ``production``. In production the app checks its settings at startup and logs a
warning, with the fix, for a weak or well-known secret, CORS open to every origin, API docs
without ``docs_auth``, an MCP endpoint without ``auth``, debug settings and more. Nothing else
changes unless you opt in with ``SecurityPolicy``:

- ``startup_check="refuse"`` stops the app instead of warning;
- ``deny_by_default=True`` makes every route need an auth check unless marked ``@public``;
- ``headers=True`` adds ``SecurityHeadersMiddleware``;
- ``allowed_hosts`` (or ``CHEEMA_ALLOWED_HOSTS``) adds ``TrustedHostMiddleware``.

``SecurityPolicy.strict()`` turns on the first three together. See ``docs/production.md``.
"""

from __future__ import annotations

import inspect
import logging
import os
import re
import sys
from dataclasses import MISSING, dataclass, field, is_dataclass
from dataclasses import fields as dataclass_fields
from types import UnionType
from typing import (
    Annotated,
    Any,
    Iterable,
    Iterator,
    Optional,
    Union,
    get_args,
    get_origin,
)

from .logs import events_logger, log_event

__all__ = [
    "SecurityPolicy",
    "SecurityFinding",
    "InsecureSettingsError",
    "public",
    "auth_check",
    "is_production",
    "secret_problem",
    "rate_limit_key",
]

ENV_VAR = "CHEEMA_ENV"
CHECK_ENV_VAR = "CHEEMA_SECURITY_CHECK"
HOSTS_ENV_VAR = "CHEEMA_ALLOWED_HOSTS"
_PRODUCTION_NAMES = {"production", "prod"}
MIN_SECRET_LENGTH = 32
_WELL_KNOWN_SECRETS = {
    "secret", "secret-key", "secret_key", "secretkey", "mysecret", "my-secret", "supersecret", "super-secret",
    "changeme", "change-me", "change_me", "changeit", "password", "passw0rd", "default", "dev", "development",
    "test", "testing", "insecure", "example", "keyboard cat", "your-secret-key", "your_secret_key",
    "please-change-me", "replace-me", "s3cr3t", "jwt-secret", "jwt_secret", "session-secret", "cheema",
}
_PUBLIC_ATTR = "__cheema_public__"
_AUTH_ATTR = "__cheema_auth__"
_GATE_ATTR = "__cheema_gate__"
_SECRET_ATTR = "__cheema_secret_problem__"


def public(fn: Any) -> Any:
    """Mark a route handler as open to everyone, so production mode lets it run without auth.

    Put it above or below the route decorator: ``@app.get("/health")`` then ``@public``.
    """
    setattr(fn, _PUBLIC_ATTR, True)
    return fn


def auth_check(obj: Any) -> Any:
    """Mark your own auth dependency (or an auth middleware) so production mode counts it.

    The ``jwt_auth``, ``api_key_auth``, ``oauth2_*``, ``require_roles`` and ``require_scopes``
    dependencies are known already. A middleware class or instance marked this way counts as
    an auth check for every route.
    """
    setattr(obj, _AUTH_ATTR, True)
    return obj


def _mark_gate(fn: Any, gate: str) -> Any:
    """Framework routes that check access themselves (actuator, MCP, readiness) or are meant to be open."""
    setattr(fn, _GATE_ATTR, gate)
    return fn


def secret_problem(secret: Union[str, bytes, None]) -> Optional[str]:
    """Why ``secret`` is too weak to sign sessions or tokens in production, or ``None``."""
    if secret is None:
        return None
    text = secret.decode("utf-8", "replace") if isinstance(secret, bytes) else str(secret)
    if text.strip().lower() in _WELL_KNOWN_SECRETS:
        return "is a well-known default value"
    if len(text) < MIN_SECRET_LENGTH:
        return f"is {len(text)} characters long (use at least {MIN_SECRET_LENGTH})"
    if len(set(text)) < 8:
        return "repeats too few different characters"
    return None


def _note_secret(obj: Any, secret: Union[str, bytes, None], label: str) -> None:
    problem = secret_problem(secret)
    try:
        setattr(obj, _SECRET_ATTR, f"{label} {problem}" if problem else None)
    except (AttributeError, TypeError):  # pragma: no cover - objects without __dict__
        pass


def is_production(app: Any = None, *, environ: Optional[dict[str, str]] = None) -> bool:
    """Whether ``app`` (or the process, when ``app`` is ``None``) runs in production mode."""
    explicit = getattr(app, "_production", None) if app is not None else None
    if explicit is not None:
        return bool(explicit)
    env = os.environ if environ is None else environ
    raw = env.get(ENV_VAR, "").strip().lower()
    if raw:
        return raw in _PRODUCTION_NAMES
    profiles: Iterable[str] = ()
    config = getattr(app, "_config", None) if app is not None else None
    if config is not None and getattr(config, "profiles", None):
        profiles = config.profiles
    else:
        from .appconfig import active_profiles

        profiles = active_profiles(environ=env)
    return any(str(p).strip().lower() in _PRODUCTION_NAMES for p in profiles)


@dataclass
class SecurityPolicy:
    """What production mode checks and adds. By default it only logs warnings; each change is opt-in.

    ``startup_check``: ``"warn"`` (default) logs each unsafe setting with its fix, ``"refuse"``
    stops the app on any finding of level ``"error"``, ``"off"`` skips the check;
    ``CHEEMA_SECURITY_CHECK`` overrides it. ``deny_by_default`` (off): a route needs an auth check
    or ``@public``. ``public_paths``: path patterns (``"/health"``, ``"/public/*"``) that count as
    public without the decorator. ``headers`` (off): add ``SecurityHeadersMiddleware`` (``True``
    or the middleware's keyword arguments as a dict). ``allowed_hosts``: add
    ``TrustedHostMiddleware`` for these hosts (default: the comma-separated
    ``CHEEMA_ALLOWED_HOSTS``, unset by default). ``public_docs``: don't report ``/docs``,
    ``/redoc`` and ``/openapi.json`` without ``docs_auth``. ``ignore``: finding codes to skip.
    """

    deny_by_default: bool = False
    public_paths: Iterable[str] = ()
    headers: Union[bool, dict[str, Any]] = False
    allowed_hosts: Optional[Iterable[str]] = None
    public_docs: bool = False
    startup_check: str = "warn"
    ignore: Iterable[str] = ()

    @classmethod
    def strict(cls, **overrides: Any) -> "SecurityPolicy":
        """Refuse unsafe settings, require auth on every route unless ``@public``, and add security headers."""
        options: dict[str, Any] = {"deny_by_default": True, "headers": True, "startup_check": "refuse"}
        options.update(overrides)
        return cls(**options)

    def __post_init__(self) -> None:
        if self.startup_check not in ("refuse", "warn", "off"):
            raise ValueError("startup_check must be 'refuse', 'warn' or 'off'")
        self.public_paths = tuple(self.public_paths)
        self.ignore = tuple(self.ignore)
        if self.allowed_hosts is not None:
            self.allowed_hosts = tuple(self.allowed_hosts)


@dataclass(frozen=True)
class SecurityFinding:
    """One result of the security check. ``level`` is ``"error"`` (refuses to start) or ``"warning"``."""

    code: str
    level: str
    message: str
    fix: str
    items: tuple[str, ...] = field(default_factory=tuple)

    def __str__(self) -> str:
        text = f"[{self.code}] {self.message}"
        if self.items:
            shown = list(self.items[:20])
            more = len(self.items) - len(shown)
            text += "\n      " + "\n      ".join(shown) + (f"\n      ... and {more} more" if more > 0 else "")
        return text + f"\n    Fix: {self.fix}"


class InsecureSettingsError(RuntimeError):
    """Production mode found settings that aren't safe to serve with. ``findings`` lists them."""

    def __init__(self, findings: list[SecurityFinding]):
        self.findings = list(findings)
        lines = "\n  ".join(str(f) for f in self.findings)
        super().__init__(
            f"refusing to start in production: {len(self.findings)} unsafe setting(s)\n  {lines}\n"
            f"(SecurityPolicy(startup_check='refuse') or SecurityPolicy.strict() asked for this. "
            f"To start anyway while you fix these, set {CHECK_ENV_VAR}=warn.)"
        )


# -- finding the auth on a route ----------------------------------------------------------------
def _walk_calls(call: Any, seen: set[int]) -> Iterator[Any]:
    from .deps import iter_dependency_markers

    if call is None or id(call) in seen:
        return
    seen.add(id(call))
    yield call
    for _p, marker in iter_dependency_markers(call):
        yield from _walk_calls(marker.call, seen)


def _route_calls(route: Any) -> Iterator[Any]:
    seen: set[int] = set()
    for spec in route.param_specs or ():
        if getattr(spec, "kind", None) == "dep" and spec.dep is not None:
            yield from _walk_calls(spec.dep.call, seen)


def _is_auth_call(call: Any) -> bool:
    return any(getattr(call, a, None) for a in ("__cheema_security_requirement__", "__cheema_authz__", _AUTH_ATTR, _GATE_ATTR))


def _gates(app: Any) -> Iterator[Any]:
    """Every ``auth=`` the app was given for something other than a route of its own."""
    found = [getattr(app, "_docs_auth", None), *getattr(app, "_mount_auth", {}).values()]
    found += [getattr(item, "auth", None) for name in ("_mcp_servers", "_actuators") for item in getattr(app, name, [])]
    for route in app._routes:
        if getattr(route.handler, _GATE_ATTR, None) == "status":
            found.append(inspect.getclosurevars(route.handler).nonlocals.get("auth"))
    return (gate for gate in found if gate is not None)


def _path_matches(pattern: str, path: str) -> bool:
    if pattern.endswith("*"):
        return path.startswith(pattern[:-1])
    return path == pattern or path.rstrip("/") == pattern.rstrip("/")


def _route_is_covered(app: Any, route: Any, policy: SecurityPolicy) -> bool:
    handler = route.handler
    if getattr(handler, _PUBLIC_ATTR, False) or getattr(handler, _GATE_ATTR, None):
        return True
    if route.internal:
        return True  # docs routes: checked on their own below
    if any(_path_matches(p, route.path) for p in policy.public_paths):
        return True
    return any(_is_auth_call(c) for c in _route_calls(route))


def _json_body_types(app: Any, route: Any, *, json_only: bool = False) -> Iterator[Any]:
    """The types a JSON body of this route is checked against, by the handler and by its dependencies.

    ``json_only`` leaves out bodies declared with another ``media_type``, a form say.
    """
    from .coerce import is_body_type, is_model_type, strip_type
    from .deps import callable_plan

    def skip(spec: Any) -> bool:
        declared = getattr(spec.param, "media_type", None) if json_only and spec.kind == "param" else None
        essence = (declared or "").split(";")[0].strip().lower() or "application/json"
        return not (essence == "application/json" or essence.endswith("+json"))

    names = route.request_body_param_names or {route.request_body_param_name}
    pending: list[Any] = []
    for spec in route.param_specs or ():
        if spec.kind == "dep":
            pending.append(spec.dep.call)
        elif spec.name in names and not (len(names) == 1 and skip(spec)):  # with several, the request's own type decides
            yield spec.annotation
    seen: set[int] = set()
    while pending:
        call = pending.pop()
        for _ in range(2):  # a request looks an override up twice, so a chain of two is followed
            call = app.dependency_overrides.get(call, call)
        if id(call) in seen:
            continue
        seen.add(id(call))
        lead = None  # a dependency reads the body once, as its first ``Body()`` says
        for spec in callable_plan(call):
            if spec.kind == "dep":
                pending.append(spec.dep.call)
                continue
            model_body = (
                spec.kind == "auto" and spec.default is inspect.Parameter.empty and route.method in ("POST", "PUT", "PATCH", "DELETE")
                and spec.name not in route.path_param_names and is_body_type(spec.annotation)
            )
            marked_body = app.validate_dependency_bodies and spec.kind == "param" and spec.param.source == "body"
            if marked_body and lead is None:
                lead = spec
            if (model_body or marked_body) and not skip(lead if marked_body else spec):
                base = strip_type(spec.annotation)
                yield base if isinstance(base, type) and is_model_type(base) else spec.annotation


def _accepts_unchecked_values(app: Any, route: Any, memo: dict[type, bool]) -> bool:
    """Whether the route's JSON body has ``Annotated`` values that only ``validate_annotated=True`` checks."""
    from .models import unchecked_annotated

    try:
        return any(unchecked_annotated(tp, memo) for tp in _json_body_types(app, route, json_only=True))
    except Exception:  # a type the walk can't follow: this is only a notice
        return False


def _loses(marker: Any, info: Any, has_default: bool) -> bool:
    """Whether a marker in ``Annotated`` says something about a model field that ``info``, its ``field()``, doesn't."""
    if marker.source == "file":  # says where a form model takes the file from
        return False
    applied = {
        "ge": ("ge",), "gt": ("gt",), "le": ("le",), "lt": ("lt",), "alias": ("alias",), "pattern": ("regex",),
        "min_length": ("min_len", "min_items"), "max_length": ("max_len", "max_items"),
    }
    for name, names in applied.items():
        if getattr(marker, name) is not None and all(getattr(info, n, None) is None for n in names):
            return True
    return not marker.required and not has_default


def _ignored_markers(tp: Any, seen: dict[Any, Any], owner: str = "", info: Any = None, has_default: bool = False) -> Iterator[str]:
    """``Model.field`` for each model field written with ``Body()``, ``Query()`` or the like.

    A model field reads ``field()``, so the marker's limits, alias and "required" are not applied.
    ``info`` is the ``field()`` that the model does apply to a value of type ``tp``.
    """
    from .annotations import class_annotations, inherited_annotations
    from .deps import Param
    from .models import (
        FieldInfo,
        Model,
        _is_class_var,
        _is_typed_dict_class,
        _model_fields,
    )

    # Types are told apart by identity: hashing deeply nested ones takes as long as walking them.
    key = tp if isinstance(tp, type) else (id(tp), owner, info is None)
    if key in seen:
        return
    seen[key] = tp
    origin = get_origin(tp)
    for alias in (tp, origin):
        if type(alias).__name__ == "TypeAliasType":  # ``type Age = Annotated[int, Body(ge=18)]``
            yield from _ignored_markers(alias.__value__, seen, owner, info, has_default)
    if origin is Annotated:
        if owner and any(isinstance(m, Param) and _loses(m, info, has_default) for m in tp.__metadata__):
            yield owner
        yield from _ignored_markers(tp.__origin__, seen, owner, info, has_default)
        return
    args = get_args(tp)
    optional = origin in (Union, UnionType) and len([a for a in args if a is not type(None)]) == 1
    for arg in args:
        yield from _ignored_markers(arg, seen, owner, info if optional else None, has_default and optional)
    if not isinstance(tp, type):
        return
    defaults: dict[str, Any] = {}
    if issubclass(tp, Model):
        hints = {name: hint for name, hint in _model_fields(tp).items() if not _is_class_var(hint)}
        defaults = {name: getattr(tp, name) for name in hints if hasattr(tp, name)}
    elif _is_typed_dict_class(tp):
        hints = class_annotations(tp)
    elif is_dataclass(tp):
        every = inherited_annotations(tp)
        fields = [f for f in dataclass_fields(tp) if f.init and f.name in every]
        hints = {f.name: every[f.name] for f in fields}
        defaults = {f.name: f.default for f in fields if f.default is not MISSING or f.default_factory is not MISSING}
    else:
        return
    for name, hint in hints.items():
        here, default = f"{tp.__name__}.{name}", defaults.get(name)
        # As a default, a marker leaves the field without "required" too, and itself as the value.
        if isinstance(default, Param) and default.source != "file":
            yield here
        applied = None
        if issubclass(tp, Model):
            written = hint.__metadata__ if get_origin(hint) is Annotated else ()
            applied = next((m for m in written if isinstance(m, FieldInfo)), default if isinstance(default, FieldInfo) else None)
        yield from _ignored_markers(hint, seen, here, applied, name in defaults and not isinstance(default, FieldInfo))


def _route_ignored_markers(app: Any, route: Any) -> list[str]:
    from .coerce import is_model_type, strip_type
    from .openapi import _documented_param_specs

    try:
        types_ = list(_json_body_types(app, route))
        for spec in _documented_param_specs(route):
            if spec.kind == "param" and spec.param is not None and spec.param.source in ("query", "header", "cookie", "form"):
                if is_model_type(strip_type(spec.annotation)):
                    types_.append(strip_type(spec.annotation))
        seen: dict[Any, Any] = {}
        return list(dict.fromkeys(found for tp in types_ for found in _ignored_markers(tp, seen)))
    except Exception:  # a type the walk can't follow: this is only a notice
        return []


def _middlewares(app: Any) -> list[Any]:
    stack = app.middleware
    return [*getattr(stack, "_asgi_mws", []), *getattr(stack, "_http_mws", [])]


def _has_middleware(app: Any, cls: type) -> bool:
    return any(isinstance(m, cls) for m in _middlewares(app))


def _any_origin_regex(pattern: Any) -> bool:
    if pattern is None:
        return False
    for probe in ("https://attacker.example", "http://evil.test", "null"):
        if pattern.fullmatch(probe):
            return True
    return False


# -- the check ----------------------------------------------------------------------------------
def security_findings(app: Any, policy: Optional[SecurityPolicy] = None) -> list[SecurityFinding]:
    """Every unsafe setting production mode would report for ``app``, errors first."""
    from .gates import gate_call
    from .middleware import (
        CORSMiddleware,
        RateLimitMiddleware,
        SessionMiddleware,
        TrustedHostMiddleware,
    )

    policy = policy or getattr(app, "_security_policy", None) or SecurityPolicy()
    found: list[SecurityFinding] = []

    def add(code: str, level: str, message: str, fix: str, items: Iterable[str] = ()) -> None:
        if code not in policy.ignore:
            found.append(SecurityFinding(code, level, message, fix, tuple(items)))

    middlewares = _middlewares(app)
    auth_middleware = any(getattr(m, _AUTH_ATTR, False) or getattr(type(m), _AUTH_ATTR, False) for m in middlewares)
    gated_by_parent = bool(getattr(app, "_gated_by_parent", False))

    # 1. Routes without an auth check.
    if policy.deny_by_default and not auth_middleware and not gated_by_parent:
        open_routes = [
            f"{'WEBSOCKET' if r.method == 'WS' else r.method} {r.path}  ({getattr(r.handler, '__qualname__', r.name)})"
            for r in app._routes
            if not _route_is_covered(app, r, policy)
        ]
        if open_routes:
            add(
                "route_without_auth",
                "error",
                f"{len(open_routes)} route(s) have no auth check and aren't marked public",
                "add an auth dependency (jwt_auth, api_key_auth, require_roles, or your own marked with @auth_check), "
                "or mark routes that are meant to be open with @public or SecurityPolicy(public_paths=[...]); "
                "security=[...] on a route only documents it",
                open_routes,
            )

    # 2. Weak secrets: sessions, JWT signing keys, and any marked dependency on a route or gate.
    weak: list[str] = []
    for m in middlewares:
        problem = getattr(m, _SECRET_ATTR, None)
        if problem:
            weak.append(problem)
        if isinstance(m, SessionMiddleware):
            weak.extend(f"SessionMiddleware secret_key_fallbacks {p}" for k in getattr(m, "_keys", [])[1:] if (p := secret_problem(k)))
    seen_calls: set[int] = set()
    calls: list[Any] = [c for r in app._routes for c in _route_calls(r)]
    for gate in _gates(app):
        calls.extend(_walk_calls(gate_call(gate), set()))
    for call in calls:
        if id(call) in seen_calls:
            continue
        seen_calls.add(id(call))
        problem = getattr(call, _SECRET_ATTR, None)
        if problem:
            weak.append(problem)
    if weak:
        add(
            "weak_secret",
            "error",
            "a secret used to sign sessions or tokens is weak or a known default",
            f"load a random secret of at least {MIN_SECRET_LENGTH} characters from the environment, "
            "for example python -c \"import secrets; print(secrets.token_urlsafe(48))\"",
            sorted(set(weak)),
        )

    # 3. CORS open to everyone.
    for m in middlewares:
        if isinstance(m, CORSMiddleware) and ("*" in m.allow_origins or _any_origin_regex(m.allow_origin_regex)):
            add(
                "cors_any_origin",
                "error",
                "CORSMiddleware lets every website call the API from a browser",
                "list the sites that may call it: CORSMiddleware(allow_origins=[\"https://app.example.com\"])",
            )
            break

    # 4. API docs without docs_auth.
    # A parent's mount(..., auth=) gate covers the docs and the MCP endpoint of a mounted app too.
    if not policy.public_docs and getattr(app, "_docs_auth", None) is None and not gated_by_parent:
        exposed = [u for u in (app._openapi_url, app._docs_url, app._redoc_url) if u]
        if exposed:
            add(
                "docs_public",
                "error",
                "the API docs and schema are open to everyone",
                "pass Cheema(docs_auth=...) to protect them, turn them off with docs_url=None, redoc_url=None, "
                "openapi_url=None, or allow them with SecurityPolicy(public_docs=True)",
                exposed,
            )

    # 5. MCP endpoints without auth, or with a fixed test token.
    for server in getattr(app, "_mcp_servers", []):
        auth = getattr(server, "auth", None)
        if auth is None and not gated_by_parent:
            add(
                "mcp_without_auth",
                "error",
                f"the MCP endpoint at {server.path} needs no token, so any agent can list and call its tools",
                "pass app.add_mcp(..., auth=jwt_auth(...), resource_url=...)",
            )
        elif getattr(auth, "__cheema_mcp_fixed_token__", False):
            add(
                "mcp_fixed_token",
                "error",
                f"the MCP endpoint at {server.path} uses fixed_token_auth, which is meant for tests",
                "use jwt_auth(...) or an OAuth provider for the MCP endpoint",
            )

    # 6. Debug and the reloading dev server.
    debug_reasons = []
    if os.environ.get("CHEEMA_DEBUG", "").strip().lower() in ("1", "true", "yes", "on"):
        debug_reasons.append("CHEEMA_DEBUG is on")
    if os.environ.get("CHEEMA_DEV_SERVER") == "1":
        debug_reasons.append("the app runs under `cheema dev` (reloading development server)")
    if debug_reasons:
        add("debug_mode", "error", "debug or development settings are on", "serve with `cheema run` and unset CHEEMA_DEBUG", debug_reasons)

    # Warnings: worth fixing, not reasons to refuse.
    for m in middlewares:
        if isinstance(m, SessionMiddleware) and not m.https_only:
            add("session_cookie_not_secure", "warning", "the session cookie is sent over plain HTTP too", "pass SessionMiddleware(..., https_only=True)")
            break
    hosts = _allowed_hosts(policy)
    if not hosts and not _has_middleware(app, TrustedHostMiddleware):
        add(
            "no_allowed_hosts",
            "warning",
            "requests for any Host header are served",
            f"set {HOSTS_ENV_VAR}=api.example.com or SecurityPolicy(allowed_hosts=[...])",
        )
    ignored = []
    for r in app._routes:
        if not r.internal and r.method != "WS" and (fields := _route_ignored_markers(app, r)):
            ignored.append(f"{r.method} {r.path}  ({', '.join(fields[:10])})")
    if ignored:
        add(
            "field_marker_ignored",
            "warning",
            f"{len(ignored)} route(s) read models with Body(), Query() or the like on a field, where its limits aren't applied",
            "write the limit on the model field with field(), such as field(ge=1)",
            ignored,
        )
    if not app.validate_annotated:
        memo: dict[type, bool] = {}
        loose = [
            f"{r.method} {r.path}  ({getattr(r.handler, '__qualname__', r.name)})"
            for r in app._routes
            if not r.internal and r.method != "WS" and _accepts_unchecked_values(app, r, memo)
        ]
        if loose:
            add(
                "annotated_not_validated",
                "warning",
                f"{len(loose)} route(s) take Annotated values in the body that aren't checked, so wrong values reach the handler",
                "pass Cheema(validate_annotated=True). Requests with wrong values are then refused with 422, so try your clients first",
                loose,
            )
    if not _has_middleware(app, RateLimitMiddleware):
        add(
            "no_rate_limit",
            "warning",
            "there is no rate limit, so one client can send unlimited requests",
            "add RateLimitMiddleware(max_requests=...) behind ProxyHeadersMiddleware, which counts per address; for a limit "
            "per signed-in caller as well, add a second one with key_func=rate_limit_key",
        )
    logger = logging.getLogger("cheema")
    if logger.getEffectiveLevel() <= logging.DEBUG:
        add("debug_logging", "warning", "debug logging is on and can write request data to the logs", "set log_level='INFO' or higher")
    for actuator in getattr(app, "_actuators", []):
        if getattr(actuator, "show_details", None) == "always":
            add("actuator_details_public", "warning", "actuator health details are shown to everyone", "use add_actuator(show_details='when_authorized')")
            break
    gated = getattr(app, "_mount_auth", {})
    open_mounts = [mount[0] for mount in getattr(app, "_subapps", []) if ("path", mount[0]) not in gated]
    open_mounts += [f"host {mount[0]}" for mount in getattr(app, "_host_mounts", []) if ("host", mount[0]) not in gated]
    if open_mounts and policy.deny_by_default and not auth_middleware and not gated_by_parent:
        add(
            "mount_without_auth",
            "warning",
            "mounted apps have no auth= gate, so they must check access themselves",
            "pass app.mount(prefix, child, auth=...) unless the mounted app has its own auth",
            open_mounts,
        )

    return sorted(found, key=lambda f: 0 if f.level == "error" else 1)


def _allowed_hosts(policy: SecurityPolicy) -> list[str]:
    if policy.allowed_hosts is not None:
        return [str(h) for h in policy.allowed_hosts if str(h).strip()]
    raw = os.environ.get(HOSTS_ENV_VAR, "")
    return [h.strip() for h in raw.split(",") if h.strip()]


def _check_mode(policy: SecurityPolicy) -> str:
    override = os.environ.get(CHECK_ENV_VAR, "").strip().lower()
    if override in ("refuse", "warn", "off"):
        return override
    return policy.startup_check


def _reaches_a_handler(logger: logging.Logger) -> bool:
    """Whether anything is set up to write the records of ``logger`` (a ``NullHandler`` doesn't)."""
    current: Optional[logging.Logger] = logger
    while current is not None:
        if any(not isinstance(h, logging.NullHandler) for h in current.handlers):
            return True
        current = current.parent if current.propagate else None
    return False


def _print_if_unlogged(findings: list[SecurityFinding]) -> None:
    """Print findings to standard error when the app has no logging setup to show them.

    A logger level above a finding's level, a disabled logger or ``logging.disable()`` still
    silences it.
    """
    if _reaches_a_handler(events_logger):
        return
    shown = [f for f in findings if events_logger.isEnabledFor(logging.ERROR if f.level == "error" else logging.WARNING)]
    if not shown:
        return
    lines = "\n".join(f"{f.level}: {f}" for f in shown)
    try:
        sys.stderr.write(f"cheema: the production security check found settings to fix:\n{lines}\n")
        sys.stderr.flush()
    except Exception:  # pragma: no cover - a closed or missing stderr must not stop the app
        pass


def apply_production_defaults(app: Any) -> list[SecurityFinding]:
    """Run the startup check and add the default protections. Raises ``InsecureSettingsError``."""
    from .middleware import (
        ProxyHeadersMiddleware,
        SecurityHeadersMiddleware,
        TrustedHostMiddleware,
    )

    policy: SecurityPolicy = getattr(app, "_security_policy", None) or SecurityPolicy()
    mode = _check_mode(policy)
    findings = security_findings(app, policy) if mode != "off" else []
    errors = [f for f in findings if f.level == "error"]
    for f in findings:
        log_event(
            "security.startup_check",
            level=40 if f.level == "error" else 30,
            code=f.code,
            finding=f.level,
            message=f.message,
            fix=f.fix,
            items=list(f.items[:20]),
        )
    # When refusing, the exception below already lists the errors.
    _print_if_unlogged([f for f in findings if f.level != "error"] if mode == "refuse" else findings)
    if errors and mode == "refuse":
        raise InsecureSettingsError(errors)

    # Protections go just inside any ProxyHeadersMiddleware, so they see the real scheme and host.
    stack = app.middleware._asgi_mws
    position = 0
    for i, m in enumerate(stack):
        if isinstance(m, ProxyHeadersMiddleware):
            position = i + 1
    added: list[Any] = []
    hosts = _allowed_hosts(policy)
    if hosts and not _has_middleware(app, TrustedHostMiddleware):
        added.append(TrustedHostMiddleware(hosts))
    if policy.headers and not _has_middleware(app, SecurityHeadersMiddleware):
        options = policy.headers if isinstance(policy.headers, dict) else {}
        added.append(SecurityHeadersMiddleware(**options))
    for m in reversed(added):
        stack.insert(position, m)
    if added:
        app._rebuild_execution_chains()
    log_event(
        "security.production_mode",
        level=20,
        message="production mode is on",
        added=[type(m).__name__ for m in added],
        errors=len(errors),
        warnings=len(findings) - len(errors),
    )
    return findings


_RATE_TOKEN = re.compile(r"^(?:bearer|basic)\s+", re.I)


def rate_limit_key(scope: dict) -> str:
    """A ``RateLimitMiddleware`` key: the caller's token when there is one, else their address.

    Each signed-in caller gets their own bucket (a hash of the ``Authorization`` header, so the
    token isn't kept in memory), and anonymous callers are counted per IP address. The token isn't
    checked here, so a caller who makes up a new one each time gets a new bucket each time: keep a
    ``RateLimitMiddleware`` with the default key, which counts per address, as well.
    """
    import hashlib

    for k, v in scope.get("headers") or []:
        if k.lower() == b"authorization" and v:
            digest = hashlib.sha256(_RATE_TOKEN.sub("", v.decode("latin1")).encode("latin1")).hexdigest()[:32]
            return f"user:{digest}"
    client = scope.get("client")
    ip = client[0] if isinstance(client, (tuple, list)) and client else "unknown"
    return f"ip:{ip}"

