"""Every algorithm and key type jwt_auth takes, and the tokens it must refuse."""

import asyncio
import base64
import hashlib
import hmac
import json
import threading
import time

import pytest

from cheema import (
    Cheema,
    Depends,
    JWKSCache,
    TestClient,
    jwt_auth,
    security,
    websocket_jwt_auth,
)

jwt = pytest.importorskip("jwt")
pytest.importorskip("cryptography")

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import (  # noqa: E402
    ec,
    ed448,
    ed25519,
    rsa,
)

SECRET = "k" * 64
URL = "https://idp.example/jwks.json"


def _rsa():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


KEYS = {
    "rsa": _rsa(),
    "p256": ec.generate_private_key(ec.SECP256R1()),
    "p384": ec.generate_private_key(ec.SECP384R1()),
    "p521": ec.generate_private_key(ec.SECP521R1()),
    "k256": ec.generate_private_key(ec.SECP256K1()),
    "ed25519": ed25519.Ed25519PrivateKey.generate(),
    "ed448": ed448.Ed448PrivateKey.generate(),
}
CASES = [
    ("RS256", "rsa"), ("RS384", "rsa"), ("RS512", "rsa"), ("PS256", "rsa"), ("PS384", "rsa"), ("PS512", "rsa"),
    ("ES256", "p256"), ("ES384", "p384"), ("ES512", "p521"), ("ES256K", "k256"),
    ("EdDSA", "ed25519"), ("EdDSA", "ed448"),
]


def pem(name):
    return KEYS[name].public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()


def jwk(name, kid=None, **extra):
    public = KEYS[name].public_key()
    if name.startswith("rsa"):
        data = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(public))
    elif name.startswith("ed"):
        data = json.loads(jwt.algorithms.OKPAlgorithm.to_jwk(public))
    else:
        # Built here: PyJWT 2.8's to_jwk doesn't pad P-521 coordinates to their full length.
        numbers, size = public.public_numbers(), (public.curve.key_size + 7) // 8
        curve = {"secp256r1": "P-256", "secp384r1": "P-384", "secp521r1": "P-521", "secp256k1": "secp256k1"}[public.curve.name]
        data = {"kty": "EC", "crv": curve, "x": b64(numbers.x.to_bytes(size, "big")), "y": b64(numbers.y.to_bytes(size, "big"))}
    return {**data, "kid": kid or name, **extra}


def sign(alg, name, kid=None):
    return jwt.encode({"sub": "u1", "exp": int(time.time()) + 60}, KEYS[name], algorithm=alg, headers={"kid": kid or name})


def b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def forge(secret: str, alg="HS256", **header):
    head = b64(json.dumps({"alg": alg, **header}).encode())
    body = b64(json.dumps({"sub": "admin", "exp": int(time.time()) + 60}).encode())
    digest = {"HS256": hashlib.sha256, "HS512": hashlib.sha512}[alg]
    return f"{head}.{body}." + b64(hmac.new(secret.encode(), f"{head}.{body}".encode(), digest).digest())


def status(dependency, token):
    app = Cheema()

    @app.get("/me")
    def me(claims=Depends(dependency)):
        return claims

    return TestClient(app).get("/me", headers={"authorization": f"Bearer {token}"}).status_code


def ws_status(dependency, token):
    app = Cheema()

    @app.get("/me")
    def me(claims=Depends(dependency)):
        return claims

    return TestClient(app).get(f"/me?token={token}").status_code


def key_set(*entries, **options):
    return JWKSCache(fetcher=lambda url: {"keys": list(entries)}, **options)


@pytest.mark.parametrize("named", [True, False])
@pytest.mark.parametrize("alg,name", CASES)
def test_valid_tokens_are_accepted(alg, name, named):
    algorithms = [alg] if named else None
    token = sign(alg, name)
    assert status(jwt_auth(public_key=pem(name), algorithms=algorithms), token) == 200
    assert status(jwt_auth(jwks_url=URL, jwks_cache=key_set(jwk(name)), algorithms=algorithms), token) == 200
    assert ws_status(websocket_jwt_auth(public_key=pem(name), algorithms=algorithms), token) == 200


@pytest.mark.parametrize("alg,name", CASES)
def test_forged_and_mismatched_tokens_are_refused(alg, name):
    public = pem(name)
    other = "p256" if name == "rsa" else "rsa"
    other_alg = "ES256" if other == "p256" else "RS256"
    bad = [
        forge(public, kid=name),
        forge(json.dumps(jwk(name)), kid=name),
        jwt.encode({"sub": "u1", "exp": int(time.time()) + 60}, None, algorithm="none", headers={"kid": name}),
        sign(other_alg, other, kid=name),
        sign(alg, name, kid="unknown"),
    ]
    for token in bad[:4]:
        assert status(jwt_auth(public_key=public), token) == 401
    for token in bad:
        assert status(jwt_auth(jwks_url=URL, jwks_cache=key_set(jwk(name))), token) == 401


