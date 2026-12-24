# Plan: token scopes PR C, token access on meetups and registration requests

Spec: `docs/superpowers/specs/2026-12-22-api-token-scopes-design.md`, sections 3.2, 3.4, 5.3, 6, 8, 11, 15.1, 18 (all defaults accepted) and the PR C row of 17 with its rollback bullets.
Base: `main` at `318ede7`, with roles PR 1 to 6 and token PR A and B merged (migrations up to `0038`).
Behavior changes: API tokens reach every route of the `meetups` and `registration_requests` routers, each with its permission (table below); a token's check-in, payment, decision and contact are recorded in `checked_in_by_token_id`, `paid_by_token_id`, `decided_by_token_id` and `contacted_by_token_id`, and its `EventLog` in `actor_token_id`; approving by token writes `guest_displayname_history.actor_token_id`; `CheckInResponse.checked_in_by` and `PaymentResponse.paid_by` become nullable and the responses gain `checked_in_by_token`, `paid_by_token`, `decided_by_token`, `contacted_by_token` and the history's `actor_token`; the operations stats count a token's check-ins in its own row; a merge keeps the token of a payment. Users keep every status and body (new nullable `*_token` keys aside).
Out of scope (PR D): the `guests` router (its routes stay `USER_ONLY` with `contact_scope_user`), `contact:edit` in `_require_contact_access`, `merges:edit`, the history writes of the guest routes.

## Route table (6.5), in C

| Route | User rule | Token | external |
|-------|-----------|-------|----------|
| `POST .../meetups/` | `meetups:import` | `meetups:edit` | 1 |
| `GET .../meetups/`, `GET .../meetups/{m}`, `GET .../meetups/{m}/stats` | member | `meetups:read` | 0 |
| `POST .../meetups/{m}/sync` | `meetups:import` | `sync:edit` | 5 |
| `GET .../meetups/{m}/guests` | member | `rsvps:read` | 0 |
| `POST .../add-walkin`, `POST .../checkin`, `PATCH .../undo-checkin` | `door:checkin` | `rsvps:edit` | 0 |
| `PATCH .../type` | `door:guest_type` | `payments:edit` | 0 |
| `PATCH .../payment`, `.../payment/undo` | `payments:manage` | `payments:edit` | 0 |
| `PATCH .../enable-payment`, `disable-payment`, `finalize`, `unfinalize` | `meetups:manage` | `meetups:edit` | 0 |
| `PATCH .../location` | `meetups:manage` | `meetups:edit` | 1 |
| `GET .../weather` | member | `weather:read` | 0 |
| `POST .../weather/refresh` | `meetups:manage` | `weather:edit` | 1 |
| `GET .../registration-requests` | member | `registrations:read` | 0 |
| `POST .../approve`, `reject`, `contacted` | `registrations:review` | `registrations:edit` | 0 |

Each user rule is today's `require_org_permission(...)` or `get_org_member` of the route, so users keep their access; the guardian of 7.2 holds for each row (`creator_needs` of the token permission contains the user permission).

## Deviations from the spec (it predates roles and token PR A and B)

- The user rules are `OrgPermission | None` (roles PR 2), as in PR B: the 3.2 column "miembro/admin" maps to the permission each route asks today.
- `ActorRef` has no `row_fields(prefix)` (PR B wrote `banned_by_id=who.user_id, banned_by_token_id=who.token_id`): the routes and services write the two columns the same way, and `GuestDisplaynameHistory(**who.event_fields(), ...)` works because the history columns are also `actor_id` and `actor_token_id`.
- Only the relationships something reads are added: `GuestDisplaynameHistory.actor_token` (viewonly, for the history loader). The check-in and payment responses build the token from the request's `OrgActor`; the registration requests load their tokens with one query (`request_actors`, next to today's `request_users`); the stats join `api_tokens`. No `MeetupRsvp.checked_in_by_token` or `paid_by_token` relationship.
- `request_users` becomes `request_actors(session, requests) -> RequestActors` (users and tokens by id, two queries at most), so the list keeps one query per kind of actor.
- 15.1 asks the walk to drop the new keys from the comparison: `NEW_TOKEN_KEYS` of `tests/test_route_permissions.py` already lists every key this PR adds, so the snapshot is not re-recorded and the file stays byte for byte.
- `test_jwt_routes_reject_api_token` (`tests/test_api_token_auth.py:187`): `GET meetups/` with the site token becomes 403 (the token reaches the route but lacks `meetups:read`); `GET guests/` stays 401 until D.

