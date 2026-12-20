"""Sign-in protection: lock out repeated failures and record sign-ins in the audit log.

Both parts are opt-in. Nothing happens until you make a ``LoginGuard`` and call it from your
login route, and with ``features=app.features`` each part sits behind a feature flag that is
off until you turn it on:

    from cheema import Cheema, HTTPError, LoginGuard, Model, Request, averify_password

    app = Cheema()
    guard = LoginGuard(audit=app.audit, features=app.features)

    class Credentials(Model):
        username: str
        password: str

    @app.post("/login")
    async def login(body: Credentials, req: Request):
        guard.check(req, body.username)                 # 429 while locked
        user = users.get(body.username)                 # your own user lookup
        if not await averify_password(body.password, user and user["hash"]):
            guard.failure(req, body.username)
            raise HTTPError(401, "Wrong username or password")
        guard.success(req, body.username)
        req.rotate_session()
        req.set_session_value("user", body.username)
        return {"ok": True}

Flags (turn them on with ``app.features.set(...)``, ``FEATURE_AUTH_LOCKOUT=true`` or the
``[features]`` table of your config):

- ``auth.lockout``: ``check()`` refuses locked sign-ins and ``failure()`` counts toward a lock.
- ``auth.login_audit``: ``failure()``, ``success()`` and new locks are written to the audit log
  as ``auth.login.failure``, ``auth.login.success`` and ``auth.lockout``.

Without ``features=`` both parts are always on for the guard you made (the audit part only when
you pass ``audit=``).

Failures are counted three ways, so one noisy client can't lock out everyone and a slow attack
from many addresses is still caught:

- ``max_failures``: the same username from the same address (default 5).
- ``max_failures_per_ip``: any usernames from one address, which catches password spraying
  (default 30).
- ``max_failures_per_user``: one username from any address, a higher bar that catches a botnet
  without letting a stranger lock you out in a few tries (default 25).

Counts live in this process. With several workers each keeps its own, so an attacker gets up to
that many times the allowance; pass ``store=`` an object with the same methods as
``MemoryAttemptStore`` that keeps them in Redis or a database to share them.
"""

from __future__ import annotations

import logging
import math
import re
import threading
import time
from collections import deque
from typing import Any, Callable, Optional

from .errors import HTTPError

__all__ = ["LoginGuard", "MemoryAttemptStore", "LOCKOUT_FLAG", "LOGIN_AUDIT_FLAG"]

log = logging.getLogger("cheema.login_guard")

