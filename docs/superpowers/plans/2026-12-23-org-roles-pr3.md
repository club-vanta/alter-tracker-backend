# Plan: roles PR 3, the roles API, `role_id` on members and the last-admin rule

Spec: `docs/superpowers/specs/2026-12-20-org-custom-roles-design.md`, sections 6, 7.1, 7.3, 8, 10.1 and the PR 3 row of 11.
Base: `main` with roles PR 1 (`org_roles`, `role_id`) and PR 2 (`get_org_access`, `require_org_permission`, the walks).
Behavior changes: the roles API is new; members accept `role_id`; the last admin of an org can no longer be demoted or removed; role and member writes are in the audit trail; `userinfo` and the member responses carry the role and its permissions.
Out of scope: token scopes (their own spec), Velvet (PR 4 and 5), dropping `user_organizations.role` (PR 6).

## Decisions where the spec leaves room

- The escalation check (7.1 rule 2) compares the permissions a write **grants** (all of them on create, the added ones on update) with the editor's. Revoking a permission is never escalation. In v1 every editor is ADMIN or SITE_ADMIN, so it never fires through a route: a service test covers it (10.1 "Escalada"). It answers 403.
- The ADMIN role is not editable (409), so no role edit can take admin away: the last-admin rule (6.5) applies to member role changes and removals only. Disabling a user is not blocked (6.5).
- `POST roles` takes `permissions` with a default of `[]` (the create dialog starts with none, 9.2). `PATCH roles` with neither field, or with the current values, is a 200 without an event.
- A `PATCH roles` that sends `name` with only a change of case for the same role is a rename, not a conflict (the unique index ignores case; the check excludes the role itself).
- Roles are deleted for real (`DELETE`): soft delete is for users. The event keeps the name and id.
- The e2e seed user is `e2e-caja`, with a custom role named `Caja` (`door:checkin`, `payments:manage`).
- A member write checks the assigned role against the assigner's permissions (403), like a role edit: it never fires in v1 (only ADMIN has `members:manage`), but self-assigning a stronger role is the escalation path once `members:manage` opens.
- STAFF compares its name exactly: `"staff"` is a rename and answers 409.
- `contact_scope` goes on the roles router too, as on every members route: the access is cached, so it costs no query.
- `app/schemas/auth.py` imports `resolve_permissions` from `app/services/org_roles.py`: a pure function with no session, so the schema still never touches the database.
- Authorization is resolved before `lock_org`: a request from an admin demoted while it waits for the lock still runs. Accepted: the last-admin rule keeps the org safe and the window is the length of one write.

## Commits

1. **Catalog of events and schemas**.
   - `EventType` (`app/models/models.py`): `ORG_ROLE_CREATED`, `ORG_ROLE_UPDATED`, `ORG_ROLE_DELETED`, `ORG_MEMBER_ADDED`, `ORG_MEMBER_ROLE_CHANGED`, `ORG_MEMBER_REMOVED` (each 32 characters or fewer; `event_log.event_type` is a plain `VARCHAR(32)`, no migration).
   - `app/schemas/org_roles.py`: `RoleName` (`Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]`), `OrgPermissionInfo`, `OrgRolePublic`, `OrgRoleListResponse`, `OrgRoleCreateRequest`, `OrgRoleUpdateRequest` (6.1, 6.2). Response fields without defaults; `system_key: OrgRole | None`; `permissions: list[OrgPermission]`. Re-exported from `app/schemas/__init__.py`.
   - `app/schemas/organizations.py`: `AddOrgMemberRequest` becomes `{role_id?: uuid, role?: OrgRole}` with a `model_validator` (exactly one, 422 otherwise); `OrgMemberPublic.role` typed `OrgRole`, plus `role_id`, `role_name`, `role_system_key` (6.3).
   - `app/schemas/auth.py`: `OrgMembershipPublic` gains `role_id`, `role_name`, `role_system_key`, `permissions: list[OrgPermission]` (resolved with `resolve_permissions`, catalog order), `role` typed `OrgRole` (6.4).

