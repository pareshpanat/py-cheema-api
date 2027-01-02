"""verify_webhook(): one delivery is handled once, however its headers are spelled."""
import asyncio
import base64
import hashlib
import hmac
import time

import pytest

from cheema import Cheema, Depends, MemoryCache
from cheema.testing import AsyncTestClient, TestClient
from cheema.webhooks import _Seen, sign_webhook, verify_webhook

SECRET = "whook-secret-0123456789abcdef"
STANDARD = "whsec_" + base64.b64encode(b"k" * 24).decode()


def client(**kwargs):
    app = Cheema()
    secret = kwargs.pop("secret", STANDARD if kwargs.get("scheme") == "standard" else SECRET)

    @app.post("/hook")
    async def hook(body: bytes = Depends(verify_webhook(secret, **kwargs))):
        return 1

    return TestClient(app)


def post(c, headers, body=b"{}"):
    return c.post("/hook", content=body, headers=headers).status_code


def upper(value):
    head, _, digest = value.rpartition("=")
    return f"{head}{_}{digest.upper()}"


@pytest.mark.parametrize(
    "scheme, header, change",
    [
        ("stripe", "stripe-signature", upper), ("stripe", "stripe-signature", lambda v: v.replace(",v1=", ",v1=00,v1=")),
        ("stripe", "stripe-signature", lambda v: v + ",v0=1"), ("slack", "x-slack-signature", upper), ("hmac-sha256", "x-signature", upper),
        ("hmac-sha256", "x-signature", lambda v: "sha256=" + v), ("github", "x-github-delivery", lambda v: "another"),
        ("github", "x-hub-signature-256", upper), ("standard", "webhook-signature", lambda v: "v1,AAAA " + v),
    ],
)
def test_another_spelling_of_the_headers_is_still_a_repeat(scheme, header, change):
    c = client(scheme=scheme)
    headers = sign_webhook(STANDARD if scheme == "standard" else SECRET, b"{}", scheme=scheme)
    assert post(c, headers) == 200
    assert post(c, {**headers, header: change(headers[header])}) == 409


def test_an_id_header_tells_deliveries_apart():
    c = client(id_header="x-id", timestamp_header="")  # no time is signed: two pings have the same body
    ping = sign_webhook(SECRET, b"{}", timestamp_header="")
    assert post(c, {**ping, "x-id": "1"}) == 200
    assert post(c, {**ping, "x-id": "2"}) == 200
    assert post(c, {**ping, "x-id": "1"}) == 409
    assert post(c, ping) == 200 and post(c, ping) == 409  # without one, the signature stands in
    c = client(id_header="x-id")  # a signed time makes each delivery's signature its own
    signed = sign_webhook(SECRET, b"{}")
    assert post(c, {**signed, "x-id": "1"}) == 200
    assert post(c, {**signed, "x-id": "2"}) == 409


def test_other_deliveries_are_still_let_in():
    c = client(scheme="github")
    for i in range(3):
        body = b'{"n": %d}' % i
        assert post(c, sign_webhook(SECRET, body, scheme="github", delivery_id=f"d{i}"), body) == 200
    c, now = client(scheme="standard"), int(time.time())
    assert post(c, sign_webhook(STANDARD, b"{}", scheme="standard", delivery_id="m1")) == 200
    assert post(c, sign_webhook(STANDARD, b"{}", scheme="standard", delivery_id="m2")) == 200
    assert post(c, sign_webhook(STANDARD, b"{}", scheme="standard", delivery_id="m1", timestamp=now - 9)) == 409  # a retry
    c = client(secret=["new-" + SECRET, SECRET], scheme="stripe")  # while a secret is replaced
    old, new = (sign_webhook(k, b"{}", scheme="stripe", timestamp=now)["stripe-signature"] for k in (SECRET, "new-" + SECRET))
    assert post(c, {"stripe-signature": old + "," + new.partition(",")[2]}) == 200
    assert post(c, {"stripe-signature": old}) == 409 and post(c, {"stripe-signature": new}) == 409


@pytest.mark.parametrize("value", ["1" * 400, "1" * 21, "abc", "1e9", ""])
def test_a_timestamp_that_is_no_time_is_a_400(value):
    for scheme, headers in {
        "stripe": {"stripe-signature": f"t={value},v1=aa"},
        "slack": {"x-slack-signature": "v0=aa", "x-slack-request-timestamp": value},
        "standard": {"webhook-id": "a", "webhook-timestamp": value, "webhook-signature": "v1,aa"},
        "hmac-sha256": {"x-signature": "aa", "x-timestamp": value},
    }.items():
        assert post(client(scheme=scheme), headers) == 400


