from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
from collections.abc import Iterable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Optional
from urllib.request import urlopen

from .deps import Form
from .errors import HTTPError
from .request import Request, note_csrf_read

MAX_AUTH_HEADER_BYTES = 8192

_logger = logging.getLogger("cheema.security")
# Key set downloads run in their own two threads, so a slow identity provider can't use up the
# threads other requests need. Each request waiting for one holds one of the app's request slots,
# and anyone can send a made-up ``kid``: so only a few wait, across all key sets, and the rest go
# on with the keys there are. While there are none at all nobody can sign in, so more may wait.
_JWKS_MAX_WAITERS = 8
_JWKS_MAX_WAIT_SECONDS = 5.0
_JWKS_MAX_FIRST_WAITERS = 100
_JWKS_MAX_FIRST_WAIT_SECONDS = 10.0
# Keys that expired are used while the provider can't be reached, for this long.
_JWKS_MAX_STALE_SECONDS = 86_400.0
_JWKS_FIRST_RETRY_SECONDS = 1.0
_jwks_refresh_lock = threading.Lock()  # never held while downloading
_jwks_pending: dict[tuple[int, str], Future] = {}
_jwks_pool: Optional[tuple[int, ThreadPoolExecutor]] = None  # (process id, pool): threads don't survive a fork
_jwks_waiting = 0
_jwks_first_waiting = 0

try:
    import jwt as _pyjwt
except Exception:  # pragma: no cover - optional dependency
    _pyjwt = None

def _mark_security(dep, *, scheme_name: str, scheme: dict[str, Any], scopes: Optional[list[str]] = None):
    dep.__cheema_security_requirement__ = {scheme_name: list(scopes or [])}
    dep.__cheema_security_scheme__ = (scheme_name, scheme)
    return dep

def _note_hmac_secret(dep, secret: Optional[str], algorithms: Optional[list[str]], label: str):
    """Record whether an HMAC signing secret is weak, for production mode's startup check."""
    if secret and any(str(a).upper().startswith("HS") for a in (algorithms or ["HS256"])):
        from .production import _note_secret

        _note_secret(dep, secret, f"{label} secret")
    return dep

def _same_secret(dep, verify):
    """Let the startup check see on ``dep`` what it would see on the ``jwt_auth`` inside it."""
    from .production import _SECRET_ATTR

    setattr(dep, _SECRET_ATTR, getattr(verify, _SECRET_ATTR, None))
    return dep

def _extract_bearer_token(req: Request, *, auto_error: bool) -> Optional[str]:
    header = req.headers.get("authorization", "")
    if len(header.encode("utf-8", "ignore")) > MAX_AUTH_HEADER_BYTES:
        raise HTTPError(401, "Authorization header too large")
    if not header:
        if auto_error:
            raise HTTPError(401, "Missing Authorization header")
        return None
    parts = header.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise HTTPError(401, "Invalid Authorization header")
    return parts[1].strip()

# Headers that carry an API key. A reply to a request that sends one may be that caller's own,
# so the response caches leave it alone, as they do for ``Authorization`` and ``Cookie``.
_API_KEY_HEADERS: set[str] = {"x-api-key"}

def api_key_headers() -> frozenset[str]:
    """``x-api-key`` and every header name given to :func:`api_key_auth`, in lower case."""
    return frozenset(_API_KEY_HEADERS)

def api_key_auth(header_name: str = "x-api-key", *, scheme_name: str = "ApiKeyAuth", auto_error: bool = True):
    header_key = header_name.lower()
    _API_KEY_HEADERS.add(header_key)
    async def _dep(req: Request):
        val = req.headers.get(header_key)
        if not val:
            if auto_error:
                raise HTTPError(401, "Missing API key", {"header": header_name})
            return None
        return val
    return _mark_security(
        _dep,
        scheme_name=scheme_name,
        scheme={"type": "apiKey", "in": "header", "name": header_name},
    )

@dataclass(frozen=True, slots=True)
class HTTPBasicCredentials:
    username: str
    password: str

def basic_auth(*, realm: Optional[str] = None, scheme_name: str = "BasicAuth", auto_error: bool = True):
    """The username and password of an ``Authorization: Basic`` header.

    It only reads them: check them yourself, comparing with ``secrets.compare_digest``.
    """
    challenge = "Basic" if realm is None else f'Basic realm="{realm}"'

    async def _dep(req: Request):
        header = req.headers.get("authorization", "")
        scheme, _, value = header.partition(" ")
        if scheme.lower() == "basic" and value and len(header) <= MAX_AUTH_HEADER_BYTES:
            try:
                username, colon, password = base64.b64decode(value.strip(), validate=True).decode("utf-8").partition(":")
            except ValueError:
                colon = ""
            if colon:
                return HTTPBasicCredentials(username, password)
        if auto_error:
            raise HTTPError(401, "Missing or invalid Basic credentials", headers={"WWW-Authenticate": challenge})
        return None
    return _mark_security(_dep, scheme_name=scheme_name, scheme={"type": "http", "scheme": "basic"})

