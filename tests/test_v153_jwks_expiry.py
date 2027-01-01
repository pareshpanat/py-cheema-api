"""Key sets that expire: an outage or a slow provider must not sign people out or hold up the app."""
import asyncio
import json
import threading
import time

import pytest

jwt = pytest.importorskip("jwt")
try:
    from cryptography.hazmat.primitives.asymmetric import ec
except ImportError:
    pytest.skip("needs cryptography", allow_module_level=True)

from cheema import (  # noqa: E402
    Cheema,
    Depends,
    HTTPError,
    JWKSCache,
    Request,
    jwt_auth,
    security,
)

URL = "https://idp.example/keys"
KEYS = {kid: ec.generate_private_key(ec.SECP256R1()) for kid in ("a", "b")}
MADE_UP = "eyJhbGciOiJFUzI1NiIsImtpZCI6ImEifQ.e30.AAAA"


def jwk(kid):
    return {**json.loads(jwt.algorithms.ECAlgorithm.to_jwk(KEYS[kid].public_key())), "kid": kid}


def token(kid="a"):
    return jwt.encode({"sub": kid, "exp": time.time() + 600}, KEYS[kid], algorithm="ES256", headers={"kid": kid})


class Provider:
    def __init__(self, *kids):
        self.kids, self.calls, self.down, self.release = list(kids or ["a"]), 0, False, None

    def __call__(self, url):
        self.calls += 1
        if self.release is not None:
            self.release.wait(5)
        if self.down:
            raise OSError("503")
        return {"keys": [jwk(kid) for kid in self.kids]}


def older(cache, seconds):
    """As if ``seconds`` had passed."""
    for url, (when, data) in list(cache._cache_by_url.items()):
        cache._cache_by_url[url] = (when - seconds, data)
    for url in cache._tried():
        cache._tried()[url] -= seconds


def setup(provider, **options):
    cache = JWKSCache(fetcher=provider, **options)
    auth = jwt_auth(jwks_url=URL, jwks_cache=cache)

    async def ask(text):
        req = Request({"type": "http", "method": "GET", "path": "/", "query_string": b"", "headers": [(b"authorization", b"Bearer " + text.encode())]})
        try:
            return (await auth(req))["sub"]
        except HTTPError as exc:
            return exc.status

    return cache, ask


async def settled():
    while security._jwks_pending:
        await asyncio.sleep(0.01)


def test_an_outage_after_the_keys_expired_signs_nobody_out():
    async def main():
        provider = Provider()
        cache, ask = setup(provider)
        assert await ask(token()) == "a"
        provider.down = True
        older(cache, 301)
        assert [await ask(token()) for _ in range(6)] == ["a"] * 6
        await settled()
        assert provider.calls == 2  # one try in min_refresh_seconds
        older(cache, 3600)
        assert await ask(token()) == "a"  # no wait either: the last download failed
        await settled()
        older(cache, 86_400)
        assert await ask(token()) == 401  # a day is the limit
        provider.down = False
        older(cache, 31)
        assert await ask(token()) == "a"

    asyncio.run(main())


def test_expired_keys_are_used_while_one_download_runs():
    async def main():
        provider = Provider()
        cache, ask = setup(provider)
        assert await ask(token()) == "a"
        provider.release = threading.Event()
        older(cache, 301)
        started = time.monotonic()
        answers = await asyncio.gather(*[ask(token()) for _ in range(30)], *[ask(MADE_UP) for _ in range(30)])
        assert answers == ["a"] * 30 + [401] * 30 and time.monotonic() - started < 2
        provider.release.set()
        await settled()
        assert provider.calls == 2
        found = cache._cached(URL)
        assert found is not None and found[1] < 5

    asyncio.run(main())


def test_after_a_quiet_time_a_removed_key_is_refused():
    async def main():
        provider = Provider("a", "b")
        cache, ask = setup(provider)
        assert await ask(token("b")) == "b"
        provider.kids = ["a"]
        older(cache, 3600)
        assert await ask(token("b")) == 401
        assert await ask(token("a")) == "a"

    asyncio.run(main())