@pytest.mark.parametrize("secret", ["whsec_", "", [STANDARD, "whsec_"]])
def test_a_standard_secret_cannot_be_empty(secret):
    with pytest.raises(ValueError):
        verify_webhook(secret, scheme="standard")


def test_a_delivery_from_a_clock_ahead_is_remembered_while_it_is_valid(monkeypatch):
    now = [1_700_000_000.0]
    monkeypatch.setattr("cheema.webhooks.time", type("T", (), {"time": staticmethod(lambda: now[0]), "monotonic": staticmethod(lambda: now[0])}))
    c = client(scheme="stripe", tolerance=300)
    headers = sign_webhook(SECRET, b"{}", scheme="stripe", timestamp=int(now[0]) + 290)
    plain = sign_webhook(SECRET, b"[]", scheme="stripe", timestamp=int(now[0]))
    assert post(c, headers) == 200 and post(c, plain, b"[]") == 200
    now[0] += 310
    assert post(c, headers) == 409 and post(c, plain, b"[]") == 401
    now[0] += 290
    assert post(c, headers) == 401


class Slow:
    """A cache backend over a network."""

    def __init__(self):
        self.data, self.down = {}, False

    async def get(self, key, default=None):
        value = self.data.get(key, default)
        await asyncio.sleep(0.01)
        return value

    async def set(self, key, value, *, ttl=None, tags=None):
        await asyncio.sleep(0.01)
        if self.down:
            raise ConnectionError
        self.data[key] = value

    async def delete(self, key):
        self.data.pop(key, None)


class Atomic(Slow):
    async def add(self, key, value, *, ttl=None):
        await asyncio.sleep(0.01)
        new = key not in self.data
        self.data[key] = value
        return new


def test_copies_sent_together_are_handled_once():
    async def main():
        seen = _Seen(300, 100, Slow())
        assert sum(await asyncio.gather(*[seen.check_and_add("a", 300) for _ in range(8)])) == 1
        shared = Atomic()
        workers = [_Seen(300, 100, shared) for _ in range(8)]
        assert sum(await asyncio.gather(*[w.check_and_add("a", 300) for w in workers])) == 1

    asyncio.run(main())


def test_a_route_runs_once_for_copies_that_arrive_together():
    app, ran = Cheema(), []

    @app.post("/")
    async def hook(body: bytes = Depends(verify_webhook(SECRET, replay_cache=Slow()))):
        ran.append(body)

    async def main():
        headers = sign_webhook(SECRET, b"{}")
        async with AsyncTestClient(app) as c:
            return [r.status_code for r in await asyncio.gather(*[c.post("/", content=b"{}", headers=headers) for _ in range(8)])]

    assert sorted(asyncio.run(main())) == [200] + [409] * 7 and ran == [b"{}"]


def test_a_delivery_is_not_lost_when_the_cache_is_down():
    cache = Slow()
    c = client(scheme="github", replay_cache=cache)
    headers = sign_webhook(SECRET, b"{}", scheme="github")
    cache.down = True
    assert post(c, headers) == 500
    cache.down = False
    assert post(c, headers) == 200 and post(c, headers) == 409
    assert post(client(scheme="github", replay_cache=cache), headers) == 409  # another worker


def test_a_cache_with_an_add_of_its_own_kind_is_used_as_before():
    class Tally(MemoryCache):
        def add(self, number):
            raise AssertionError("not for this")

    c = client(replay_cache=Tally())
    headers = sign_webhook(SECRET, b"{}")
    assert post(c, headers) == 200 and post(c, headers) == 409


def test_records_end_in_any_order_and_stay_few():
    async def main():
        seen = _Seen(300, 3, None)
        assert await seen.check_and_add("long", 300) and await seen.check_and_add("short", 0.0)
        assert await seen.check_and_add("short", 300) and not await seen.check_and_add("short", 300)
        for i in range(10):
            assert await seen.check_and_add(f"k{i}", 300)
        assert len(seen._items) == 3

    asyncio.run(main())


def test_sign_webhook_still_matches_by_hand():
    sent = sign_webhook(SECRET, b"x", timestamp=1)
    assert sent["x-signature"] == hmac.new(SECRET.encode(), b"1.x", hashlib.sha256).hexdigest()
