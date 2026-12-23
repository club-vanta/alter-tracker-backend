# Plan: token scopes PR A, the token permission catalog, IP filter, validity window and rate limit

Spec: `docs/superpowers/specs/2026-12-22-api-token-scopes-design.md`, sections 4, 5, 7.2, 8, 9, 10, 11, 12, 13, 15.1, 18 (all defaults accepted) and the PR A row of 17.
Base: `main` at `989f7f4`, with roles PR 1, 2 and 3 merged (`OrgPermission`, `OrgAccess`, `resolve_org_access`, `get_org_access`, `require_org_permission`, the roles API).
Behavior changes: tokens can be created with the 22 keys of the new catalog (no route uses the new ones until PR B), with `not_before` and an IP filter; the site token now respects its IP filter, its window and the `general` quota (1200 every 5 minutes) on `POST /integrations/registrations`; verify respects the window, ignores the IP filter, has its own `verify` quota and no longer refreshes `last_used_at`; `PATCH` rejects explicit `null` for `name`, `status`, `permissions` and `ip_filter` (today `name: null` and `status: null` are ignored); a naive datetime is 422, not 500.
Out of scope (PR B and later): `get_request_principal`, `require_org_access`, the `external` quota consumer, `contact_scope` by principal, `*_by_token` in responses, the route table of 6.5, the `CHECK`s of 5.3, the token-only filters of `events:read` (11, second and third bullets: no token reaches `events` until PR B).

## Deviations from the spec (the spec predates roles PR 2 and 3)

- The creator cap reads the editor's permissions from `OrgAccess.permissions` (`app/core/deps.py:114-128`), which the token routes get with `Depends(get_org_access)` next to `require_org_permission(API_TOKENS_MANAGE)` (FastAPI caches `get_org_access` per request: no extra query). The spec's `effective_permissions_of(user, org_id)` is that field.
- `can_see_contact` already takes an `OrgAccess` (`app/core/deps.py:229`), not `(user, org_id, session)`: nothing to change in PR A.
- The token routes already use `require_org_permission(OrgPermission.API_TOKENS_MANAGE)` (`app/routers/api_tokens.py:97`), not `get_org_admin` (8.1 rule 1 already holds).
- `require_token_permission` returns an object with a `.check` attribute (the sync part) and an async `__call__` that binds the log context, built like `OrgPermissionCheck` (a class, `app/core/deps.py:192`), cached per permission.
- The relationships of the new `*_token_id` columns (5.3, `viewonly`) are not added in PR A: nothing reads them until B and C, which add each relationship with its loader. The columns and FKs are in the model and the migration now, as 17 asks.
- The "one authentication per request" test (15.1) runs on `POST /integrations/registrations`: `GET guests/{id}` does not take tokens until PR D.
- The `events:read` exclusions (11) wait for PR B, when a token first reaches `events`.

## Decisions where the spec leaves room

- One commit per authenticated `api` request: the `general` increment and `touch_last_used` share it (`touch_last_used` already commits, `app/services/api_tokens.py:91-104`). The spec asks the increment to commit "right away" so a 429 or a failing route still counts: a 429 commits on its own before returning, and on success the commit happens in the dependency, before the route body. So the hot path of the site token adds one `INSERT ... ON CONFLICT` and no extra round trip for a commit. `consume_rate` (commit included) exists for the `external` quota of PR B.
- The cleanup `DELETE` of windows older than one hour runs when the upsert returns `count == weight` (the first hit of a new window), only for that token and bucket (10.2).
- Moving `not_before` earlier also counts as loosening (8.1 rule 6 names only removing it). Any `ip_filter` change other than "`not_in` only grows and `in` is unchanged or shrinks without emptying" is loosening; entries are compared as normalized CIDR strings, not by containment (conservative).
- The cross-field checks (requires, exclusivity of `registrations:create`, `contact:*` expiry, `not_before < expires_at`) run on the resulting token when the `PATCH` sends `permissions`, `not_before`, `expires_at` or `ip_filter`, or reactivates the token. A rename or a disable alone skips them and the cap (13.2).
- The window of a quota is fixed: `window_start = floor(epoch / 300) * 300`, UTC.
- `Retry-After` and `t=` are the whole seconds to the end of the window, at least 1.
- Duplicated entries in an IP list are 422, like repeated permissions.
- The startup warning (9.1, json logs without `client_ip_header`) is logged from the `lifespan`, once per worker.
- `client_ip_header` defaults to `None`; the compose sets `CLIENT_IP_HEADER: CF-Connecting-IP` on `app` (spec 9.1, decision 18.6). The compose file ships with each deploy (`CLAUDE.md`, Deploy), so production needs no manual change. A blank value means unset (docker passes `""`).
- `effective_permissions(stored, catalog=TOKEN_PERMISSIONS)` is pure. The service logs the dropped keys (`dropped_permissions`) at most once per token every 5 minutes, per process.
- Log throttles (12) are per process, in memory, keyed by token id (bounded by the 50 tokens per org).

## Commits