def test_a_key_that_was_rotated_in_while_the_set_expired():
    async def main():
        provider = Provider("a")
        cache, ask = setup(provider)
        assert await ask(token("a")) == "a"
        provider.kids = ["b"]
        older(cache, 301)
        assert await ask(token("b")) == "b"

    asyncio.run(main())


def test_the_first_download_is_shared_and_everyone_waits_for_it():
    async def main():
        provider = Provider()
        provider.release = threading.Event()
        cache, ask = setup(provider)
        calls = [asyncio.ensure_future(ask(token())) for _ in range(150)]
        await asyncio.sleep(0.2)
        started = time.monotonic()
        await asyncio.to_thread(lambda: None)  # the shared threads are free
        assert time.monotonic() - started < 0.5
        provider.release.set()
        assert await asyncio.gather(*calls) == ["a"] * 150
        assert provider.calls == 1 and security._jwks_waiting == 0

    asyncio.run(main())


def test_few_wait_for_a_provider_that_failed_before():
    async def main():
        provider = Provider()
        provider.down = True
        cache, ask = setup(provider)
        assert await ask(token()) == 401
        provider.release = threading.Event()
        older(cache, 1)
        calls = [asyncio.ensure_future(ask(MADE_UP)) for _ in range(40)]
        await asyncio.sleep(0.3)
        assert sum(call.done() for call in calls) == 32
        provider.release.set()
        assert set(await asyncio.gather(*calls)) == {401}
        assert provider.calls == 2 and security._jwks_waiting == 0

    asyncio.run(main())


def test_a_failed_first_download_is_tried_again_soon():
    async def main():
        provider = Provider()
        provider.down = True
        cache, ask = setup(provider)
        assert [await ask(token()) for _ in range(5)] == [401] * 5
        assert provider.calls == 1
        provider.down = False
        older(cache, 1)
        assert await ask(token()) == "a"

    asyncio.run(main())


def test_a_direct_get_and_a_subclass_keep_working():
    provider = Provider()
    cache = JWKSCache(fetcher=provider)
    assert cache.get(URL) is cache.get(URL) and provider.calls == 1
    older(cache, 301)
    provider.kids = ["b"]
    assert cache.get(URL)["keys"][0]["kid"] == "b"  # expired: downloaded there and then
    provider.down = True
    older(cache, 301)
    assert cache.get(URL)["keys"][0]["kid"] == "b"
    with pytest.raises(OSError):
        cache.get("https://other.example/keys")

    class Fixed(JWKSCache):
        def __init__(self):
            pass

        def get(self, url):
            return {"keys": [jwk("a")]}

    async def main():
        auth = jwt_auth(jwks_url=URL, jwks_cache=Fixed())
        app = Cheema()

        @app.get("/")
        async def me(user=Depends(auth)):
            return user

        req = Request({"type": "http", "method": "GET", "path": "/", "query_string": b"", "headers": [(b"authorization", b"Bearer " + token().encode())]})
        assert (await auth(req))["sub"] == "a"

    asyncio.run(main())


def test_a_critical_header_is_refused_without_pyjwt_too():
    import base64
    import hashlib
    import hmac

    def sign(header):
        head, body = (base64.urlsafe_b64encode(json.dumps(part).encode()).rstrip(b"=") for part in (header, {"exp": time.time() + 60}))
        digest = hmac.new(b"k" * 32, head + b"." + body, hashlib.sha256).digest()
        return (head + b"." + body + b"." + base64.urlsafe_b64encode(digest).rstrip(b"=")).decode()

    async def ask(text):
        req = Request({"type": "http", "method": "GET", "path": "/", "query_string": b"", "headers": [(b"authorization", b"Bearer " + text.encode())]})
        return await jwt_auth(secret="k" * 32)(req)

    assert asyncio.run(ask(sign({"alg": "HS256"})))["exp"]
    with pytest.raises(HTTPError) as caught:
        asyncio.run(ask(sign({"alg": "HS256", "crit": ["b64"], "b64": False})))
    assert caught.value.status == 401
