# API Compatibility And Stability Policy

## Status
- Current maturity: v1.5.3.
- Public API stabilized under SemVer as of `v1.0.0`; see `README.md` "What's New" for release-by-release changes.

## Public API Surface
The following are treated as public API:
- Symbols exported from `cheema/__init__.py`.
- Route decorators and runtime hooks on `Cheema` and `APIRouter`.
- Dependency marker and security helper APIs documented in `README.md`.
- OpenAPI output contract fields that are documented by py-cheema-api.
- Production mode, added in v1.2.1: `Cheema(production=..., security=...)`, `SecurityPolicy`, `public`, `auth_check`, `SecurityHeadersMiddleware`, `rate_limit_key`, `app.security_report()`, the `cheema security` command and the `CHEEMA_ENV`, `CHEEMA_SECURITY_CHECK` and `CHEEMA_ALLOWED_HOSTS` variables. Defaults never change how an app answers: stricter behaviour is opt-in through `SecurityPolicy`. Finding codes are stable; new checks may be added in minor releases.
- Sign-in helpers, added in v1.2.2: `hash_password`, `verify_password`, `needs_rehash`, `ahash_password`, `averify_password`, `Request.rotate_session()`, `LoginGuard` and `MemoryAttemptStore`, and the feature flags `auth.lockout` and `auth.login_audit` (off by default). Nothing else changes how an app answers.
- Added in v1.3.0: `BackgroundTasks`, `basic_auth`, `HTTPBasicCredentials`, `api_key_query`, `api_key_cookie`, `OAuth2PasswordRequestForm`, the new route options and `Cheema` settings in `docs/api-reference.md`, and test client `files=` and `follow_redirects=`. This release also changes some replies by default to fix data leaks and silent failures; `README.md` lists them under "Upgrading from 1.2.2".
- Added in v1.4.0: `cheema.mcp`'s `Progress`, `mcp_progress`, `Elicit`, `mcp_elicit`, `OAuthSignIn`, `MemoryOAuthStore` and `SQLiteOAuthStore`, the `oauth=`, `elicitation_timeout=` and `state_secret=` options of `add_mcp()`, and `progress=` and `answer=` on `MCPTestClient.call_tool()`.
- Added in v1.5.0: `Cheema(stop_streams_on_disconnect=...)` and `StreamingResponse.stop_on_disconnect`, both off by default, and `Cheema(resolve_later_response_models=...)`, on by default, `check_sql(strict=...)`, on by default, `ResponseCacheMiddleware(private_headers=...)` and `model_config = {"class_var_fields": True}`. The response caches store less and `app.use()` takes the app's ASGI middleware. This release also changes some behaviour by default to fix data leaks and other bugs; `README.md` lists each change under "Breaking changes, upgrading from 1.4.0".
- Added in v1.5.3, the last 1.5.x release, for its bug fixes: `Subscriber` in the exports, `fetch(total_timeout=...)`, `stop_timeout=` on the brokers, `InMemoryJobQueue(keep_finished=...)`, `ConnectionManager.send_timeout`, `WebSocket.app` and `WebSocket.state`, `cheema run --no-access-log`, and `AsyncTestClient` with `files=` and `follow_redirects=`. This release also changes some behaviour by default to close security holes and to do what the docs say; `README.md` lists each change under "Upgrading from 1.5.2".
- The `cheema.outbound`, `cheema.webhooks` and `cheema.uploads` modules, `Cheema(redact_secrets=...)`, `cheema.logs.RedactingFilter` and `install_log_redaction()`, `AuditLog(chain=..., chain_key=...)` with `verify()` and `cheema.audit.verify_audit_chain()`, and remote MCP tool pinning (`pin=`, `pins=`, `RemoteServer.pins()` and `approve()`), added in v1.2.1. Fingerprint and chain hash formats are stable within 1.x; detection rules (file types, secret patterns) may grow in any release.
- The `cheema.llm` module (`untrusted`, `check_sql`, `safe_argv`, `check_url`, `safe_html`, `redact_secrets`), added in v1.2.1. Its checks may become stricter in patch releases when a bypass is found.
- The `cheema.mcp` package (`app.add_mcp()`, `MCPServer`, its decorators and `fixed_token_auth`), the `cheema mcp` command and `cheema.testing.MCPTestClient`, added in v1.2.0, and `add_remote()`, `add_databricks_genie()` and `add_snowflake_cortex()`, added in v1.2.1. The tool names, schemas and annotations they build from your routes follow your routes. New MCP protocol versions may be added in minor releases; support for a version is removed only in a major release.

Everything else is internal and may change without notice.

## Versioning
- py-cheema-api follows SemVer after `v1.0.0`.
- `MAJOR`: breaking public API changes.
- `MINOR`: backward-compatible features.
- `PATCH`: backward-compatible fixes.

## Deprecation Policy (Post-1.0)
- Deprecations are announced in release notes and docs.
- Deprecated behavior remains available for at least two minor releases.
- Deprecations emit runtime warnings where feasible.
- Removals happen only in a major release.

## Security Compatibility
- Security helper behavior and OpenAPI security metadata are public API.
- Claim parsing, scope enforcement semantics, and failure status codes are maintained unless explicitly versioned in a major release.

## Migration Requirements
Breaking changes must include:
- Clear migration section in release notes.
- Before/after code examples.
- Any required config or env variable changes.