1. **Catalog** `app/core/token_permissions.py` (test first: `tests/test_token_catalog.py`).
   - `ApiTokenPermission` (22 keys, the order of 4.2), `TokenResource` (14), `TokenLevel` (`read`, `edit`, `create`), `TokenPermissionSpec(resource, level, requires, creator_needs)`, `TOKEN_PERMISSIONS`, `implied_read(permission)`, `effective_permissions(stored, catalog)`, `dropped_permissions(stored, catalog)`, `normalize_permissions(requested)` (drops a `:read` covered by an `:edit`, catalog order), `TOKEN_TEMPLATES` (8, 4.5), `MAX_IP_ENTRIES = 20`, `CONTACT_MAX_DAYS = 365`, `MAX_TOKENS_PER_ORG = 50`.
   - `app/models/models.py` re-exports `ApiTokenPermission` (imports keep working).
   - Guardian tests: every key has a spec; resources `api_tokens`, `roles` and `push` absent and `members` only `members:read` (allow list); every `requires` key exists; templates meet `requires`, have no repeats and only the site template has `registrations:create`; every key has `creator_needs` matching the table of 7.2; `effective_permissions` fixed point with a fake catalog (X before Y, X requires Y, Y misses its own) that a single pass fails; `{contact:edit}` alone gives an empty set; unknown keys dropped.

