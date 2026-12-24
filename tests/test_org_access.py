"""
How a user's access to an org is decided: resolve_permissions, resolve_org_access,
can_see_contact, and the permission each org route asks for (roles spec 5).
"""

import pytest
from fastapi import HTTPException, status
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import event
from sqlmodel import Session

from app.core.deps import (
    OrgAccessDependency,
    OrgPermissionCheck,
    RequestPrincipal,
    can_see_contact,
    get_org_access,
    get_org_access_for,
    get_site_admin,
    resolve_org_access,
)
from app.core.permissions import PERMISSIONS, STAFF_DEFAULT_PERMISSIONS, OrgPermission
from app.main import app
from app.models.models import Organization, OrgRole, OrgRoleRow, PossibleRoles, User
from app.services.org_roles import get_system_role, resolve_permissions
from tests.conftest import get_auth_headers, make_guest, make_org_member, make_user
from tests.test_route_permissions import CALLS, PASSWORD, Actor, Call, Rule, World


def _role(session: Session, org: Organization, permissions: list[str], name: str = "Puerta") -> OrgRoleRow:
    """A custom role seeded straight in the database, as a bug or a hand edit could leave it."""
    role = OrgRoleRow(org_id=org.id, name=name, permissions=permissions)
    session.add(role)
    session.flush()
    return role


# -- resolve_permissions --


def test_resolve_permissions_gives_admin_the_whole_catalog(session: Session, org: Organization):
    """
    Verify that the ADMIN system role has every permission although it stores none.

    WHY: ADMIN's permissions are computed, so a permission added later reaches ADMIN alone (roles spec 4.1).
    """
    admin = get_system_role(session, org.id, OrgRole.ADMIN)

    assert admin.permissions == []
    assert resolve_permissions(admin) == frozenset(PERMISSIONS)


def test_resolve_permissions_gives_staff_its_stored_defaults(session: Session, org: Organization):
    """
    Verify that the STAFF system role has exactly its stored defaults.

    WHY: STAFF must keep exactly what every member could do before roles.
    """
    assert resolve_permissions(get_system_role(session, org.id, OrgRole.STAFF)) == STAFF_DEFAULT_PERMISSIONS


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        pytest.param(["door:checkin", "teleport:anyone"], {OrgPermission.DOOR_CHECKIN}, id="unknown key"),
        pytest.param(["door:checkin", "members:manage"], {OrgPermission.DOOR_CHECKIN}, id="reserved key"),
        pytest.param(["guests:merge", "stats:view"], {OrgPermission.STATS_VIEW}, id="missing requires"),
        pytest.param(
            ["guests:merge", "guests:contact"],
            {OrgPermission.GUESTS_MERGE, OrgPermission.GUESTS_CONTACT},
            id="requires met",
        ),
    ],
)
def test_resolve_permissions_enforces_the_catalog_rules_on_read(
    session: Session, org: Organization, stored: list[str], expected: set[OrgPermission]
):
    """
    Verify that a role row breaking the catalog rules grants only what the rules allow.

    WHY: a row written by hand or by a bug must not give access; an unknown key (a rollback) must not crash.
    """
    assert resolve_permissions(_role(session, org, stored)) == frozenset(expected)


# -- resolve_org_access --


def test_resolve_org_access_of_a_site_admin_has_everything_without_a_query(session: Session, org: Organization):
    """
    Verify that a SITE_ADMIN who is not a member gets every permission and no membership query runs.

    WHY: the SITE_ADMIN bypass is how a site admin works in any org, as before roles.
    """
    boss = make_user(session, username="boss", role=PossibleRoles.SITE_ADMIN)
    assert boss.role is not None  # loaded now, so only resolve_org_access's own queries are counted
    statements: list[str] = []

    def record(_conn: object, _cursor: object, statement: str, *_rest: object) -> None:
        statements.append(statement)

    connection = session.connection()
    event.listen(connection, "before_cursor_execute", record)
    try:
        access = resolve_org_access(session, boss, org.id)
    finally:
        event.remove(connection, "before_cursor_execute", record)

    assert access.is_site_admin is True
    assert access.permissions == frozenset(PERMISSIONS)
    assert access.role_id is None
    assert [s for s in statements if "user_organizations" in s] == []


def test_resolve_org_access_of_a_site_admin_who_is_a_member_ignores_the_membership(session: Session, org: Organization):
    """
    Verify that a SITE_ADMIN who is also a STAFF member still gets every permission, without a role.

    WHY: the bypass comes first, as before roles: a site admin's membership never narrows their access.
    """
    boss = make_user(session, username="boss", role=PossibleRoles.SITE_ADMIN)
    make_org_member(session, org=org, user=boss, role=OrgRole.STAFF)

    access = resolve_org_access(session, boss, org.id)

    assert (access.is_site_admin, access.role_id, access.role_name) == (True, None, None)
    assert access.permissions == frozenset(PERMISSIONS)


