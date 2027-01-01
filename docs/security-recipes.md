# py-cheema-api Security Recipes

## API key authentication
- Use `api_key_auth("X-API-Key")`
- Inject with `Depends(...)`. It returns the key and only checks that one was sent: compare it yourself
- Fail closed on missing key

## Bearer token auth
- Use `bearer_auth()`
- Validate token format and enforce `Authorization: Bearer ...`

## JWT auth (HS256/JWKS)
- Use `jwt_auth(...)` for token validation
- Enforce issuer/audience/expiry; tokens with no `exp` claim get a 401 unless you pass `require_exp=False`
- Prefer key rotation + `kid` for asymmetric verification paths. A new `kid` downloads the key set again (at most once every 30 seconds per cache), so a rotated key works without a restart
- RSA, EC and EdDSA keys work from `public_key=` or `jwks_url=`; see [JWT keys and algorithms](api-reference.md#jwt-keys-and-algorithms)
- Pass a public key as `public_key=`, never as a shared `secret=`

## OAuth2 scopes
- Use `oauth2_bearer(...)`
- Use `oauth2_authorization_code(...)` for user-agent/browser login flows
- Use `oauth2_client_credentials(...)` for service-to-service flows
- Enforce scopes via `Security(dep, scopes=[...])`
- Keep scope mapping in OpenAPI for client generation

## Session cookies
- Use `SessionMiddleware(secret_key=...)`
- Set `https_only=True` in production
- Use `SameSite` and bounded `max_age`

## CSRF protection
- Use `CSRFMiddleware(...)` together with `SessionMiddleware(...)`
- Expose token from a safe endpoint (for example `GET /csrf`) using `req.csrf_token`
- Send token back on unsafe methods in `X-CSRF-Token`
- Optional route-level checks: `Depends(csrf_protect())`

## Host and transport hardening
- Use `TrustedHostMiddleware([...])`
- With `HTTPSRedirectMiddleware`, pass `allowed_hosts=[...]` so a forged `Host` header gets a 400 instead of a redirect to another site
- Terminate TLS at edge and pass secure headers safely

## Docs pages
- `/docs` and `/redoc` load exact Swagger UI and ReDoc versions from the CDN with integrity hashes, so the browser refuses a file that was changed
- A custom `swagger_js_url`, `swagger_css_url` or `redoc_js_url` gets no hash; use `app.enable_docs_self_host("docs-assets")` to serve the files yourself instead. The folder must hold `swagger-ui-bundle.js`, `swagger-ui.css` and `redoc.standalone.js`

## WebSocket auth patterns
- Token in query/header via dependency
- Fail with policy close (`1008`) for unauthorized connections
- Use subprotocol allow-lists where relevant

## Production mode
- `CHEEMA_ENV=production` (or a `prod` profile) logs a warning at startup for weak secrets, open CORS, public docs, MCP without auth and more. `SecurityPolicy.strict()` refuses to start instead, requires auth on every route unless `@public`, and adds security headers. See [Production mode](production.md).
- `cheema.llm` guards apps that call a language model: mark user and fetched text as untrusted, and check model output before it reaches SQL, a command, a URL or a page.

## Recommended defaults
- Keep request size limits strict
- Keep multipart file/part/field limits explicit
- Log security decisions with request IDs

For passwords, new sessions on sign-in and lockout after repeated failures, see [Sign-in security](login-security.md).
