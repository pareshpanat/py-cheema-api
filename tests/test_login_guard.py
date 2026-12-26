import asyncio
import json

import pytest

from cheema import (
    AuditLog,
    Cheema,
    FeatureFlags,
    HTTPError,
    LoginGuard,
    MemoryAttemptStore,
    MemoryAuditSink,
    Model,
    Request,
    averify_password,
    hash_password,
)
from cheema.testing import TestClient


class FakeReq:
    def __init__(self, ip="198.51.100.7"):
        self.scope = {"client": (ip, 5000), "method": "POST", "path": "/login"}


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now

    def tick(self, seconds):
        self.now += seconds


def make(**kwargs):
    clock = Clock()
    return LoginGuard(clock=clock, **kwargs), clock


def fail(guard, times, ip="198.51.100.7", user="ada"):
    for _ in range(times):
        guard.failure(FakeReq(ip), user)


def locked(guard, ip="198.51.100.7", user="ada"):
    if guard.retry_after(FakeReq(ip), user) <= 0:
        return None  # only looking: check() would count a try
    try:
        guard.check(FakeReq(ip), user)
    except HTTPError as exc:
        return exc
    return None


def test_five_failures_lock_the_username_on_that_address_with_retry_after():
    guard, _ = make()
    fail(guard, 4)
    assert locked(guard) is None
    fail(guard, 1)
    err = locked(guard)
    assert err is not None and err.status == 429
    assert err.headers == {"Retry-After": "900"}


def test_other_addresses_and_other_users_are_not_locked_out_by_it():
    guard, _ = make()
    fail(guard, 5)
    assert locked(guard) is not None
    assert locked(guard, ip="203.0.113.9") is None  # the real owner, elsewhere
    assert locked(guard, user="grace") is None  # a different account from the same address


def test_the_lock_ends_and_gives_a_fresh_allowance():
    guard, clock = make()
    fail(guard, 5)
    clock.tick(901)
    assert locked(guard) is None
    fail(guard, 4)
    assert locked(guard) is None  # the old failures were forgotten when the lock was set


def test_failures_outside_the_window_do_not_add_up():
    guard, clock = make()
    for _ in range(4):
        guard.failure(FakeReq(), "ada")
        clock.tick(300)
    guard.failure(FakeReq(), "ada")  # the first two are now older than 15 minutes
    assert locked(guard) is None


def test_success_clears_the_count_for_that_user():
    guard, _ = make()
    fail(guard, 4)
    guard.success(FakeReq(), "ada")
    fail(guard, 4)
    assert locked(guard) is None


def test_retry_after_counts_down():
    guard, clock = make()
    fail(guard, 5)
    clock.tick(600)
    assert locked(guard).headers == {"Retry-After": "300"}
    assert 299 < guard.retry_after(FakeReq(), "ada") <= 300


def test_password_spraying_from_one_address_is_caught():
    guard, _ = make(max_failures_per_ip=10)
    for i in range(10):
        guard.failure(FakeReq("192.0.2.1"), f"user{i}")
    assert locked(guard, ip="192.0.2.1", user="someone-new") is not None
    assert locked(guard, ip="192.0.2.2", user="someone-new") is None


def test_a_slow_attack_on_one_account_from_many_addresses_is_caught():
    guard, _ = make(max_failures_per_user=8)
    for i in range(8):
        guard.failure(FakeReq(f"192.0.2.{i}"), "ada")
    assert locked(guard, ip="198.51.100.99", user="ada") is not None
    assert locked(guard, ip="198.51.100.99", user="grace") is None


def test_a_count_can_be_switched_off_with_none():
    guard, _ = make(max_failures_per_ip=None, max_failures_per_user=None)
    for i in range(100):
        guard.failure(FakeReq(f"192.0.2.{i % 5}"), f"u{i}")
    assert locked(guard, ip="192.0.2.1", user="fresh") is None


def test_usernames_are_normalised():
    guard, _ = make()
    for name in ["ADA", " ada ", "Ada\x00", "ada", "aDa"]:
        guard.failure(FakeReq(), name)
    assert locked(guard) is not None


def test_bad_settings_are_refused():
    with pytest.raises(ValueError):
        LoginGuard(max_failures=0)
    with pytest.raises(ValueError):
        LoginGuard(window=0)


