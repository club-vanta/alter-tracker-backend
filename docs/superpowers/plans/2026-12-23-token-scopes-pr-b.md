# Plan: token scopes PR B, the request principal and token access on organizations, stats and events

Spec: `docs/superpowers/specs/2026-12-22-api-token-scopes-design.md`, sections 3, 6, 7.3, 8, 9.3, 10, 11, 12, 15.1, 18 (all defaults accepted) and the PR B row of 17.
Base: `main` at `eb223c9`, with roles PR 1, 2 and 3 and token PR A merged. Roles PR 6 (migration `0037_drop_user_organizations_role`) lands before this PR; the chain is rebased to be linear before opening it.
Behavior changes: API tokens reach the routes of 6.5 marked with a token permission in `organizations`, `stats` and `events`; a token with `bans:edit` bans and unbans, and the ban records it in `banned_by_token_id`; `geocode` counts in the `external` quota of a token; phones typed in free text (ban reasons, event reasons, the stats ban list, the two 409s that quote a ban reason) are hidden from who may not see contact, STAFF included (decisions 18.15 and 18.16).
Out of scope (PR C and D): the routers `meetups`, `guests` and `registration_requests` (in B their routes are `USER_ONLY` and their router dependency is `contact_scope_user`), the columns `checked_in_by_token_id`, `paid_by_token_id`, `decided_by_token_id`, `contacted_by_token_id`, `guest_displayname_history.actor_token_id` and their responses, the `CHECK`s of those pairs, the staff check-ins by token in the operations stats, `contact:edit` in `_require_contact_access`.

## Deviations from the spec (it predates roles PR 2 and 3 and token PR A)

- The user rule of `require_org_access` is `OrgPermission | None` (7.3, roles first): `None` is the member base, a permission is checked with `OrgAccess.can`, with the same 403 text as `OrgPermissionCheck` (`app/core/deps.py:224-236`), from one shared helper. `get_org_admin` and `is_org_admin` no longer exist.
- The user side calls `resolve_org_access` (`app/core/deps.py:152`) through a cached sync dependency `get_org_access_for(org_id, principal) -> OrgAccess | None` (7.3): the user's access, or `None` for a token. `require_org_access` and `contact_scope` both depend on it, so a route still makes one membership query (`tests/test_org_access.py:510`).
- `can_see_contact(org_id, principal, access)`: for a token, same org and `contact:read` in its effective permissions; for a user, `access.can(GUESTS_CONTACT)` (today `can_see_contact(access)`, `app/core/deps.py:250`). `_require_contact_access` in `guests` (not moved until D) builds `RequestPrincipal(user=access.user, token=None)`.
- `contact_scope_user` is today's `contact_scope` (on `get_org_access`), so the order of the 403s of `PATCH /organizations/{org_id}` does not change. It serves the USER_ONLY routes of `organizations`, `org_roles` and the routers `meetups`, `guests` and `registration_requests`. `api_tokens` has no `contact_scope`.
- `OrgActor` also carries the user's `OrgAccess` (`None` for a token): the events routes read `access.can(EVENTS_VIEW_ALL)` for users, as today (`app/routers/events.py:328`, `:395`).
- The `*_by_token` responses enter with the PR that writes their column: in B only `BannedGuestPublic.banned_by_token` (with the `selectinload` of the viewonly relationship `OrganizationBan.banned_by_token`) and the token of a ban in the stats ban list (`BanRowPublic.actor_token_id`, `actor_token_name`). `checked_in_by_token`, `paid_by_token`, `decided_by_token`, `contacted_by_token` and the history's `actor_token` go to C with their writes: a field nothing can fill yet would be noise in `openapi.json` and in Velvet.
- `banned_by_token_id` gets its `CHECK (num_nonnulls(banned_by_id, banned_by_token_id) <= 1)` in B (17, row D), in migration `0038_organization_bans_one_actor.py` (`down_revision = "0037"`). Its `upgrade()` first sets `banned_by_token_id = NULL` where `banned_by_id` is set (17, rollback).
- The "API token" case of `test_walk_rejects_callers_without_an_approved_session` moves to `tests/test_api_token_auth.py` in the first commit, so the user walk is not touched by the refactor; it becomes "a valid token gets 401 on every USER_ONLY route and 403 on every token route it lacks the permission of".

## Decisions where the spec leaves room