2. **Service** `app/services/org_role_admin.py` (no FastAPI; errors the router converts). Test first: `tests/test_org_role_admin.py`.
   - Errors: `RoleConflictError` (409), `InvalidRolePermissionsError` (422), `PermissionEscalationError` (403), each carrying the actionable message.
   - `normalize_permissions(requested, *, editor, current=frozenset())` -> stored list: duplicates dropped, catalog order; a reserved key or a missing `requires` is `InvalidRolePermissionsError`; a granted key (requested minus current) the editor lacks is `PermissionEscalationError`.
   - `list_roles(session, org_id)` -> `[(role, member_count)]`: ADMIN, STAFF, then custom by `lower(name)`; one grouped count query.
   - `create_role`, `update_role`, `delete_role`: rules of 6.2 and 7.1 (20 custom roles, names unique ignoring case against every role of the org, ADMIN not editable, STAFF not renamed, system roles not deleted, a role with members not deleted and the message says how many). Each adds its `EventLog` (8) in the caller's transaction; the caller commits once.
   - Members: `resolve_member_role(session, org_id, role_id | legacy)` (a `role_id` of another org or unknown is a not-found error the router turns into 404), `check_not_last_admin(session, org_id, user_id)` (6.5: blocks when the target is an active ADMIN member and no other active ADMIN member is left; active is approved and not disabled; a SITE_ADMIN counts only through a real ADMIN membership), and the reasons of the three member events.
   - Reasons exactly as section 8, cut to 500 with `...`.

3. **Roles router** `app/routers/org_roles.py`, included in `app/main.py`.
   - `GET/POST /organizations/{org_id}/roles`, `PATCH/DELETE /organizations/{org_id}/roles/{role_id:uuid}`, all `require_org_permission(ROLES_MANAGE)`. `GET` returns the catalog (`OrgPermissionInfo` per permission, catalog order) and the roles, with permissions from `resolve_permissions`. Writes start with `lock_org`, check the org with `get_org_or_404`, take `access: OrgAccess = Depends(get_org_access)` for the editor's permissions, commit once and log after the commit.
   - `app/openapi_examples/org_roles_examples.py`, with `merge_error_responses` where statuses repeat.

4. **Members** (`app/routers/organizations.py`).
   - `POST` and `PATCH` accept `role_id` or the legacy `role`; 404 for a role that is not of the org.
   - `PATCH` and `DELETE` apply the last-admin rule with the exact texts of 6.5; `DELETE` now takes `lock_org` too.
   - Events `ORG_MEMBER_ADDED`, `ORG_MEMBER_ROLE_CHANGED` (not when the role does not change) and `ORG_MEMBER_REMOVED` in the same commit.
   - Responses built by one helper with the new fields; the duplicate 409 names the role.
   - Examples: `role_id` body, 404 role, 409 last admin, 422 both or neither; `ORG_MEMBER_*` constants gain the new fields.

5. **userinfo** (`app/routers/auth.py` already loads `role_row`): the validator of `OrgMembershipPublic` fills the new fields. SITE_ADMIN keeps an empty list. Example updated.

6. **Seed** `scripts/seed_e2e.py`: user `e2e-caja` with role `Caja` (looked up by name, permissions rewritten each run); each run resets STAFF to `staff_default` and deletes the other custom roles of the e2e org after moving their members to STAFF. `tests/test_seed_e2e.py` covers the new user, the reset of STAFF, and a stray custom role removed.

7. **Walks and docs**.
   - `tests/test_route_permissions.py`: the four roles routes in `CALLS` (`Rule.ADMIN`, a spare custom role for `PATCH` and another for `DELETE`) and their statuses; a comment says they are new in PR 3.
   - `tests/test_org_access.py`: the four routes in `ROUTE_PERMISSIONS` with `ROLES_MANAGE`.
   - `tests/test_contact_visibility.py`: nothing to add. The roles routes carry no guest, request or event, so they need no `contact_scope` (`CLAUDE.md`, "Datos de contacto"). The new events have no contact data, so `redact_event_reason` leaves them alone (8).
   - `openapi.json` regenerated.
   - `CLAUDE.md`: the `lock_org` bullet adds role writes and member removal; the roles bullet of "Avisos push" mentions the roles API.

