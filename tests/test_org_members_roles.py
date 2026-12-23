"""
Members with any role of the org, the last-admin rule and the member events (roles spec 6.3, 6.4, 6.5, 7.3 and 8).
"""

import uuid

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlmodel import Session, col, select

from app.core.permissions import PERMISSIONS
from app.models.models import EventLog, EventType, Organization, OrgRole, OrgRoleRow, User, UserOrganization
from app.services.org_roles import get_system_role, org_admin_recipient_ids, user_admin_org_ids
from tests.conftest import get_auth_headers, make_org, make_org_member, make_user
from tests.test_organizations import _assert_waits_for_org_lock

PASSWORD = "a-very-secure-passphrase"


def _url(org: Organization, user: User) -> str:
    return f"/organizations/{org.id}/members/{user.id}"


def _role(session: Session, org: Organization, name: str = "Caja", permissions: list[str] | None = None) -> OrgRoleRow:
    role = OrgRoleRow(org_id=org.id, name=name, permissions=permissions or ["door:checkin", "payments:manage"])
    session.add(role)
    session.flush()
    return role


def _events(session: Session, org: Organization) -> list[EventLog]:
    session.expire_all()
    return list(session.exec(select(EventLog).where(EventLog.org_id == org.id).order_by(col(EventLog.id))).all())


def _role_id(session: Session, org: Organization, user: User) -> uuid.UUID:
    session.expire_all()
    membership = session.get(UserOrganization, (user.id, org.id))
    assert membership is not None
    return membership.role_id


@pytest.fixture
def boss(session: Session, org: Organization) -> User:
    """The only admin of org."""
    user = make_user(session, username="boss")
    make_org_member(session, org=org, user=user, role=OrgRole.ADMIN)
    return user


@pytest.fixture
def boss_headers(client: TestClient, boss: User) -> dict[str, str]:
    return get_auth_headers(client, "boss", PASSWORD)


# -- role_id on POST and PATCH --


def test_add_member_with_role_id_returns_201_with_the_role(
    client: TestClient, session: Session, org: Organization, boss: User, boss_headers: dict
):
    """
    Verify that POST members takes any role of the org by id, answers the new fields and writes ORG_MEMBER_ADDED.

    WHY: custom roles are assigned by id (roles spec 6.3); role stays the legacy STAFF for old clients.
    """
    role = _role(session, org)
    carla = make_user(session, username="carla")

    resp = client.post(_url(org, carla), json={"role_id": str(role.id)}, headers=boss_headers)

    assert resp.status_code == status.HTTP_201_CREATED
    assert resp.json() == {
        "user_id": carla.id,
        "org_id": str(org.id),
        "role": "STAFF",
        "username": "carla",
        "role_id": str(role.id),
        "role_name": "Caja",
        "role_system_key": None,
    }
    [event] = _events(session, org)
    assert (event.event_type, event.actor_id, event.guest_id, event.meetup_id, event.reason) == (
        EventType.ORG_MEMBER_ADDED,
        boss.id,
        None,
        None,
        f"User 'carla' (id={carla.id}) added with role 'Caja'",
    )


def test_add_member_with_the_legacy_role_still_works(
    client: TestClient, session: Session, org: Organization, boss_headers: dict
):
    """
    Verify that the legacy body {"role": "ADMIN"} still assigns the system role.

    WHY: an old Velvet tab can stay open for days (roles spec 11).
    """
    carla = make_user(session, username="carla")

    resp = client.post(_url(org, carla), json={"role": "ADMIN"}, headers=boss_headers)

    assert resp.status_code == status.HTTP_201_CREATED
    assert (resp.json()["role"], resp.json()["role_name"], resp.json()["role_system_key"]) == (
        "ADMIN",
        "Admin",
        "ADMIN",
    )