2. **Model and migration** `0036_api_token_scopes.py` (`down_revision = "0035"`; test first: `tests/test_migration_0036.py`).
   - `OrgApiToken`: `not_before`, `ip_in`, `ip_not_in` (`ARRAY(String(49))`, `server_default="{}"`, in the model too).
   - `*_token_id` columns of 5.3 with their FKs (composite to `api_tokens (id, org_id)` on `meetup_rsvps`, `organization_bans`, `registration_requests`; simple to `api_tokens.id` on `guest_displayname_history`), no `CHECK`, no relationships.
   - `ApiTokenRateWindow` (`api_token_rate_windows`, PK `(token_id, bucket, window_start)`, `count` not null).
   - `downgrade()` refuses (raises with a message naming the cause and the fix) if a non-deleted token has a key other than `registrations:create`, a `not_before` or an IP filter, or any `*_token_id` column has data; then drops table, FKs and columns in reverse.
   - Tests: upgrade from 0035 with a production-shaped token keeps it and gives `not_before NULL`, `{}` lists; downgrade works on clean data and fails on each blocking case; `compare_metadata` against the migrated schema shows nothing of this change. Plus the real chain on a throwaway database (`alembic upgrade 0035`, seed a site token, `alembic upgrade head`, run the app's verify and registration against it, `alembic downgrade 0035`).

3. **Settings, engine, compose**: `client_ip_header`, `api_token_rate_general` (1200), `api_token_rate_external` (30), `api_token_rate_verify` (30) in `app/core/config.py`; `hide_parameters=not settings.debug` in `app/core/database.py`; `CLIENT_IP_HEADER: CF-Connecting-IP` on `app` in `docker-compose.yml`; README env table.

4. **Authentication service** in `app/services/api_tokens.py` (test first).
   - The lookup adds `not_before IS NULL OR not_before <= now` (`find_valid_token` goes: `authenticate_token` checks the format itself, to log a malformed secret at debug).
   - `ip_allowed(ip_in, ip_not_in, client_ip)`: no filter passes; with a filter, a missing or unparsable IP fails closed; `::ffff:a.b.c.d` compared as IPv4.
   - `RateLimits`, `RateState`, `_increment_rate` (no commit), `consume_rate` (commit), window helpers, `rate_headers(states)`.
   - `authenticate_token(session, secret, now, client_ip, *, purpose, limits) -> TokenAuthResult` (9.3 order: lookup, IP for `api`, quota, `touch_last_used` for `api`; snapshot after the lookup; `TokenPrincipal.permissions` is `effective_permissions`). Results: `TokenAuthenticated`, `TokenNotFound`, `TokenIpDenied`, `TokenRateLimited`.
   - Logs of 12 with throttles.
   - Tests: window, IP matrix (IPv4, IPv6, mapped, `not_in`, missing IP), quota counts and headers, IP rejection does not count, verify does not touch `last_used_at`, concurrency of `_increment_rate` from two connections (`pg_stat_activity` wait), commit of the counter seen from another connection on a 429.

5. **Dependencies and middleware** (`app/core/deps.py`, `app/middleware/request_context.py`).
   - `get_now`; `_client_ip(request, settings)` (header if configured; else `None` with `json_logs`; else `request.client.host`); `get_token_principal` (`purpose="api"`) and `get_token_principal_any_ip` (`purpose="verify"`), mapping results to 401, 403 (IP), 429 (with `Ratelimit`, `Ratelimit-Policy`, `Retry-After`); success stores `request.state.rate_limits[bucket]`.
   - `require_token_permission` as a cached `TokenPermissionCheck` with `.check` (sync, 403 with the `CLAUDE.md` pattern and the route summary; warning log with token id, permission, route) and async `__call__` that binds `actor_kind="token"`, `token_id`, `org_id`.
   - `RequestContextMiddleware` writes the rate headers when the response lacks them.
   - `api_token_scheme` gains its `description` (13.4).
   - Tests on `POST /integrations/registrations` and verify through HTTP: site token with `ip_in` (403 outside, 202 inside), `CF-Connecting-IP` read when configured, header missing fails closed only with a filter, json logs without header fails closed only with a filter, `general` 429 with `Retry-After` and the next window back to 200, 202 carries `Ratelimit`, verify 31 times from a blocked IP then a normal call 200, before `not_before` 401 (verify too), one lookup and at most one `last_used_at` update per request, logs carry `actor_kind` and never the secret or the header.

6. **Schemas, service and routes of token management**.
   - `app/schemas/api_tokens.py`: `ApiTokenIpFilter` (`in` alias, strict CIDR, IPv4-mapped rejected, at most 20, no repeats, normalized), `ApiToken` gains `not_before`, `ip_filter` (built from `ip_in` and `ip_not_in` in a `model_validator(mode="before")`), `permissions` stored and effective; requests with `AwareDatetime`; `PATCH` fields that reject explicit `null` and hide `null` in OpenAPI; catalog schemas.
   - `app/services/api_tokens.py`: `create_token`, `update_token`, `roll_token` checks (`check_creator_cap`), the 50-token limit under `lock_org`, event reasons of 11 (no IPs, permission list cut at 300 characters with "and N more"). Errors `TokenRuleError` (422), `CreatorCapError` (403), `TokenLimitError` (409).
   - `app/routers/api_tokens.py`: routes call the service; `GET /organizations/{org_id}/api-tokens/catalog`; verify on `get_token_principal_any_ip`.
   - OpenAPI examples (catalog, create with restrictions, new 422/403/409, IP 403 and 429 on the integration route and verify) with `merge_error_responses`.
   - Tests: validation list of 15.1, PATCH on the resulting token, null rejections, cap through the service with a fake editor (create, add, roll, reactivate, remove `not_before`, extend or remove expiry, widen the filter; removing a key the editor lacks passes), ADMIN and SITE_ADMIN can grant everything, 51st token 409, exact bodies of create, list and roll with a filter, events naming what changed, catalog body, `GET catalog` 401 without auth and 403 for STAFF, walk of `tests/test_route_permissions.py` extended with the catalog.

7. **Docs and openapi.json**: `CLAUDE.md` (integrations line: verify uses `get_token_principal_any_ip`), regenerated `openapi.json`, traps if any.

## From the plan review

- Verify commits its own quota increment in `authenticate_token` (the route never commits and `get_session` closes with a rollback); `touch_last_used` keeps its unconditional commit, which the `general` count relies on. The counter commit is tested with a real `Session(test_engine)` read from another connection.
- Tests that commit rows for real (concurrency, counter commit) seed the creator user, the org and the token from their own `test_engine` connection and delete them in a `finally`, in FK order: a leftover token with new keys would make 0036's refusing `downgrade()` fail every older migration test (`run_downgrades_after`).
- `tests/conftest.py` blanks `CLIENT_IP_HEADER` and the `API_TOKEN_RATE_*` variables like the VAPID keys, so a dev `.env` cannot change the tests.
- IP tests use a `TestClient(app, client=("203.0.113.7", 50000))` fixture, or override `get_settings` and send the header (`"testclient"` is not an IP).
- The response has one `permissions` field: the effective permissions filtered to the stored keys (spec 13.3).
- `update_token` and `roll_token` load the token `FOR UPDATE` before checking, so two concurrent `PATCH`es cannot each pass the cross-field checks on stale data.
- Example keys `token_lacks_permission`, `token_ip_denied`, `token_rate_limited`, so `merge_error_responses` keeps them all.
- Tests also cover: a valid token on `GET .../api-tokens/catalog` gets 401, `PATCH` with `permissions: []` is 422, the host-bits 422 names the corrected range, two lookups for a secret in grace.
- `CLAUDE.md`: token creation joins the writes that start with `lock_org`. The rollback and verify notes go in the PR body (and in the 0036 docstring): the runbooks of this repo do not cover tokens, and the `club-vanta-com` note is the owner's.

## From the diff review

Fixed: the cap on a `PATCH` checks what the change puts in use (`effective(new) - effective(old)`), so a stored key without its requires that comes alive is capped too; IPv6 zone indexes are 422 and an entry is at most 49 characters (the column); a read covered by a granted edit is not reported as revoked; `find_valid_token` is gone (no callers); `consume_rate` has its own test.

Kept, with the reason:
- The site token shares the `general` quota of 1200 every 5 minutes with every visitor of the form (decision 18.7, accepted with the defaults). The real form is far below it, and the setting moves it without code. Whether the Worker limits per visitor is for the owner to confirm.
- An IPv6 range that contains `::ffff:0:0/96` (such as `::/0`) never matches an IPv4 caller, because a mapped caller is compared as IPv4 (spec 9.1, families do not mix). Velvet's help text says so.
- Verify does not bind the token to the log context: its route logs nothing. PR B binds it for every token route through `require_org_access`.