def api_key_query(name: str = "api_key", *, scheme_name: str = "ApiKeyQuery", auto_error: bool = True):
    """An API key from the query string. Headers are safer: URLs end up in logs."""
    async def _dep(req: Request):
        values = req.query_params_multi.get(name)
        if values and values[0]:
            return values[0]
        if auto_error:
            raise HTTPError(401, "Missing API key", {"query": name})
        return None
    return _mark_security(_dep, scheme_name=scheme_name, scheme={"type": "apiKey", "in": "query", "name": name})

def api_key_cookie(name: str = "api_key", *, scheme_name: str = "ApiKeyCookie", auto_error: bool = True):
    """An API key from a cookie. Protect routes that change things against CSRF as well."""
    async def _dep(req: Request):
        value = req.cookies.get(name)
        if value:
            return value
        if auto_error:
            raise HTTPError(401, "Missing API key", {"cookie": name})
        return None
    return _mark_security(_dep, scheme_name=scheme_name, scheme={"type": "apiKey", "in": "cookie", "name": name})

class OAuth2PasswordRequestForm:
    """The form an OAuth2 password login posts: ``form: OAuth2PasswordRequestForm = Depends()``."""

    def __init__(
        self,
        username: str = Form(),
        password: str = Form(),
        grant_type: Optional[str] = Form(default=None, pattern="^password$"),
        scope: str = Form(default=""),
        client_id: Optional[str] = Form(default=None),
        client_secret: Optional[str] = Form(default=None),
    ):
        self.username = username
        self.password = password
        self.grant_type = grant_type
        self.scopes = scope.split()
        self.client_id = client_id
        self.client_secret = client_secret

def bearer_auth(*, scheme_name: str = "BearerAuth", bearer_format: Optional[str] = None, auto_error: bool = True):
    async def _dep(req: Request):
        return _extract_bearer_token(req, auto_error=auto_error)
    scheme = {"type": "http", "scheme": "bearer"}
    if bearer_format:
        scheme["bearerFormat"] = bearer_format
    return _mark_security(_dep, scheme_name=scheme_name, scheme=scheme)

_URLSAFE_TO_STANDARD = bytes.maketrans(b"-_", b"+/")

def _b64url_decode(value: str) -> bytes:
    pad = "=" * (-len(value) % 4)
    raw = (value + pad).encode("ascii", "strict")
    # Translate here: b64decode(altchars=..., validate=True) is deprecated for input with "+" or "/".
    return base64.b64decode(raw.translate(_URLSAFE_TO_STANDARD), validate=True)

def _claim_int(payload: dict[str, Any], name: str) -> Optional[int]:
    value = payload.get(name)
    if value is None:
        return None
    if isinstance(value, bool):
        raise HTTPError(401, f"Invalid JWT {name} claim")
    try:
        return int(value)
    except Exception as exc:
        raise HTTPError(401, f"Invalid JWT {name} claim") from exc

def _decode_jwt_hs256(token: str, *, secret: str, issuer: Optional[str], audience: Optional[str], leeway: int, require_exp: bool = True) -> dict[str, Any]:
    parts = token.split(".")
    if len(parts) != 3:
        raise HTTPError(401, "Invalid JWT format")
    head_b64, payload_b64, sig_b64 = parts
    try:
        header = json.loads(_b64url_decode(head_b64).decode("utf-8"))
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except Exception:
        raise HTTPError(401, "Invalid JWT payload")
    if header.get("alg") != "HS256":
        raise HTTPError(401, "Unsupported JWT algorithm")
    if "crit" in header:  # names extensions that must be understood, and none are
        raise HTTPError(401, "Unsupported JWT header")
    signing_input = f"{head_b64}.{payload_b64}".encode("ascii")
    expected = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    given = _b64url_decode(sig_b64)
    if not hmac.compare_digest(expected, given):
        raise HTTPError(401, "Invalid JWT signature")

    _validate_registered_claims(payload, issuer=issuer, audience=audience, leeway=leeway, require_exp=require_exp)
    return payload