@pytest.mark.parametrize("body", [{}, {"role": "STAFF", "role_id": "00000000-0000-0000-0000-000000000000"}])
def test_member_writes_return_422_without_exactly_one_role_field(
    client: TestClient, session: Session, org: Organization, boss: User, boss_headers: dict, body: dict
):
    """
    Verify that POST and PATCH members are 422 with both role fields or neither.

    WHY: with both, which one wins would be a guess (roles spec 6.3).
    """
    carla = make_user(session, username="carla")

    added = client.post(_url(org, carla), json=body, headers=boss_headers)
    changed = client.patch(_url(org, boss), json=body, headers=boss_headers)

    assert (added.status_code, changed.status_code) == (status.HTTP_422_UNPROCESSABLE_ENTITY,) * 2


@pytest.mark.parametrize("where", ["other org", "unknown"])
def test_member_writes_return_404_for_a_role_not_of_the_org(
    client: TestClient, session: Session, org: Organization, boss: User, boss_headers: dict, where: str
):
    """
    Verify that a role_id of another org or unknown is 404 on POST and PATCH, and nothing changes.

    WHY: a 422 would tell an id of another org exists; the composite FK would answer 500.
    """
    role_id = _role(session, make_org(session, name="Other", slug="other")).id if where == "other org" else uuid.uuid4()
    carla = make_user(session, username="carla")

    added = client.post(_url(org, carla), json={"role_id": str(role_id)}, headers=boss_headers)
    changed = client.patch(_url(org, boss), json={"role_id": str(role_id)}, headers=boss_headers)

    assert (added.status_code, changed.status_code) == (status.HTTP_404_NOT_FOUND,) * 2
    assert added.json()["detail"] == (
        f"Cannot assign role {role_id}: it is not a role of organization {org.id}. "
        f"List the organization's roles with GET /organizations/{org.id}/roles to find the correct id."
    )
    assert _role_id(session, org, boss) == get_system_role(session, org.id, OrgRole.ADMIN).id


def test_add_existing_member_returns_409_naming_their_role(
    client: TestClient, session: Session, org: Organization, boss_headers: dict
):
    """
    Verify that adding a member again is 409 and names the role they have.

    WHY: with custom roles, "STAFF" would hide which role they really have.
    """
    carla = make_user(session, username="carla")
    make_org_member(session, org=org, user=carla, role=_role(session, org))

    resp = client.post(_url(org, carla), json={"role": "STAFF"}, headers=boss_headers)

    assert resp.status_code == status.HTTP_409_CONFLICT
    assert resp.json()["detail"] == (
        "User 'carla' is already a member of this organization with role 'Caja'. Use PATCH to change their role."
    )


def test_change_member_role_writes_its_event(
    client: TestClient, session: Session, org: Organization, boss: User, boss_headers: dict
):
    """
    Verify that PATCH members with role_id moves the member and writes ORG_MEMBER_ROLE_CHANGED.

    WHY: the audit trail names the member and both roles (roles spec 8).
    """
    role = _role(session, org)
    carla = make_user(session, username="carla")
    make_org_member(session, org=org, user=carla)

    resp = client.patch(_url(org, carla), json={"role_id": str(role.id)}, headers=boss_headers)

    assert resp.status_code == status.HTTP_200_OK
    assert (resp.json()["role_id"], resp.json()["role_name"]) == (str(role.id), "Caja")
    assert _role_id(session, org, carla) == role.id
    [event] = _events(session, org)
    assert (event.event_type, event.actor_id, event.reason) == (
        EventType.ORG_MEMBER_ROLE_CHANGED,
        boss.id,
        f"User 'carla' (id={carla.id}): role 'Staff' -> 'Caja'",
    )


