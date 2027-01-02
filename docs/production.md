# Production mode and security helpers

Production mode checks an app's security settings when it starts and tells you what to fix.
By default it only logs warnings, so an app behaves exactly as it did before. Stricter
protections are there when you opt in:

| Opt-in | What it does |
|---|---|
| `SecurityPolicy(startup_check="refuse")` | stops the app at startup instead of warning, with the list of fixes |
| `SecurityPolicy(deny_by_default=True)` | reports every route without an auth check, unless you mark it `@public`. With `startup_check="refuse"` the app stops for it; with `"warn"` the route still answers |
| `SecurityPolicy(headers=True)` | adds `SecurityHeadersMiddleware` to every response |
| `SecurityPolicy(allowed_hosts=[...])` or `CHEEMA_ALLOWED_HOSTS` | adds `TrustedHostMiddleware` |
| `SecurityPolicy.strict()` | the first three together |

Attackers now scan the internet with AI tools and try weak settings within hours of an app
going live, and many apps are written with AI help that skips security setup. The check makes
those settings visible before an attacker finds them.

The check runs once, when the app starts, so requests cost nothing extra.

## Turning it on

Production mode is on when any of these holds, checked in this order:

| Setting | Example |
|---|---|
| `Cheema(production=True)` (`False` turns it off whatever the environment says) | `app = Cheema(production=True)` |
| `CHEEMA_ENV` is `production` or `prod` (any other value turns it off) | `CHEEMA_ENV=production cheema run main:app` |
| An active config profile is `prod` or `production` | `CHEEMA_PROFILE=prod`, `cheema run --profile prod` |

`cheema run main:app --production` sets `CHEEMA_ENV=production` for you. `app.production` tells
you whether it is on.

Findings are logged as `security.startup_check` events on the `cheema.events` logger (errors at
`ERROR`, the rest at `WARNING`). If you haven't set up logging (no `logging.basicConfig()`,
`Cheema(log_format=...)` or handler of your own), they are printed to standard error with their
fixes, so you still see them. Raising the `cheema` logger's level above them silences them.

## Before you deploy: `cheema security`

```bash
cheema security main:app            # what the startup check finds
cheema security main:app --strict   # as SecurityPolicy.strict() would, routes without auth included
```

prints each finding with its fix, whatever environment you run it in, and exits with code 1 when
a finding is an error. Run it in CI. In code, `app.security_report()` returns the same findings.

## What the check finds

Errors are the findings that `startup_check="refuse"` stops the app for:

