# Plan: roles PR 2, one org access check for every route

Spec: `docs/superpowers/specs/2026-12-20-org-custom-roles-design.md`, sections 5.1 to 5.3, 10.1 and the PR 2 row of 11.
Base: `main` with roles PR 1 (`0035_org_roles`, `app/core/permissions.py`, `app/services/org_roles.py`).
No behavior change: every status stays the same. Two 403 texts change: a missing permission (5.1), and a non-member on `PATCH /organizations/{org_id}` gets the membership text before the site admin one (5.3).

## Commits

1. **Equivalence walk, against the old code** (`tests/test_route_permissions.py`).
   - A hand-written table `CALLS`: one entry per route with `{org_id}` (62 today), with method, path template, body, and today's rule from 2.2 (`MEMBER`, `ADMIN`, `SITE_ADMIN`).
   - A world fixture: one org with a STAFF, an ADMIN, a guest with contact data, a banned guest, a meetup with payment, three pending registration requests, a member to change and one to remove, an API token. The Mazmo mocks of `conftest.py` (`mock_mazmo_for_guests`, `mock_mazmo_for_meetups`). Calls that would reach Photon or Open-Meteo stop earlier (no `q` on `geocode`: 422; `weather/refresh` on a meetup without location).
   - Actors: STAFF, ADMIN, an approved user who is ADMIN of another org (outsider), a SITE_ADMIN who is not a member.
   - `test_every_org_route_is_walked`: the set of `(method, path)` of `CALLS` equals the routes with `{org_id}` in `app.routes`.
   - `test_walk_matches_todays_rules[actor]`: one fresh world per actor, every call in table order. 403 exactly when the rule forbids the actor (outsider: all; STAFF: `ADMIN` and `SITE_ADMIN`; ADMIN: `SITE_ADMIN`; SITE_ADMIN: none). Otherwise the status is not 401 nor 403 (500 raises in the test client). All mismatches reported at once.
   - `events/staff/{me}` targets the caller itself in the walk. Separate tests: another member's events are 403 for STAFF and 200 for ADMIN and SITE_ADMIN; `events/guests/{id}` returns only BAN and UNBAN to STAFF and every type to ADMIN.
   - Contact: `GET guests/{id}` has `phone` null for STAFF and set for ADMIN and SITE_ADMIN; `guests/mazmo`, `guests/manual` (with `instagram_username`) and `PATCH guests/{id}` (with `phone`) are 403 `contact_admin_only` for STAFF and not 403 for ADMIN. The walk sends them without contact fields.
   - Green on `main` before any change in `app/`.