- Branch on the bearer value: `vnt_` prefix goes the token way (`authenticate_token`, `purpose="api"`), anything else the JWT way. A missing header (or a non-bearer scheme) is 401 `Not authenticated` with `WWW-Authenticate: Bearer`, what `OAuth2PasswordBearer(auto_error=True)` answers today. `get_current_user` and `get_approved_user` keep their behavior through two private helpers (`_user_from_jwt`, `_check_approved`) shared with `get_request_principal`.
- Order of the token checks in `require_org_access`: other org (403, 6.2 text), then the permission (403, the text of `TokenPermissionCheck`, with its warning log), then the `external` quota. A 429 there carries the headers of every bucket the request used (`general` and `external`).
- The `external` quota commits on its own (`consume_rate`), before the route body and before any `lock_org`.
- `require_org_access` is cached on its arguments, like `require_token_permission`, and is a class (`OrgAccessDependency`) with `.check` (sync, does the I/O) and an async `__call__` that only binds `actor_kind`, `token_id` and `org_id` (or `actor_kind="user"` and `user`) to the log context (12).
- Token exclusions on `events` (11): `API_TOKEN_*`, `ORG_MEMBER_*` and `ORG_ROLE_*`, derived from `EventType` by prefix (a new type of those families is excluded without editing a list), as `exclude_types` of `_build_event_query`, on the four routes when the actor is a token. A token sees every other type on `events/guests/{g}` and any member's events on `events/staff/{id}`; a user who is not a member of the org (or does not exist) is 404 for a token, with the same text.
- The 404 for a staff id under a token checks `user_organizations` of this org only (a SITE_ADMIN who is not a member is 404 too, accepted by 3.2).
- Free-text phone pattern of 8.2 in `redact_phone_in_reason`: the code's pattern first, then the protected pairs (`id=`, `mazmo_user_id=`, `guest_id=`, `meetup_id=` with at most 9 digits), UUIDs and ISO dates and times, then the wide candidate with a callback that counts 8 or more digits. Protected spans are cut out and put back, not matched with lookbehinds.
- `log_fields(user_key)` keeps each route's log key for users (`admin=` in `organizations`), and gives `token_id` and `token_name` for tokens.

## Route table (6.5), in B

| Route | User rule | Token | external |
|-------|-----------|-------|----------|
| `GET /organizations/{org_id}` | member | `organization:read` | 0 |
| `PATCH /organizations/{org_id}` | SITE_ADMIN | USER_ONLY | |
| `GET .../members` | `members:manage` | `members:read` | 0 |
| `POST`, `PATCH`, `DELETE .../members/{user_id}` | `members:manage` | USER_ONLY | |
| `GET .../guests/banned` | member | `bans:read` | 0 |
| `GET .../guests/{guest_id}/meetups` | member | `guests:read` | 0 |
| `PATCH .../guests/{guest_id}/ban`, `unban` | `guests:ban` | `bans:edit` | 0 |
| `GET .../geocode` | `meetups:manage` | `meetups:edit` | 1 |
| 8 routes `GET .../stats/*` | `stats:view` | `stats:read` | 0 |
| `GET .../events/` | `events:view_all` | `events:read` | 0 |
| `GET .../events/meetups/{m}`, `guests/{g}`, `staff/{id}` | member | `events:read` | 0 |
| every route of `guests`, `meetups`, `registration_requests`, `api-tokens`, `roles` | as today | USER_ONLY | |

## Commits

