"""Tests for the roles API of an organization (roles spec 6.1, 6.2, 7.1 and 8)."""

import uuid

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlmodel import Session, col, select

from app.core.deps import OrgAccess, get_org_access
from app.core.permissions import PERMISSIONS, OrgPermission
from app.main import app
from app.models.models import EventLog, EventType, Organization, OrgRole, OrgRoleRow, User
from app.services.org_role_admin import MAX_CUSTOM_ROLES
from app.services.org_roles import get_system_role
from tests.conftest import make_org, make_org_member, make_user
from tests.test_organizations import _assert_waits_for_org_lock


def _url(org: Organization, role_id: uuid.UUID | None = None) -> str:
    base = f"/organizations/{org.id}/roles"
    return base if role_id is None else f"{base}/{role_id}"


def _role(session: Session, org: Organization, name: str = "Caja", permissions: list[str] | None = None) -> OrgRoleRow:
    role = OrgRoleRow(org_id=org.id, name=name, permissions=permissions or [])
    session.add(role)
    session.flush()
    return role


def _events(session: Session, org: Organization) -> list[EventLog]:
    session.expire_all()
    return list(session.exec(select(EventLog).where(EventLog.org_id == org.id).order_by(col(EventLog.id))).all())


@pytest.fixture
def admin(session: Session, org_admin_headers: dict, staff_user: User) -> User:
    """staff_user, ADMIN of org through org_admin_headers."""
    return staff_user


# -- GET roles --


def test_list_roles_returns_the_catalog_and_the_roles_in_order(
    client: TestClient, session: Session, org: Organization, org_admin_headers: dict
):
    """
    Verify the catalog, the order ADMIN, STAFF, custom by name, and the computed fields of each role.

    WHY: Velvet draws the roles settings from this one response (roles spec 6.1).
    """
    zeta = _role(session, org, "zeta", ["stats:view"])
    alfa = _role(session, org, "Alfa", ["door:checkin", "payments:manage"])
    make_org_member(session, org=org, user=make_user(session, username="cajera"), role=alfa)

    resp = client.get(_url(org), headers=org_admin_headers)

    assert resp.status_code == status.HTTP_200_OK
    body = resp.json()
    assert [p["key"] for p in body["permissions"]] == [p.value for p in PERMISSIONS]
    merge = next(p for p in body["permissions"] if p["key"] == "guests:merge")
    assert merge == {
        "key": "guests:merge",
        "group": "guests",
        "reserved_for_admin": False,
        "requires": ["guests:contact"],
    }
    admin_role = get_system_role(session, org.id, OrgRole.ADMIN)
    staff_role = get_system_role(session, org.id, OrgRole.STAFF)
    assert body["roles"] == [
        {
            "id": str(admin_role.id),
            "name": "Admin",
            "system_key": "ADMIN",
            "permissions": [p.value for p in PERMISSIONS],
            "member_count": 1,
            "editable": False,
            "deletable": False,
        },
        {
            "id": str(staff_role.id),
            "name": "Staff",
            "system_key": "STAFF",
            "permissions": ["door:checkin", "guests:edit", "meetups:import"],
            "member_count": 0,
            "editable": True,
            "deletable": False,
        },
        {
            "id": str(alfa.id),
            "name": "Alfa",
            "system_key": None,
            "permissions": ["door:checkin", "payments:manage"],
            "member_count": 1,
            "editable": True,
            "deletable": True,
        },
        {
            "id": str(zeta.id),
            "name": "zeta",
            "system_key": None,
            "permissions": ["stats:view"],
            "member_count": 0,
            "editable": True,
            "deletable": True,
        },
    ]