def test_the_store_does_not_grow_without_limit():
    store = MemoryAttemptStore(max_keys=50)
    guard = LoginGuard(store=store, max_failures_per_ip=None, max_failures_per_user=None)
    for i in range(500):
        guard.failure(FakeReq(), f"made-up-{i}")
    assert len(store) <= 60


# -- feature flags -----------------------------------------------------------


def test_with_features_both_parts_start_off():
    flags = FeatureFlags()
    audit = AuditLog(sinks=[MemoryAuditSink()])
    guard, _ = make(features=flags, audit=audit)
    fail(guard, 10)
    assert locked(guard) is None
    assert audit.recorded == 0
    assert flags.enabled("auth.lockout") is False and flags.enabled("auth.login_audit") is False


def test_turning_the_lockout_flag_on_starts_locking_without_a_restart():
    flags = FeatureFlags()
    guard, _ = make(features=flags)
    fail(guard, 10)
    flags.set("auth.lockout", True)
    fail(guard, 5)
    assert locked(guard) is not None
    flags.set("auth.lockout", False)
    assert locked(guard) is None  # off again: the check lets it through


def test_the_flags_can_come_from_the_environment():
    flags = FeatureFlags(environ={"FEATURE_AUTH_LOCKOUT": "true"})
    guard, _ = make(features=flags)
    fail(guard, 5)
    assert locked(guard) is not None


def test_flag_names_can_be_changed():
    flags = FeatureFlags()
    guard, _ = make(features=flags, lockout_flag="login.lock")
    flags.set("login.lock", True)
    fail(guard, 5)
    assert locked(guard) is not None


# -- audit -------------------------------------------------------------------


def audited_guard(**kwargs):
    sink = MemoryAuditSink()
    audit = AuditLog(sinks=[sink])
    guard, clock = make(audit=audit, **kwargs)
    return guard, clock, sink


def test_sign_ins_are_audited_when_an_audit_log_is_given():
    guard, _, sink = audited_guard()
    guard.failure(FakeReq(), "ada", reason="bad_password")
    guard.success(FakeReq(), "ada")
    events = sink.query()
    assert [(e.action, e.outcome, e.actor) for e in reversed(events)] == [
        ("auth.login.failure", "failure", "ada"),
        ("auth.login.success", "success", "ada"),
    ]
    failure = events[-1]
    assert failure.details["reason"] == "bad_password"
    assert failure.ip == "198.51.100.7" and failure.path == "/login"


def test_a_new_lock_is_audited_once_per_scope():
    guard, _, sink = audited_guard()
    fail(guard, 6)
    locks = sink.query(action="auth.lockout")
    assert len(locks) == 1
    assert locks[0].outcome == "denied"
    assert locks[0].details["scope"] == "user_ip"


def test_audit_follows_its_own_flag():
    flags = FeatureFlags()
    guard, _, sink = audited_guard(features=flags)
    guard.failure(FakeReq(), "ada")
    assert len(sink) == 0
    flags.set("auth.login_audit", True)
    guard.failure(FakeReq(), "ada")
    assert len(sink) == 1


def test_audit_works_without_the_lockout():
    flags = FeatureFlags({"auth.login_audit": True})
    guard, _, sink = audited_guard(features=flags)
    fail(guard, 10)
    assert locked(guard) is None
    assert len(sink.query(action="auth.login.failure", limit=50)) == 10


def test_usernames_in_audit_events_are_cleaned_and_no_password_is_ever_recorded():
    guard, _, sink = audited_guard()
    guard.failure(FakeReq(), "ada\n{\"forged\": true}\x00" + "x" * 500)
    event = sink.query()[0]
    assert "\n" not in event.actor and "\x00" not in event.actor
    assert len(event.actor) <= 128
    assert "password" not in str(event.details).lower()


def test_a_broken_audit_log_does_not_change_the_answer():
    class Broken:
        def record_nowait(self, *a, **k):
            raise RuntimeError("disk full")

    guard, _ = make(audit=Broken())
    fail(guard, 5)
    assert locked(guard) is not None


# -- in a real route ----------------------------------------------------------