def _der(name):
    raw = KEYS[name].public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return base64.b64encode(raw).decode()


PUBLIC_KEY_TEXTS = {
    "pem": pem("rsa"),
    "pem with a comment": "# our key\n" + pem("p256"),
    "literal \\n": pem("rsa").replace("\n", "\\n"),
    "spaces": pem("rsa").replace("\n", " "),
    "bare base64 rsa": _der("rsa"),
    "bare base64 ec": _der("p256"),
    "jwk": json.dumps(jwk("rsa")),
    "key set": json.dumps({"keys": [jwk("rsa")]}),
    "ssh": KEYS["rsa"].public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode(),
    "base64 of the pem": base64.b64encode(pem("rsa").encode()).decode(),
    "quoted base64": '"' + _der("rsa") + '"',
    "base64 with an end line": _der("p256") + "\n-----END PUBLIC KEY-----",
    "realm json": json.dumps({"realm": "shop", "public_key": _der("rsa")}),
    "jwk list": json.dumps([jwk("p256")]),
    "jwk without kty": json.dumps({k: v for k, v in jwk("rsa").items() if k != "kty"}),
    "ssh blob": KEYS["ed25519"].public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode().split()[1],
    "hex der": base64.b64decode(_der("rsa")).hex(),
    "x509 certificate label": pem("rsa").replace("PUBLIC KEY", "X509 CERTIFICATE"),
}


@pytest.mark.parametrize("text", PUBLIC_KEY_TEXTS.values(), ids=list(PUBLIC_KEY_TEXTS))
def test_a_public_key_is_never_an_hmac_secret(text):
    for alg in ("HS256", "HS512"):
        token = forge(text, alg)
        assert status(jwt_auth(public_key=text), token) == 401
        assert status(jwt_auth(secret=text), token) == 401
        assert status(jwt_auth(secret=text, algorithms=[alg]), token) == 401
        assert status(jwt_auth(secret=text, algorithms=["HS256", "HS512", "RS256"]), token) == 401
        assert ws_status(websocket_jwt_auth(public_key=text), token) == 401
        assert ws_status(websocket_jwt_auth(secret=text, algorithms=[alg]), token) == 401


def test_public_key_given_as_secret_still_verifies_signatures():
    token = sign("RS256", "rsa")
    assert status(jwt_auth(secret=pem("rsa")), token) == 200
    assert status(jwt_auth(secret=pem("rsa"), algorithms=["RS256"]), token) == 200


def test_empty_keys_accept_nothing():
    token = forge("")
    assert ws_status(websocket_jwt_auth(secret=""), token) == 401
    assert ws_status(websocket_jwt_auth(public_key=""), token) == 401
    assert status(jwt_auth(secret="", public_key=pem("rsa")), token) == 401
    assert status(jwt_auth(secret="", public_key=pem("rsa")), sign("RS256", "rsa")) == 200


def test_secret_and_public_key_together():
    dependency = jwt_auth(secret=SECRET, public_key=pem("p256"), algorithms=["HS256", "ES256"])
    assert status(dependency, forge(SECRET)) == 200
    assert status(dependency, sign("ES256", "p256")) == 200
    assert status(dependency, forge(pem("p256"))) == 401


def test_key_set_never_supplies_a_shared_secret():
    entry = {"kty": "oct", "kid": "o", "k": b64(SECRET.encode())}
    for algorithms in (None, ["HS256"]):
        dependency = jwt_auth(jwks_url=URL, jwks_cache=key_set(entry, jwk("rsa")), algorithms=algorithms)
        assert status(dependency, forge(SECRET, kid="o")) == 401


def test_keys_sharing_a_kid_and_encryption_keys():
    cache = key_set(jwk("rsa", kid="k"), jwk("p256", kid="k"))
    for algorithms in (None, ["RS256", "ES256"]):
        dependency = jwt_auth(jwks_url=URL, jwks_cache=cache, algorithms=algorithms)
        assert status(dependency, sign("ES256", "p256", kid="k")) == 200
        assert status(dependency, sign("RS256", "rsa", kid="k")) == 200
    cache = key_set(jwk("rsa", use="enc"))
    assert status(jwt_auth(jwks_url=URL, jwks_cache=cache), sign("RS256", "rsa")) == 401


def test_the_keys_own_alg_limits_the_default():
    dependency = jwt_auth(jwks_url=URL, jwks_cache=key_set(jwk("rsa", alg="RS256")))
    assert status(dependency, sign("RS256", "rsa")) == 200
    assert status(dependency, sign("RS512", "rsa")) == 401


class Provider:
    def __init__(self):
        self.keys = [jwk("p256")]
        self.fetches = 0

    def __call__(self, url):
        self.fetches += 1
        return {"keys": list(self.keys)}


def _later(cache):
    cache._refresh_tried = {url: when - 31 for url, when in cache._tried().items()}


