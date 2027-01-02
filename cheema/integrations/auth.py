from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Optional

from ..deps import (
    Depends,
    Header,
    _CheckedByCaller,
    _extract_scopes_from_claims,
)
from ..errors import HTTPError

_logger = logging.getLogger("cheema.security")


@dataclass(slots=True)
class AuthContext:
    subject: str
    scopes: set[str]
    raw_token: str
    claims: dict[str, Any]


def _names(value: Any) -> set[str]:
    """Scopes given as text with spaces between them, or as a list."""
    if isinstance(value, str):
        return set(value.split())
    if isinstance(value, (list, tuple, set, frozenset)):
        return {str(s) for s in value}
    return set()


def build_bearer_guard(*, header_name: str = "authorization", token_parser=None):
    parser = token_parser or (lambda token: {"sub": "anonymous", "scope": ""})

    async def _dep(authorization: Optional[str] = Header(default=None, alias=header_name)):
        parts = (authorization or "").split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
            raise HTTPError(401, "Invalid bearer token")
        token = parts[1].strip()
        try:
            claims = parser(token)
            if hasattr(claims, "__await__"):
                claims = await claims
        except HTTPError:
            raise
        except Exception as exc:  # jwt.decode() and the like raise for a token that isn't valid
            _logger.info("the token parser refused a token: %s", type(exc).__name__)
            raise HTTPError(401, "Invalid bearer token") from None
        if not isinstance(claims, dict):
            raise HTTPError(401, "Invalid token payload")
        subject = str(claims.get("sub", ""))
        scope_raw = claims.get("scope")
        scopes = _names(scope_raw)
        if not isinstance(scope_raw, str):
            scopes |= _names(claims.get("scopes"))
        return AuthContext(subject=subject, scopes=scopes, raw_token=token, claims=claims)

    return Depends(_dep)


def build_scope_guard(auth_dep: Depends, *, required_scopes: Optional[list[str]] = None):
    # With Security(..., scopes=[...]) those are needed as well. They are checked here, where the
    # scopes of an AuthContext can be read too.
    given = list(auth_dep.scopes or [])
    required = {*(required_scopes or []), *given}
    marker = _CheckedByCaller(auth_dep.call, cache=auth_dep.cache, scopes=given)

    async def _dep(ctx=marker):
        have = _extract_scopes_from_claims(ctx) if isinstance(ctx, dict) else set(getattr(ctx, "scopes", set()))
        missing = sorted(required - have)
        if missing:
            raise HTTPError(403, "Insufficient scope", {"missing": missing, "required": sorted(required)})
        return ctx

    return Depends(_dep)