| Code | Found when | Fix |
|---|---|---|
| `weak_secret` | a `SessionMiddleware` secret or an HMAC `jwt_auth` secret is shorter than 32 characters, a well-known value such as `changeme`, or repeats a few characters | load a random secret from the environment: `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `cors_any_origin` | `CORSMiddleware` allows every origin (`"*"`, origins left out, or a regex that matches any site) | list your sites in `allow_origins` |
| `docs_public` | `/docs`, `/redoc` or `/openapi.json` is on without `docs_auth` | `Cheema(docs_auth=...)`, turn them off, or `SecurityPolicy(public_docs=True)` for a public API |
| `mcp_without_auth` | `app.add_mcp()` has no `auth` | `add_mcp(auth=jwt_auth(...), resource_url=...)` |
| `mcp_fixed_token` | the MCP endpoint uses `fixed_token_auth`, which is for tests | a real token check |
| `debug_mode` | `CHEEMA_DEBUG` is on, or the app runs under `cheema dev` | serve with `cheema run` |
| `route_without_auth` | only with `deny_by_default=True`: a route has no auth check and isn't public | add an auth dependency or `@public` |

Warnings:

| Code | Found when |
|---|---|
| `no_allowed_hosts` | no host list (`CHEEMA_ALLOWED_HOSTS` or `SecurityPolicy(allowed_hosts=...)`) and no `TrustedHostMiddleware` |
| `no_rate_limit` | no `RateLimitMiddleware` |
| `session_cookie_not_secure` | `SessionMiddleware` without `https_only=True` |
| `field_marker_ignored` | a model field is written with `Body()`, `Query()` or the like, whose limits, alias and "required" a model doesn't apply; use `field()` |
| `annotated_not_validated` | a JSON body route has `Annotated` values that are only checked with `Cheema(validate_annotated=True)` |
| `debug_logging` | the `cheema` logger is at `DEBUG`, which can write request data to logs |
| `actuator_details_public` | `add_actuator(show_details="always")` |
| `mount_without_auth` | only with `deny_by_default=True`: a mounted app has no `auth=` gate |

With `startup_check="refuse"`, an error raises `InsecureSettingsError` during startup, so the
server prints the whole list and stops. If the server skips the lifespan startup, the app runs
the check on its first request and answers 503 until the settings are fixed.
`CHEEMA_SECURITY_CHECK=warn` (or `off`, or `refuse`) overrides `startup_check` without a code
change, for the day you must deploy before you can fix a finding.

`cheema worker`, `cheema cmd` and `cheema mcp` (stdio) serve no HTTP, so they skip the check.

## Deny by default (opt-in)

`SecurityPolicy(deny_by_default=True)` adds the finding `route_without_auth` to the startup check.
Use it with `startup_check="refuse"`, or take `SecurityPolicy.strict()`, which sets both: with
`"warn"`, or `CHEEMA_SECURITY_CHECK=warn`, an unprotected route is logged and still answers.

These count as an auth check on a route:

- `jwt_auth`, `api_key_auth`, `bearer_auth`, the `oauth2_*` helpers, `websocket_token_auth`
  and `websocket_jwt_auth`, on the route or anywhere in its dependencies;
- `require_roles(...)` and `require_scopes(...)`;
- dependencies on the app (`Cheema(dependencies=[...])`) or a router (`APIRouter(dependencies=[...])`);
- your own dependency, or an auth middleware that covers every route, marked with `@auth_check`;
- a `Cheema` app mounted under another with `app.mount(prefix, child, auth=...)`.

`security=[...]` on a route only documents it and doesn't count.

Mark routes that are meant to be open with `@public`, above or below the route decorator, or
list path patterns with `SecurityPolicy(public_paths=["/health", "/public/*"])`:

```python
import os

from cheema import Cheema, Depends, Request, SecurityPolicy, auth_check, jwt_auth, public, require_roles

user = jwt_auth(os.environ["JWT_SECRET"])
app = Cheema(docs_auth=require_roles("admin", user=user), security=SecurityPolicy.strict())

@app.get("/health")
@public
async def health():
    return {"ok": True}

@app.get("/orders")
async def orders(me=Depends(user)):
    ...

@auth_check
async def session_user(request: Request):  # your own check
    ...
```

Say `request: Request` in a dependency of your own. Without the type, `request` is a required query
parameter.

The framework's own routes are already covered: actuator endpoints check their own `auth`,
`add_readiness_route()` is open (it only says up or down), `add_status_route(auth=...)` checks
its gate, and the MCP endpoint checks its `auth`. `add_status_route()` without `auth` is
reported, because it shows the app's routes and middleware to everyone. Static files from
`mount_static()` are treated as public.

A gate (`auth=` or `docs_auth=`) is a function, plain or async, that gets the `Request` and may have
`Depends()` or `Security()` parameters or `yield`. `False` refuses, a `Response` is sent as it is,
and a raised `HTTPError` is sent as that error. A built-in sign-in helper such as `jwt_auth(...)`
refuses when it finds nobody. A function of your own that returns `None` lets the request in, so
return `False` to refuse. See [Gates](access-control.md#gates-auth).

## Security headers (opt-in)

`SecurityPolicy(headers=True)` adds `SecurityHeadersMiddleware` at startup, and you can add it
in any mode with `app.use_asgi(SecurityHeadersMiddleware())`. It sets
`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`,
`Referrer-Policy: strict-origin-when-cross-origin`, `Cross-Origin-Opener-Policy: same-origin`,
a `Permissions-Policy` that turns off camera, microphone, location and payment, a
`Content-Security-Policy` that lets nothing load or frame JSON responses, and
`Strict-Transport-Security` (one year) on HTTPS requests. Replies to requests with an
`Authorization` header get `Cache-Control: no-store` unless they set their own. A header your
route already sets is kept, and `None` leaves one out:
`SecurityPolicy(headers={"frame_options": "SAMEORIGIN"})`.

`SecurityPolicy(allowed_hosts=["api.example.com", "*.example.org"])`, or
`CHEEMA_ALLOWED_HOSTS=api.example.com`, adds `TrustedHostMiddleware`; other `Host` headers get a
400. Both middlewares go just inside `ProxyHeadersMiddleware` when you have one, so they see the
scheme and host your proxy forwarded, and neither is added twice.

Rate limits stay yours to add, because behind a proxy without `ProxyHeadersMiddleware` every client
shares the proxy's address. By default `RateLimitMiddleware` counts each address and path, so every
path has its own allowance. `rate_limit_key` gives each `Authorization` token one bucket for all
paths (it keeps a hash, never the token) and counts anonymous callers by IP address. It doesn't
check the token, so a caller who makes up one each time gets a new bucket each time. Keep a limit
per address as well:

```python
from cheema import ProxyHeadersMiddleware, RateLimitMiddleware, rate_limit_key