LOCKOUT_FLAG = "auth.lockout"
LOGIN_AUDIT_FLAG = "auth.login_audit"

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class MemoryAttemptStore:
    """Failure counts and locks, kept in this process.

    A store has four methods, so a shared one is easy to write:
    ``hit(key, window, now)`` records a failure and returns how many fall in the last
    ``window`` seconds; ``lock(key, until)`` locks ``key`` until that time and forgets its
    failures; ``locked_until(key, now)`` returns the unlock time or ``0.0``; ``reset(key)``
    forgets a key.

    ``max_keys`` bounds memory: a flood of made-up usernames can't grow it without limit.
    """

    def __init__(self, max_keys: int = 100_000):
        self.max_keys = int(max_keys)
        self._hits: dict[str, deque[float]] = {}
        self._locks: dict[str, float] = {}
        self._lock = threading.Lock()

    def hit(self, key: str, window: float, now: float) -> int:
        with self._lock:
            q = self._hits.get(key)
            if q is None:
                self._make_room(now)
                q = self._hits[key] = deque()
            q.append(now)
            cutoff = now - window
            while q and q[0] <= cutoff:
                q.popleft()
            return len(q)

    def lock(self, key: str, until: float) -> None:
        with self._lock:
            self._hits.pop(key, None)
            self._locks[key] = until

    def locked_until(self, key: str, now: float) -> float:
        with self._lock:
            until = self._locks.get(key, 0.0)
            if until <= now:
                self._locks.pop(key, None)
                return 0.0
            return until

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)
            self._locks.pop(key, None)

    def _make_room(self, now: float) -> None:
        if len(self._hits) < self.max_keys:
            return
        for key in [k for k, until in self._locks.items() if until <= now]:
            del self._locks[key]
        # Drop the keys that have been quiet longest (dicts keep insertion order).
        for key in list(self._hits)[: max(1, self.max_keys // 10)]:
            del self._hits[key]

    def __len__(self) -> int:
        return len(self._hits) + len(self._locks)


def _clean_name(username: Any) -> str:
    text = _CONTROL.sub("", str(username or "")).strip().casefold()
    return text[:256]


def _client_ip(req: Any) -> str:
    scope = getattr(req, "scope", None) or {}
    client = scope.get("client")
    return str(client[0]) if client else "unknown"


class LoginGuard:
    """Count failed sign-ins, lock out repeat offenders and audit sign-in events.

    - ``max_failures``, ``max_failures_per_ip``, ``max_failures_per_user``: how many failures
      in ``window`` seconds cause a lock (``None`` switches one count off).
    - ``window``: the span failures are counted in (default 15 minutes).
    - ``lockout``: how long a lock lasts (default 15 minutes).
    - ``audit``: an ``AuditLog`` (``app.audit``) to record events in.
    - ``features``: ``app.features``. When given, ``lockout_flag`` and ``audit_flag`` decide
      whether each part runs, and both are defined off if you haven't defined them.
    - ``store``: where counts are kept (see ``MemoryAttemptStore``).
    """

    def __init__(
        self,
        *,
        max_failures: Optional[int] = 5,
        max_failures_per_ip: Optional[int] = 30,
        max_failures_per_user: Optional[int] = 25,
        window: float = 900.0,
        lockout: float = 900.0,
        audit: Any = None,
        features: Any = None,
        lockout_flag: str = LOCKOUT_FLAG,
        audit_flag: str = LOGIN_AUDIT_FLAG,
        store: Any = None,
        clock: Callable[[], float] = time.time,
    ):
        for name, value in (("max_failures", max_failures), ("max_failures_per_ip", max_failures_per_ip), ("max_failures_per_user", max_failures_per_user)):
            if value is not None and int(value) < 1:
                raise ValueError(f"{name} must be at least 1 or None")
        if window <= 0 or lockout <= 0:
            raise ValueError("window and lockout must be positive")
        self.max_failures = max_failures
        self.max_failures_per_ip = max_failures_per_ip
        self.max_failures_per_user = max_failures_per_user
        self.window = float(window)
        self.lockout = float(lockout)
        self.audit = audit
        self.features = features
        self.lockout_flag = lockout_flag
        self.audit_flag = audit_flag
        self.store = store if store is not None else MemoryAttemptStore()
        self._clock = clock
        if features is not None:
            if lockout_flag not in features:
                features.define(lockout_flag, default=False, description="Lock out repeated failed sign-ins (LoginGuard)")
            if audit_flag not in features:
                features.define(audit_flag, default=False, description="Record sign-ins in the audit log (LoginGuard)")

    # -- switches ----------------------------------------------------------

    @property
    def lockout_enabled(self) -> bool:
        return self.features is None or bool(self.features.enabled(self.lockout_flag))

    @property
    def audit_enabled(self) -> bool:
        return self.audit is not None and (self.features is None or bool(self.features.enabled(self.audit_flag)))

    # -- keys --------------------------------------------------------------

    def _keys(self, req: Any, username: Any) -> list[tuple[str, str, Optional[int]]]:
        """``(scope name, store key, limit)`` for each count that applies."""
        name, ip = _clean_name(username), _client_ip(req)
        keys: list[tuple[str, str, Optional[int]]] = [
            ("user_ip", f"user_ip|{name}|{ip}", self.max_failures),
            ("ip", f"ip|{ip}", self.max_failures_per_ip),
            ("user", f"user|{name}", self.max_failures_per_user),
        ]
        return [item for item in keys if item[2] is not None]

    # -- the three calls your login route makes ----------------------------

    def retry_after(self, req: Any, username: Any) -> float:
        """Seconds until this sign-in may be tried again, or ``0.0`` when it isn't locked."""
        if not self.lockout_enabled:
            return 0.0
        now = self._clock()
        until = max((self.store.locked_until(key, now) for _s, key, _l in self._keys(req, username)), default=0.0)
        return max(0.0, until - now)

    def check(self, req: Any, username: Any) -> None:
        """Raise ``HTTPError(429)`` with ``Retry-After`` when this sign-in is locked. Call it before checking the password."""
        wait = self.retry_after(req, username)
        if wait > 0:
            raise HTTPError(
                429,
                "Too many failed sign-in attempts. Try again later.",
                headers={"Retry-After": str(max(1, math.ceil(wait)))},
            )

    def failure(self, req: Any, username: Any, *, reason: str = "bad_credentials") -> int:
        """Record a failed sign-in. Returns the failures so far for this username and address."""
        now = self._clock()
        count = 0
        locked: list[tuple[str, float]] = []
        if self.lockout_enabled:
            for scope_name, key, limit in self._keys(req, username):
                hits = self.store.hit(key, self.window, now)
                if scope_name == "user_ip":
                    count = hits
                if limit is not None and hits >= limit:
                    self.store.lock(key, now + self.lockout)
                    locked.append((scope_name, now + self.lockout))
        if self.audit_enabled:
            self._record("auth.login.failure", username, "failure", req, {"reason": str(reason)[:64], "failures": count})
            for scope_name, until in locked:
                self._record("auth.lockout", username, "denied", req, {"scope": scope_name, "seconds": int(until - now)})
        return count

    def success(self, req: Any, username: Any) -> None:
        """Record a good sign-in and clear this username's counts (the address-wide count stays, so spraying still adds up)."""
        if self.lockout_enabled:
            for scope_name, key, _limit in self._keys(req, username):
                if scope_name != "ip":
                    self.store.reset(key)
        if self.audit_enabled:
            self._record("auth.login.success", username, "success", req, {})

    # -- audit -------------------------------------------------------------

    def _record(self, action: str, username: Any, outcome: str, req: Any, details: dict[str, Any]) -> None:
        try:
            self.audit.record_nowait(action, actor=_CONTROL.sub("", str(username or ""))[:128] or "unknown", outcome=outcome, details=details, request=req)
        except Exception:  # an audit problem must never change a sign-in answer
            log.warning("login audit failed", exc_info=True)
