"""Sign-in for agents' users, served by the app itself (OAuth 2.1 with PKCE).

With ``app.add_mcp("/mcp", oauth=OAuthSignIn(...))`` an MCP client given only the endpoint's
address can find the sign-in page, register itself, send its user to it and receive a token
that carries that user's scopes and roles::

    async def check_login(username: str, password: str):
        user = await users.get(username)
        if not await averify_password(password, user and user.password_hash):
            return None
        return {"sub": user.name, "scope": user.scopes, "roles": user.roles}

    sign_in = OAuthSignIn(
        resource_url="https://api.example.com/mcp",
        secret=os.environ["JWT_SECRET"],
        authenticate=check_login,
        scopes={"orders:read": "Read orders", "orders:write": "Change orders"},
    )
    mcp = app.add_mcp("/mcp", oauth=sign_in)

It is for apps that keep their own users. With an identity provider (Auth0, Entra ID,
Keycloak and the like) use ``auth=`` and ``authorization_servers=`` instead.

The endpoints live under the MCP path (``/mcp/oauth/authorize``, ``/token``, ``/register``).
Clients are public (no client secret), PKCE with S256 is required, codes work once, and
refresh tokens are issued only when ``load_user`` can check the user again each time.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import inspect
import json
import re
import secrets
import sqlite3
import threading
import time
from typing import Any, Callable, Iterable, Mapping, Optional, Union
from urllib.parse import parse_qsl, urlencode, urlsplit

from ..deps import Body
from ..errors import HTTPError
from ..logs import log_event
from ..production import _mark_gate
from ..request import Request
from ..response import HTMLResponse, JSONResponse, Response
from ..security import jwt_auth
from .interact import open_state, seal_state

_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_UNSAFE_SCHEMES = {"http", "https", "javascript", "data", "file", "vbscript", "about", "blob"}
_RESERVED = {"iss", "sub", "aud", "exp", "iat", "nbf", "jti", "scope", "scopes", "client_id"}
_SECRET_CLAIM = re.compile(r"passw|secret|hash|api_?key|private", re.IGNORECASE)
_VERIFIER = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_CHALLENGE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_PAGE_TTL = 600
_NO_STORE = [(b"cache-control", b"no-store"), (b"pragma", b"no-cache")]


class MemoryOAuthStore:
    """Codes and refresh tokens, kept in this process. Fine for one worker; with several, use
    ``SQLiteOAuthStore`` or your own object with these three ``async`` methods, where ``pop``
    reads and removes in one step."""

    def __init__(self, max_entries: int = 100_000):
        self.max_entries = int(max_entries)
        self._data: dict[str, tuple[float, dict[str, Any]]] = {}

    async def put(self, key: str, value: dict[str, Any], ttl: float) -> None:
        now = time.time()
        if len(self._data) >= self.max_entries:
            for old in [k for k, (expires, _) in self._data.items() if expires <= now]:
                del self._data[old]
            # Oldest first, but a revocation goes last: dropping one would let a token that
            # was ended be used again.
            spare = max(0, len(self._data) - self.max_entries + 1)
            oldest = sorted(self._data, key=lambda k: k.startswith("revoked:"))  # keeps the order within each
            for old in oldest[:spare]:
                del self._data[old]
        self._data[key] = (now + ttl, value)

    async def get(self, key: str) -> Optional[dict[str, Any]]:
        item = self._data.get(key)
        return item[1] if item is not None and item[0] > time.time() else None

    async def pop(self, key: str) -> Optional[dict[str, Any]]:
        item = self._data.pop(key, None)
        return item[1] if item is not None and item[0] > time.time() else None


class SQLiteOAuthStore:
    """Codes and refresh tokens in a SQLite file that every worker on the machine shares, and
    that keeps refresh tokens across restarts. Values are stored under a hash of the token."""

    def __init__(self, path: str = "cheema_oauth.db"):
        if path == ":memory:":
            raise ValueError("SQLiteOAuthStore needs a file; use MemoryOAuthStore to keep them in memory")
        self.path = path
        self._lock = threading.Lock()
        self._ready = False

    def _run(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        with self._lock:
            conn = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
            try:
                if not self._ready:
                    conn.execute("CREATE TABLE IF NOT EXISTS cheema_oauth (key TEXT PRIMARY KEY, value TEXT NOT NULL, expires REAL NOT NULL)")
                    self._ready = True
                conn.execute("BEGIN IMMEDIATE")
                try:
                    result = fn(conn)
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                conn.execute("COMMIT")
                return result
            finally:
                conn.close()

    async def put(self, key: str, value: dict[str, Any], ttl: float) -> None:
        def write(conn: sqlite3.Connection) -> None:
            now = time.time()
            conn.execute("DELETE FROM cheema_oauth WHERE expires <= ?", (now,))
            conn.execute("INSERT OR REPLACE INTO cheema_oauth VALUES (?, ?, ?)", (key, json.dumps(value), now + ttl))

        await asyncio.to_thread(self._run, write)

    async def get(self, key: str) -> Optional[dict[str, Any]]:
        return await asyncio.to_thread(self._run, lambda conn: _row(conn, key))

    async def pop(self, key: str) -> Optional[dict[str, Any]]:
        def take(conn: sqlite3.Connection) -> Optional[dict[str, Any]]:
            value = _row(conn, key)
            conn.execute("DELETE FROM cheema_oauth WHERE key = ?", (key,))
            return value

        return await asyncio.to_thread(self._run, take)


def _row(conn: sqlite3.Connection, key: str) -> Optional[dict[str, Any]]:
    row = conn.execute("SELECT value FROM cheema_oauth WHERE key = ? AND expires > ?", (key, time.time())).fetchone()
    return json.loads(row[0]) if row else None


class _TokenError(Exception):
    def __init__(self, error: str, description: str):
        super().__init__(description)
        self.error = error
        self.description = description


class OAuthSignIn:
    """An authorization server for one MCP endpoint, using the app's own accounts.

    - ``resource_url``: the public address of the MCP endpoint (https, or http on localhost).
    - ``secret``: at least 32 characters; it signs the access tokens. Give the secret your
      routes' ``jwt_auth`` already uses and they accept these tokens; give another and only
      routes that depend on ``sign_in.auth`` do.
    - ``authenticate(username, password)``: the user's claims (``sub``, ``scope``, ``roles``,
      ...) or ``None``. Everything returned goes into the token, which the client can read.
    - ``load_user(sub)``: the same claims looked up again, or ``None`` when the user may no
      longer sign in. With it, clients get refresh tokens, and each refresh picks up the
      user's current permissions.
    - ``scopes``: the scopes this endpoint knows, as a list or ``{name: what it allows}``. A
      token gets those the client asked for and the user has.
    - ``audiences``: more ``aud`` values for tokens, such as the one your routes check.
    - ``redirect_hosts``: the hosts an https redirect address may be on, such as
      ``["claude.ai"]`` for a hosted client. None are allowed unless named, because anyone can
      register a client, and a link to this sign-in page could otherwise send a user's code to
      their site. ``["*"]`` allows any. ``redirect_schemes`` allows app addresses such as
      ``cursor://``. Loopback addresses (``http://127.0.0.1:port``), which agents on the user's
      own computer use, are always allowed.
    - ``guard``: the ``LoginGuard`` that locks out repeated failures (one is made by default).
    - ``store``: where codes and refresh tokens are kept (``MemoryOAuthStore`` by default).
    """

    def __init__(
        self,
        *,
        resource_url: str,
        secret: str,
        authenticate: Callable[[str, str], Any],
        load_user: Optional[Callable[[str], Any]] = None,
        scopes: Union[Mapping[str, str], Iterable[str]] = (),
        audiences: Iterable[str] = (),
        redirect_hosts: Iterable[str] = (),
        redirect_schemes: Iterable[str] = (),
        access_ttl: int = 3600,
        refresh_ttl: int = 30 * 24 * 3600,
        code_ttl: int = 60,
        title: Optional[str] = None,
        guard: Any = None,
        store: Any = None,
    ):
        parts = urlsplit(resource_url or "")
        if parts.scheme not in ("https", "http") or not parts.netloc or parts.query or parts.fragment:
            raise ValueError("resource_url must be the MCP endpoint's absolute URL with no query or fragment")
        if parts.scheme == "http" and parts.hostname not in _LOOPBACK:
            raise ValueError("resource_url must use https, since passwords and tokens travel over it (http is allowed only for localhost)")
        if not isinstance(secret, str) or len(secret) < 32:
            raise ValueError("secret needs at least 32 characters")
        if not callable(authenticate) or (load_user is not None and not callable(load_user)):
            raise TypeError("authenticate and load_user must be functions")
        if min(access_ttl, refresh_ttl, code_ttl) <= 0:
            raise ValueError("token and code lifetimes must be greater than 0")
        self.resource_url = resource_url.rstrip("/")
        self.issuer = self.resource_url
        self._secret = secret
        self._authenticate = authenticate
        self._load_user = load_user
        if isinstance(scopes, str):
            scopes = scopes.split()
        self.scopes: dict[str, str] = dict(scopes) if isinstance(scopes, Mapping) else {name: name for name in scopes}
        self.audiences = (audiences,) if isinstance(audiences, str) else tuple(audiences)
        if isinstance(redirect_hosts, str):
            redirect_hosts = [redirect_hosts]
        if isinstance(redirect_schemes, str):
            redirect_schemes = [redirect_schemes]
        self.redirect_hosts = {h.lower() for h in redirect_hosts}
        self.redirect_schemes = {s.lower().rstrip(":/") for s in redirect_schemes}
        if self.redirect_schemes & _UNSAFE_SCHEMES:
            raise ValueError(f"redirect_schemes is for app schemes such as 'cursor', not {', '.join(sorted(self.redirect_schemes & _UNSAFE_SCHEMES))}")
        self.access_ttl = int(access_ttl)
        self.refresh_ttl = int(refresh_ttl)
        self.code_ttl = int(code_ttl)
        self.title = title
        self.guard = guard
        self.store = store if store is not None else MemoryOAuthStore()
        self.auth = jwt_auth(secret=secret, issuer=self.issuer, audience=self.resource_url)
        """The dependency that accepts this sign-in's access tokens: ``Depends(sign_in.auth)``."""
        self._server: Any = None

    def derived_key(self, label: str) -> bytes:
        return hmac.new(self._secret.encode("utf-8"), f"cheema.oauth:{label}".encode("ascii"), hashlib.sha256).digest()

    # -- metadata and routes -----------------------------------------------------------------
    def metadata(self) -> dict[str, Any]:
        """The authorization server metadata (RFC 8414)."""
        meta: dict[str, Any] = {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.issuer}/oauth/authorize",
            "token_endpoint": f"{self.issuer}/oauth/token",
            "registration_endpoint": f"{self.issuer}/oauth/register",
            "response_types_supported": ["code"],
            "response_modes_supported": ["query"],
            "grant_types_supported": ["authorization_code", "refresh_token"] if self._load_user else ["authorization_code"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "authorization_response_iss_parameter_supported": True,
        }
        if self.scopes:
            meta["scopes_supported"] = list(self.scopes)
        return meta

    def install(self, server: Any) -> None:
        """Add the sign-in routes for an ``MCPServer``. ``add_mcp(oauth=...)`` calls this."""
        if self._server is not None:
            raise ValueError("one OAuthSignIn serves one MCP endpoint; make another for this one")
        app = server.app
        suffix = urlsplit(self.resource_url).path.rstrip("/")
        if not suffix.endswith(server.path.rstrip("/")):
            raise ValueError(f"resource_url must end with the MCP path {server.path!r}")
        self._server = server
        base = f"{server.path.rstrip('/')}/oauth"
        raw_body = Body(default=b"", media_type="application/octet-stream")

        async def oauth_metadata(req: Request):
            return JSONResponse(self.metadata(), encoders={})

        async def oauth_authorize(req: Request):
            return self._authorize_page(req)

        async def oauth_approve(req: Request, raw: bytes = raw_body):
            return await self._approve(req, raw)

        async def oauth_token(req: Request, raw: bytes = raw_body):
            return await self._token(raw)

        async def oauth_register(req: Request, raw: bytes = raw_body):
            return self._register(raw)

        number = len(app._mcp_servers)
        taken = {(r.method.upper(), r.path) for r in app._routes}
        routes: list[tuple[str, str, Callable[..., Any]]] = [
            ("GET", f"{base}/authorize", oauth_authorize),
            ("POST", f"{base}/authorize", oauth_approve),
            ("POST", f"{base}/token", oauth_token),
            ("POST", f"{base}/register", oauth_register),
            ("GET", f"/.well-known/oauth-authorization-server{suffix}", oauth_metadata),
        ]
        if suffix:
            routes.append(("GET", "/.well-known/oauth-authorization-server", oauth_metadata))
        # Signing in is how a caller gets a token, so app-wide dependencies (often auth) stay
        # off these routes.
        saved, app._dependencies = app._dependencies, []
        try:
            for i, (method, path, handler) in enumerate(routes):
                if (method, path) in taken:
                    continue
                _mark_gate(handler, "public")
                app.route(method, path, name=f"cheema_mcp_oauth_{number}_{i}", include_in_schema=False)(handler)
        finally:
            app._dependencies = saved
        posts = {f"{base}/authorize", f"{base}/token", f"{base}/register"}

        async def _exempt_from_csrf():
            # The token and registration calls carry no cookies, and the sign-in form has its
            # own check, so CSRFMiddleware's header check doesn't belong on them.
            from ..middleware import CSRFMiddleware

            for middleware in app.middleware._asgi_mws:
                if isinstance(middleware, CSRFMiddleware):
                    middleware.exempt_paths |= posts

        app.startup(_exempt_from_csrf)

    # -- clients ------------------------------------------------------------------------------
    def _redirect_allowed(self, uri: Any) -> bool:
        if not isinstance(uri, str) or len(uri) > 2000 or any(ord(c) < 33 or ord(c) > 126 for c in uri):
            return False
        try:
            parts = urlsplit(uri)
            host = (parts.hostname or "").lower()
            parts.port  # noqa: B018 - raises for a port that isn't a number
        except ValueError:
            return False
        if parts.fragment or parts.username or parts.password:
            return False
        if parts.scheme == "https":
            return bool(host) and ("*" in self.redirect_hosts or host in self.redirect_hosts)
        if parts.scheme == "http":
            return host in _LOOPBACK
        return parts.scheme in self.redirect_schemes

    def _register(self, raw: bytes) -> Response:
        """Dynamic client registration (RFC 7591). The client id is a signed record of what
        was registered, so nothing is stored and a flood of registrations costs no memory."""
        try:
            data = json.loads(raw.decode("utf-8")) if len(raw) <= 20_000 else None
        except (ValueError, RecursionError):
            data = None
        if not isinstance(data, dict):
            return _oauth_error("invalid_client_metadata", "send the client's metadata as a JSON object")
        asked = data.get("redirect_uris")
        asked = asked if isinstance(asked, list) and len(asked) <= 10 else []
        # Some clients register every address they might use (Cursor sends three). The ones
        # this server allows are registered, as RFC 7591 lets it, and the rest are dropped.
        uris = [u for u in asked if self._redirect_allowed(u)]
        if len(uris) < len(asked):
            log_event("mcp.oauth_redirect_refused", level=30, redirect_uris=[str(u)[:200] for u in asked if not self._redirect_allowed(u)], message="add the host to OAuthSignIn(redirect_hosts=[...]) or the scheme to redirect_schemes=[...] if you trust it")
        if not uris:
            return _oauth_error("invalid_redirect_uri", "redirect_uris must be loopback http, https on a host this server allows, or an allowed app scheme")
        name = data.get("client_name")
        name = name.strip()[:100] if isinstance(name, str) else ""
        try:
            name.encode("utf-8")
        except UnicodeEncodeError:  # half a surrogate pair: no page could show it
            name = ""
        issued = int(time.time())
        record = base64.urlsafe_b64encode(json.dumps({"r": uris, "n": name, "t": issued}, separators=(",", ":")).encode("utf-8")).rstrip(b"=")
        mac = base64.urlsafe_b64encode(hmac.new(self.derived_key("client"), record, hashlib.sha256).digest()).rstrip(b"=")
        body: dict[str, Any] = {
            "client_id": f"cm1.{record.decode('ascii')}.{mac.decode('ascii')}",
            "client_id_issued_at": issued,
            "redirect_uris": uris,
            "token_endpoint_auth_method": "none",
            "grant_types": self.metadata()["grant_types_supported"],
            "response_types": ["code"],
        }
        if name:
            body["client_name"] = name
        return JSONResponse(body, status=201, headers=list(_NO_STORE), encoders={})

    def _client(self, client_id: Any) -> Optional[dict[str, Any]]:
        if not isinstance(client_id, str) or client_id.count(".") != 2 or not client_id.startswith("cm1.") or not client_id.isascii():
            return None
        _, record, mac = client_id.split(".")
        good = base64.urlsafe_b64encode(hmac.new(self.derived_key("client"), record.encode("ascii"), hashlib.sha256).digest()).rstrip(b"=")
        if not hmac.compare_digest(mac.encode("ascii"), good):
            return None
        data = json.loads(base64.urlsafe_b64decode(record + "=" * (-len(record) % 4)))
        return {"redirect_uris": data["r"], "name": data["n"]}

    def _registered_redirect(self, client: dict[str, Any], uri: str) -> bool:
        if not self._redirect_allowed(uri):
            return False
        if uri in client["redirect_uris"]:
            return True
        parts = urlsplit(uri)
        if parts.scheme != "http" or parts.hostname not in _LOOPBACK:
            return False
        # A native app's loopback port is chosen at sign-in time (RFC 8252).
        wanted = (parts.scheme, parts.hostname, parts.path, parts.query)
        return any((r.scheme, r.hostname, r.path, r.query) == wanted for r in map(urlsplit, client["redirect_uris"]))

    # -- the sign-in page ---------------------------------------------------------------------
    def _redirect(self, redirect_uri: str, params: dict[str, Optional[str]], *, status: int = 302, cookie: Optional[str] = None) -> Response:
        query = urlencode({k: v for k, v in {**params, "iss": self.issuer}.items() if v is not None})
        location = f"{redirect_uri}{'&' if urlsplit(redirect_uri).query else '?'}{query}"
        headers = [(b"location", location.encode("latin-1")), (b"content-length", b"0"), *_NO_STORE]
        if cookie:
            headers.append((b"set-cookie", cookie.encode("latin-1")))
        return Response(status=status, headers=headers, body=b"")

    def _authorize_page(self, req: Request) -> Response:
        pairs = parse_qsl((req.scope.get("query_string") or b"").decode("latin-1"), keep_blank_values=True)
        query = dict(pairs)
        if len(query) != len(pairs):
            return _error_page("The sign-in request repeats a parameter.")
        client = self._client(query.get("client_id"))
        redirect_uri = query.get("redirect_uri", "")
        if client is None or not self._registered_redirect(client, redirect_uri):
            # nowhere safe to send the browser, so the problem is shown here
            if client is not None:
                log_event("mcp.oauth_redirect_refused", level=30, redirect_uris=[redirect_uri[:200]], message="not registered: if you trust it, add the host to OAuthSignIn(redirect_hosts=[...]) or the scheme to redirect_schemes=[...]")
            return _error_page("This sign-in request doesn't come from a registered app. Start again from your agent.")
        state = query.get("state")

        def refuse(error: str, description: str) -> Response:
            return self._redirect(redirect_uri, {"error": error, "error_description": description, "state": state})

        if query.get("response_type") != "code":
            return refuse("unsupported_response_type", "only response_type=code is supported")
        challenge = query.get("code_challenge", "")
        if query.get("code_challenge_method") != "S256" or not _CHALLENGE.match(challenge):
            return refuse("invalid_request", "PKCE with code_challenge_method=S256 is required")
        resource = query.get("resource")
        if resource is not None and resource.rstrip("/") != self.resource_url:
            return refuse("invalid_target", "this server only issues tokens for its own MCP endpoint")
        asked = query.get("scope", "").split()
        if self.scopes:
            asked = [s for s in asked if s in self.scopes] if asked else list(self.scopes)
        nonce = secrets.token_urlsafe(18)
        transaction = seal_state(
            self.derived_key("page"),
            {"c": query["client_id"], "r": redirect_uri, "s": state, "h": challenge, "sc": asked, "n": nonce},
            ttl=_PAGE_TTL,
        )
        return self._page(req, client, redirect_uri, asked, transaction, cookie=self._cookie(nonce, _PAGE_TTL))

    def _cookie(self, nonce: str, max_age: int) -> str:
        parts = urlsplit(self.resource_url)
        secure = "; Secure" if parts.scheme == "https" else ""
        value = nonce if max_age else ""
        return f"cheema_signin_{nonce[:10]}={value}; Path={parts.path}/oauth/authorize; Max-Age={max_age}; HttpOnly; SameSite=Lax{secure}"

    def _page(self, req: Request, client: dict[str, Any], redirect_uri: str, scopes: list[str], transaction: str, *, cookie: Optional[str] = None, problem: str = "", status: int = 200) -> Response:
        app_name = self.title or getattr(self._server.app, "_title", "this app")
        target = urlsplit(redirect_uri)
        if target.scheme == "http":
            where = "an app on this computer"
        elif target.scheme == "https":
            where = target.hostname or redirect_uri
        else:
            where = f"the {target.scheme} app on this computer"
        e = html.escape
        permissions = "".join(f"<li>{e(self.scopes.get(s, s))}</li>" for s in scopes)
        permissions = f"<p>It asks to:</p><ul>{permissions}</ul>" if permissions else "<p>It will act with your account's permissions.</p>"
        warning = f'<p class="problem" role="alert">{e(problem)}</p>' if problem else ""
        body = f"""<h1>Sign in to {e(app_name)}</h1>
<p><strong><bdi>{e(client['name'] or 'An app that gave no name')}</bdi></strong> wants to use {e(app_name)} for you.</p>
<p>After you sign in you go back to <strong>{e(where)}</strong>. Only continue if you started this.</p>
{permissions}
{warning}
<form method="post" action="">
<input type="hidden" name="transaction" value="{e(transaction)}">
<label>Username <input name="username" autocomplete="username" required></label>
<label>Password <input name="password" type="password" autocomplete="current-password" required></label>
<button type="submit" name="decision" value="allow">Sign in and allow</button>
<button type="submit" name="decision" value="deny" formnovalidate class="quiet">Cancel</button>
</form>"""
        return _html_page(f"Sign in to {app_name}", body, status=status, cookie=cookie)

    async def _approve(self, req: Request, raw: bytes) -> Response:
        form = dict(parse_qsl(raw.decode("utf-8", "replace"), keep_blank_values=True))
        data = open_state(self.derived_key("page"), form.get("transaction"))
        expired = "This sign-in page has expired or was opened twice. Start again from your agent."
        if data is None:
            return _error_page(expired)
        nonce = data["n"]
        if not hmac.compare_digest(req.cookies.get(f"cheema_signin_{nonce[:10]}", "").encode("utf-8"), nonce.encode("ascii")):
            return _error_page(expired)
        client = self._client(data["c"])
        redirect_uri = data["r"]
        if client is None or not self._registered_redirect(client, redirect_uri):
            return _error_page(expired)
        done = self._cookie(nonce, 0)
        if form.get("decision") != "allow":
            return self._redirect(redirect_uri, {"error": "access_denied", "state": data["s"]}, status=303, cookie=done)
        username, password = form.get("username", ""), form.get("password", "")
        guard = self._login_guard()

        def again(message: str, status: int) -> Response:
            return self._page(req, client, redirect_uri, data["sc"], form["transaction"], problem=message, status=status)

        try:
            guard.check(req, username)
        except HTTPError as exc:
            return again("Too many failed sign-ins. Wait a while and try again.", exc.status)
        try:
            claims = await _call(self._authenticate, username, password) if username and password else None
        except BaseException:
            guard.failure(req, username, reason="error")
            raise
        if not claims:
            guard.failure(req, username)
            return again("Wrong username or password.", 401)
        guard.success(req, username)
        subject, extra, held = self._claims(claims, username)
        granted = [s for s in data["sc"] if s in held] if (self.scopes or data["sc"]) else held
        code = secrets.token_urlsafe(32)
        await self.store.put(
            f"code:{_hash(code)}",
            {"client": data["c"], "redirect": redirect_uri, "challenge": data["h"], "sub": subject, "claims": extra, "scope": granted, "family": secrets.token_urlsafe(16), "resource": self.resource_url},
            self.code_ttl,
        )
        return self._redirect(redirect_uri, {"code": code, "state": data["s"]}, status=303, cookie=done)

    def _login_guard(self) -> Any:
        if self.guard is None:
            from ..login_guard import LoginGuard

            self.guard = LoginGuard(audit=getattr(self._server.app, "_audit", None))
        return self.guard

    def _claims(self, claims: Any, fallback_subject: str) -> tuple[str, dict[str, Any], list[str]]:
        if not isinstance(claims, Mapping):
            raise TypeError("authenticate() and load_user() return a dict of claims or None")
        leaky = sorted(k for k in claims if _SECRET_CLAIM.search(str(k)))
        if leaky:
            raise ValueError(f"these claims look secret and the client can read the token; don't return them: {', '.join(leaky)}")
        raw = claims.get("scope", claims.get("scopes")) or []
        held = raw.split() if isinstance(raw, str) else [str(s) for s in raw]
        if self.scopes:
            held = [s for s in held if s in self.scopes]
        subject = str(claims.get("sub") or fallback_subject)
        return subject, {k: v for k, v in claims.items() if k not in _RESERVED}, held

    # -- tokens -------------------------------------------------------------------------------
    async def _token(self, raw: bytes) -> Response:
        form = dict(parse_qsl(raw.decode("utf-8", "replace"), keep_blank_values=True))
        try:
            client_id = form.get("client_id")
            if self._client(client_id) is None:
                raise _TokenError("invalid_client", "unknown client_id")
            resource = form.get("resource")
            if resource is not None and resource.rstrip("/") != self.resource_url:
                raise _TokenError("invalid_target", "this server only issues tokens for its own MCP endpoint")
            grant = form.get("grant_type")
            if grant == "authorization_code":
                body = await self._exchange_code(form, str(client_id))
            elif grant == "refresh_token" and self._load_user is not None:
                body = await self._refresh(form, str(client_id))
            else:
                raise _TokenError("unsupported_grant_type", "use authorization_code, or refresh_token when one was issued")
        except _TokenError as exc:
            return _oauth_error(exc.error, exc.description)
        return JSONResponse(body, headers=list(_NO_STORE), encoders={})

    async def _exchange_code(self, form: dict[str, str], client_id: str) -> dict[str, Any]:
        code = _hash(form.get("code", ""))
        # Marked as used before it is taken, so of two requests at the same moment the second
        # is always noticed.
        grant = self._own(await self.store.get(f"code:{code}"), "code")
        if grant is not None:
            await self.store.put(f"used:{code}", {"family": grant["family"]}, self.refresh_ttl)
            grant = await self.store.pop(f"code:{code}")
        if grant is None:
            used = await self.store.get(f"used:{code}")
            if used is not None:  # someone is replaying a code: end what it started
                await self.store.put(f"revoked:{used['family']}", {}, self.refresh_ttl)
                log_event("mcp.oauth_code_reused", level=40)
            raise _TokenError("invalid_grant", "the code is wrong, expired or already used")
        verifier = form.get("code_verifier", "")
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("utf-8")).digest()).rstrip(b"=").decode("ascii")
        if not _VERIFIER.match(verifier) or not hmac.compare_digest(challenge, grant["challenge"]):
            raise _TokenError("invalid_grant", "code_verifier doesn't match")
        if grant["client"] != client_id or grant["redirect"] != form.get("redirect_uri"):
            raise _TokenError("invalid_grant", "the code was issued to another client or redirect address")
        body = self._access_token(grant["sub"], grant["claims"], grant["scope"], client_id)
        if self._load_user is not None:
            body["refresh_token"] = await self._refresh_token(grant, client_id, time.time() + self.refresh_ttl)
        return body

    def _own(self, grant: Optional[dict[str, Any]], what: str) -> Optional[dict[str, Any]]:
        """``grant``, unless another endpoint that shares this store made it. That one's is left
        in place, and ones stored before they named their endpoint count as this one's."""
        if grant is not None and grant.get("resource", self.resource_url) != self.resource_url:
            raise _TokenError("invalid_grant", f"the {what} was issued for another MCP endpoint")
        return grant

    async def _refresh_token(self, grant: dict[str, Any], client_id: str, expires: float) -> str:
        token = secrets.token_urlsafe(32)
        await self.store.put(
            f"refresh:{_hash(token)}",
            {"client": client_id, "sub": grant["sub"], "scope": grant["scope"], "family": grant["family"], "expires": expires, "resource": self.resource_url},
            max(1.0, expires - time.time()),
        )
        return token

    async def _refresh(self, form: dict[str, str], client_id: str) -> dict[str, Any]:
        digest = _hash(form.get("refresh_token", ""))
        grant = self._own(await self.store.get(f"refresh:{digest}"), "refresh token")
        if grant is not None:
            await self.store.put(f"rotated:{digest}", {"family": grant["family"]}, self.refresh_ttl)
            grant = await self.store.pop(f"refresh:{digest}")
        if grant is None:
            used = await self.store.get(f"rotated:{digest}")
            if used is not None:  # an old token came back, so a copy may be in other hands
                await self.store.put(f"revoked:{used['family']}", {}, self.refresh_ttl)
                log_event("mcp.oauth_refresh_reused", level=40)
            raise _TokenError("invalid_grant", "the refresh token is wrong, expired or already used")
        if await self.store.get(f"revoked:{grant['family']}") is not None:
            raise _TokenError("invalid_grant", "this sign-in was ended; sign in again")
        if grant["client"] != client_id:
            raise _TokenError("invalid_grant", "the refresh token was issued to another client")
        assert self._load_user is not None
        try:
            claims = await _call(self._load_user, grant["sub"])
        except BaseException:
            # The account couldn't be looked up, which says nothing about the token: put it
            # back, or the client's next try would look like a stolen copy and end the sign-in.
            await self.store.put(f"refresh:{digest}", grant, max(1.0, grant["expires"] - time.time()))
            await self.store.pop(f"rotated:{digest}")
            raise
        if not claims:
            raise _TokenError("invalid_grant", "this account can no longer sign in")
        subject, extra, held = self._claims(claims, grant["sub"])
        if subject != grant["sub"]:
            raise _TokenError("invalid_grant", "this account can no longer sign in")
        # The first grant is the ceiling; permissions removed since then drop out.
        scope = [s for s in grant["scope"] if s in held]
        wanted = form.get("scope", "").split()
        if wanted:
            scope = [s for s in scope if s in wanted]
        body = self._access_token(subject, extra, scope, client_id)
        body["refresh_token"] = await self._refresh_token(grant, client_id, grant["expires"])
        return body

    def _access_token(self, subject: str, claims: dict[str, Any], scope: list[str], client_id: str) -> dict[str, Any]:
        now = int(time.time())
        audience: Any = [self.resource_url, *self.audiences] if self.audiences else self.resource_url
        payload = {**claims, "iss": self.issuer, "sub": subject, "aud": audience, "iat": now, "exp": now + self.access_ttl, "jti": secrets.token_urlsafe(12), "client_id": client_id, "scope": " ".join(scope)}
        head = _b64json({"alg": "HS256", "typ": "at+jwt"})
        signed = f"{head}.{_b64json(payload)}"
        signature = base64.urlsafe_b64encode(hmac.new(self._secret.encode("utf-8"), signed.encode("ascii"), hashlib.sha256).digest()).rstrip(b"=")
        return {"access_token": f"{signed}.{signature.decode('ascii')}", "token_type": "Bearer", "expires_in": self.access_ttl, "scope": " ".join(scope)}


