"""Signature checks with replay protection for incoming webhooks.

``verify_webhook(secret, scheme=...)`` builds a dependency that reads the raw body, checks its
signature in constant time, refuses timestamps outside ``tolerance`` seconds and refuses a
delivery it has already seen, then returns the body::

    from cheema import Depends
    from cheema.webhooks import verify_webhook

    stripe = verify_webhook(os.environ["STRIPE_WEBHOOK_SECRET"], scheme="stripe")

    @app.post("/hooks/stripe")
    async def stripe_hook(body: bytes = Depends(stripe)):
        event = json.loads(body)

Schemes: ``"stripe"``, ``"github"``, ``"slack"``, ``"standard"`` (Standard Webhooks, as sent by
Svix, Resend, Clerk and others) and ``"hmac-sha256"`` for your own senders. Pass a list of
secrets while you rotate one. The dependency is marked with ``auth_check``, so
``SecurityPolicy(deny_by_default=True)`` counts it as the route's auth. Standard library only.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import inspect
import math
import time
from collections import OrderedDict
from typing import Any, Iterable, Optional, Union

from .errors import HTTPError
from .logs import log_event
from .production import auth_check
from .request import Request

__all__ = ["verify_webhook", "sign_webhook", "WEBHOOK_SCHEMES"]

WEBHOOK_SCHEMES = ("hmac-sha256", "stripe", "github", "slack", "standard")


class _Seen:
    """Delivery ids and signatures seen in the last ``ttl`` seconds, in memory and in any cache backend."""

    def __init__(self, ttl: float, max_items: int, cache: Any):
        self.ttl = ttl
        self.max_items = max_items
        self.cache = cache
        self._items: OrderedDict[str, float] = OrderedDict()
        add = getattr(cache, "add", None)
        try:
            takes_ttl = add is not None and "ttl" in inspect.signature(add).parameters
        except (TypeError, ValueError):
            takes_ttl = False
        self._add = add if takes_ttl else None

    @staticmethod
    def _cache_key(key: str) -> str:
        return "cheema.webhook:" + hashlib.sha256(key.encode()).hexdigest()

    async def check_and_add(self, key: str, ttl: float) -> bool:
        """``True`` when ``key`` is new (and is now recorded, for ``ttl`` seconds)."""
        now = time.monotonic()
        while self._items and next(iter(self._items.values())) <= now:
            self._items.popitem(last=False)
        if self._items.get(key, now) > now:
            return False
        # Recorded here before the cache is asked, so copies that arrive together can't all pass.
        self._items[key] = now + ttl
        self._items.move_to_end(key)
        while len(self._items) > self.max_items:
            self._items.popitem(last=False)
        if self.cache is None:
            return True
        cache_key = self._cache_key(key)
        try:
            if self._add is not None:
                return bool(await self._add(cache_key, 1, ttl=ttl))
            if await self.cache.get(cache_key) is not None:
                return False
            await self.cache.set(cache_key, 1, ttl=ttl)
            return True
        except BaseException:
            self._items.pop(key, None)  # not handled, so the sender may try again
            raise

    async def check_and_add_all(self, keys: list[str], ttl: float) -> bool:
        """``True`` when every one of ``keys`` is new."""
        for i, key in enumerate(keys):
            try:
                if not await self.check_and_add(key, ttl):
                    return False
            except BaseException:
                for earlier in keys[:i]:
                    self._items.pop(earlier, None)
                    with contextlib.suppress(Exception):
                        await self.cache.delete(self._cache_key(earlier))
                raise
        return True


def _secrets(secret: Union[str, bytes, Iterable[Union[str, bytes]]], scheme: str) -> list[bytes]:
    items = [secret] if isinstance(secret, (str, bytes)) else list(secret)
    if not items or any(not s for s in items):
        raise ValueError("verify_webhook() needs a non-empty secret")
    out = []
    for s in items:
        raw = s.encode() if isinstance(s, str) else bytes(s)
        if scheme == "standard":
            text = raw.decode()
            if text.startswith("whsec_"):
                text = text[len("whsec_"):]
            try:
                raw = base64.b64decode(text, validate=True)
            except ValueError:
                raise ValueError("a Standard Webhooks secret is base64, usually starting with whsec_") from None
            if not raw:
                raise ValueError("verify_webhook() needs a non-empty secret")
        out.append(raw)
    return out


def _hex(key: bytes, msg: bytes) -> str:
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def _any_match(candidates: Iterable[str], expected: Iterable[str]) -> bool:
    found = False
    for given in candidates:
        for want in expected:
            if hmac.compare_digest(given.encode(), want.encode()):
                found = True  # keep going: constant work whichever one matches
    return found


def _fail(status: int, message: str, scheme: str, reason: str, req: Request) -> HTTPError:
    log_event("webhook.rejected", level=30, scheme=scheme, reason=reason, path=req.scope.get("path"))
    return HTTPError(status, message)


def verify_webhook(
    secret: Union[str, bytes, Iterable[Union[str, bytes]]],
    *,
    scheme: str = "hmac-sha256",
    tolerance: float = 300.0,
    header: Optional[str] = None,
    timestamp_header: Optional[str] = None,
    id_header: Optional[str] = None,
    replay_cache: Any = None,
    max_seen: int = 100_000,
):
    """A dependency that returns the request body once its webhook signature checks out.

    Missing headers get a 400, a bad signature or a timestamp more than ``tolerance`` seconds
    away a 401, and a delivery seen in the last ``tolerance`` seconds a 409. Deliveries are told
    apart by what the signature covers: ``webhook-id`` for Standard Webhooks, else the signature.
    An id that isn't signed (``X-GitHub-Delivery``, ``id_header``) is checked as well, so the same
    id, or the same signed body under another id, is a repeat. Only with ``id_header`` and
    ``timestamp_header=""`` does the id alone count, as two genuine deliveries may have the same
    body: whoever has seen one can then send it again under a new id. The record of seen deliveries is
    kept in memory per process; pass ``replay_cache=`` a cache backend that the workers share,
    such as one on Redis, to share it (``app.cache`` is in memory too unless you gave the app
    another). If the backend has ``add(key, value, ttl=...)``, storing only a new key and returning
    whether it did, that is used, so that two workers can't both take one delivery.

    For ``"hmac-sha256"``, ``header`` (default ``X-Signature``) holds the hex HMAC-SHA256 of the
    body, optionally as ``sha256=<hex>``; with ``timestamp_header`` (default ``X-Timestamp``,
    Unix seconds) the signed text is ``"<timestamp>.<body>"`` and old timestamps are refused.
    Set ``timestamp_header=""`` for senders that sign the body alone. ``sign_webhook()`` makes
    matching headers for your own senders and tests.
    """
    if scheme not in WEBHOOK_SCHEMES:
        raise ValueError(f"scheme must be one of {', '.join(WEBHOOK_SCHEMES)}")
    keys = _secrets(secret, scheme)
    seen = _Seen(max(1.0, float(tolerance)), max_seen, replay_cache)
    if scheme == "hmac-sha256":
        sig_header = (header or "x-signature").lower()
        ts_header = (timestamp_header if timestamp_header is not None else "x-timestamp").lower()
        delivery_header = (id_header or "").lower()

    def check_time(req: Request, value: str) -> float:
        """How long the record of a delivery with this timestamp must be kept."""
        try:
            if len(value) > 20:
                raise ValueError
            ts = int(value)
        except ValueError:
            raise _fail(400, "Invalid webhook timestamp", scheme, "bad_timestamp", req) from None
        ahead = ts - time.time()
        if abs(ahead) > tolerance:
            raise _fail(401, "Webhook timestamp is too old or in the future", scheme, "stale", req)
        # From a clock ahead of ours, it stays valid for longer.
        return max(seen.ttl, float(math.ceil(ahead + tolerance + 1)) if ahead > 0 else 0.0)

    async def webhook(req: Request) -> bytes:
        receive = req.scope.get("cheema.receive")
        body = await req.body(receive) if receive is not None else (req._body or b"")
        h = req.headers
        delivery: Optional[str] = None  # an id other than the signature
        keep = seen.ttl
        if scheme == "stripe":
            raw = h.get("stripe-signature")
            if not raw:
                raise _fail(400, "Missing Stripe-Signature header", scheme, "missing", req)
            parts = [p.split("=", 1) for p in raw.split(",") if "=" in p]
            ts = next((v for k, v in parts if k.strip() == "t"), None)
            given = [v for k, v in parts if k.strip() == "v1"]
            if ts is None or not given:
                raise _fail(400, "Malformed Stripe-Signature header", scheme, "malformed", req)
            keep = check_time(req, ts)
            expected = [_hex(k, ts.encode() + b"." + body) for k in keys]
        elif scheme == "github":
            raw = h.get("x-hub-signature-256", "")
            if not raw.startswith("sha256="):
                raise _fail(400, "Missing X-Hub-Signature-256 header", scheme, "missing", req)
            given = [raw[len("sha256="):]]
            expected = [_hex(k, body) for k in keys]
            delivery = h.get("x-github-delivery")
        elif scheme == "slack":
            raw = h.get("x-slack-signature", "")
            ts = h.get("x-slack-request-timestamp")
            if not raw.startswith("v0=") or not ts:
                raise _fail(400, "Missing Slack signature headers", scheme, "missing", req)
            keep = check_time(req, ts)
            given = [raw[3:]]
            expected = [_hex(k, b"v0:" + ts.encode() + b":" + body) for k in keys]
        elif scheme == "standard":
            msg_id, ts, raw = h.get("webhook-id"), h.get("webhook-timestamp"), h.get("webhook-signature")
            if not (msg_id and ts and raw):
                raise _fail(400, "Missing webhook-id, webhook-timestamp or webhook-signature header", scheme, "missing", req)
            keep = check_time(req, ts)
            given = [item.split(",", 1)[1] for item in raw.split() if item.startswith("v1,")]
            signed = f"{msg_id}.{ts}.".encode() + body
            expected = [base64.b64encode(hmac.new(k, signed, hashlib.sha256).digest()).decode() for k in keys]
            delivery = msg_id
        else:
            raw = h.get(sig_header, "")
            if not raw:
                raise _fail(400, f"Missing {sig_header} header", scheme, "missing", req)
            given = [raw[len("sha256="):] if raw.startswith("sha256=") else raw]
            signed = body
            if ts_header:
                ts = h.get(ts_header)
                if not ts:
                    raise _fail(400, f"Missing {ts_header} header", scheme, "missing", req)
                keep = check_time(req, ts)
                signed = ts.encode() + b"." + body
            expected = [_hex(k, signed) for k in keys]
            delivery = h.get(delivery_header) if delivery_header else None
        if not _any_match([g.strip().lower() if scheme != "standard" else g.strip() for g in given], expected):
            raise _fail(401, "Invalid webhook signature", scheme, "bad_signature", req)
        # The first expected signature stands for what was signed, however the header spelled it.
        # ``webhook-id`` is signed itself, and a sender's retry has a new signature but the same id.
        # Nor does a repeated body mean a repeated delivery where the sender's id tells them apart
        # and no time is signed (two pings, say); GitHub's bodies hold ids and times of their own.
        by_id = scheme == "standard" or (scheme == "hmac-sha256" and delivery and not ts_header)
        ids = [delivery] if by_id else [delivery, f"signature:{expected[0]}"]
        if not await seen.check_and_add_all([f"{scheme}:{one}" for one in ids if one], keep):
            raise _fail(409, "Webhook delivery already received", scheme, "replay", req)
        return body

    webhook.__name__ = f"verify_webhook_{scheme.replace('-', '_')}"
    return auth_check(webhook)


def sign_webhook(
    secret: Union[str, bytes],
    body: bytes,
    *,
    scheme: str = "hmac-sha256",
    timestamp: Optional[int] = None,
    delivery_id: str = "msg_1",
    header: str = "x-signature",
    timestamp_header: str = "x-timestamp",
) -> dict[str, str]:
    """Headers that ``verify_webhook(secret, scheme=...)`` accepts for ``body``, for your own senders and tests."""
    key = _secrets(secret, scheme)[0]
    ts = str(int(time.time()) if timestamp is None else timestamp)
    if scheme == "stripe":
        return {"stripe-signature": f"t={ts},v1={_hex(key, ts.encode() + b'.' + body)}"}
    if scheme == "github":
        return {"x-hub-signature-256": "sha256=" + _hex(key, body), "x-github-delivery": delivery_id}
    if scheme == "slack":
        return {"x-slack-signature": "v0=" + _hex(key, b"v0:" + ts.encode() + b":" + body), "x-slack-request-timestamp": ts}
    if scheme == "standard":
        sig = base64.b64encode(hmac.new(key, f"{delivery_id}.{ts}.".encode() + body, hashlib.sha256).digest()).decode()
        return {"webhook-id": delivery_id, "webhook-timestamp": ts, "webhook-signature": f"v1,{sig}"}
    if scheme == "hmac-sha256":
        if timestamp_header:
            return {header: _hex(key, ts.encode() + b"." + body), timestamp_header: ts}
        return {header: _hex(key, body)}
    raise ValueError(f"scheme must be one of {', '.join(WEBHOOK_SCHEMES)}")