def test_resolve_org_access_of_a_member_carries_their_role(session: Session, org: Organization):
    """
    Verify that a member's access carries their role and its permissions.

    WHY: the 403 message names the role, and the permissions come from it.
    """
    user = make_user(session, username="door")
    role = _role(session, org, ["door:checkin", "payments:manage"], name="Caja")
    make_org_member(session, org=org, user=user, role=role)

    access = resolve_org_access(session, user, org.id)

    assert (access.is_site_admin, access.role_id, access.role_name, access.system_key) == (False, role.id, "Caja", None)
    assert access.permissions == {OrgPermission.DOOR_CHECKIN, OrgPermission.PAYMENTS_MANAGE}
    assert access.can(OrgPermission.PAYMENTS_MANAGE) is True
    assert access.can(OrgPermission.GUESTS_EDIT) is False


def test_resolve_org_access_rejects_a_non_member_with_403(session: Session, org: Organization):
    """
    Verify that a user who is not a member gets 403.

    WHY: being a member is the base of every org route (roles spec 3.1).
    """
    user = make_user(session, username="elsewhere")

    with pytest.raises(HTTPException) as exc:
        resolve_org_access(session, user, org.id)

    assert exc.value.status_code == status.HTTP_403_FORBIDDEN
    assert f"org_id={org.id}" in exc.value.detail


# -- can_see_contact --


def _user_sees_contact(session: Session, user: User, org: Organization) -> bool:
    return can_see_contact(org.id, RequestPrincipal(user=user, token=None), resolve_org_access(session, user, org.id))


@pytest.mark.parametrize(
    ("role", "expected"),
    [(OrgRole.ADMIN, True), (OrgRole.STAFF, False)],
)
def test_can_see_contact_follows_the_system_role(session: Session, org: Organization, role: OrgRole, expected: bool):
    """
    Verify that ADMIN sees contact and STAFF does not.

    WHY: on deploy day ADMIN sees contact and STAFF does not, as before roles.
    """
    user = make_user(session, username="member")
    make_org_member(session, org=org, user=user, role=role)

    assert _user_sees_contact(session, user, org) is expected


def test_can_see_contact_lets_a_site_admin_see_every_org(session: Session, org: Organization):
    """
    Verify that a SITE_ADMIN who is not a member sees contact.

    WHY: a site admin must keep seeing contact data of every org, member or not.
    """
    boss = make_user(session, username="boss", role=PossibleRoles.SITE_ADMIN)

    assert _user_sees_contact(session, boss, org) is True


def test_can_see_contact_follows_the_guests_contact_permission(session: Session, org: Organization):
    """
    Verify that a custom role with guests:contact sees contact.

    WHY: contact is one permission, guests:contact, that any role can have.
    """
    user = make_user(session, username="member")
    make_org_member(session, org=org, user=user, role=_role(session, org, ["guests:contact"]))

    assert _user_sees_contact(session, user, org) is True


# -- The route table (roles spec 5.3) --

SITE_ADMIN_ONLY = "SITE_ADMIN"
P = OrgPermission
G = "/organizations/{org_id}/guests"
M = "/organizations/{org_id}/meetups"
AT = M + "/{meetup_id}/guests/{guest_id}"
R = M + "/{meetup_id:uuid}/registration-requests"
T = "/organizations/{org_id}/api-tokens"
S = "/organizations/{org_id}/stats"
E = "/organizations/{org_id}/events"