## Decisions where the spec leaves room

- Migration `0039_actor_pairs_one_actor.py` (`down_revision = "0038"`), same style as `0038`. Its `upgrade()` runs on every upgrade: `checked_in_by_token_id = NULL` where `checked_in_by_id IS NOT NULL OR NOT has_arrived`; `paid_by_token_id = NULL` where `paid_by_id IS NOT NULL OR NOT has_paid`; `decided_by_token_id`, `contacted_by_token_id` and `guest_displayname_history.actor_token_id` NULL where their user column is set. Then five `CHECK (num_nonnulls(user, token) <= 1)`: `ck_meetup_rsvps_one_checkin_actor`, `ck_meetup_rsvps_one_payment_actor`, `ck_registration_requests_one_decider`, `ck_registration_requests_one_contact_actor`, `ck_guest_displayname_history_one_actor`, also in the models. `downgrade()` drops the five.
- Every write of an actor pair sets both columns from the `ActorRef`, so a token check-in after a user one (or the other way) never leaves both. Undo check-in and undo payment set both to `None`.
- The `external` weights follow 6.5: 1 for `POST meetups/`, `location` (it counts even when the change does not fetch weather, 3.2 accepts it) and `weather/refresh`; 5 for `sync`.
- The check-in and payment responses: `checked_in_by` / `paid_by` is the user or `null`, `checked_in_by_token` / `paid_by_token` is `EventActorTokenPublic` (id and name from the `TokenPrincipal`) or `null`. No defaults (lesson of reviews).
- `RegistrationRequestOut` keeps `decided_by_id` (Velvet reads it) and gains `decided_by_token` and `contacted_by_token`. `GuestDisplaynameHistoryPublic` gains `actor_token` (loaded with `selectinload(GuestDisplaynameHistory.actor_token)` in the guests history route; the route itself stays USER_ONLY until D).
- Operations stats: `_staff` groups by `checked_in_by_id`, the username, `checked_in_by_token_id` and the token name (outer joins to `users` and `api_tokens`). `StaffCheckins` and `StaffCheckinsPublic` gain `token_id` and `token_name`; order: people (most check-ins first, ties by username), then tokens (same, by name), then the row without a recorded checker.
- Merge (`_combined_values`, `app/services/guest_merge.py:197`): with the payment it copies `paid_by_token_id` too. Check-in fields stay out, as today.
- Sync: `checked_in_by_token_id` and `paid_by_token_id` join the `model_dump` exclusion of `_upsert_rsvps` (`app/services/sync.py:317-326`), so an insert never sends them; the `ON CONFLICT` list (`rsvp_time`, `cancelled_rsvp`, `source`) does not change. `CLAUDE.md` rule 2 and the `MeetupRsvp` docstring name the new columns.
- Logs: each route keeps its key (`staff=` or `admin=`) through `actor.log_fields(...)`.
- The route summaries stay as they are ("(org admin only)"): the user 403 quotes them and the walk must not change.

## Commits

