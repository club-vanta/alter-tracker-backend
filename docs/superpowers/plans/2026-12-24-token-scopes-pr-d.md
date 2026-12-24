# Plan: token scopes PR D, token access on guests

Spec: `docs/superpowers/specs/2026-12-22-api-token-scopes-design.md`, sections 3.2, 6, 8, 10.1, 11, 15.1, 18 (all defaults accepted) and the PR D row of 17.
Base: `main` at `35eecc4`, with roles PR 1 to 6 and token PR A, B and C merged (migrations up to `0039`).
Behavior changes: API tokens reach every route of the `guests` router, each with its permission (table below); a token that sends phone, Instagram or Telegram needs `contact:edit` (403 `contact_admin_only` otherwise, as for a user without `guests:contact`); a token with `merges:edit` merges guests; the `EventLog` and `GuestDisplaynameHistory` rows a token writes name it in `actor_token_id`; the Mazmo routes count in the token's `external` quota. Users keep every status and body.
No migration and no `CHECK` (spec 17: the `CHECK` of `guest_displayname_history` came in C with `0039`).

## Route table (6.5), in D

| Route | User rule | Token | external |
|-------|-----------|-------|----------|
| `POST .../guests/mazmo` | `guests:edit` | `guests:edit` (Instagram: also `contact:edit`) | 1 |
| `POST .../guests/manual` | `guests:edit` | `guests:edit` (Instagram: also `contact:edit`) | 0 |
| `GET .../guests/` | member | `guests:read` | 0 |
| `POST .../guests/refresh-mazmo` | `guests:edit` | `guests:edit` | 5 |
| `GET .../guests/{guest_id}` | member | `guests:read` | 0 |
| `GET .../guests/by-mazmo-handle/{h}` | member | `guests:read` | 0 |
| `PATCH .../{guest_id}/link-mazmo` | `guests:edit` | `guests:edit` | 1 |
| `PATCH .../{guest_id}/unlink-mazmo` | `guests:edit` | `guests:edit` | 0 |
| `PATCH .../{guest_id}` | `guests:edit` | `guests:edit` (phone, Instagram, Telegram: also `contact:edit`) | 0 |
| `POST .../{keep_id}/merge` | `guests:merge` | `merges:edit` | 0 |
| `GET .../{guest_id}/displayname-history` | member | `guests:read` | 0 |

Each user rule is today's dependency of the route, so users keep their access. The guardians of PR B hold: `guests:edit` is shared with `OrgPermission` and names the same routes in both columns (4.3), and every user rule is inside the `creator_needs` of the token permission (`guests:read` has none and its routes ask any member; `merges:edit` needs `guests:merge`).
After D the only `USER_ONLY` org routes are `PATCH /organizations/{org_id}`, the members writes, `api-tokens` (with the catalog) and `roles`: the spec's "solo usuario" rows (3.2, 8.1 rules 1 and 2).

## Deviations from the spec (it predates roles and token PR A, B and C)

- User rules are `OrgPermission | None` (roles PR 2): spec 3.2 says "miembro" for the guest writes, but the code asks `guests:edit` since roles PR 2, and the 4.3 guardian demands the same permission for users and tokens.
- `_require_contact_access(actor: OrgActor)` (spec 6.3): a user goes through `can_see_contact(org_id, RequestPrincipal(user=...), access)` as today; a token needs `contact:edit` in its effective permissions (the org already matches: `require_org_access` gave the other-org 403). The detail stays `contact_admin_only` (Velvet reads it).
- `ActorRef` has no `row_fields` (PR B and C deviation): `GuestDisplaynameHistory(**who.event_fields(), ...)` works because the history columns are `actor_id` and `actor_token_id`.
- No new response field: `GuestDisplaynameHistoryPublic.actor_token` and its loader came in C. Only `openapi.json` changes (the `ApiToken` scheme and the token errors on the guest routes).
- The "one authentication per request" test of 15.1 names `GET guests/{id}`: PR B ran it on `GET /organizations/{org_id}`. D adds it on `GET guests/{id}`, current secret and secret in grace (two lookups).

## Decisions where the spec leaves room