# What each org route asks for: None is the member base (3.1), a permission, or SITE_ADMIN only.
ROUTE_PERMISSIONS: dict[tuple[str, str], OrgPermission | str | None] = {
    ("GET", "/organizations/{org_id}"): None,
    ("PATCH", "/organizations/{org_id}"): SITE_ADMIN_ONLY,
    ("GET", "/organizations/{org_id}/members"): P.MEMBERS_MANAGE,
    ("POST", "/organizations/{org_id}/members/{user_id}"): P.MEMBERS_MANAGE,
    ("PATCH", "/organizations/{org_id}/members/{user_id}"): P.MEMBERS_MANAGE,
    ("DELETE", "/organizations/{org_id}/members/{user_id}"): P.MEMBERS_MANAGE,
    ("GET", "/organizations/{org_id}/geocode"): P.MEETUPS_MANAGE,
    ("GET", G + "/"): None,
    ("GET", G + "/banned"): None,
    ("GET", G + "/{guest_id:uuid}"): None,
    ("GET", G + "/{guest_id:uuid}/meetups"): None,
    ("GET", G + "/{guest_id:uuid}/displayname-history"): None,
    ("GET", G + "/by-mazmo-handle/{mazmo_handle}"): None,
    ("POST", G + "/mazmo"): P.GUESTS_EDIT,
    ("POST", G + "/manual"): P.GUESTS_EDIT,
    ("POST", G + "/refresh-mazmo"): P.GUESTS_EDIT,
    ("PATCH", G + "/{guest_id:uuid}"): P.GUESTS_EDIT,
    ("PATCH", G + "/{guest_id:uuid}/link-mazmo"): P.GUESTS_EDIT,
    ("PATCH", G + "/{guest_id:uuid}/unlink-mazmo"): P.GUESTS_EDIT,
    ("PATCH", G + "/{guest_id:uuid}/ban"): P.GUESTS_BAN,
    ("PATCH", G + "/{guest_id:uuid}/unban"): P.GUESTS_BAN,
    ("POST", G + "/{keep_id:uuid}/merge"): P.GUESTS_MERGE,
    ("GET", M + "/"): None,
    ("GET", M + "/{meetup_id}"): None,
    ("GET", M + "/{meetup_id}/guests"): None,
    ("GET", M + "/{meetup_id}/stats"): None,
    ("GET", M + "/{meetup_id}/weather"): None,
    ("POST", M + "/"): P.MEETUPS_IMPORT,
    ("POST", M + "/{meetup_id}/sync"): P.MEETUPS_IMPORT,
    ("POST", AT + "/checkin"): P.DOOR_CHECKIN,
    ("PATCH", AT + "/undo-checkin"): P.DOOR_CHECKIN,
    ("POST", AT + "/add-walkin"): P.DOOR_CHECKIN,
    ("PATCH", AT + "/type"): P.DOOR_GUEST_TYPE,
    ("PATCH", AT + "/payment"): P.PAYMENTS_MANAGE,
    ("PATCH", AT + "/payment/undo"): P.PAYMENTS_MANAGE,
    ("PATCH", M + "/{meetup_id}/enable-payment"): P.MEETUPS_MANAGE,
    ("PATCH", M + "/{meetup_id}/disable-payment"): P.MEETUPS_MANAGE,
    ("PATCH", M + "/{meetup_id}/location"): P.MEETUPS_MANAGE,
    ("PATCH", M + "/{meetup_id}/finalize"): P.MEETUPS_MANAGE,
    ("PATCH", M + "/{meetup_id}/unfinalize"): P.MEETUPS_MANAGE,
    ("POST", M + "/{meetup_id}/weather/refresh"): P.MEETUPS_MANAGE,
    ("GET", R): None,
    ("POST", R + "/{request_id:uuid}/approve"): P.REGISTRATIONS_REVIEW,
    ("POST", R + "/{request_id:uuid}/reject"): P.REGISTRATIONS_REVIEW,
    ("POST", R + "/{request_id:uuid}/contacted"): P.REGISTRATIONS_REVIEW,
    ("GET", E + "/"): P.EVENTS_VIEW_ALL,
    ("GET", E + "/meetups/{meetup_id}"): None,
    # Members see part of these; events:view_all shows all (checked inside the route).
    ("GET", E + "/guests/{guest_id}"): None,
    ("GET", E + "/staff/{staff_id}"): None,
    **{
        ("GET", S + f"/{tab}"): P.STATS_VIEW
        for tab in (
            "attendance",
            "arrivals",
            "no-shows",
            "demographics",
            "retention",
            "operations",
            "weather",
            "segment",
        )
    },
    ("GET", T): P.API_TOKENS_MANAGE,
    ("GET", T + "/catalog"): P.API_TOKENS_MANAGE,
    ("POST", T): P.API_TOKENS_MANAGE,
    ("PATCH", T + "/{token_id:uuid}"): P.API_TOKENS_MANAGE,
    ("DELETE", T + "/{token_id:uuid}"): P.API_TOKENS_MANAGE,
    ("POST", T + "/{token_id:uuid}/roll"): P.API_TOKENS_MANAGE,
    ("GET", "/organizations/{org_id}/roles"): P.ROLES_MANAGE,
    ("POST", "/organizations/{org_id}/roles"): P.ROLES_MANAGE,
    ("PATCH", "/organizations/{org_id}/roles/{role_id:uuid}"): P.ROLES_MANAGE,
    ("DELETE", "/organizations/{org_id}/roles/{role_id:uuid}"): P.ROLES_MANAGE,
}