1. **Equivalence walk against today's code** (`tests/test_route_permissions.py`, `tests/snapshots/route_walk.json`). The walk also compares each response body (detail included) with a snapshot recorded on `eb223c9`, normalized: known ids to their names, other UUIDs, datetimes, secrets and autoincrement ints to placeholders, and the new token keys of 15.1 dropped. `UPDATE_ROUTE_WALK_SNAPSHOT=1` rewrites the file. The rejection test also compares the `detail` and `WWW-Authenticate`. The API token case moves to `tests/test_api_token_auth.py`. No later commit edits the file's user walk or the snapshot.
2. **Principal and access dependencies** (`app/core/deps.py`, `app/core/contact.py`, `app/services/actors.py`; tests first): `oauth2_scheme_optional`, `RequestPrincipal`, `get_request_principal`, `get_org_access_for`, `OrgActor` (`actor_ref`, `log_fields`), `require_org_access` / `OrgAccessDependency` with the `external` quota, `ActorRef` (`event_fields`, `row_fields`, `ValueError` unless exactly one), `can_see_contact(org_id, principal, access)`, `contact_scope` on the principal, `contact_scope_user`. Every router switches to `contact_scope_user` (no route accepts a token yet). Tests: unit tests of `ActorRef`, `can_see_contact`, a 401 for a missing header with the same body; the full walk green.
3. **Free-text phone redaction** (`app/core/contact.py`, `tests/test_contact_visibility.py`): the wide pattern, the two 409s through `redact_phone_in_reason`. Tests: the three typed formats hidden for STAFF; ISO date, UUID and `mazmo_user_id=12345678` untouched; `tel=1155551234` hidden; `turno 2 - 3 - 4 - 5` untouched; the unlink 409 redacted for STAFF; the ban 409 redacted for a custom role with `guests:ban` and without `guests:contact`. The `BanRowPublic.reason` serializer waits for commit 5, where the `stats` router gets `contact_scope` (without it an ADMIN would read `[hidden]`).
4. **Migration 0038 and the ban's token** (`alembic/versions/0038_...`, `OrganizationBan` `CHECK` and `banned_by_token` viewonly relationship; tests first: `tests/test_migration_0038.py`): upgrade cleans and adds the `CHECK`, downgrade drops it; `compare_metadata` without own drift; `tests/test_guest_org_integrity.py` without mapper warnings.
5. **organizations, stats and events on `require_org_access`, with their token tests** (one commit, tests first): constants per row of the table, `contact_scope` on the token routes and on the `stats` router, `BanRowPublic.reason` serializer, `ActorRef` in the ban, unban and their `EventLog`, `banned_by_token` in the responses, `_ban_list` with the token (`tests/test_stats_operations.py:540` compares a whole row: updated), `stats_scope` on `STATS_READ`, the events filters and exclusions, `log_fields`. Docs: `CLAUDE.md` line on JWT routes and the "Datos de contacto" section (a token with `contact:read` sees contact), `app/core/deps.py` docstring. Token tests: the route table of 6.5 (`tests/test_route_permissions.py`, new functions only) with the dependency and the OpenAPI `security` of each route; one test per token permission with a spy on `const.check` (`app.dependency_overrides`); guardians: each token route asks users for something inside the `creator_needs` of its token permission (7.2), and a key shared with `OrgPermission` (`guests:edit`) names the same routes in both columns (4.3); USER_ONLY routes, `/auth/userinfo`, `/users/`, `/push/*`, `/staff/*`, `POST` and `GET /organizations/` answer 401 to a token with every permission; a token of another org gets 403 and no contact; contact walk with a token with and without `contact:read`, including the stats ban list and the ban 409; ban and unban by token write `banned_by_token_id` and `EventLog.actor_token_id`; the stats ban list names the token; `events` exclusions and the staff 404; `external` quota on `geocode` (a 200 carries the `general` and `external` entries of `Ratelimit`; 429 before the general one; a 502 and a 429 still count, seen from another connection; a spy on `session.commit` shows the count committed before the route body); log context `actor_kind == "token"`; no secret in logs; one lookup and at most one `last_used_at` update per request on `GET /organizations/{org_id}`.
6. **openapi.json and examples**: `merge_error_responses` with the token 403s (`token_lacks_permission`, `token_other_org`), the IP 403 and the 429 on the token routes; regenerated `openapi.json`.

## From the plan review

Taken: the ban list serializer moves next to the `stats` `contact_scope`; the two guardians of 7.2 and 4.3; the stats ban list and the ban 409 in the contact walk; the exact-body test of the operations stats; empty bearer and `Basic` scheme in the rejection walk (checked green on the old code); the success headers of the `external` quota; exclusions by prefix; routes and tests in one commit; the extra 401 routes, the commit spy and the 429 count; the `CLAUDE.md` contact section.
Kept: `0038` on `0037`. Roles PR 6 creates `0037` and merges first; until its branch is pushed, `0038` is written on `0036` and its `down_revision` moved at the rebase.

## From the diff review

Fixed: the geocode commit-order test spies on `consume_rate` (a fresh token's `last_used_at` commit made it pass without the quota commit; checked by removing that commit), the contact walk gives the banned guest phone, Instagram and Telegram and reads the unban `GuestPublic`, `require_org_access` caches on positional arguments (an explicit `external=0` built a second object), an openapi.json guardian keeps the `ApiToken` scheme on `TOKEN_ROUTES` and the token-only routes, the ISO date protection no longer matches inside a longer number, the 429 examples read the limits from `Settings`.

Kept, with the reason:
- No `/` separator in typed phones: "23/12/2026" has 8 digits and a typed date must stay readable in a reason.
- The route summaries "(org admin only)" stay: the user 403 quotes them and the user walk must not change. PR C or D can rename them with their own snapshot change.
- The hidden event families and the member lookup for `/events/staff/{id}` stay in `app/routers/events.py`: they are access rules of the route (like the `_get_..._or_404` helpers), not business counts.
- `with_token_errors` takes the summary as an argument: the example is built at import time, before the route exists.

## Rollback

B adds a `CHECK` on `organization_bans`. Rolling back the image needs `alembic downgrade 0037` first, with the new image (it only drops the `CHECK`), then the old image. Rows a token wrote keep `banned_by_token_id`; the old code never updates a ban row (a re-ban of a banned guest is 409, unban deletes it), so no row can get both columns.