def test_change_member_role_to_the_same_role_writes_no_event(
    client: TestClient, session: Session, org: Organization, boss: User, boss_headers: dict
):
    """
    Verify that giving the last admin the role they have is 200 and writes nothing.

    WHY: the last-admin rule only applies to a change away from ADMIN; a no-op is not a change.
    """
    admin_role = get_system_role(session, org.id, OrgRole.ADMIN)

    by_id = client.patch(_url(org, boss), json={"role_id": str(admin_role.id)}, headers=boss_headers)
    legacy = client.patch(_url(org, boss), json={"role": "ADMIN"}, headers=boss_headers)

    assert (by_id.status_code, legacy.status_code) == (status.HTTP_200_OK, status.HTTP_200_OK)
    assert by_id.json()["role_system_key"] == "ADMIN"
    assert _events(session, org) == []


def test_remove_member_writes_its_event(
    client: TestClient, session: Session, org: Organization, boss: User, boss_headers: dict
):
    """
    Verify that DELETE members writes ORG_MEMBER_REMOVED with the role they had.

    WHY: after the removal, the event is the only trace of the membership.
    """
    carla = make_user(session, username="carla")
    make_org_member(session, org=org, user=carla, role=_role(session, org))

    resp = client.delete(_url(org, carla), headers=boss_headers)

    assert resp.status_code == status.HTTP_204_NO_CONTENT
    [event] = _events(session, org)
    assert (event.event_type, event.actor_id, event.reason) == (
        EventType.ORG_MEMBER_REMOVED,
        boss.id,
        f"User 'carla' (id={carla.id}) removed (role 'Caja')",
    )


def test_member_change_and_its_event_go_in_one_commit(
    client: TestClient, session: Session, org: Organization, boss_headers: dict, monkeypatch: pytest.MonkeyPatch
):
    """
    Verify that the membership and its event are pending together at the single commit of the request.

    WHY: a failed commit must leave neither (roles spec 8).
    """
    carla = make_user(session, username="carla")
    make_org_member(session, org=org, user=carla)
    pending: list[list[object]] = []
    real_commit = session.commit

    def commit() -> None:
        pending.append([*session.new, *session.dirty])
        real_commit()

    monkeypatch.setattr(session, "commit", commit)

    resp = client.patch(_url(org, carla), json={"role": "ADMIN"}, headers=boss_headers)

    assert resp.status_code == status.HTTP_200_OK
    assert len(pending) == 1
    assert {type(obj) for obj in pending[0]} >= {UserOrganization, EventLog}


# -- Last admin (roles spec 6.5) --


def _last_admin(action: str, org: Organization) -> str:
    return (
        f"Cannot {action} 'boss': they are the last admin of organization {org.id}. "
        "Give the ADMIN role to another member first."
    )


@pytest.mark.parametrize("caller", ["boss", "site_admin"])
def test_last_admin_cannot_be_demoted_nor_removed(
    client: TestClient, session: Session, org: Organization, boss: User, site_admin_user: User, caller: str
):
    """
    Verify that demoting or removing the last active admin is 409 with the exact text, also for a SITE_ADMIN.

    WHY: an org without admins has nobody to run it; the rule protects from a mistake, not from a person.
    """
    headers = get_auth_headers(client, caller, PASSWORD)
    custom = _role(session, org)

    demoted = client.patch(_url(org, boss), json={"role": "STAFF"}, headers=headers)
    to_custom = client.patch(_url(org, boss), json={"role_id": str(custom.id)}, headers=headers)
    removed = client.delete(_url(org, boss), headers=headers)

    assert [r.status_code for r in (demoted, to_custom, removed)] == [status.HTTP_409_CONFLICT] * 3
    assert demoted.json()["detail"] == _last_admin("change the role of", org)
    assert removed.json()["detail"] == _last_admin("remove", org)
    assert _role_id(session, org, boss) == get_system_role(session, org.id, OrgRole.ADMIN).id
    assert _events(session, org) == []


def test_site_admin_bypass_does_not_count_as_an_admin(
    client: TestClient, session: Session, org: Organization, boss: User, site_admin_headers: dict
):
    """
    Verify that a SITE_ADMIN who is only a STAFF member does not let the last admin go.

    WHY: only a real ADMIN membership counts (roles spec 7.1, rule 6).
    """
    make_org_member(session, org=org, user=session.exec(select(User).where(User.username == "site_admin")).one())

    resp = client.patch(_url(org, boss), json={"role": "STAFF"}, headers=site_admin_headers)

    assert resp.status_code == status.HTTP_409_CONFLICT


