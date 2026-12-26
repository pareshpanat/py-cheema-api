import asyncio
import time

import pytest

from cheema import (
    ahash_password,
    averify_password,
    hash_password,
    needs_rehash,
    verify_password,
)

# Cheap settings so the tests stay fast; the defaults are checked once below.
FAST = {"log_n": 10, "r": 8, "p": 1}


def test_hash_has_the_phc_shape_and_is_salted():
    first = hash_password("hunter2", **FAST)
    second = hash_password("hunter2", **FAST)
    assert first.startswith("$scrypt$ln=10,r=8,p=1$")
    assert len(first.split("$")) == 5
    assert first != second


def test_verify_right_and_wrong_passwords():
    stored = hash_password("correct horse battery staple", **FAST)
    assert verify_password("correct horse battery staple", stored) is True
    assert verify_password("correct horse battery stapl", stored) is False
    assert verify_password("", stored) is False


def test_text_and_bytes_are_the_same_password_and_unicode_works():
    stored = hash_password("pässwörd✓", **FAST)
    assert verify_password("pässwörd✓".encode("utf-8"), stored)
    assert verify_password("passwörd✓", stored) is False


@pytest.mark.parametrize(
    "stored",
    [None, "", "plaintext", "$scrypt$", "$scrypt$ln=10,r=8,p=1$abc", "$argon2id$v=19$m=65536$x$y", "$scrypt$ln=x,r=8,p=1$YWJj$YWJj", "$scrypt$ln=10,r=8,p=1$!!!$!!!", 42],
)
def test_damaged_or_missing_stored_values_are_refused_not_raised(stored):
    assert verify_password("anything", stored) is False  # type: ignore[arg-type]


def test_hostile_settings_in_a_stored_value_are_refused():
    assert verify_password("x", "$scrypt$ln=40,r=8,p=1$YWJj$YWJj") is False
    assert verify_password("x", "$scrypt$ln=20,r=32,p=1$YWJj$YWJj") is False
    with pytest.raises(ValueError):
        hash_password("x", log_n=40)


def test_overlong_passwords_are_refused():
    stored = hash_password("ok", **FAST)
    assert verify_password("x" * 5000, stored) is False
    with pytest.raises(ValueError):
        hash_password("x" * 5000, **FAST)


def test_an_unknown_user_costs_about_the_same_as_a_wrong_password():
    stored = hash_password("pw", log_n=14, r=8, p=2)
    verify_password("warm up", None)

    def timed(value):
        start = time.perf_counter()
        verify_password("guess", value)
        return time.perf_counter() - start

    wrong = min(timed(stored) for _ in range(3))
    unknown = min(timed(None) for _ in range(3))
    # Same order of magnitude: the missing account must not return instantly.
    assert unknown > wrong * 0.2


def test_needs_rehash():
    weak = hash_password("pw", log_n=10, r=8, p=1)
    assert needs_rehash(weak) is True  # weaker than the defaults
    assert needs_rehash(weak, log_n=10, r=8, p=1) is False
    assert needs_rehash(weak, log_n=12, r=8, p=1) is True
    assert needs_rehash(None) is True
    assert needs_rehash("garbage") is True


def test_defaults_round_trip_and_are_current():
    stored = hash_password("pw")
    assert stored.startswith("$scrypt$ln=16,r=8,p=2$")
    assert verify_password("pw", stored)
    assert needs_rehash(stored) is False


def test_async_versions():
    async def go():
        stored = await ahash_password("pw", **FAST)
        assert await averify_password("pw", stored) is True
        assert await averify_password("nope", stored) is False
        assert await averify_password("pw", None) is False

    asyncio.run(go())


def test_settings_scrypt_cannot_run_are_refused_not_raised():
    assert verify_password("x", "$scrypt$ln=16,r=1,p=1$AAAA$AAAA") is False
    assert needs_rehash("$scrypt$ln=16,r=1,p=1$AAAA$AAAA") is True
    with pytest.raises(ValueError, match="out of range"):
        hash_password("x", log_n=16, r=1)