def _org_routes() -> dict[tuple[str, str], APIRoute]:
    return {
        (method, route.path): route
        for route in app.routes
        if isinstance(route, APIRoute) and "{org_id" in route.path
        for method in route.methods
    }


def _calls(dependant: Dependant) -> list[object]:
    return [call for sub in dependant.dependencies for call in (sub.call, *_calls(sub))]


def test_route_table_covers_every_org_route():
    """
    Verify that the route table has an entry for every org route.

    WHY: a new org route without an entry would pick its check without anybody deciding it.
    """
    assert set(ROUTE_PERMISSIONS) == set(_org_routes())


@pytest.mark.parametrize("key", sorted(ROUTE_PERMISSIONS), ids=" ".join)
def test_route_asks_for_the_permission_of_the_table(key: tuple[str, str]):
    """
    Verify that each org route goes through get_org_access (or get_org_access_for, on routes that also take
    API tokens) and asks users for exactly the permission of the table.

    WHY: deps.py is the only place that decides (roles spec 5.3); a route comparing roles by hand would escape it.
    """
    calls = _calls(_org_routes()[key].dependant)
    asked = {call.permission for call in calls if isinstance(call, OrgPermissionCheck)} | {
        call.user_permission
        for call in calls
        if isinstance(call, OrgAccessDependency) and call.user_permission is not None
    }
    expected = ROUTE_PERMISSIONS[key]

    assert get_org_access in calls or get_org_access_for in calls
    if expected == SITE_ADMIN_ONLY:
        assert get_site_admin in calls
        assert asked == set()
    else:
        assert asked == ({expected} if expected is not None else set())


def test_route_table_matches_todays_rules():
    """
    Verify that member routes ask for nothing or a STAFF default, and admin routes for a permission STAFF lacks.

    WHY: with the system roles as migrated, that is what keeps the access of deploy day (the walk proves it too).
    """
    rules = {(call.method, call.route): call.rule for call in CALLS}
    wrong = []
    for key, permission in ROUTE_PERMISSIONS.items():
        rule = rules[key]
        if rule == Rule.SITE_ADMIN:
            ok = permission == SITE_ADMIN_ONLY
        elif rule == Rule.MEMBER:
            ok = permission is None or permission in STAFF_DEFAULT_PERMISSIONS
        else:
            ok = isinstance(permission, OrgPermission) and permission not in STAFF_DEFAULT_PERMISSIONS
        if not ok:
            wrong.append((key, rule, permission))

    assert wrong == []


# -- Each permission opens its routes and nothing else (roles spec 10.1) --


def _closure(permission: OrgPermission) -> set[OrgPermission]:
    return {permission, *PERMISSIONS[permission].requires}


def _walk_as(world: World, headers: dict[str, str], user: User) -> list[tuple[Call, Response]]:
    ids = {**world.ids(Actor.STAFF), "me": str(user.id)}
    responses = []
    for call in CALLS:
        body = (
            None
            if call.body is None
            else {k: v.format(**ids) if isinstance(v, str) else v for k, v in call.body.items()}
        )
        response = world.walker.request(
            call.method, call.path.format(**ids), json=body, params=call.query or None, headers=headers
        )
        responses.append((call, response))
    return responses


PER_PERMISSION = [p for p, spec in PERMISSIONS.items() if not spec.reserved_for_admin and p != P.GUESTS_CONTACT]


@pytest.mark.parametrize("permission", PER_PERMISSION, ids=str)
def test_custom_role_opens_exactly_the_routes_of_its_permission(
    session: Session, org: Organization, permission: OrgPermission, route_world: World
):
    """
    Verify that a custom role with one permission (and its requires) passes those routes and gets 403 on the rest.

    WHY: each switch of the roles settings must open its routes and nothing more; a permission without routes fails.
    """
    granted = _closure(permission)
    user = make_user(session, username="custom")
    make_org_member(session, org=org, user=user, role=_role(session, org, sorted(granted)))
    headers = get_auth_headers(route_world.client, "custom", PASSWORD)

    wrong = []
    opened = 0
    for call, response in _walk_as(route_world, headers, user):
        needed = ROUTE_PERMISSIONS[(call.method, call.route)]
        allowed = needed is None or needed in granted
        opened += needed == permission
        if allowed == (response.status_code == status.HTTP_403_FORBIDDEN) or response.status_code >= 500:
            wrong.append(f"{call.method} {call.path} -> {response.status_code} {response.text[:150]}")

    assert wrong == []
    assert opened > 0