def _validate_registered_claims(payload: dict[str, Any], *, issuer: Optional[str], audience: Optional[str], leeway: int, require_exp: bool = True):
    now = int(time.time())
    exp = _claim_int(payload, "exp")
    if exp is None and require_exp:
        # A token with no expiry stays valid forever once it leaks.
        raise HTTPError(401, "JWT has no exp claim")
    if exp is not None and exp < now - int(leeway):
        raise HTTPError(401, "JWT expired")
    nbf = _claim_int(payload, "nbf")
    if nbf is not None and nbf > now + int(leeway):
        raise HTTPError(401, "JWT not active yet")
    iat = _claim_int(payload, "iat")
    if iat is not None and iat > now + int(leeway):
        raise HTTPError(401, "JWT issued-at is in the future")
    if issuer is not None and payload.get("iss") != issuer:
        raise HTTPError(401, "Invalid JWT issuer")
    if audience is not None:
        aud = payload.get("aud")
        if isinstance(aud, list):
            if any(not isinstance(item, str) for item in aud):
                raise HTTPError(401, "Invalid JWT audience")
            if audience not in aud:
                raise HTTPError(401, "Invalid JWT audience")
        elif isinstance(aud, str):
            if aud != audience:
                raise HTTPError(401, "Invalid JWT audience")
        else:
            raise HTTPError(401, "Invalid JWT audience")

_PEM_PUBLIC = re.compile(r"BEGIN [A-Z0-9 ]*(PUBLIC KEY|CERTIFICATE)")
_SSH_LINE = re.compile(r"(?:^|\s)(?:ssh-rsa|ssh-ed25519|ecdsa-sha2-[a-z0-9-]+)\s+AAAA")
_SSH_BLOBS = ("AAAAB3NzaC1", "AAAAC3NzaC1", "AAAAE2VjZHNh")

def _is_der_public_key(data: bytes) -> bool:
    if data[:1] != b"0":  # every DER key and certificate is a SEQUENCE
        return False
    try:
        from cryptography.hazmat.primitives.serialization import load_der_public_key
        from cryptography.x509 import load_der_x509_certificate
    except ImportError:  # pragma: no cover - without cryptography there are no public keys
        return False
    for load in (load_der_public_key, load_der_x509_certificate):
        try:
            load(data)
            return True
        except Exception:
            continue
    return False

def _is_public_key(value: Any, depth: int = 0) -> bool:
    """Whether a configured key is a public one: anyone may have it, so it can't be an HMAC secret.

    A safety net for the usual mistakes, not a proof: it knows PEM, certificates, SSH, a JWK
    or key set as JSON, DER (raw, base64 or hex) and base64 of any of those. A secret that
    holds a private key isn't public.
    """
    if isinstance(value, bytes):
        if _is_der_public_key(value) or _is_der_public_key(value.rstrip()):
            return True
        value = value.decode("utf-16" if value[:2] in (b"\xff\xfe", b"\xfe\xff") else "latin-1", "replace")
        value = value.removeprefix("\xef\xbb\xbf")  # a UTF-8 byte order mark, read as latin-1
    if not isinstance(value, str) or depth > 2:
        return False
    text = value.strip().lstrip("\ufeff").strip().strip("\"'").strip()
    if "PRIVATE KEY" in text:
        return False
    if _PEM_PUBLIC.search(text) or _SSH_LINE.search(text) or text.startswith(_SSH_BLOBS):
        return True
    if text.startswith(("{", "[")):
        try:
            return _json_holds_public_key(json.loads(text), depth)
        except (ValueError, RecursionError):
            return False
    # What is left of a key once its BEGIN/END lines, line breaks or literal "\n" are gone.
    compact = re.sub(r"-----[^-]*-----|\\[rn]|\s", "", text)
    if len(compact) < 40 or not re.fullmatch(r"[A-Za-z0-9+/_-]+={0,2}", compact):
        return False
    if re.fullmatch(r"30(?:[0-9a-fA-F]{2})+", compact) and _is_der_public_key(bytes.fromhex(compact)):
        return True
    try:
        raw = base64.b64decode(compact.translate(str.maketrans("-_", "+/")).rstrip("=") + "=" * (-len(compact.rstrip("=")) % 4))
    except ValueError:
        return False
    if _is_der_public_key(raw):
        return True
    try:
        return _is_public_key(raw.decode("utf-8"), depth + 1)
    except UnicodeDecodeError:
        return False

def _json_holds_public_key(data: Any, depth: int) -> bool:
    if isinstance(data, list):
        return any(_json_holds_public_key(item, depth + 1) for item in data) if depth < 3 else False
    if isinstance(data, str):
        return len(data) >= 40 and _is_public_key(data, depth + 1)
    if not isinstance(data, dict) or depth >= 3:
        return False
    if not data.get("d") and (("n" in data and "e" in data) or ("crv" in data and "x" in data)):
        return True
    return any(_json_holds_public_key(item, depth + 1) for item in data.values())