2. **Refactor** (TDD: the new unit tests first, then the code).
   - `app/services/org_roles.py`: `resolve_permissions(role: OrgRoleRow) -> frozenset[OrgPermission]`. ADMIN system role: the whole catalog. Otherwise the stored keys, dropping (with a warning each) unknown keys, reserved keys, and keys whose `requires` is not met (repeated until stable). `is_org_admin` is deleted; the module docstring loses it.
   - `app/core/deps.py`:
     - `OrgAccess` (frozen dataclass of 5.1, with `can`).
     - `resolve_org_access(session, user, org_id) -> OrgAccess`: a plain function, so token PR B can call it from `require_org_access` without the JWT chain (token spec 6.2 and 7.3). SITE_ADMIN: every permission, no query, `role_id` None. Otherwise one query (`UserOrganization` joined to `OrgRoleRow`); no membership is today's 403 text.
     - `get_org_access(org_id, user=Depends(get_approved_user), session=Depends(get_session))` wraps it.
     - `get_org_member(access=Depends(get_org_access)) -> User`.
     - `require_org_permission(permission)` returns one prebuilt object per permission (a dict filled at import), so the cache key and OpenAPI stay stable (5.2) and the argument stays typed. It returns an `OrgPermissionCheck` instance (a class with `permission` and `__call__(request, access=Depends(get_org_access)) -> User`), so the route table test reads the permission from the dependency tree without touching function attributes. 403: `Cannot call '<route summary>': your role '<name>' in organization <org_id> lacks the '<permission>' permission. Ask an organization admin to grant it in the organization's roles settings.` The summary comes from `request.scope["route"]`, as the token spec does for tokens (6.2).
     - `can_see_contact(access: OrgAccess) -> bool`: `access.can(GUESTS_CONTACT)`.
     - `get_org_admin` and `is_org_admin` deleted. Module docstring updated.
   - `app/core/contact.py`: `contact_scope(access: OrgAccess = Depends(get_org_access))`, still async, no query of its own.
   - Routes (2.2 to 3.2): member reads keep `get_org_member`; writes and admin routes use `require_org_permission(...)` with the permission of 3.2. `stats_scope` and its 8 routes use `STATS_VIEW`; `api_tokens.py` uses `API_TOKENS_MANAGE` (only the dependency and its docstring line). `events.py` guest and staff routes take `access: OrgAccess = Depends(get_org_access)` and use `access.can(EVENTS_VIEW_ALL)`. `_require_contact_access(access)` in `guests.py`; its three routes add `access: OrgAccess = Depends(get_org_access)` (same cached call).
   - `missing_permission_error(summary, access, permission)` builds that 403, so token PR B can reuse it.
   - OpenAPI examples: a new `error_403_missing_permission()` (with a non-member example in the same entry, so no `**` overwrite), and `error_403_not_member()` merged with the site admin 403 on `PATCH /organizations/{org_id}`; in `_error_responses.py` with the new text, used by the org routes instead of `error_403_admin_required` (the `/staff` routes keep theirs); `_403_NOT_ADMIN` of `registrations_examples.py` follows. Docstrings of 2.3 fixed (`organizations.py:11`, `organizations_examples.py:9-12`, `api_tokens.py:4`). `openapi.json` regenerated.
   - Tests that name `get_org_admin` in a docstring are reworded. `test_is_org_admin_still_lets_site_admin_through` (`tests/test_org_roles.py:207`) is deleted; `can_see_contact` gets its own tests.
   - `CLAUDE.md` "Datos de contacto": who sees contact is whoever has `guests:contact`.

3. **Tests that come with the refactor** (`tests/test_org_access.py`, so the walk file stays as committed).
   - The table of 5.3: `ROUTE_PERMISSIONS` maps every walked route to `None` (member base), an `OrgPermission`, or `SITE_ADMIN`. A test walks the dependency tree of each route: it depends on `get_org_access` (SITE_ADMIN routes on `get_site_admin`), and the `OrgPermissionCheck` it carries matches the table. Another checks the table against today's rule: `MEMBER` routes need nothing or a STAFF default, `ADMIN` routes a permission STAFF lacks.
   - One test per non-reserved permission except `guests:contact` (parametrized over `PERMISSIONS`): a custom role seeded in the database with that permission and its `requires` passes every route the table allows it and gets 403 on the rest.
   - Reads enforce the rules: a STAFF row seeded with `members:manage` gets 403 on `GET members`; a custom role with `guests:merge` and no `guests:contact` gets 403 on merge.
   - Edit without contact and the reverse (10.1).
   - Contact walks of `tests/test_contact_visibility.py` (10.1): STAFF with `guests:contact` sees everything; a custom role with `guests:ban` and `payments:manage` but no contact sees none.
   - One query to `user_organizations` per request on a route with `contact_scope` and a permission (listener on `session.connection()`).
   - `resolve_permissions` and `resolve_org_access` unit tests (SITE_ADMIN without a query, non-member 403, unknown key).

## Checks

`basedpyright`, `ruff check`, `ruff format --check`, full `pytest` against a private Postgres on port 5434, coverage of the diff, an Opus review of the diff before the PR.

## Review of this plan (Opus, against the code)

Applied:
- The walk compares the exact status of every call with the one recorded on the old code (not only 403 against not 403), runs with `raise_server_exceptions=False`, and also walks no header, an invalid JWT, an API token, a pending and a disabled user. Second commit, green on the old code.
- The non-member text change on `PATCH /organizations/{org_id}` is documented in OpenAPI.
- A dict of prebuilt checks instead of `functools.cache` (keeps the parameter typed).
- A plain `missing_permission_error` for token PR B.
- `tests/test_contact_visibility.py` gets the two walks of 10.1; the route table lives in `tests/test_org_access.py`.