@pytest.mark.parametrize("state", ["disabled", "unapproved"])
def test_an_inactive_admin_does_not_count(
    client: TestClient, session: Session, org: Organization, boss: User, boss_headers: dict, state: str
):
    """
    Verify that a disabled or unapproved second admin does not let the last active admin go.

    WHY: an admin who cannot log in runs nothing (roles spec 13).
    """
    other = make_user(session, username="other", is_approved=state != "unapproved")
    other.is_disabled = state == "disabled"
    session.add(other)
    make_org_member(session, org=org, user=other, role=OrgRole.ADMIN)

    resp = client.delete(_url(org, boss), headers=boss_headers)

    assert resp.status_code == status.HTTP_409_CONFLICT


def test_an_inactive_admin_can_be_demoted_and_removed_while_another_admin_is_active(
    client: TestClient, session: Session, org: Organization, boss_headers: dict
):
    """
    Verify that a disabled admin can be demoted and removed while the org keeps an active one.

    WHY: the rule counts active admins; the disabled one is not the last.
    """
    other = make_user(session, username="other")
    other.is_disabled = True
    session.add(other)
    make_org_member(session, org=org, user=other, role=OrgRole.ADMIN)

    demoted = client.patch(_url(org, other), json={"role": "STAFF"}, headers=boss_headers)
    removed = client.delete(_url(org, other), headers=boss_headers)

    assert (demoted.status_code, removed.status_code) == (status.HTTP_200_OK, status.HTTP_204_NO_CONTENT)


def test_with_two_admins_one_can_be_demoted_and_the_other_removed_then_not(
    client: TestClient, session: Session, org: Organization, boss: User, boss_headers: dict
):
    """
    Verify that with two active admins one can go, and then the last one cannot.

    WHY: the rule is "not from one to zero", nothing stricter.
    """
    other = make_user(session, username="other")
    make_org_member(session, org=org, user=other, role=OrgRole.ADMIN)

    removed = client.delete(_url(org, other), headers=boss_headers)
    last = client.patch(_url(org, boss), json={"role": "STAFF"}, headers=boss_headers)

    assert (removed.status_code, last.status_code) == (status.HTTP_204_NO_CONTENT, status.HTTP_409_CONFLICT)


def test_org_without_admins_lets_other_changes_pass(
    client: TestClient, session: Session, org: Organization, site_admin_headers: dict
):
    """
    Verify that in an org with no admins (old data), changes that touch no admin pass.

    WHY: the rule forbids going from one admin to zero, not being at zero.
    """
    carla = make_user(session, username="carla")
    make_org_member(session, org=org, user=carla)

    changed = client.patch(_url(org, carla), json={"role_id": str(_role(session, org).id)}, headers=site_admin_headers)
    removed = client.delete(_url(org, carla), headers=site_admin_headers)

    assert (changed.status_code, removed.status_code) == (status.HTTP_200_OK, status.HTTP_204_NO_CONTENT)


@pytest.mark.parametrize(
    ("path", "body"),
    [("disable", {"reason": "se fue del club"}), ("approve", {"is_approved": False})],
)
def test_global_account_changes_of_the_last_admin_are_not_blocked(
    client: TestClient, session: Session, org: Organization, boss: User, site_admin_headers: dict, path: str, body: dict
):
    """
    Verify that disabling the last admin, or revoking their approval, is not blocked.

    WHY: those are global actions of a SITE_ADMIN, who can repair the org afterwards (roles spec 6.5).
    """
    resp = client.patch(f"/staff/{boss.id}/{path}", json=body, headers=site_admin_headers)

    assert resp.status_code == status.HTTP_200_OK


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
def test_member_role_change_and_removal_wait_for_org_lock(
    client: TestClient, session: Session, org: Organization, boss: User, boss_headers: dict, method: str
):
    """
    Verify that PATCH and DELETE members block on the org lock.

    WHY: two concurrent removals of the last two admins must not both pass (roles spec 6.5).
    """
    other = make_user(session, username="other")
    make_org_member(session, org=org, user=other, role=OrgRole.ADMIN)
    body = {"role": "STAFF"} if method == "PATCH" else None

    _assert_waits_for_org_lock(
        session, org, lambda: client.request(method, _url(org, other), json=body, headers=boss_headers)
    )