## Tests (10.1, PR 3 lines)

- Roles: create, rename, edit permissions, delete; the same name in another case (409, also against "admin"); a reserved permission (422); a missing `requires` (422, `guests:merge` without `guests:contact` included); an unknown key (422 from validation); ADMIN not editable (409); STAFF not renamed (409) but its permissions editable and its own name accepted; a system role not deleted (409); a role with members (409 with the count); a role of another org (404); 401 without auth per route; 403 for STAFF per route; the 21st custom role (409); list order and `member_count`, `editable`, `deletable`; an unknown key stored in the array does not break `GET roles` nor `userinfo`.
- Escalation: the service with an editor without a permission (403 error), and revoking what the editor lacks passes.
- Members: `role_id` on `POST` and `PATCH`; `role_id` of another org and unknown (404); both or neither (422); the new response fields; the duplicate 409.
- Last admin: demote and remove the last one (409, exact texts), also as SITE_ADMIN; a disabled or unapproved admin does not count; with two admins it passes; an org with no admins lets other changes pass; disabling the last admin through `/staff/{id}/disable` is not blocked; `PATCH` and `DELETE` members and every roles write wait for the org lock (pattern of `test_merge_waits_for_org_lock`).
- Audit: each roles and members write writes its event with the exact reason, `actor_id` and `org_id`, `guest_id` and `meetup_id` null; a no-op `PATCH` writes none; the event and the change go in one commit (a wrapped `session.commit` sees both pending and runs once).
- userinfo: `permissions` for ADMIN (whole catalog), STAFF (defaults), a custom role; SITE_ADMIN with an empty list.
- Push (7.3, no rule change): a custom role with `registrations:review` is neither a recipient nor eligible.

## Checks

`basedpyright`, `ruff check`, `ruff format --check`, full `pytest` against a private Postgres on port 5434, patch coverage against `git diff main -- app`, an Opus review of the diff before the PR.

## Review of this plan (Opus, against the code)

Applied:
- The member response helper goes in with the schema change, so no commit returns 500 on the members routes.
- Existing tests that demote or remove the only ADMIN (`test_update_member_role_moves_role_id_and_push_recipients`, `test_org_admin_who_demotes_themselves_loses_admin_access`, the `DELETE` tests) get a second ADMIN member.
- The last-admin check runs only when the current role is ADMIN and the new one is not, before any change (no autoflush); a no-op `PATCH` on the last admin is a 200 with no event.
- Escalation compares against `resolve_permissions(role)`, so a dormant stored key that a write makes effective counts as granted.
- `GET roles` checks the org (404 for a SITE_ADMIN with an unknown org).
- Names are compared with `lower()` in SQL, as the unique index does.
- Revoking approval (`PATCH /staff/{id}/approve` with false) is not blocked either, with a test next to disable.
- The seed finds `Caja` with `lower(name)` and removes the other custom roles first.
- `DELETE` responses combine only errors with `merge_error_responses`; the 422 of the member body says where to find a `role_id`.

## Review of the diff (Opus)

Applied: the escalation 403 of member writes in OpenAPI, merged with the missing permission 403; the edited role reloaded after `lock_org` (`populate_existing`), since `get_org_access` may have loaded it before the lock; permissions assigned only when something changes (no autoflushed UPDATE without a commit); the inactive-admin test also removes; route tests of escalation on `PATCH roles` and `PATCH members`; the one-commit test for every roles write; no `assert` for control flow; the member 404 in the "Cannot X" pattern.

Not applied:
- Checking the current role of the member being demoted or removed against the editor: that is a role hierarchy, out of scope (spec 12), and in v1 only ADMIN manages members.
- Moving `resolve_permissions` to `app/core/permissions.py`: the spec places it in `app/services/org_roles.py` (5.1, 7.3), and the schema import is a pure function (plan decisions).