- Router dependency `contact_scope` (on the principal) instead of `contact_scope_user`, so the whole router moves at once (17).
- `refresh-mazmo` weighs 5 (10.1 names it with `sync`); `mazmo` and `link-mazmo` make one Mazmo call each and weigh 1. The quota is consumed before the contact check, so a token's `POST guests/mazmo` with an Instagram and without `contact:edit` uses its unit and gets 403 (10.2 counts rejected requests too).
- Merge by token: `lock_org` stays the first statement of the route body, after `require_org_access` (which commits the token's `general` count and, on external routes, the `external` one, before any lock, 10.2). `merge_guests` does not take an actor: moved history rows, events, bans and RSVPs keep their own actor pairs (`_move_ban` keeps the older ban with its `banned_by_id` or `banned_by_token_id`; `_combined_values` copies `paid_by_token_id` since C). Only the `GUESTS_MERGED` event names the token.
- Logs keep each route's key (`staff=`) through `actor.log_fields("staff")`.
- `test_site_token_reads_no_guests_nor_meetups` (`tests/test_api_token_auth.py`): `GET guests/` becomes 403 "lacks the 'guests:read' permission" for the site token.

## Commits

1. **guests on `require_org_access`, with its token tests** (one commit, tests first): constants per row of the table, `contact_scope` on the router, `_require_contact_access(actor)`, `ActorRef` in every `EventLog` and `GuestDisplaynameHistory` of the router, `log_fields`, `with_token_errors` on every route, the module docstring. `TOKEN_ROUTES` gains the 11 rows (the per-permission walk, the other-org 403, the USER_ONLY 401 and the site token walk of PR B and C cover them). New `tests/test_token_guest_routes.py`: every write by a token (create by Mazmo and manual with their history, link with a displayname change, unlink, `PATCH` displayname, phone, Telegram, merge) names the token and no user in each `EventLog` and history row; `PATCH` with phone, Instagram or Telegram and `guests:edit` without `contact:edit` is 403 `contact_admin_only` and changes nothing; with `contact:edit`, 200; `POST mazmo` and `manual` with Instagram the same; a token with `guests:read` and without `contact:read` reads no phone, Instagram nor Telegram on the four reads, and with `contact:read` reads them; the unlink 409 hides a typed phone in the ban reason from a token without `contact:read`; merge by token keeps a token's ban and payment on the combined rows, takes the org lock (listener on `session.connection()` sees `pg_advisory_xact_lock` before the guest reads), and the `GUESTS_MERGED` reason is redacted for a token without `contact:read` on `events/guests/{g}`; `refresh-mazmo` takes 5 units and `mazmo` and `link-mazmo` 1 of the `external` quota; the log context of a token write has `actor_kind == "token"`; `GET guests/{id}` authenticates once (and twice with the secret in grace).
2. **openapi.json**: regenerated.
3. **Docs**: `CLAUDE.md` lines on which routes accept tokens, this plan's review sections.

The user walk (`tests/test_route_permissions.py` user functions and `tests/snapshots/route_walk.json`) is not touched: no new key in any guest response.

## Rollback

D adds no migration. Rolling back the image is enough: tokens with `guests:*`, `merges:edit` and `contact:edit` get 401 on these routes again. Rows a token wrote keep `actor_token_id` (events and history), which the old image reads as today (C added the history loader; events show `actor_token` since before A).

## From the plan review

Taken: the contact walk also covers the writes that return a guest (`PATCH` displayname, unlink and link of a guest with phone, Instagram and Telegram), with and without contact; the `contact_admin_only` cases include the explicit `null` clears of the three fields and assert the guest row and its events did not change; the merge reason is read with a second token (`events:read` only), since `merges:edit` requires `contact:edit` and so sees contact; the docstrings of the create, edit and merge routes name `contact:edit` for tokens.
Kept, with the reason:
- The unlink 409 tells a `guests:edit` token without `bans:read` that the guest is banned, with the reason (phones hidden, typed handles not). A STAFF with `guests:edit` reads the same today, the 409 is what stops the ban evasion, and spec 8.2 only redacts phones in free text. Accepted.
- `refresh-mazmo` writes no `EventLog`, for users either (like `sync`, PR C): adding one is a change for users and stays out of D.

## From the diff review

Fixed: the Telegram `null` case of the `contact:edit` test now clears a real handle (the guest had none, so it proved nothing); the unlink route documents its two 409s (not linked, banned), which tokens now reach; the `contact_admin_only` description reads "Writing contact data takes guests:contact, or contact:edit for an API token".
Kept, with the reason: the unlink 409 quotes the ban reason with only phones hidden (accepted in the plan review, spec 8.2).
Found clean: auth bypass, contact leaks (writes, `null` clears, `phone_taken`, merge reason), escalation, merge lock order, actor pairs, the user walk.