@pytest.fixture
def route_world(
    client: TestClient,
    session: Session,
    org: Organization,
    site_admin_user: User,
    mock_mazmo_for_guests,
    mock_mazmo_for_meetups,
) -> World:
    return World(client, session, org, site_admin_user)


# -- Reads enforce the catalog rules --


def test_staff_row_with_a_reserved_permission_cannot_manage_members(
    client: TestClient, session: Session, org: Organization, org_staff_headers: dict
):
    """
    Verify that a STAFF row seeded with members:manage still gets 403 on the members list.

    WHY: a reserved permission written on STAFF by hand or by a bug must not open the members routes.
    """
    staff = get_system_role(session, org.id, OrgRole.STAFF)
    staff.permissions = [*staff.permissions, "members:manage"]
    session.add(staff)
    session.flush()

    response = client.get(f"/organizations/{org.id}/members", headers=org_staff_headers)

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json()["detail"] == (
        f"Cannot call 'List members of an organization': your role 'Staff' in organization {org.id} "
        "lacks the 'members:manage' permission. "
        "Ask an organization admin to grant it in the organization's roles settings."
    )


def test_merge_without_guests_contact_is_403(client: TestClient, session: Session, org: Organization):
    """
    Verify that guests:merge without guests:contact gets 403 on merge.

    WHY: a merge writes contact data, so guests:merge without guests:contact grants nothing.
    """
    user = make_user(session, username="merger")
    make_org_member(session, org=org, user=user, role=_role(session, org, ["guests:merge"]))
    keep = make_guest(session, org=org, mazmo_user_id=None, mazmo_handle=None, displayname="Queda")
    absorb = make_guest(session, org=org, mazmo_user_id=None, mazmo_handle=None, displayname="Se va")

    response = client.post(
        f"/organizations/{org.id}/guests/{keep.id}/merge",
        json={"absorb_id": str(absorb.id)},
        headers=get_auth_headers(client, "merger", PASSWORD),
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert "lacks the 'guests:merge' permission" in response.json()["detail"]


# -- Editing and contact are two permissions --


def test_contact_without_edit_cannot_patch_a_guest(client: TestClient, session: Session, org: Organization):
    """
    Verify that guests:contact without guests:edit gets 403 on PATCH guests/{id}.

    WHY: guests:contact shows contact data but does not open the edit route, even for a phone only.
    """
    user = make_user(session, username="viewer")
    make_org_member(session, org=org, user=user, role=_role(session, org, ["guests:contact"]))
    guest = make_guest(session, org=org)

    response = client.patch(
        f"/organizations/{org.id}/guests/{guest.id}",
        json={"phone": "+5491155550000"},
        headers=get_auth_headers(client, "viewer", PASSWORD),
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert "lacks the 'guests:edit' permission" in response.json()["detail"]


def test_edit_without_contact_patches_names_but_not_phones(client: TestClient, session: Session, org: Organization):
    """
    Verify that guests:edit without guests:contact edits a name but not a phone.

    WHY: guests:edit opens the route, and contact fields still need guests:contact (contact_admin_only).
    """
    user = make_user(session, username="editor")
    make_org_member(session, org=org, user=user, role=_role(session, org, ["guests:edit"]))
    guest = make_guest(session, org=org)
    headers = get_auth_headers(client, "editor", PASSWORD)
    url = f"/organizations/{org.id}/guests/{guest.id}"

    renamed = client.patch(url, json={"displayname": "Nuevo nombre"}, headers=headers)
    phoned = client.patch(url, json={"phone": "+5491155550000"}, headers=headers)

    assert renamed.status_code == status.HTTP_200_OK
    assert renamed.json()["displayname"] == "Nuevo nombre"
    assert phoned.status_code == status.HTTP_403_FORBIDDEN
    assert phoned.json()["detail"] == "contact_admin_only"


# -- One membership query per request (roles spec 5.2) --


def test_route_with_contact_scope_and_a_permission_queries_the_membership_once(
    client: TestClient, session: Session, org: Organization, org_admin_headers: dict
):
    """
    Verify that contact_scope and the permission check share one membership query.

    WHY: both depend on get_org_access, which FastAPI caches per request; before roles the same route queried twice.
    """
    statements: list[str] = []

    def record(_conn: object, _cursor: object, statement: str, *_rest: object) -> None:
        statements.append(statement)

    connection = session.connection()
    event.listen(connection, "before_cursor_execute", record)
    try:
        response = client.get(f"/organizations/{org.id}/events/", headers=org_admin_headers)
    finally:
        event.remove(connection, "before_cursor_execute", record)

    assert response.status_code == status.HTTP_200_OK
    assert len([s for s in statements if "user_organizations" in s]) == 1
