"""Role and scope checks for routes: ``require_roles("admin")``, ``require_scopes("orders:write")``.

The user comes from a dependency you already have (``jwt_auth(...)``, ``oauth2_bearer(...)``
or your own ``get_current_user``), or from ``request.state.user`` when no dependency is given.
Roles and scopes are read from a dict key or an attribute, which may be a dotted path such as
``realm_access.roles``, and may hold a list or a space- or comma-separated string.
"""

from __future__ import annotations

import contextvars
from typing import Any, Callable, Iterable, Optional

from .deps import Depends, _CheckedByCaller
from .errors import HTTPError
from .logs import log_event
from .request import Request

__all__ = ["require_roles", "require_scopes", "roles_of", "current_principal", "RoleHierarchy"]

_principal: contextvars.ContextVar[Any] = contextvars.ContextVar("cheema_principal", default=None)


def current_principal() -> Any:
    """The user the last role or scope check in this request let through, or ``None``."""
    return _principal.get()


def _lookup(principal: Any, path: str) -> Any:
    node = principal
    for part in path.split("."):
        if node is None:
            return None
        if isinstance(node, dict):
            node = node.get(part)
        else:
            node = getattr(node, part, None)
    return node


def roles_of(principal: Any, claim: str = "roles") -> set[str]:
    """The set of names at ``claim`` in ``principal``: a list, set or tuple, or a string split on spaces and commas."""
    value = _lookup(principal, claim)
    if value is None:
        return set()
    if isinstance(value, str):
        return {part for part in value.replace(",", " ").split() if part}
    if isinstance(value, dict):
        return {str(k) for k, v in value.items() if v}
    try:
        return {str(v) for v in value}
    except TypeError:
        return {str(value)}


class RoleHierarchy:
    """Roles that include other roles: ``RoleHierarchy({"admin": ["editor"], "editor": ["viewer"]})``.

    A user with ``admin`` then also passes checks for ``editor`` and ``viewer``.
    """

    def __init__(self, includes: dict[str, Iterable[str]]):
        self.includes = {str(k): tuple(str(r) for r in v) for k, v in includes.items()}

    def expand(self, roles: Iterable[str]) -> set[str]:
        out: set[str] = set()
        todo = list(roles)
        while todo:
            role = todo.pop()
            if role in out:
                continue
            out.add(role)
            todo.extend(self.includes.get(role, ()))
        return out


def _principal_from_state(req: Request) -> Any:
    state = req.scope.get("state")
    if isinstance(state, dict) and "user" in state:
        return state["user"]
    try:
        return getattr(req.state, "user", None)
    except Exception:
        return None


def _make_check(
    kind: str,
    names: tuple[str, ...],
    *,
    user: Optional[Callable[..., Any]],
    claim: str,
    any_of: bool,
    status: int,
    hierarchy: Optional[RoleHierarchy],
) -> Callable[..., Any]:
    if not names:
        raise ValueError(f"require_{kind}() needs at least one name")
    wanted = tuple(str(n) for n in names)

    def held_and_missing(principal: Any) -> tuple[bool, list[str]]:
        # Called by hand, nothing looked the user up: ``principal`` is still ``Depends(user)``.
        try:
            have = set() if isinstance(principal, Depends) else roles_of(principal, claim)
        except Exception:
            if kind != "scopes":
                raise
            have = set()  # a scope that can't be read is not there
        if hierarchy is not None:
            have = hierarchy.expand(have)
        missing = [n for n in wanted if n not in have]
        return (len(missing) < len(wanted) if any_of else not missing), missing

    def check(req: Request, principal: Any) -> Any:
        if principal is None:
            raise HTTPError(401, "Not authenticated", headers={"www-authenticate": "Bearer"})
        ok, missing = held_and_missing(principal)
        if not ok:
            route = req.scope.get("route")
            log_event(
                "auth.forbidden",
                level=30,
                check=kind,
                required=list(wanted),
                mode="any" if any_of else "all",
                missing=missing,
                path=req.scope.get("path"),
                route=getattr(route, "path", None),
            )
            app = req.scope.get("app")
            audit = getattr(app, "_audit", None)
            if audit is not None:
                audit.record_nowait(
                    "auth.forbidden",
                    actor=principal,
                    outcome="denied",
                    request=req,
                    details={"required": list(wanted), "missing": missing},
                )
            raise HTTPError(status, "Forbidden", {"required": list(wanted), "mode": "any" if any_of else "all"})
        _principal.set(principal)
        return principal

    if user is None:
        async def dep(req: Request):
            return check(req, _principal_from_state(req))
    else:
        # The scopes are named on the marker for OpenAPI; ``check`` is what enforces them.
        marker = _CheckedByCaller(user, scopes=list(wanted)) if kind == "scopes" else Depends(user)

        async def dep(req: Request, principal: Any = marker):  # type: ignore[misc]
            return check(req, principal)

    dep.__cheema_authz__ = {"kind": kind, "names": list(wanted), "mode": "any" if any_of else "all"}  # type: ignore[attr-defined]
    dep.__name__ = f"require_{kind}"
    return dep


def require_roles(
    *roles: str,
    user: Optional[Callable[..., Any]] = None,
    claim: str = "roles",
    any_of: bool = False,
    status: int = 403,
    hierarchy: Optional[RoleHierarchy] = None,
) -> Callable[..., Any]:
    """A dependency that lets a request through only when its user has ``roles``.

    All the roles are needed, or one of them with ``any_of=True``. No user answers 401; a user
    without the roles answers ``status`` (403) and is logged as ``auth.forbidden``. The
    dependency returns the user, so ``me = Depends(require_roles("admin", user=auth))`` works.
    """
    return _make_check("roles", roles, user=user, claim=claim, any_of=any_of, status=status, hierarchy=hierarchy)


def require_scopes(
    *scopes: str,
    user: Optional[Callable[..., Any]] = None,
    claim: str = "scope",
    any_of: bool = False,
    status: int = 403,
) -> Callable[..., Any]:
    """Like ``require_roles``, reading OAuth2 scopes from the ``scope`` claim (``"orders:read orders:write"``).

    With an ``oauth2_bearer(...)`` user, the scopes also show on the route in the OpenAPI document.
    """
    return _make_check("scopes", scopes, user=user, claim=claim, any_of=any_of, status=status, hierarchy=None)