def test_a_rotated_key_is_picked_up_without_waiting_for_the_cache_to_expire():
    provider = Provider()
    cache = JWKSCache(fetcher=provider)
    dependency = jwt_auth(jwks_url=URL, jwks_cache=cache)
    assert status(dependency, sign("ES256", "p256")) == 200
    provider.keys.append(jwk("p384"))
    assert status(dependency, sign("ES384", "p384")) == 401  # inside the 30s pause
    assert provider.fetches == 1
    _later(cache)
    assert status(dependency, sign("ES384", "p384")) == 200
    for i in range(20):  # made-up kids can't force downloads
        assert status(dependency, sign("ES256", "p256", kid=f"made-up-{i}")) == 401
    assert provider.fetches == 2
    provider.keys = []
    _later(cache)
    assert status(dependency, sign("ES256", "p256", kid="made-up")) == 401
    assert status(dependency, sign("ES256", "p256")) == 200  # an empty set doesn't replace a good one


def test_requests_do_not_pile_up_behind_a_slow_refresh():
    release, provider = threading.Event(), Provider()

    def fetch(url):
        if provider.fetches:
            release.wait(5)
        return provider(url)

    cache = JWKSCache(fetcher=fetch)
    app = Cheema()

    @app.get("/me")
    async def me(claims=Depends(jwt_auth(jwks_url=URL, jwks_cache=cache))):
        return claims

    async def call(token):
        sent = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "method": "GET", "path": "/me", "raw_path": b"/me", "query_string": b"", "scheme": "http", "server": ("t", 80), "headers": [(b"authorization", f"Bearer {token}".encode())]}
        await app(scope, receive, send)
        return sent[0]["status"]

    async def main():
        assert await call(sign("ES256", "p256")) == 200
        _later(cache)
        unknown = sign("ES256", "p256", kid="made-up")
        tasks = [asyncio.create_task(call(unknown)) for _ in range(60)]
        await asyncio.sleep(0.5)
        refused = sum(task.done() for task in tasks)
        assert refused == 60 - 8  # eight wait for the download, the rest are answered
        assert await call(sign("ES256", "p256")) == 200
        release.set()
        assert set(await asyncio.gather(*tasks)) == {401}
        assert security._jwks_waiting == 0
        assert provider.fetches == 2

    asyncio.run(main())


@pytest.mark.parametrize("secret", [
    "ssh-rsa is how this passphrase starts, but it is only words",
    json.dumps({"keys": [{"kty": "oct", "k": "c2VjcmV0"}]}),
    json.dumps({"kty": []}),
    "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n-----BEGIN CERTIFICATE-----\n",
    base64.b64encode(bytes(range(256))).decode(),
    "0123456789abcdef" * 8,
    "30" * 40,
], ids=["ssh words", "oct key set", "odd json", "private bundle", "base64", "hex", "der-like hex"])
def test_ordinary_secrets_still_work(secret):
    assert status(jwt_auth(secret=secret), forge(secret)) == 200


def test_algorithms_may_be_a_generator():
    allowed = jwt_auth(public_key=pem("rsa"), algorithms=(a for a in ["RS512"]))
    assert status(allowed, sign("RS256", "rsa")) == 401
    assert status(jwt_auth(public_key=pem("rsa"), algorithms=(a for a in ["RS512"])), sign("RS512", "rsa")) == 200
    assert status(jwt_auth(secret=SECRET, algorithms=(a for a in ["HS512"])), forge(SECRET, "HS512")) == 200


def test_made_up_kids_on_many_key_sets_leave_the_app_answering():
    release = threading.Event()

    class Slow:
        calls = 0

        def __call__(self, url):
            self.calls += 1
            if self.calls > 1:
                release.wait(5)
            return {"keys": [jwk("p256")]}

    caches = [JWKSCache(fetcher=Slow()) for _ in range(6)]
    app = Cheema(max_concurrency=20)
    for index, cache in enumerate(caches):
        async def handler(claims=Depends(jwt_auth(jwks_url=URL, jwks_cache=cache))):
            return claims

        app.get(f"/r{index}", name=f"r{index}")(handler)

    async def call(path, token):
        sent = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "method": "GET", "path": path, "raw_path": path.encode(), "query_string": b"", "scheme": "http", "server": ("t", 80), "headers": [(b"authorization", f"Bearer {token}".encode())]}
        await app(scope, receive, send)
        return sent[0]["status"]

    async def main():
        good = sign("ES256", "p256")
        for index, cache in enumerate(caches):
            assert await call(f"/r{index}", good) == 200
            _later(cache)
        unknown = sign("ES256", "p256", kid="made-up")
        tasks = [asyncio.create_task(call(f"/r{i % 6}", unknown)) for i in range(120)]
        await asyncio.sleep(0.3)
        for index in range(6):
            assert await asyncio.wait_for(call(f"/r{index}", good), 2) == 200
        release.set()
        assert set(await asyncio.gather(*tasks)) == {401}
        assert security._jwks_waiting == 0

    asyncio.run(main())