_EC_ALGORITHMS = {"secp256r1": "ES256", "secp384r1": "ES384", "secp521r1": "ES512", "secp256k1": "ES256K"}
# JWK key type -> the PyJWT class that reads it. "oct" is left out on purpose: a key set is
# public, so a shared secret in one would let anybody sign tokens.
_JWK_CLASSES = {"RSA": "RSAAlgorithm", "EC": "ECAlgorithm", "OKP": "OKPAlgorithm"}

def _algorithms_for_key(key: Any) -> list[str]:
    """The signature algorithms a public key can verify, for when none were named."""
    if _pyjwt is None:
        return []
    try:
        from cryptography.hazmat.primitives.asymmetric import ec, ed448, ed25519, rsa
    except ImportError:  # pragma: no cover - PyJWT without cryptography does HMAC only
        return []
    if isinstance(key, rsa.RSAPublicKey):
        names = ["RS256", "RS384", "RS512", "PS256", "PS384", "PS512"]
    elif isinstance(key, ec.EllipticCurvePublicKey):
        names = [_EC_ALGORITHMS.get(key.curve.name, "")]
    elif isinstance(key, ed25519.Ed25519PublicKey):
        names = ["EdDSA", "Ed25519"]
    elif isinstance(key, ed448.Ed448PublicKey):
        names = ["EdDSA", "Ed448"]
    else:
        return []
    known = _pyjwt.algorithms.get_default_algorithms()
    return [name for name in names if name in known]

def _algorithms_for_public_key(public_key: Any) -> list[str]:
    """As :func:`_algorithms_for_key`, for a key given as PEM or SSH text, or a key object."""
    if not isinstance(public_key, (str, bytes)):
        return _algorithms_for_key(public_key)
    try:
        from cryptography.hazmat.primitives.serialization import (
            load_pem_public_key,
            load_ssh_public_key,
        )

        data = public_key.encode("utf-8") if isinstance(public_key, str) else public_key
        start = data.find(b"-----BEGIN")  # comment lines may come before it
        key = load_pem_public_key(data[start:].strip()) if start >= 0 else load_ssh_public_key(data.strip())
    except Exception:
        return []
    return _algorithms_for_key(key)

def _plan_keys(secret: Optional[str], public_key: Optional[str], jwks_url: Optional[str], algorithms: Optional[list[str]], label: str) -> tuple[Optional[str], Optional[str], Optional[list[str]]]:
    """Sort out the configured keys once, as ``(secret, public_key, allowed algorithms)``.

    ``allowed`` is ``None`` for a key set with no algorithms named: whatever the key named by
    the token's ``kid`` is for. A public or empty key never verifies an HS* token.
    """
    named = list(algorithms) if algorithms else None
    secret = None if secret in ("", b"") else secret
    public_key = None if public_key in ("", b"") else public_key
    if jwks_url:
        return secret, public_key, named
    if _is_public_key(secret):
        _logger.warning("%s: secret looks like a public key, so it only verifies signatures made with the private key; pass it as public_key=", label)
        secret, public_key = None, secret
    is_public = _is_public_key(public_key) or (public_key is not None and not isinstance(public_key, (str, bytes)))
    if named:
        allowed = named
    elif secret is None and is_public:
        allowed = _algorithms_for_public_key(public_key)
        if not allowed:
            _logger.warning("%s: public_key isn't a PEM or SSH public key, so every token will be refused", label)
    else:
        allowed = ["HS256"]
    if secret is None and is_public:
        allowed = [name for name in allowed if not str(name).upper().startswith("HS")]
    return secret, public_key, allowed

class _KeysStale(Exception):
    """The key set must be downloaded before the token can be checked, or checked well.

    ``none`` says that there are no keys at all, ``usable`` that the old ones will do if the
    download takes too long or fails.
    """

    def __init__(self, *, none: bool = False, usable: bool = False):
        self.none = none
        self.usable = usable

def _jwks_executor() -> ThreadPoolExecutor:
    global _jwks_pool
    if _jwks_pool is None or _jwks_pool[0] != os.getpid():
        _jwks_pool = (os.getpid(), ThreadPoolExecutor(max_workers=2, thread_name_prefix="cheema-jwks"))
    return _jwks_pool[1]