1. **Migration 0039 and the CHECKs** (tests first: `tests/test_migration_0039.py`): upgrade cleans each pair and the rows without arrival or payment, adds the five `CHECK`s; a row with both actors fails with its constraint name; downgrade drops them and keeps token rows; `compare_metadata` without own drift; `GuestDisplaynameHistory.actor_token` viewonly; `tests/test_guest_org_integrity.py` without mapper warnings.
2. **Merge and sync keep the token of a payment** (tests first in `tests/test_guest_merge.py` and `tests/test_sync_service.py`): the merge copies `paid_by_token_id`; the sync upsert leaves `checked_in_by_token_id` and `paid_by_token_id` as they were.
3. **Operations stats with token rows** (tests first in `tests/test_stats_operations.py`): a token's check-ins in their own row with its name, between people and "no checker"; the exact-body test gains the two keys.
4. **meetups and registration_requests on `require_org_access`** (one commit, tests first): constants per row of the table, `contact_scope` on both routers, `ActorRef` in every write and `EventLog` of both routers and in `approve_request`, `reject_request`, `mark_contacted` (which take `actor: ActorRef`), `request_actors`, the new response fields, the history loader, `log_fields`. Docs: rule 2 of `CLAUDE.md`, the `MeetupRsvp` docstring, the routers' module docstrings. Tests: `TOKEN_ROUTES` gains the rows (the per-permission, other-org, USER_ONLY 401 and site token walks of PR B cover them); `test_jwt_routes_reject_api_token` updated; contact walk with a token, with and without `contact:read`, adds `GET meetups/{m}/guests` and `GET registration-requests`; writes by token: check-in, undo (also a user undo of a token check-in, then a user check-in), payment and undo, approve (guest, history, `EventLog` and the list's `decided_by_token`), reject, contacted; every `EventLog` written by the token walk has `actor_token_id` and no `actor_id`; a user's check-in and payment name no token; the sync takes 5 units of the `external` quota; the log context of a token check-in has `actor_kind == "token"`; the history route shows `actor_token`.
5. **openapi.json and examples**: `with_token_errors` on every route of both routers, the examples gain the new keys, regenerated `openapi.json`.

## From the plan review

Taken: the contact walk covers every read and write of both routers that returns a guest or a request (`tests/test_token_meetup_routes.py`); `POST meetups/` no longer quotes the id, name and date of another org's meetup with the same Mazmo URL (unique across orgs, so a token with `meetups:edit` could probe hidden orgs; the user walk does not hit that branch); undo check-in reads the RSVP `FOR UPDATE`, like check-in, since it clears both actor columns; `checked_in_by_id` joins the sync's `model_dump` exclusion and the sync docstrings name the new columns; the CHECK test runs 0039's upgrade (autogenerate does not compare CHECKs, so `create_all` alone proves nothing about the migration); the approve test asserts the history token is of the guest's org; the PR body says not to create door tokens until Velvet PR E (StaffList key).
Kept, with the reason:
- The no-contact walk with `registrations:edit` and without `contact:read` is impossible: `registrations:edit` requires `contact:edit`, and an `:edit` includes the `:read` of its resource (`implied_read`, `app/core/token_permissions.py`). The no-contact walk uses a door and cashier token; the review token's walk proves contact is shown.
- `POST meetups/`, `location`, `weather/refresh` and `sync` write no `EventLog` with an actor, for users either (sync's events keep `actor_id=None`, spec 6.4). Adding events for them is a change for users too and stays out of C.
- The sync test passes without the exclusion change: the `ON CONFLICT` set list is what protects existing rows. It stays as a guard of rule 2.

## From the diff review

Fixed: a test proves undo check-in reads the RSVP `FOR UPDATE` (fails without it); the cross-org 409 of `POST meetups/` is in its OpenAPI examples; the `update_guest_type` docstring names `paid_by_token_id`; `StaffCheckins` is built from named columns.
Kept, with the reason: the sync guard test (see above); the rollback case below is written down instead of coded, because the data cannot tell it from a real token payment.

## Proof of the migration

The real chain on a throwaway database: `alembic upgrade 0038`, rows seeded like production (user check-ins and payments, decided and contacted requests, history by a user) plus a token check-in and a token left on an undone check-in; `alembic upgrade head` cleared the undone one, kept the token-only one and added the five `CHECK`s; `alembic downgrade 0038` dropped them; a person's check-in over the token row (what the old image does) was cleaned by the next `alembic upgrade head`.

## Rollback

C adds five `CHECK`s. Rolling back the image needs `alembic downgrade 0038` first, with the new image (it only drops them), then the old image. The old image can then leave rows with both columns (a token check-in undone by the old code keeps `checked_in_by_token_id`, and a person's check-in fills `checked_in_by_id` too): the next `alembic upgrade head` cleans them before adding the `CHECK`s, so `migrate` never stops `app` from starting. Tokens with C's permissions get 401 on these routes under the old image.
One case the cleanup cannot repair: under the old image, a token payment undone leaves `paid_by_token_id` with `has_paid` false, and an old-image merge that copies a payment onto that row copies only `paid_by_id`. The row ends paid, without a user and with the stale token, which reads as a token payment. It breaks no `CHECK`; only the attribution is wrong.
