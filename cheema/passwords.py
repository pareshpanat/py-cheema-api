"""Password hashing with scrypt from the standard library.

    from cheema import hash_password, verify_password, needs_rehash

    stored = hash_password("correct horse battery staple")   # keep this string in your database
    verify_password("correct horse battery staple", stored)  # True
    verify_password("wrong", stored)                         # False

The stored value is one string that holds everything needed to check a password later, in
the PHC format used by other libraries: ``$scrypt$ln=16,r=8,p=2$<salt>$<hash>``. Each call makes a
new random salt, so two users with the same password get different strings.

Hashing is meant to be slow and uses about 64 MiB of memory per call, so inside an ``async``
handler use ``await ahash_password(...)`` and ``await averify_password(...)``, which run it in
a thread and leave the event loop free.

``verify_password`` never raises for a bad ``stored`` value, and ``verify_password(pw, None)``
(an unknown user) still does the full amount of work, so the time it takes doesn't reveal
whether an account exists.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import secrets
from typing import Optional, Union

__all__ = [
    "hash_password",
    "verify_password",
    "needs_rehash",
    "ahash_password",
    "averify_password",
    "DEFAULT_LOG_N",
    "DEFAULT_R",
    "DEFAULT_P",
]

# OWASP's password storage guidance lists scrypt with N=2**16, r=8, p=2 (64 MiB) as one of its
# equal-strength settings. Raise ``log_n`` as your servers allow.
DEFAULT_LOG_N = 16
DEFAULT_R = 8
DEFAULT_P = 2
_SALT_BYTES = 16
_KEY_BYTES = 32
_MIN_KEY_BYTES = 16
_MAX_PASSWORD_BYTES = 1024
# A stored string that asks for more than this is refused, so a corrupted or hostile row
# can't make the server allocate gigabytes.
_MAX_LOG_N = 20
_MAX_R = 32
_MAX_P = 16
_MAX_MEMORY = 1 << 30  # 1 GiB

_dummy: Optional[str] = None


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.b64decode(text + "=" * (-len(text) % 4), validate=True)


def _as_bytes(password: Union[str, bytes]) -> bytes:
    raw = password.encode("utf-8") if isinstance(password, str) else bytes(password)
    if len(raw) > _MAX_PASSWORD_BYTES:
        raise ValueError(f"password is longer than {_MAX_PASSWORD_BYTES} bytes")
    return raw


def _check_params(log_n: int, r: int, p: int) -> None:
    # scrypt also needs N < 2**(16 * r), which only bites when r is 1.
    if not (1 <= log_n <= _MAX_LOG_N and 1 <= r <= _MAX_R and 1 <= p <= _MAX_P and log_n < 16 * r):
        raise ValueError(f"scrypt settings out of range: log_n={log_n}, r={r}, p={p}")
    if 128 * (1 << log_n) * r > _MAX_MEMORY:
        raise ValueError("scrypt settings need too much memory")


def _derive(raw: bytes, salt: bytes, log_n: int, r: int, p: int, length: int) -> bytes:
    n = 1 << log_n
    # hashlib's default memory cap is 32 MiB, which is below the cost of the settings above.
    maxmem = 128 * n * r + 128 * r * p + (1 << 20)
    return hashlib.scrypt(raw, salt=salt, n=n, r=r, p=p, maxmem=maxmem, dklen=length)


def hash_password(
    password: Union[str, bytes],
    *,
    log_n: int = DEFAULT_LOG_N,
    r: int = DEFAULT_R,
    p: int = DEFAULT_P,
) -> str:
    """Hash ``password`` and return the string to store.

    ``log_n`` is the base-2 logarithm of scrypt's cost ``N`` (16 means 65,536), ``r`` the block
    size and ``p`` the parallelism. The defaults follow OWASP's guidance.
    """
    _check_params(log_n, r, p)
    salt = secrets.token_bytes(_SALT_BYTES)
    digest = _derive(_as_bytes(password), salt, log_n, r, p, _KEY_BYTES)
    return f"$scrypt$ln={log_n},r={r},p={p}${_b64(salt)}${_b64(digest)}"


def _parse(stored: object) -> Optional[tuple[int, int, int, bytes, bytes]]:
    if not isinstance(stored, str):
        return None
    parts = stored.split("$")
    # "", "scrypt", "ln=16,r=8,p=2", salt, hash
    if len(parts) != 5 or parts[0] != "" or parts[1] != "scrypt":
        return None
    try:
        params = dict(item.split("=", 1) for item in parts[2].split(","))
        log_n, r, p = int(params["ln"]), int(params["r"]), int(params["p"])
        _check_params(log_n, r, p)
        salt, digest = _unb64(parts[3]), _unb64(parts[4])
    except (KeyError, ValueError, binascii.Error):
        return None
    if not salt or len(digest) < _MIN_KEY_BYTES:  # a short rest of a cut-off hash matches many passwords
        return None
    return log_n, r, p, salt, digest


def _dummy_hash() -> str:
    global _dummy
    if _dummy is None:
        _dummy = hash_password(secrets.token_urlsafe(16))
    return _dummy


def verify_password(password: Union[str, bytes], stored: Optional[str]) -> bool:
    """True when ``password`` matches ``stored``. Never raises for a missing or damaged ``stored``.

    Pass ``None`` for an unknown user: the work is still done, so a missing account takes the
    same time to refuse as a wrong password.
    """
    try:
        raw = _as_bytes(password)
    except ValueError:
        return False
    parsed = _parse(stored)
    if parsed is None:
        dummy = _parse(_dummy_hash())
        assert dummy is not None
        log_n, r, p, salt, digest = dummy
        _derive(raw, salt, log_n, r, p, len(digest))
        return False
    log_n, r, p, salt, digest = parsed
    candidate = _derive(raw, salt, log_n, r, p, len(digest))
    return hmac.compare_digest(candidate, digest)


def needs_rehash(
    stored: Optional[str],
    *,
    log_n: int = DEFAULT_LOG_N,
    r: int = DEFAULT_R,
    p: int = DEFAULT_P,
) -> bool:
    """True when ``stored`` is damaged or was made with weaker settings than these.

    Call it after a successful ``verify_password`` and, when it says True, save
    ``hash_password(password)`` in its place. Hashes then improve as people sign in.
    """
    parsed = _parse(stored)
    if parsed is None:
        return True
    old_n, old_r, old_p, _salt, digest = parsed
    return old_n < log_n or old_r < r or old_p < p or len(digest) < _KEY_BYTES


async def ahash_password(password: Union[str, bytes], **kwargs: int) -> str:
    """``hash_password`` run in a thread, for ``async`` handlers."""
    return await asyncio.to_thread(hash_password, password, **kwargs)


async def averify_password(password: Union[str, bytes], stored: Optional[str]) -> bool:
    """``verify_password`` run in a thread, for ``async`` handlers."""
    return await asyncio.to_thread(verify_password, password, stored)