app.use_asgi(ProxyHeadersMiddleware(trusted_cidrs=["10.0.0.0/8"]))
app.use_asgi(RateLimitMiddleware(max_requests=600, window_seconds=60, key_func=lambda scope: scope["client"][0]))
app.use_asgi(RateLimitMiddleware(max_requests=300, window_seconds=60, key_func=rate_limit_key))
```

## `SecurityPolicy`

| Field | Default | Meaning |
|---|---|---|
| `startup_check` | `"warn"` | `"refuse"` stops the app on an error; `"off"` skips the check |
| `deny_by_default` | `False` | a route without an auth check or `@public` is an error |
| `public_paths` | `()` | path patterns that count as public |
| `headers` | `False` | add `SecurityHeadersMiddleware`; `True` or a dict of its options |
| `allowed_hosts` | `None` | hosts for `TrustedHostMiddleware`; `None` reads `CHEEMA_ALLOWED_HOSTS` |
| `public_docs` | `False` | don't report the docs without `docs_auth` |
| `ignore` | `()` | finding codes to skip |

`SecurityPolicy.strict(**overrides)` sets `startup_check="refuse"`, `deny_by_default=True` and
`headers=True`, and takes any field to change.

## More security helpers

Each of these is a helper you call or a switch you turn on, so nothing changes until you use it.

### Outbound requests to URLs you were given: `cheema.outbound`

When a user or an agent gives your app a URL to fetch, an attacker can give
`http://169.254.169.254/` (cloud metadata, where server credentials live) or an internal service
instead. `fetch()` stops that server-side request forgery:

```python
from cheema import HTTPError
from cheema.outbound import OutboundBlocked, afetch

try:
    resp = await afetch(user_url, allowed_hosts=["*.example.com"], timeout=5, max_bytes=1_000_000)
except OutboundBlocked as exc:
    raise HTTPError(400, f"That address can't be fetched: {exc.reason}")
except OSError:                       # not reachable, or too slow
    raise HTTPError(502, "That address didn't answer")
```

It resolves the host once, refuses the request if any address is private, loopback, link-local,
multicast or reserved (IPv4, IPv6 and IPv4-mapped), and connects to the address it checked, so DNS
can't swap in a private one in between. Each redirect is checked the same way, and `Authorization`
and cookies aren't sent on to another host, port or scheme (the usual upgrade from `http` to `https`
keeps them).

URLs with user names, replies over `max_bytes` and replies that end too early raise
`OutboundBlocked`. `timeout` is for each wait. `total_timeout` is for the whole call, redirects
included: 30 seconds, or more with a longer `timeout` or a larger `max_bytes`, unless you set it.
Both raise `TimeoutError`, and a host that can't be reached raises another `OSError`.
`schemes=("https",)` requires TLS; `allow_private=True` turns the address check off for trusted
internal services. `fetch()` is the same without `await`.

### Secrets in logs and error replies: `Cheema(redact_secrets=True)`

