# Sign-in security

The pieces a sign-in route needs: hashing passwords, giving a signed-in visitor a new session,
locking out repeated failures and recording sign-ins in the audit log. Standard library only.

py-cheema-api doesn't have users or a login route of its own: you write that, with your own user
table. These helpers are the parts that are easy to get wrong.

## Hash passwords

```python
from cheema import hash_password, verify_password, needs_rehash

stored = hash_password("correct horse battery staple")   # keep this string in your user table
verify_password("correct horse battery staple", stored)  # True
verify_password("wrong", stored)                         # False
```

`hash_password` uses scrypt from the standard library with a new random salt on every call, so
two people with the same password get different strings. The result is one string in the
[PHC format](https://github.com/P-H-C/phc-string-format/blob/master/phc-sf-spec.md),
`$scrypt$ln=16,r=8,p=2$<salt>$<hash>`, that holds the settings it was made with. Store it in a text column; never store the
password.

- **Slow on purpose.** The defaults (cost `2**16`, block size 8, parallelism 2, from OWASP's
  password storage guidance) take about a quarter of a second and 64 MiB of memory. That is what
  makes guessing a stolen database slow. Change them with `hash_password(pw, log_n=17)`.
- **In an `async` handler** use `await ahash_password(...)` and `await averify_password(...)`.
  They run the work in a thread; the plain versions would stop every other request while they
  run.
- **Unknown users.** `verify_password(password, None)` does the same work and returns `False`,
  so a missing account isn't faster to refuse than a wrong password. Pass `user and user["hash"]`.
- **Bad stored values** (empty, damaged, another algorithm's) give `False`, not an exception. A
  stored value that asks for absurd settings is refused too.
- **Longer than 1,024 bytes** is refused: `hash_password` raises `ValueError`, and
  `verify_password` returns `False`.

### Raise the cost later

Check after each good sign-in and save a stronger hash when the settings have moved on:

```python
if verify_password(password, user["hash"]):
    if needs_rehash(user["hash"]):
        user["hash"] = hash_password(password)   # write it back to your table
```

`needs_rehash(stored, log_n=17)` is `True` for anything made with weaker settings than those you
pass (the defaults when you pass none), and for a damaged value.

> **Note:** Hashes made by other libraries (bcrypt, Argon2, plain SHA-256) aren't read by
> `verify_password`. To move over, check the old hash with the old library on each sign-in and,
> when it matches, store `hash_password(password)`.

## New session on sign-in

A session that lives on the server (`SessionMiddleware(..., backend=...)`) keeps the same id
from the first visit to the last. If an attacker can plant their own session cookie in a victim's
browser (from a sibling subdomain, or over plain HTTP), the victim's sign-in would then belong to
the attacker's cookie too. This is *session fixation*. Call `rotate_session()` when someone signs
in, and again when their rights change (becoming an admin, say):

```python
req.rotate_session()                       # new id; the data stays, the old id stops working
req.set_session_value("user", username)
```

Without a `backend` the cookie holds the data and is signed again on every change, so planting
one doesn't help an attacker, and `rotate_session()` only makes sure the cookie is sent again.

## Lock out repeated failures

`LoginGuard` counts failed sign-ins and answers `429 Too Many Requests` with a `Retry-After`
header while someone is locked out. It doesn't touch passwords or users, so it fits any login
route. Both the lockout and the audit part are off until you turn them on.

```python
from cheema import (
    Cheema, HTTPError, LoginGuard, MemorySessionBackend, Model, Request,
    SessionMiddleware, averify_password, hash_password,
)

app = Cheema()
app.use_asgi(SessionMiddleware(secret_key="change-me-" * 5, backend=MemorySessionBackend()))
guard = LoginGuard(audit=app.audit, features=app.features)

users = {"ada": {"hash": hash_password("correct horse battery staple")}}


class Credentials(Model):
    username: str
    password: str


@app.post("/login")
async def login(body: Credentials, req: Request):
    guard.check(req, body.username)                  # 429 while locked; counts this try
    user = users.get(body.username)
    if not await averify_password(body.password, user and user["hash"]):
        guard.failure(req, body.username)
        raise HTTPError(401, "Wrong username or password")
    guard.success(req, body.username)                # clears this user's count
    req.rotate_session()
    req.set_session_value("user", body.username)
    return {"ok": True}
```

Call `check()` once, before the password is looked at, then `failure()` or `success()`.
`check()` is where a try is counted, so requests sent at the same moment share one allowance:
with the default of 5, a sixth parallel guess gets `429` before its password is checked. A try
that reports neither result (your handler raised in between, say) stays counted as a failed one
until it is older than `window`.

Turn the parts on when you are ready, without a code change:

| Flag | Turns on | Switch it on with |
|---|---|---|
| `auth.lockout` | `check()` counting tries and refusing locked sign-ins, and `failure()` setting the lock | `app.features.set("auth.lockout", True)`, the environment variable `FEATURE_AUTH_LOCKOUT=true`, or `"auth.lockout" = true` under `[features]` in your config |
| `auth.login_audit` | audit events for failures, successes and new locks | `FEATURE_AUTH_LOGIN_AUDIT=true` and the same other ways |

See [Feature flags](feature-flags.md). Without `features=`, both parts are on for as long as you
call the guard (the audit part only if you pass `audit=`). If you rename the flags, pass
`lockout_flag=` and `audit_flag=`.

### What counts as too many

Failures are counted in `window` seconds (default 900, fifteen minutes). Three counts run side
by side, so one noisy client can't lock out everyone, and a slow attack from many addresses is
still caught:

| Setting | Counts | Default |
|---|---|---|
| `max_failures` | the same username from the same address | 5 |
| `max_failures_per_ip` | any usernames from one address (password spraying) | 30 |
| `max_failures_per_user` | one username from any address (a botnet) | 25 |

Reaching one locks that count for `lockout` seconds (default 900) and gives a fresh allowance
afterwards. Pass `None` to switch a count off. Names are compared without case and with
control characters removed.

> **Warning:** Locking by username alone lets a stranger lock *you* out by failing on purpose.
> That is why the default lock is per username *and* address, and the per-user lock needs 25
> failures.

Behind a proxy, put `ProxyHeadersMiddleware` first so the address is the visitor's, not the
proxy's. Otherwise every visitor shares one address count.

### Several workers

`MemoryAttemptStore`, the default, keeps counts in the process. With four workers an attacker gets
four times the allowance. To share counts, pass `store=` any object with these five methods and
keep the counts in Redis or your database. `hit` must record and count in one atomic step, or
parallel requests can slip past the limit:

```python
class SharedStore:
    def hit(self, key: str, window: float, now: float) -> int: ...   # record a try; return tries in the last `window` seconds
    def release(self, key: str, at: float) -> None: ...              # remove one try recorded at time `at`
    def lock(self, key: str, until: float) -> None: ...              # lock `key` until then and forget its failures
    def locked_until(self, key: str, now: float) -> float: ...       # the unlock time, or 0.0
    def reset(self, key: str) -> None: ...
```

## Audit sign-ins

With `audit=app.audit` and `auth.login_audit` on, the guard records:

| Action | Outcome | When |
|---|---|---|
| `auth.login.failure` | `failure` | `guard.failure()`; `details` has `reason` and `failures` |
| `auth.login.success` | `success` | `guard.success()` |
| `auth.lockout` | `denied` | a lock is set; `details` has `scope` (`user_ip`, `ip` or `user`) and `seconds` |

The username is the actor, cut to 128 characters with control characters removed, so a crafted
name can't forge a log line. Passwords are never passed to the guard, so they can't be logged.
Refused attempts while locked aren't recorded one by one, so an attacker can't fill the log. Find
sign-ins with `app.audit.query(action="auth.login.*")`; see [Audit events](audit.md).

A failure reported with `guard.failure(...)` is counted only while `auth.lockout` is on, so with only the
audit flag on, `failures` is `0`.

## Limits

- None of this replaces rate limiting for the whole API, strong passwords or two-factor sign-in.
  `RateLimitMiddleware` counts each address and path by default; pass `key_func=` for one count per
  caller (see [Production mode](production.md#security-headers-opt-in)).
- A lock tells an attacker the account exists and was tried. Your 401 message should be the same
  for a wrong password and an unknown user, as above.