@dataclass
class JWKSCache:
    ttl_seconds: int = 300
    fetcher: Optional[Callable[[str], dict[str, Any]]] = None
    _cache_by_url: dict[str, tuple[float, dict[str, Any]]] = None  # type: ignore[assignment]
    min_refresh_seconds: float = 30.0

    def __post_init__(self):
        if self._cache_by_url is None:
            self._cache_by_url = {}

    def _failing(self) -> set[str]:
        """The URLs whose last download failed. Made on first use, as below."""
        return self.__dict__.setdefault("_refresh_failing", set())

    def _tried(self) -> dict[str, float]:
        """time.monotonic() of the last download per URL. Made on first use, for subclasses
        with their own ``__init__``."""
        return self.__dict__.setdefault("_refresh_tried", {})

    def get(self, url: str) -> dict[str, Any]:
        """The key set, downloaded when there is none or it is older than ``ttl_seconds``.

        When the download fails, or another call is already at it, the old keys are used for up
        to a day longer.
        """
        found = self._cached(url)
        if found is not None:
            data, age = found
            return data if age < self.ttl_seconds else self.refresh(url)
        now = time.time()
        data = self._fetch(url)
        self._cache_by_url[url] = (now, data)
        self._tried()[url] = time.monotonic()
        self._failing().discard(url)
        return data

    def _cached(self, url: str) -> Optional[tuple[dict[str, Any], float]]:
        """The keys there are and their age in seconds, unless they are too old to be used at all."""
        cached = self._cache_by_url.get(url)
        if not cached:
            return None
        age = max(0.0, time.time() - cached[0])
        return (cached[1], age) if age < self.ttl_seconds + _JWKS_MAX_STALE_SECONDS else None

    def _ready(self, url: str, waited: bool) -> dict[str, Any]:
        """The keys for a request, which must not download them itself: raises ``_KeysStale`` to wait."""
        found = self._cached(url)
        if found is None:
            raise _KeysStale(none=True)
        data, age = found
        if age >= self.ttl_seconds:
            pending = self._pending_refresh(url)
            # After a quiet time a key may be long gone at the provider: give the download a moment.
            if pending is not None and not waited and age >= 2 * self.ttl_seconds and url not in self._failing():
                raise _KeysStale(usable=True)
        return data

    def refresh(self, url: str) -> dict[str, Any]:
        """The key set again, for a ``kid`` the cached one lacks (the provider rotated its keys).

        This cache downloads at most once per ``min_refresh_seconds``, however many made-up
        ``kid`` values arrive (once a second while it has no keys at all). A download that fails or
        holds no usable key keeps the cached keys.
        """
        with _jwks_refresh_lock:
            due = self._refresh_due(url)
            if due:
                self._tried()[url] = time.monotonic()
        if due:
            try:
                data = self._fetch(url)
                if self._cached(url) is None or any(isinstance(k, Mapping) and k.get("kty") in _JWK_CLASSES for k in _jwks_entries(data)):
                    self._cache_by_url[url] = (time.time(), data)
                self._failing().discard(url)
            except Exception as exc:
                self._failing().add(url)
                _logger.warning("could not refresh the JWT key set: %s", type(exc).__name__)
            finally:
                self._tried()[url] = time.monotonic()
        current = self._cache_by_url.get(url)
        return current[1] if current else {}

    def _refresh_due(self, url: str) -> bool:
        last = self._tried().get(url)
        if last is None:
            return True
        pause = self.min_refresh_seconds if self._cached(url) else min(_JWKS_FIRST_RETRY_SECONDS, self.min_refresh_seconds)
        return time.monotonic() - last >= pause

    def _pending_refresh(self, url: str) -> Optional[Future]:
        """The refresh of ``url`` under way, started now if one is due."""
        key = (id(self), url)
        with _jwks_refresh_lock:
            future = _jwks_pending.get(key)
            if future is not None or not self._refresh_due(url):
                return future
            future = _jwks_pending[key] = _jwks_executor().submit(self.refresh, url)
        future.add_done_callback(lambda _: _jwks_pending.pop(key, None))
        return future

    def _fetch(self, url: str) -> dict[str, Any]:
        if self.fetcher is not None:
            return self.fetcher(url)
        if not url.lower().startswith(("https://", "http://")):
            raise ValueError("jwks_url must be an http(s) URL")
        with urlopen(url, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

def _jwks_entries(jwks: Any) -> list[Any]:
    entries = jwks.get("keys") if isinstance(jwks, Mapping) else None
    if not isinstance(entries, Iterable) or isinstance(entries, (str, bytes, Mapping)):
        return []
    return list(entries)

def _jwks_key(jwks: Any, kid: str, alg: Any, algorithms: Optional[list[str]]) -> Optional[tuple[Any, list[str]]]:
    """The key named ``kid`` and the algorithms allowed with it, or ``None`` if there is none.

    A set may hold several keys under one ``kid`` (one per key type), so a signing key that
    fits the token's ``alg`` wins. One that doesn't fit is still returned, to be refused.
    """
    matches = [k for k in _jwks_entries(jwks) if isinstance(k, Mapping) and k.get("kid") == kid and k.get("kty") in _JWK_CLASSES]
    if algorithms is None:
        matches = [k for k in matches if k.get("use") != "enc"]
    fallback = None
    for entry in sorted(matches, key=lambda k: k.get("use") == "enc"):
        try:
            key = getattr(_pyjwt.algorithms, _JWK_CLASSES[entry["kty"]]).from_jwk(json.dumps(dict(entry)))
        except Exception:
            continue
        allowed = algorithms
        if allowed is None:
            allowed = _algorithms_for_key(key)
            # "Ed25519"/"Ed448" are newer names for what tokens may still call "EdDSA".
            if entry.get("alg") and entry["alg"] not in ("EdDSA", "Ed25519", "Ed448"):
                allowed = [name for name in allowed if name == entry["alg"]]
        if alg in allowed:
            if algorithms is not None:
                try:
                    _pyjwt.algorithms.get_default_algorithms()[alg].prepare_key(key)
                except Exception:
                    fallback = fallback or (key, allowed)
                    continue
            return key, allowed
        fallback = fallback or (key, allowed)
    return fallback

def _decode_jwt_with_pyjwt(token: str, *, algorithms: Optional[list[str]], secret: Optional[str], public_key: Optional[str], jwks_url: Optional[str], jwks_cache: Optional[JWKSCache], issuer: Optional[str], audience: Optional[str], leeway: int, require_exp: bool = True, waited: bool = False):
    if _pyjwt is None:
        raise HTTPError(500, "PyJWT is required for RS256/ES256/JWKS verification")
    options: dict[str, Any] = {"verify_signature": True}
    if require_exp:
        options["require"] = ["exp"]
    kwargs: dict[str, Any] = {"options": options, "leeway": leeway}
    if issuer is not None:
        kwargs["issuer"] = issuer
    if audience is not None:
        kwargs["audience"] = audience

    if jwks_url:
        header = _pyjwt.get_unverified_header(token)
        kid = header.get("kid")
        if not kid:
            raise HTTPError(401, "Missing kid in JWT header")
        cache = jwks_cache or JWKSCache()
        # A subclass with its own get() keeps full say over which keys there are.
        ours = isinstance(cache, JWKSCache) and type(cache).get is JWKSCache.get and "get" not in vars(cache)
        found = _jwks_key(cache._ready(jwks_url, waited) if ours else cache.get(jwks_url), kid, header.get("alg"), algorithms)
        # A new kid usually means the provider rotated its keys.
        if found is None and ours and not waited:
            if (id(cache), jwks_url) in _jwks_pending or cache._refresh_due(jwks_url):
                raise _KeysStale
        if found is None:
            raise HTTPError(401, "No matching JWK for kid")
        key, allowed = found
        return _pyjwt.decode(token, key=key, algorithms=allowed, **kwargs)

    key = secret if secret is not None else public_key
    if isinstance(secret, (str, bytes)) and public_key is not None:
        # Both given, for tokens of both kinds: the secret checks HS*, the public key the rest.
        if not str(_pyjwt.get_unverified_header(token).get("alg")).startswith("HS"):
            key = public_key
    if key is None:
        raise HTTPError(401, "JWT key material missing")
    return _pyjwt.decode(token, key=key, algorithms=algorithms, **kwargs)

async def _verify_off_loop(fetches_keys: bool, token: str, **kwargs: Any):
    # Downloading a key set blocks; run it in a worker thread so one slow identity provider
    # doesn't stall every other request on the event loop.
    global _jwks_waiting, _jwks_first_waiting
    if not fetches_keys:
        return _decode_jwt_with_pyjwt(token, **kwargs)
    try:
        return await asyncio.to_thread(_decode_jwt_with_pyjwt, token, **kwargs)
    except _KeysStale as exc:
        stale = exc
    waits = _jwks_first_waiting < _JWKS_MAX_FIRST_WAITERS if stale.none else _jwks_waiting < _JWKS_MAX_WAITERS
    if waits:
        _jwks_first_waiting += stale.none
        _jwks_waiting += not stale.none
        try:
            future = kwargs["jwks_cache"]._pending_refresh(kwargs["jwks_url"])
            if future is not None:
                # wait() leaves the download running if this request gives up.
                seconds = _JWKS_MAX_FIRST_WAIT_SECONDS if stale.none else _JWKS_MAX_WAIT_SECONDS
                await asyncio.wait([asyncio.wrap_future(future)], timeout=seconds)
        finally:
            _jwks_first_waiting -= stale.none
            _jwks_waiting -= not stale.none
    if waits or stale.usable:
        try:
            return await asyncio.to_thread(_decode_jwt_with_pyjwt, token, waited=True, **kwargs)
        except _KeysStale:
            pass
    raise HTTPError(401, "No matching JWK for kid")

def jwt_auth(
    secret: Optional[str] = None,
    *,
    scheme_name: str = "JWTAuth",
    issuer: Optional[str] = None,
    audience: Optional[str] = None,
    leeway: int = 0,
    auto_error: bool = True,
    require_exp: bool = True,
    algorithms: Optional[list[str]] = None,
    public_key: Optional[str] = None,
    jwks_url: Optional[str] = None,
    jwks_cache: Optional[JWKSCache] = None,
):
    algorithms = None if algorithms is None else list(algorithms)  # it may be a generator
    if "HS256" in (algorithms or ["HS256"]) and not secret and not (public_key or jwks_url):
        raise ValueError("secret is required for HS256")
    secret, public_key, allowed = _plan_keys(secret, public_key, jwks_url, algorithms, "jwt_auth")
    # One key cache per dependency: a new cache per request would download the key set on
    # every request.
    if jwks_url and jwks_cache is None:
        jwks_cache = JWKSCache()
    async def _dep(req: Request):
        token = _extract_bearer_token(req, auto_error=auto_error)
        if token is None:
            return None
        try:
            if allowed == ["HS256"] and secret and not (public_key or jwks_url):
                return _decode_jwt_hs256(token, secret=secret, issuer=issuer, audience=audience, leeway=leeway, require_exp=require_exp)
            return await _verify_off_loop(
                bool(jwks_url),
                token,
                algorithms=allowed,
                secret=secret,
                public_key=public_key,
                jwks_url=jwks_url,
                jwks_cache=jwks_cache,
                issuer=issuer,
                audience=audience,
                leeway=leeway,
                require_exp=require_exp,
            )
        except HTTPError:
            raise
        except Exception:
            raise HTTPError(401, "Invalid JWT token")
    _note_hmac_secret(_dep, secret, allowed, "jwt_auth")
    return _mark_security(
        _dep,
        scheme_name=scheme_name,
        scheme={"type": "http", "scheme": "bearer", "bearerFormat": "JWT"},
    )

def oauth2_bearer(
    token_url: str,
    *,
    scheme_name: str = "OAuth2",
    scopes: Optional[dict[str, str]] = None,
    secret: Optional[str] = None,
    public_key: Optional[str] = None,
    jwks_url: Optional[str] = None,
    algorithms: Optional[list[str]] = None,
    issuer: Optional[str] = None,
    audience: Optional[str] = None,
    leeway: int = 0,
    auto_error: bool = True,
    require_exp: bool = True,
):
    defined_scopes = dict(scopes or {})
    verify = jwt_auth(
        secret=secret,
        scheme_name=scheme_name,
        issuer=issuer,
        audience=audience,
        leeway=leeway,
        auto_error=auto_error,
        algorithms=algorithms,
        public_key=public_key,
        jwks_url=jwks_url,
        require_exp=require_exp,
    )
    async def _dep(req: Request):
        return await verify(req)
    _same_secret(_dep, verify)
    return _mark_security(
        _dep,
        scheme_name=scheme_name,
        scheme={
            "type": "oauth2",
            "flows": {
                "password": {
                    "tokenUrl": token_url,
                    "scopes": defined_scopes,
                }
            },
        },
    )

def oauth2_authorization_code(
    authorization_url: str,
    token_url: str,
    *,
    refresh_url: Optional[str] = None,
    scheme_name: str = "OAuth2AuthorizationCode",
    scopes: Optional[dict[str, str]] = None,
    secret: Optional[str] = None,
    public_key: Optional[str] = None,
    jwks_url: Optional[str] = None,
    algorithms: Optional[list[str]] = None,
    issuer: Optional[str] = None,
    audience: Optional[str] = None,
    leeway: int = 0,
    auto_error: bool = True,
    require_exp: bool = True,
):
    defined_scopes = dict(scopes or {})
    verify = jwt_auth(
        secret=secret,
        scheme_name=scheme_name,
        issuer=issuer,
        audience=audience,
        leeway=leeway,
        auto_error=auto_error,
        algorithms=algorithms,
        public_key=public_key,
        jwks_url=jwks_url,
        require_exp=require_exp,
    )
    async def _dep(req: Request):
        return await verify(req)
    _same_secret(_dep, verify)
    flow: dict[str, Any] = {
        "authorizationUrl": authorization_url,
        "tokenUrl": token_url,
        "scopes": defined_scopes,
    }
    if refresh_url:
        flow["refreshUrl"] = refresh_url
    return _mark_security(
        _dep,
        scheme_name=scheme_name,
        scheme={"type": "oauth2", "flows": {"authorizationCode": flow}},
    )

def oauth2_client_credentials(
    token_url: str,
    *,
    refresh_url: Optional[str] = None,
    scheme_name: str = "OAuth2ClientCredentials",
    scopes: Optional[dict[str, str]] = None,
    secret: Optional[str] = None,
    public_key: Optional[str] = None,
    jwks_url: Optional[str] = None,
    algorithms: Optional[list[str]] = None,
    issuer: Optional[str] = None,
    audience: Optional[str] = None,
    leeway: int = 0,
    auto_error: bool = True,
    require_exp: bool = True,
):
    defined_scopes = dict(scopes or {})
    verify = jwt_auth(
        secret=secret,
        scheme_name=scheme_name,
        issuer=issuer,
        audience=audience,
        leeway=leeway,
        auto_error=auto_error,
        algorithms=algorithms,
        public_key=public_key,
        jwks_url=jwks_url,
        require_exp=require_exp,
    )
    async def _dep(req: Request):
        return await verify(req)
    _same_secret(_dep, verify)
    flow: dict[str, Any] = {
        "tokenUrl": token_url,
        "scopes": defined_scopes,
    }
    if refresh_url:
        flow["refreshUrl"] = refresh_url
    return _mark_security(
        _dep,
        scheme_name=scheme_name,
        scheme={"type": "oauth2", "flows": {"clientCredentials": flow}},
    )

def csrf_token(req: Request, *, auto_error: bool = True) -> Optional[str]:
    token = req.scope.get("cheema.csrf_token")
    if isinstance(token, str) and token:
        note_csrf_read(req.scope)
        return token
    if auto_error:
        raise HTTPError(500, "CSRF middleware is not configured")
    return None

def csrf_protect(
    *,
    header_name: str = "x-csrf-token",
    auto_error: bool = True,
):
    key = header_name.lower()
    async def _dep(req: Request):
        expected = csrf_token(req, auto_error=auto_error)
        if expected is None:
            return None
        provided = req.headers.get(key, "").strip()
        if not provided:
            if auto_error:
                raise HTTPError(403, "CSRF token missing", {"header": header_name})
            return None
        if not hmac.compare_digest(provided.encode("utf-8", "surrogateescape"), expected.encode("utf-8", "surrogateescape")):
            if auto_error:
                raise HTTPError(403, "CSRF token invalid")
            return None
        return expected
    return _dep

def websocket_token_auth(query_param: str = "token", *, scheme_name: str = "WebSocketTokenAuth", auto_error: bool = True):
    async def _dep(req: Request):
        token = req.query_params.get(query_param)
        if token:
            return token
        if auto_error:
            raise HTTPError(401, "Missing websocket token", {"query": query_param})
        return None
    return _mark_security(
        _dep,
        scheme_name=scheme_name,
        scheme={"type": "apiKey", "in": "query", "name": query_param},
    )

def websocket_jwt_auth(
    secret: Optional[str] = None,
    *,
    query_param: str = "token",
    scheme_name: str = "WebSocketJWTAuth",
    issuer: Optional[str] = None,
    audience: Optional[str] = None,
    leeway: int = 0,
    auto_error: bool = True,
    require_exp: bool = True,
    algorithms: Optional[list[str]] = None,
    public_key: Optional[str] = None,
    jwks_url: Optional[str] = None,
):
    token_dep = websocket_token_auth(query_param=query_param, scheme_name=scheme_name, auto_error=auto_error)
    jwks_cache = JWKSCache() if jwks_url else None
    algorithms = None if algorithms is None else list(algorithms)
    secret, public_key, allowed = _plan_keys(secret, public_key, jwks_url, algorithms, "websocket_jwt_auth")
    async def _dep(req: Request):
        token = await token_dep(req)
        if token is None:
            return None
        try:
            if allowed == ["HS256"] and secret and not (public_key or jwks_url):
                return _decode_jwt_hs256(token, secret=secret, issuer=issuer, audience=audience, leeway=leeway, require_exp=require_exp)
            return await _verify_off_loop(
                bool(jwks_url),
                token,
                algorithms=allowed,
                secret=secret,
                public_key=public_key,
                jwks_url=jwks_url,
                jwks_cache=jwks_cache,
                issuer=issuer,
                audience=audience,
                leeway=leeway,
                require_exp=require_exp,
            )
        except HTTPError:
            raise
        except Exception:
            raise HTTPError(401, "Invalid JWT token")
    _note_hmac_secret(_dep, secret, allowed, "websocket_jwt_auth")
    return _mark_security(
        _dep,
        scheme_name=scheme_name,
        scheme={"type": "apiKey", "in": "query", "name": query_param},
    )