Hides tokens, API keys, private keys, JWTs, bearer tokens, `password=...` and `"password": "..."`
values, passwords in URLs and card numbers (13 to 19 digits that pass the Luhn check) in log lines
and in `HTTPError` replies. It adds `cheema.logs.RedactingFilter` to the handlers of the root,
`cheema` and `uvicorn` loggers when the app is built and again at startup. It rewrites the message,
exception text and fields added with `extra=` or `log_event()`, and hides a field whose name says it
is one, such as `password` or `api_key`. Use
`install_log_redaction("my.logger")` or `handler.addFilter(RedactingFilter())` for other handlers.
The patterns are the ones in `cheema.llm.redact_secrets`, so they narrow a leak rather than rule one
out.

### Incoming webhooks: `cheema.webhooks`

```python
import json

from cheema.webhooks import verify_webhook

stripe = verify_webhook(os.environ["STRIPE_WEBHOOK_SECRET"], scheme="stripe")

@app.post("/hooks/stripe")
async def stripe_hook(body: bytes = Depends(stripe)):
    event = json.loads(body)
```

The dependency reads the raw body, checks the signature in constant time and returns the body.
Schemes: `"stripe"`, `"github"`, `"slack"`, `"standard"` (Standard Webhooks, sent by Svix, Resend,
Clerk and others) and `"hmac-sha256"` for your own senders (`X-Signature` over
`"<X-Timestamp>.<body>"`; `sign_webhook()` makes the headers). Pass a list of secrets while you
rotate. Missing headers get 400, a bad signature or a timestamp more than `tolerance` seconds (300)
away gets 401, and a delivery already seen in that window gets 409.

Seen deliveries are kept in memory per process. Pass `replay_cache=` a cache backend that the
workers share, such as one on Redis (`app.cache` is in memory unless you gave the app another). Give
it an `add(key, value, ttl=...)` that stores only a new key and returns whether it did, so two
workers can't both take one delivery. GitHub sends no timestamp: a repeat of the same
`X-GitHub-Delivery` or the same signed body within the window gets 409, but one sent again later
can't be told apart, so make the work safe to repeat. The dependency counts as the route's auth for
`deny_by_default`. For your own senders, `id_header=` names a header with an id for each delivery;
without a signed time (`timestamp_header=""`) that id alone tells deliveries apart.

### Uploaded files: `cheema.uploads`

```python
from cheema import File, UploadFile
from cheema.uploads import check_upload, safe_filename

@app.post("/avatars")
async def avatar(file: UploadFile = File()):
    kind = await check_upload(file, allowed=["image/png", "image/jpeg", "image/webp"], max_bytes=2_000_000)
    stored_name = safe_filename(file.filename)
```

- `detect_type()` finds the real type from the file's first bytes (images, PDF, archives, Office
  files, audio and video, executables, HTML, SVG and XML, text), never from its name or
  `Content-Type`, so a script sent as `photo.jpg` comes back as `text/html`. Text that starts with
  an HTML tag counts as HTML, so allow `text/html` as well if you accept Markdown.
- `check_upload()` refuses types outside `allowed` (415; `"image/*"` works) and files over
  `max_bytes` (413), and runs `check_archive()` on ZIP-based files.
- `check_archive()` refuses zip bombs (more than `max_ratio` 100 times smaller than they unpack, for
  the whole archive and each file), archives over `max_total_size` or `max_files`, paths that leave
  the folder, encrypted members, damaged archives and archives inside archives (422), by their name
  or their contents. Documents inside (`.docx`, `.xlsx`, `.jar`...) are fine. It also reads each
  member with a cap, because an archive's directory can understate its sizes.
- `safe_filename()` drops folders and control characters, replaces unusual characters, removes a
  leading dot, prefixes Windows device names and keeps the name within 255 bytes. Store files under
  a name you generate where you can, and keep this one for display.

### Tamper-evident audit log: `AuditLog(chain=True)`

```python
from cheema import SQLiteAuditSink

app.use_audit(sinks=[SQLiteAuditSink("audit.db")], chain_key=os.environ["AUDIT_CHAIN_KEY"])
problems = app.audit.verify()   # [] while the log is intact
```