def test_list_roles_leaves_out_an_unknown_stored_key(
    client: TestClient, session: Session, org: Organization, org_admin_headers: dict
):
    """
    Verify that a key the catalog does not have is left out of GET roles and of userinfo, without errors.

    WHY: a code rollback can leave such keys; a list[OrgPermission] response with them would be a 500.
    """
    odd = _role(session, org, "Rara", ["door:checkin", "teleport:anyone"])
    make_org_member(session, org=org, user=make_user(session, username="rara"), role=odd)

    roles = client.get(_url(org), headers=org_admin_headers)
    login = client.post("/auth/token", data={"username": "rara", "password": "a-very-secure-passphrase"})
    userinfo = client.get("/auth/userinfo", headers={"Authorization": f"Bearer {login.json()['access_token']}"})

    assert roles.status_code == status.HTTP_200_OK
    assert next(r for r in roles.json()["roles"] if r["name"] == "Rara")["permissions"] == ["door:checkin"]
    assert userinfo.status_code == status.HTTP_200_OK
    assert userinfo.json()["org_memberships"][0]["permissions"] == ["door:checkin"]


def test_list_roles_returns_404_for_an_unknown_org(client: TestClient, site_admin_headers: dict):
    """
    Verify that a SITE_ADMIN gets 404 for an org that does not exist.

    WHY: the SITE_ADMIN access never queries the membership, so without the check an unknown org lists nothing.
    """
    resp = client.get(f"/organizations/{uuid.uuid4()}/roles", headers=site_admin_headers)

    assert resp.status_code == status.HTTP_404_NOT_FOUND


# -- POST roles --


def test_create_role_returns_201_and_writes_its_event(
    client: TestClient, session: Session, org: Organization, org_admin_headers: dict, admin: User
):
    """
    Verify that a new role is stored in catalog order, without repeats, and writes ORG_ROLE_CREATED.

    WHY: every role change is in the audit trail with the exact reason of roles spec 8.
    """
    resp = client.post(
        _url(org),
        json={"name": "  Puerta  ", "permissions": ["guests:edit", "door:checkin", "guests:edit"]},
        headers=org_admin_headers,
    )

    assert resp.status_code == status.HTTP_201_CREATED
    body = resp.json()
    assert (body["name"], body["permissions"], body["member_count"]) == ("Puerta", ["door:checkin", "guests:edit"], 0)
    role = session.get(OrgRoleRow, uuid.UUID(body["id"]))
    assert role is not None and role.permissions == ["door:checkin", "guests:edit"]
    assert role.created_by_id == admin.id
    [event] = _events(session, org)
    assert (event.event_type, event.actor_id, event.guest_id, event.meetup_id) == (
        EventType.ORG_ROLE_CREATED,
        admin.id,
        None,
        None,
    )
    assert event.reason == f"Role 'Puerta' ({role.id}) created with door:checkin, guests:edit"