async def _call(fn: Callable[..., Any], *args: Any) -> Any:
    if inspect.iscoroutinefunction(fn):
        return await fn(*args)
    result = await asyncio.to_thread(fn, *args)  # password hashing must not stall other requests
    return await result if inspect.isawaitable(result) else result


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _b64json(value: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode("utf-8")).rstrip(b"=").decode("ascii")


def _oauth_error(error: str, description: str) -> Response:
    return JSONResponse({"error": error, "error_description": description}, status=400, headers=list(_NO_STORE), encoders={})


def _error_page(message: str) -> Response:
    return _html_page("Sign-in stopped", f"<h1>Sign-in stopped</h1><p>{html.escape(message)}</p>", status=400)


def _html_page(title: str, body: str, *, status: int = 200, cookie: Optional[str] = None) -> Response:
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:26rem;margin:3rem auto;padding:0 1rem}}label{{display:block;margin:.75rem 0}}
input{{display:block;width:100%;box-sizing:border-box;padding:.5rem;font:inherit}}button{{padding:.5rem 1rem;font:inherit;margin-right:.5rem}}
.quiet{{background:none;border:1px solid}}.problem{{color:#b00020}}</style></head><body>
{body}
</body></html>"""
    headers = [
        *_NO_STORE,
        (b"content-security-policy", b"default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'"),
        (b"x-frame-options", b"DENY"),
        (b"referrer-policy", b"no-referrer"),
        (b"x-content-type-options", b"nosniff"),
    ]
    if cookie:
        headers.append((b"set-cookie", cookie.encode("latin-1")))
    return HTMLResponse(page, status=status, headers=headers)
