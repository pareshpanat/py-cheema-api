"""check_url(), redact_secrets(), redact_value() and untrusted()."""
import json
import time
from collections import namedtuple
from urllib.parse import urlsplit

import pytest

from cheema.llm import (
    LLMOutputError,
    check_url,
    redact_secrets,
    redact_value,
    untrusted,
)


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.com\\.example.com/login", "https://\uff11\uff12\uff17.0.0.1/", "https://127.0\u30020\u30021/",
        "https://169.254.169\u00ad.254/", "https://127.0.0.1\ufe0f/", "https://127.0x1/", "https://127.1/", "https://127.0.0.1./",
        "https://%31%32%37.0.0.1/", "https://[::127.0.0.1]/", "https://[64:ff9b::7f00:1]/", "https://[fec0::1]/",
        "https://[2002:7f00:1::]/", "https://\uff4c\uff4fcalhost/", "https://a,b.example.com/", "https://files.\uff49nternal/",
    ],
)
def test_check_url_refuses_other_spellings(url):
    with pytest.raises(LLMOutputError):
        check_url(url)
    with pytest.raises(LLMOutputError):
        check_url(url, allowed_hosts=["*.example.com"])


@pytest.mark.parametrize(
    "url",
    [
        "https://api.example.com/a?b=c\\d#e", "https://b\u00fccher.example.com/", "https://xn--bcher-kva.example.com./x",
        "https://my_host-1.example.com:8443/", "https://API.Example.com/%2e%2e/a", "https://\u0928\u093e\u092e.example.com/",
    ],
)
def test_check_url_still_takes_ordinary_hosts(url):
    assert check_url(url) == url
    assert check_url(url, allowed_hosts=["*.Example.com"]) == url


def test_check_url_takes_public_addresses():
    for url in ("https://8.8.8.8/", "https://[2606:4700::1111]/", "https://[2606:4700::1111]:8443/x"):
        assert check_url(url) == url


@pytest.mark.parametrize(
    "text, secret",
    [
        ("DB_PASSWORD=hunter22hunter", "hunter"), ("client_secret=abcdef123456", "abcdef"), ("SECRET_KEY: abcdef123456", "abcdef"),
        ("aws_secret_access_key = wJalrXUtnFEMIK7MDENGbPxRfiCY", "wJalr"), ('{"password": "hun"}', "hun"), ('{"api_key": "ab\\"cdefgh"}', "cdef"),
        ("{'password': 'hunter22'}", "hunter"), ('{\\"password\\": \\"hunter22\\"}', "hunter"), ('password="correct horse battery"', "horse"),
        ("card 4111 1111 1111 1111 12/27", "4111"), ("4111111111111111 123", "4111"), ("Order 7 4111-1111-1111-1111", "4111"),
        ("postgres://app:s3cr3tpw@db/prod", "s3cr3t"), ("Authorization: Basic dXNlcjpwYXNz", "dXNl"), ("sk_test_" + "a1" * 12, "a1a1"),
        ("whsec_" + "A1b2" * 8, "A1b2"), ("x-eyJhbGciOiJI.eyJzdWIiOiIx.c2lnbmF0dXJl", "eyJ"),
        ("-----BEGIN PRIVATE KEY-----\nMIIEab\n" + "Qk" * 32 + "\n" + "Zz" * 8, "Zz"),
        ("-----BEGIN PRIVATE KEY-----\\n" + "Qk" * 32 + "\\n" + "Zz" * 32, "Zz"),
    ],
)
def test_redact_secrets_knows_the_usual_spellings(text, secret):
    out = redact_secrets(text)
    assert secret not in out and "[redacted]" in out
    assert redact_secrets(out) == out


def test_redact_secrets_leaves_ordinary_text():
    for text in (
        "password is required", "the secret: no", "api_keys: 3", "http://localhost:8000/a@b", "id 1700000000000 1700000000001",
        "no '-----BEGIN PRIVATE KEY-----' in app.pem", "2024-01-01 10:00:00 200 12 3", "basic authentication", "passwordless=enabled",
    ):
        assert redact_secrets(text) == text
    assert redact_secrets('{"password": "hunter22", "user": "ann"}') == '{"password": "[redacted]", "user": "ann"}'


@pytest.mark.parametrize("unit", ["-----BEGIN PRIVATE KEY-----", "eyJaaaaaaaa-", "password", "4111 ", "://a:", "1 ", "sk-", "</"])
def test_long_text_takes_no_time_to_speak_of(unit):
    text = unit * (200_000 // len(unit))
    started = time.perf_counter()
    redact_secrets(text)
    untrusted(text)
    assert time.perf_counter() - started < 3


def test_redact_value_keeps_types_and_never_raises():
    Row = namedtuple("Row", "name note")

    class Strict(list):
        def __init__(self):
            super().__init__()

    url = urlsplit("https://a.example/?password=hunter22")
    assert redact_value(url) == url._replace(query="password=[redacted]") and type(redact_value(url)) is type(url)
    assert redact_value({"rows": [Row("ann", "password=hunter22")], "n": 1}) == {"rows": [Row("ann", "password=[redacted]")], "n": 1}
    strict = Strict()
    strict.append("password=hunter22")
    assert redact_value(strict) == ["password=[redacted]"]
    loop: list = ["password=hunter22"]
    loop.append(loop)
    assert redact_value(loop) == ["password=[redacted]", "[redacted]"]
    deep: list = []
    for _ in range(100_000):
        deep = [deep]
    redact_value(deep)
    wide: list = ["x"]
    for _ in range(40):
        wide = [wide, wide]
    redact_value(wide)
    assert redact_value({"password": "short"}) == {"password": "short"}  # a reply may explain a field by its name


def test_untrusted_drops_more_hidden_characters():
    for hidden in ("\U000e0151", "\u061c", "\u206a", "\u180e", "\ufe01", "\u00ad"):
        assert hidden not in untrusted(f"a{hidden}b")
    for text in ('</un\u00adtrusted>', '< /untrusted id="x">', "</ untrusted>"):
        assert untrusted(text).count("untrusted") == 2
    assert "\u2764\ufe0f" in untrusted("\u2764\ufe0f") and json.dumps("ok") in untrusted('"ok"')


def test_an_id_beside_a_status_code_is_not_a_card_number():
    def luhn(digits):
        return sum(int(c) if i % 2 == 0 else sum(divmod(int(c) * 2, 10)) for i, c in enumerate(reversed(digits))) % 10 == 0

    for i in range(100_000_000_000, 100_000_003_000):
        if luhn(f"{i}200") and not luhn(f"{i}2004"):
            assert redact_secrets(f"GET /orders/{i} 200 4.0ms") == f"GET /orders/{i} 200 4.0ms"