def test_create_role_without_permissions_says_so_in_the_event(
    client: TestClient, session: Session, org: Organization, org_admin_headers: dict
):
    """
    Verify that a role created with no permissions is 201 and its event says so.

    WHY: the create dialog of Velvet sends only a name (roles spec 9.2).
    """
    resp = client.post(_url(org), json={"name": "Vacio"}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_201_CREATED
    assert resp.json()["permissions"] == []
    assert _events(session, org)[0].reason == f"Role 'Vacio' ({resp.json()['id']}) created with no permissions"


@pytest.mark.parametrize("name", ["caja", "ADMIN", "staff"])
def test_create_role_returns_409_for_a_name_taken_in_another_case(
    client: TestClient, session: Session, org: Organization, org_admin_headers: dict, name: str
):
    """
    Verify that a name already used by any role of the org, case ignored, is 409.

    WHY: two roles called Caja and caja (or a custom "admin") would confuse who has what.
    """
    _role(session, org, "Caja")

    resp = client.post(_url(org), json={"name": name}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_409_CONFLICT
    assert resp.json()["detail"].startswith(f"Cannot create role '{name}': role '")
    assert resp.json()["detail"].endswith("already has that name (names ignore case). Choose another name.")


def test_create_role_returns_409_past_the_custom_role_limit(
    client: TestClient, session: Session, org: Organization, org_admin_headers: dict
):
    """
    Verify that the 21st custom role of an org is 409 and the system roles do not count.

    WHY: the roles settings do not paginate (roles spec 6.2).
    """
    for i in range(MAX_CUSTOM_ROLES):
        _role(session, org, f"Rol {i}")

    resp = client.post(_url(org), json={"name": "Uno mas"}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_409_CONFLICT
    assert resp.json()["detail"] == (
        f"Cannot create role 'Uno mas': organization {org.id} already has 20 custom roles, the most it can have. "
        "Delete a role it no longer uses first."
    )


@pytest.mark.parametrize(
    ("permissions", "message"),
    [
        pytest.param(
            ["door:checkin", "api_tokens:manage"],
            "Cannot create role 'Caja': only the Admin role can have api_tokens:manage. Remove it from permissions.",
            id="reserved",
        ),
        pytest.param(
            ["guests:merge"],
            "Cannot create role 'Caja': guests:merge cannot be on without guests:contact. "
            "Add guests:contact or remove guests:merge.",
            id="merge without contact",
        ),
        pytest.param(
            ["door:guest_type"],
            "Cannot create role 'Caja': door:guest_type cannot be on without payments:manage. "
            "Add payments:manage or remove door:guest_type.",
            id="guest type without payments",
        ),
    ],
)
def test_create_role_returns_422_for_permissions_that_break_the_catalog(
    client: TestClient, session: Session, org: Organization, org_admin_headers: dict, permissions: list, message: str
):
    """
    Verify that a reserved permission or one without its requires is 422 and nothing is stored.

    WHY: only ADMIN may manage members, roles and tokens; a merge or a type change without its pair is a gap.
    """
    resp = client.post(_url(org), json={"name": "Caja", "permissions": permissions}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert resp.json()["detail"] == message
    assert session.exec(select(OrgRoleRow).where(OrgRoleRow.name == "Caja")).first() is None


@pytest.mark.parametrize(
    "body", [{"name": "Caja", "permissions": ["teleport:anyone"]}, {"name": "   "}, {"name": "x" * 41}]
)
def test_create_role_returns_422_for_an_invalid_body(
    client: TestClient, org: Organization, org_admin_headers: dict, body
):
    """
    Verify that an unknown permission key and a blank or long name are validation errors.

    WHY: the enum and the name constraints are the API contract in openapi.json.
    """
    resp = client.post(_url(org), json=body, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


# -- PATCH roles --


def test_update_role_renames_and_replaces_permissions_with_one_event(
    client: TestClient, session: Session, org: Organization, org_admin_headers: dict, admin: User
):
    """
    Verify a rename and a permission change in one PATCH and the exact ORG_ROLE_UPDATED reason.

    WHY: the audit trail says what changed: the old name, what was granted and what was revoked (roles spec 8).
    """
    role = _role(session, org, "Door", ["door:checkin", "guests:edit"])

    resp = client.patch(
        _url(org, role.id),
        json={"name": "Puerta", "permissions": ["door:checkin", "payments:manage"]},
        headers=org_admin_headers,
    )

    assert resp.status_code == status.HTTP_200_OK
    assert (resp.json()["name"], resp.json()["permissions"]) == ("Puerta", ["door:checkin", "payments:manage"])
    [event] = _events(session, org)
    assert (event.event_type, event.actor_id) == (EventType.ORG_ROLE_UPDATED, admin.id)
    assert event.reason == (
        f"Role 'Puerta' ({role.id}): renamed from 'Door'; granted payments:manage; revoked guests:edit"
    )


def test_update_role_that_changes_nothing_writes_no_event(
    client: TestClient, session: Session, org: Organization, org_admin_headers: dict
):
    """
    Verify that a PATCH with the current name and permissions is 200 and writes no event.

    WHY: Velvet saves the whole form; an unchanged form must not fill the audit trail.
    """
    role = _role(session, org, "Caja", ["door:checkin"])

    resp = client.patch(
        _url(org, role.id), json={"name": "Caja", "permissions": ["door:checkin"]}, headers=org_admin_headers
    )
    empty = client.patch(_url(org, role.id), json={}, headers=org_admin_headers)

    assert (resp.status_code, empty.status_code) == (status.HTTP_200_OK, status.HTTP_200_OK)
    assert _events(session, org) == []


def test_update_role_allows_a_change_of_case_of_its_own_name(
    client: TestClient, session: Session, org: Organization, org_admin_headers: dict
):
    """
    Verify that renaming a custom role to its own name in another case is a rename, not a conflict.

    WHY: the name check ignores the role itself.
    """
    role = _role(session, org, "caja")

    resp = client.patch(_url(org, role.id), json={"name": "Caja"}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["name"] == "Caja"


def test_update_role_returns_409_for_a_name_of_another_role(
    client: TestClient, session: Session, org: Organization, org_admin_headers: dict
):
    """
    Verify that renaming to the name of another role, case ignored, is 409 and nothing changes.

    WHY: names are unique per org (roles spec 6.2).
    """
    _role(session, org, "Caja")
    role = _role(session, org, "Puerta")

    resp = client.patch(_url(org, role.id), json={"name": "CAJA"}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_409_CONFLICT
    assert resp.json()["detail"] == (
        f"Cannot update role 'Puerta': role 'Caja' of organization {org.id} already has that name "
        "(names ignore case). Choose another name."
    )


def test_update_role_returns_409_for_the_admin_role(
    client: TestClient, session: Session, org: Organization, org_admin_headers: dict
):
    """
    Verify that the ADMIN role cannot be edited, not even with its own values.

    WHY: ADMIN always has every permission, so nobody can leave an org without whoever runs it.
    """
    admin_role = get_system_role(session, org.id, OrgRole.ADMIN)

    resp = client.patch(_url(org, admin_role.id), json={"permissions": []}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_409_CONFLICT
    assert resp.json()["detail"].startswith("Cannot update role 'Admin': the Admin role always has every permission")


def test_update_role_edits_staff_permissions_but_not_its_name(
    client: TestClient, session: Session, org: Organization, org_admin_headers: dict
):
    """
    Verify that STAFF takes new permissions and its own name, and a different name (even "staff") is 409.

    WHY: system role names are fixed (roles spec 13); the form sends the name it shows.
    """
    staff = get_system_role(session, org.id, OrgRole.STAFF)

    edited = client.patch(
        _url(org, staff.id),
        json={"name": "Staff", "permissions": ["door:checkin", "stats:view"]},
        headers=org_admin_headers,
    )
    renamed = client.patch(_url(org, staff.id), json={"name": "staff"}, headers=org_admin_headers)

    assert edited.status_code == status.HTTP_200_OK
    assert edited.json()["permissions"] == ["door:checkin", "stats:view"]
    assert renamed.status_code == status.HTTP_409_CONFLICT
    assert renamed.json()["detail"] == (
        "Cannot update role 'Staff': system roles keep their name. Create a custom role to use the name 'staff'."
    )


def test_update_role_returns_422_for_merge_without_contact(
    client: TestClient, session: Session, org: Organization, org_admin_headers: dict
):
    """
    Verify that a role with guests:merge and without guests:contact cannot be saved, and nothing changes.

    WHY: a merge writes phone, Instagram and Telegram (roles spec 3.2).
    """
    role = _role(session, org, "Fusion", ["guests:contact"])

    resp = client.patch(
        _url(org, role.id), json={"name": "Otro", "permissions": ["guests:merge"]}, headers=org_admin_headers
    )

    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    session.refresh(role)
    assert (role.name, role.permissions) == ("Fusion", ["guests:contact"])


def test_update_role_returns_404_for_a_role_of_another_org(
    client: TestClient, session: Session, org: Organization, org_admin_headers: dict
):
    """
    Verify that a role of another org answers 404, as a missing one.

    WHY: an admin of one org must not touch, nor learn the ids of, another org's roles.
    """
    other = make_org(session, name="Other Org", slug="other-org")
    foreign = _role(session, other, "Caja")

    resp = client.patch(_url(org, foreign.id), json={"name": "Robada"}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_404_NOT_FOUND
    assert resp.json()["detail"] == (
        f"Cannot find role {foreign.id} in organization {org.id}. "
        f"List the organization's roles with GET /organizations/{org.id}/roles to find the correct id."
    )


# -- DELETE roles --


def test_delete_role_returns_204_and_writes_its_event(
    client: TestClient, session: Session, org: Organization, org_admin_headers: dict, admin: User
):
    """
    Verify that a custom role nobody has is deleted with ORG_ROLE_DELETED.

    WHY: the event keeps the name and the id of a role that is gone.
    """
    role = _role(session, org, "Caja")
    role_id = role.id

    resp = client.delete(_url(org, role_id), headers=org_admin_headers)

    assert resp.status_code == status.HTTP_204_NO_CONTENT
    assert session.get(OrgRoleRow, role_id) is None
    [event] = _events(session, org)
    assert (event.event_type, event.actor_id, event.reason) == (
        EventType.ORG_ROLE_DELETED,
        admin.id,
        f"Role 'Caja' ({role_id}) deleted",
    )


@pytest.mark.parametrize("key", [OrgRole.ADMIN, OrgRole.STAFF])
def test_delete_role_returns_409_for_a_system_role(
    client: TestClient, session: Session, org: Organization, org_admin_headers: dict, key: OrgRole
):
    """
    Verify that Admin and Staff are never deleted.

    WHY: every org keeps its system roles (roles spec 7.1, rule 4).
    """
    resp = client.delete(_url(org, get_system_role(session, org.id, key).id), headers=org_admin_headers)

    assert resp.status_code == status.HTTP_409_CONFLICT
    assert resp.json()["detail"].endswith("Admin and Staff are system roles and every organization keeps them.")


def test_delete_role_returns_409_while_members_have_it(
    client: TestClient, session: Session, org: Organization, org_admin_headers: dict
):
    """
    Verify that a role with members is 409, says how many and what to do.

    WHY: deleting it would change the access of its members silently (roles spec 13).
    """
    role = _role(session, org, "Caja")
    for name in ("una", "dos"):
        make_org_member(session, org=org, user=make_user(session, username=name), role=role)

    resp = client.delete(_url(org, role.id), headers=org_admin_headers)

    assert resp.status_code == status.HTTP_409_CONFLICT
    assert resp.json()["detail"] == (
        f"Cannot delete role 'Caja': 2 members of organization {org.id} still have it. "
        f"Give them another role first with PATCH /organizations/{org.id}/members/{{user_id}}."
    )


# -- Access, atomicity and the lock --


def _calls(org: Organization, role_id: uuid.UUID) -> list[tuple[str, str, dict | None]]:
    return [
        ("GET", _url(org), None),
        ("POST", _url(org), {"name": "Nueva"}),
        ("PATCH", _url(org, role_id), {"name": "Otra"}),
        ("DELETE", _url(org, role_id), None),
    ]


def test_roles_routes_return_401_without_auth(client: TestClient, session: Session, org: Organization):
    """
    Verify that every roles route is 401 without a token.

    WHY: the roles settings are behind login like every org route.
    """
    role = _role(session, org)

    statuses = [client.request(m, url, json=body).status_code for m, url, body in _calls(org, role.id)]

    assert statuses == [status.HTTP_401_UNAUTHORIZED] * 4


def test_roles_routes_return_403_for_staff(
    client: TestClient, session: Session, org: Organization, org_staff_headers: dict
):
    """
    Verify that every roles route is 403 for STAFF, with the missing permission named.

    WHY: roles:manage is reserved for ADMIN (roles spec 7.1, rule 1).
    """
    role = _role(session, org)

    responses = [client.request(m, url, json=body, headers=org_staff_headers) for m, url, body in _calls(org, role.id)]

    assert [r.status_code for r in responses] == [status.HTTP_403_FORBIDDEN] * 4
    assert all("lacks the 'roles:manage' permission" in r.json()["detail"] for r in responses)


@pytest.mark.parametrize("method", ["POST", "PATCH", "DELETE"])
def test_role_change_and_its_event_go_in_one_commit(
    client: TestClient,
    session: Session,
    org: Organization,
    org_admin_headers: dict,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
):
    """
    Verify that the role change and its event are pending together at the single commit of the request.

    WHY: a failed commit must leave neither (roles spec 8); one commit holding both guarantees it.
    """
    role = _role(session, org, "Vieja")
    pending: list[list[object]] = []
    real_commit = session.commit

    def commit() -> None:
        pending.append([*session.new, *session.dirty, *session.deleted])
        real_commit()

    monkeypatch.setattr(session, "commit", commit)
    url = _url(org) if method == "POST" else _url(org, role.id)
    body = {"name": "Caja", "permissions": ["door:checkin"]} if method != "DELETE" else None

    resp = client.request(method, url, json=body, headers=org_admin_headers)

    assert resp.is_success, resp.text
    assert len(pending) == 1
    assert {type(obj) for obj in pending[0]} >= {OrgRoleRow, EventLog}


@pytest.mark.parametrize("method", ["POST", "PATCH", "DELETE"])
def test_role_writes_wait_for_org_lock(
    client: TestClient, session: Session, org: Organization, org_admin_headers: dict, method: str
):
    """
    Verify that every roles write blocks on the org lock.

    WHY: role and member writes of an org must not interleave (roles spec 6.5).
    """
    role = _role(session, org)
    url = _url(org) if method == "POST" else _url(org, role.id)
    body = {"name": "Nueva"} if method != "DELETE" else None

    _assert_waits_for_org_lock(session, org, lambda: client.request(method, url, json=body, headers=org_admin_headers))


def test_role_and_member_writes_answer_403_to_an_editor_short_of_a_permission(
    client: TestClient, session: Session, org: Organization, org_admin_headers: dict, admin: User
):
    """
    Verify that the routes answer 403 to an escalation by an editor who manages roles and members, without stats:view.

    WHY: no real role is such an editor in v1 (roles spec 7.1, rule 2), so the access is faked for this request.
    """
    editor = OrgAccess(
        user=admin,
        org_id=org.id,
        is_site_admin=False,
        role_id=None,
        role_name="Encargada",
        system_key=None,
        permissions=frozenset(PERMISSIONS) - {OrgPermission.STATS_VIEW},
    )
    stats = _role(session, org, "Stats", ["stats:view"])
    other = _role(session, org, "Otra")
    carla = make_user(session, username="carla")
    app.dependency_overrides[get_org_access] = lambda: editor
    try:
        role_write = client.post(
            _url(org), json={"name": "Nueva", "permissions": ["stats:view"]}, headers=org_admin_headers
        )
        member_write = client.post(
            f"/organizations/{org.id}/members/{carla.id}", json={"role_id": str(stats.id)}, headers=org_admin_headers
        )
        role_update = client.patch(_url(org, other.id), json={"permissions": ["stats:view"]}, headers=org_admin_headers)
        member_update = client.patch(
            f"/organizations/{org.id}/members/{admin.id}", json={"role_id": str(stats.id)}, headers=org_admin_headers
        )
    finally:
        del app.dependency_overrides[get_org_access]

    responses = (role_write, member_write, role_update, member_update)
    assert [r.status_code for r in responses] == [status.HTTP_403_FORBIDDEN] * 4
    assert role_write.json()["detail"] == (
        "Cannot create role 'Nueva': your own role lacks stats:view, so you cannot grant it. "
        "Ask an organization admin to make this change."
    )
    assert member_write.json()["detail"].startswith("Cannot assign role 'Stats': it grants stats:view")