def test_a_login_route_end_to_end():
    app = Cheema()
    flags = FeatureFlags({"auth.lockout": True, "auth.login_audit": True})
    audit = AuditLog(sinks=[MemoryAuditSink()])
    guard = LoginGuard(features=flags, audit=audit, max_failures=3)
    users = {"ada": hash_password("correct horse", log_n=10, r=8, p=1)}

    class Credentials(Model):
        username: str
        password: str

    @app.post("/login")
    async def login(body: Credentials, req: Request):
        guard.check(req, body.username)
        if not await averify_password(body.password, users.get(body.username)):
            guard.failure(req, body.username)
            raise HTTPError(401, "Wrong username or password")
        guard.success(req, body.username)
        return {"ok": True}

    client = TestClient(app)
    for _ in range(3):
        assert client.post("/login", json={"username": "ada", "password": "nope"}).status_code == 401
    blocked = client.post("/login", json={"username": "ada", "password": "correct horse"})
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) > 0
    # an account that doesn't exist answers exactly like a wrong password, then gets locked too
    assert client.post("/login", json={"username": "nobody", "password": "x"}).status_code == 401
    assert [e.action for e in audit.query(action="auth.lockout")] == ["auth.lockout"]


# -- tries running at the same time -------------------------------------------


def begin(guard, ip="198.51.100.7", user="ada"):
    """check() as a route does it, before the password work. Returns the request, or None if refused."""
    req = FakeReq(ip)
    try:
        guard.check(req, user)
    except HTTPError:
        return None
    return req


def test_parallel_wrong_passwords_get_no_more_than_the_limit():
    app = Cheema()
    guard = LoginGuard()
    stored = hash_password("correct horse", log_n=10, r=8, p=1)
    checked = []

    class Credentials(Model):
        username: str
        password: str

    @app.post("/login")
    async def login(body: Credentials, req: Request):
        guard.check(req, body.username)
        checked.append(body.password)
        if not await averify_password(body.password, stored):
            guard.failure(req, body.username)
            raise HTTPError(401, "Wrong username or password")
        guard.success(req, body.username)
        return {"ok": True}

    async def post(i):
        body = json.dumps({"username": "ada", "password": f"guess-{i}"}).encode()
        sent = []

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "method": "POST", "path": "/login", "query_string": b"",
                 "headers": [(b"content-type", b"application/json")], "client": ("192.0.2.1", 1)}
        await app(scope, receive, send)
        return next(m["status"] for m in sent if m["type"] == "http.response.start")

    async def burst():
        return await asyncio.gather(*[post(i) for i in range(60)])

    statuses = asyncio.run(burst())
    assert sorted(statuses) == [401] * 5 + [429] * 55
    assert len(checked) == 5


def test_a_burst_from_one_address_does_not_lock_the_owner_out():
    guard, _ = make()
    tries = [begin(guard) for _ in range(30)]  # all start before any of them fails
    running = [req for req in tries if req is not None]
    assert len(running) == 5
    for req in running:
        guard.failure(req, "ada")
    assert locked(guard) is not None
    assert begin(guard, ip="203.0.113.9") is not None


def test_parallel_tries_from_many_addresses_stop_at_the_per_user_limit():
    guard, _ = make(max_failures_per_user=8)
    tries = [begin(guard, ip=f"192.0.2.{i}") for i in range(20)]
    assert len([req for req in tries if req is not None]) == 8


def test_a_refusal_for_tries_still_running_does_not_set_a_lock():
    guard, _ = make()
    running = [begin(guard) for _ in range(5)]
    with pytest.raises(HTTPError) as refused:
        guard.check(FakeReq(), "ada")
    assert refused.value.headers == {"Retry-After": "1"}
    assert guard.retry_after(FakeReq(), "ada") == 0.0
    guard.success(running[0], "ada")
    assert begin(guard) is not None


def test_a_try_is_counted_once_between_check_and_failure():
    guard, _ = make()
    counts = []
    for _ in range(5):
        req = begin(guard)
        counts.append(guard.failure(req, "ada"))
    assert counts == [1, 2, 3, 4, 5]
    assert begin(guard) is None


def test_good_sign_ins_do_not_count_against_the_address():
    guard, _ = make(max_failures_per_ip=3)
    for i in range(10):
        req = begin(guard, user=f"user{i}")
        assert req is not None
        guard.success(req, f"user{i}")


def test_a_try_that_reports_nothing_stays_counted_until_the_window_ends():
    guard, clock = make()
    for _ in range(5):
        assert begin(guard) is not None
    assert begin(guard) is None
    clock.tick(901)
    assert begin(guard) is not None