Each event gets `details["_chain"]` with its `seq`, the previous event's hash and its own hash, so
an edited event, a removed one (a gap) or a reordered one shows up in `verify()` or
`cheema.audit.verify_audit_chain(events, key=...)`, which also takes events read back from a
JSON-lines file. `chain_key` uses HMAC-SHA256, so someone who can edit the store but doesn't have
the key can't recompute the chain; `chain=True` alone uses SHA-256. After a restart the chain
carries on from the newest event in a `SQLiteAuditSink` or `JSONLinesAuditSink` (the in-memory sink
starts over, so keep one of those two when you chain).

`verify()` reads the SQLite table, else the JSON-lines file, else memory. Worker processes can share
one chain in a `SQLiteAuditSink`; give each its own `JSONLinesAuditSink` file. `prune()` notes where
the log now starts, so the rest still verifies; with a `chain_key`, call it on the sink you gave to
the `AuditLog`. Removing the newest events leaves no gap, so copy the latest hash somewhere else
from time to time (a log line, another system) and compare.

## Apps that call a language model: `cheema.llm`

A model can't tell your instructions from instructions hidden in a user's message, a document
or a fetched page, and what it writes back can carry them on into your database, a command or a
page. `cheema.llm` has small, standard-library guards for both directions:

```python
from cheema.llm import UNTRUSTED_NOTICE, check_sql, check_url, redact_secrets, safe_argv, safe_html, untrusted

system = "You answer questions about orders.\n" + UNTRUSTED_NOTICE
prompt = f"Question: {untrusted(question, source='user')}\nPage: {untrusted(page_text, source='web')}"

sql = check_sql(model_sql, tables=["orders", "customers"])  # one read-only SELECT on these tables
argv = safe_argv(model_cmd, allowed_programs=["git"])        # for subprocess.run(argv), never shell=True
url = check_url(model_url, allowed_hosts=["*.example.com"])  # no private addresses or other hosts
html = safe_html(model_reply)                                 # shown as text, never run
log_line = redact_secrets(model_reply)                        # keys and tokens hidden
```

- `untrusted(text, source=...)` wraps text in an `<untrusted>` block whose closing tag carries a
  random id, removes characters that hide text from people (Unicode tag characters, direction
  overrides, zero-width characters) and breaks up lookalike tags, so the text can't end the block
  early. Put `UNTRUSTED_NOTICE` in the system prompt.
- `check_sql(sql, tables=...)` allows one `SELECT` or `WITH ... SELECT` and refuses comments, a
  second statement, writes (including data-changing CTEs, `SELECT INTO` and `FOR UPDATE`) and
  functions that read files, reach the network or sleep. With `tables`, every table the query reads
  must be listed, whether it is named after `FROM`, `JOIN`, `APPLY` or `IN`, quoted, bracketed or in
  parentheses. It also refuses dollar quoting, text that SQL dialects read differently, unusual
  characters outside quotes, files named after `FROM`, and a `WITH` name read in another spelling
  than it was defined in; `strict=False` leaves those checks out, and part of the list of functions.
  It is a check, not a full SQL parser, so give the query's database user read-only rights to those
  tables alone.
- `safe_argv(text, allowed_programs=...)` refuses shell syntax and programs you didn't list, and
  options unless `allow_options=True`, since an option like `--upload-pack=...` can run another
  program.
- `check_url(url, allowed_hosts=..., schemes=("https",))` refuses other schemes (`javascript:`,
  `file:`), user names in the address, `localhost` and local names, and private, loopback,
  link-local and reserved addresses, including the cloud metadata address.
- `safe_html(text)` escapes text for a page. `redact_secrets(text)` hides private keys, cloud and
  API keys, GitHub, Slack and Stripe tokens, JWTs, bearer tokens, `password=...` and
  `"password": "..."` values, passwords in URLs and card numbers; `redact_value()` does the same
  inside dicts and lists.

Each check raises `LLMOutputError` with a reason you can log or send back to the model. They
narrow the damage; they don't make a model trustworthy. Give the model's database user read-only
rights and its tools the least access they need.