# -- userinfo (roles spec 6.4) --


def test_userinfo_carries_the_role_and_its_resolved_permissions(client: TestClient, session: Session):
    """
    Verify role_id, role_name, role_system_key and permissions per membership for ADMIN, STAFF and a custom role.

    WHY: Velvet gates every button with these permissions (roles spec 9.1).
    """
    carla = make_user(session, username="carla")
    admin_org = make_org(session, name="A", slug="a")
    staff_org = make_org(session, name="B", slug="b")
    custom_org = make_org(session, name="C", slug="c")
    make_org_member(session, org=admin_org, user=carla, role=OrgRole.ADMIN)
    make_org_member(session, org=staff_org, user=carla)
    custom = _role(session, custom_org, permissions=["payments:manage", "door:checkin"])
    make_org_member(session, org=custom_org, user=carla, role=custom)

    resp = client.get("/auth/userinfo", headers=get_auth_headers(client, "carla", PASSWORD))

    assert resp.status_code == status.HTTP_200_OK
    memberships = {m["org_name"]: m for m in resp.json()["org_memberships"]}
    admin_role = get_system_role(session, admin_org.id, OrgRole.ADMIN)
    staff_role = get_system_role(session, staff_org.id, OrgRole.STAFF)
    assert memberships == {
        "A": {
            "org_id": str(admin_org.id),
            "org_name": "A",
            "role": "ADMIN",
            "role_id": str(admin_role.id),
            "role_name": "Admin",
            "role_system_key": "ADMIN",
            "permissions": [p.value for p in PERMISSIONS],
        },
        "B": {
            "org_id": str(staff_org.id),
            "org_name": "B",
            "role": "STAFF",
            "role_id": str(staff_role.id),
            "role_name": "Staff",
            "role_system_key": "STAFF",
            "permissions": ["door:checkin", "guests:edit", "meetups:import"],
        },
        "C": {
            "org_id": str(custom_org.id),
            "org_name": "C",
            "role": "STAFF",
            "role_id": str(custom.id),
            "role_name": "Caja",
            "role_system_key": None,
            "permissions": ["door:checkin", "payments:manage"],
        },
    }


def test_userinfo_of_a_site_admin_lists_no_memberships(
    client: TestClient, session: Session, org: Organization, site_admin_user: User, site_admin_headers: dict
):
    """
    Verify that a SITE_ADMIN, member or not, gets an empty org_memberships.

    WHY: Velvet treats a SITE_ADMIN as "everything" from the global role (roles spec 6.4).
    """
    make_org_member(session, org=org, user=site_admin_user, role=OrgRole.ADMIN)

    resp = client.get("/auth/userinfo", headers=site_admin_headers)

    assert resp.json()["org_memberships"] == []


# -- Push (roles spec 7.3: no rule change) --


def test_custom_role_with_registrations_review_gets_no_push(session: Session, org: Organization):
    """
    Verify that a member whose custom role reviews registrations is neither a push recipient nor eligible.

    WHY: push stays for ADMIN members, as the owner asked; opening it is a decision of spec 13.
    """
    reviewer = make_user(session, username="reviewer")
    make_org_member(
        session, org=org, user=reviewer, role=_role(session, org, "Revisa", ["guests:contact", "registrations:review"])
    )

    assert org_admin_recipient_ids(session, org.id) == []
    assert user_admin_org_ids(session, reviewer.id or 0) == []
