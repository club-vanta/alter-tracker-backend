"""Tests for the /organizations router CRUD endpoints.

Covers org creation, listing, retrieval, and member management.
Ban/unban/list-banned are already covered in test_guests.py.
"""

import uuid

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, col, delete, select

from app.models.models import Organization, OrgRole, OrgRoleRow, User, UserOrganization
from app.services.org_lock import org_lock_key
from app.services.org_roles import get_system_role, org_admin_recipient_ids
from tests.conftest import get_auth_headers, make_org, make_org_member, make_user, test_engine


def _membership(session: Session, org: Organization, user: User) -> UserOrganization:
    session.expire_all()
    membership = session.get(UserOrganization, (user.id, org.id))
    assert membership is not None
    return membership


def _assert_waits_for_org_lock(session: Session, org: Organization, request) -> None:
    """Hold the org lock from another connection; the request must block on it (lock_timeout)."""
    conn = test_engine.connect()
    try:
        conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": org_lock_key(org.id)})
        session.execute(text("SET LOCAL lock_timeout = '200ms'"))
        with pytest.raises(OperationalError), session.begin_nested():
            request()
    finally:
        conn.rollback()
        conn.close()


# ======================================================================
# POST /organizations/
# ======================================================================


class TestCreateOrganization:
    """Tests for POST /organizations/."""

    def test_create_org_as_site_admin_returns_201(self, client: TestClient, admin_headers: dict):
        """
        SITE_ADMIN can create a new organization.

        WHY: Creating orgs is a privileged operation that should
        only be available to site administrators.
        """
        resp = client.post(
            "/organizations/",
            json={"name": "New Org", "slug": "new-org"},
            headers=admin_headers,
        )
        assert resp.status_code == status.HTTP_201_CREATED
        data = resp.json()
        assert data["name"] == "New Org"
        assert data["slug"] == "new-org"
        assert "id" in data

    def test_create_org_without_token_returns_401(self, client: TestClient):
        """Unauthenticated requests are rejected."""
        resp = client.post("/organizations/", json={"name": "Org", "slug": "org"})
        assert resp.status_code == status.HTTP_401_UNAUTHORIZED

    def test_create_org_as_regular_user_returns_403(self, client: TestClient, staff_headers: dict):
        """Regular users cannot create organizations."""
        resp = client.post(
            "/organizations/",
            json={"name": "Org", "slug": "org"},
            headers=staff_headers,
        )
        assert resp.status_code == status.HTTP_403_FORBIDDEN

    def test_create_org_duplicate_name_returns_409(self, client: TestClient, admin_headers: dict, session: Session):
        """
        Duplicate organization name returns 409 Conflict.

        WHY: Organization names must be unique to avoid confusion.
        """
        make_org(session, name="Existing Org", slug="existing-org")

        resp = client.post(
            "/organizations/",
            json={"name": "Existing Org", "slug": "other-slug"},
            headers=admin_headers,
        )
        assert resp.status_code == status.HTTP_409_CONFLICT
        assert "already taken" in resp.json()["detail"]

    def test_create_org_duplicate_slug_returns_409(self, client: TestClient, admin_headers: dict, session: Session):
        """
        Duplicate organization slug returns 409 Conflict.

        WHY: Slugs are used in URLs and must be globally unique.
        """
        make_org(session, name="First Org", slug="my-slug")

        resp = client.post(
            "/organizations/",
            json={"name": "Second Org", "slug": "my-slug"},
            headers=admin_headers,
        )
        assert resp.status_code == status.HTTP_409_CONFLICT
        assert "already taken" in resp.json()["detail"]

    def test_create_org_missing_name_returns_422(self, client: TestClient, admin_headers: dict):
        """Missing required fields return 422."""
        resp = client.post(
            "/organizations/",
            json={"slug": "no-name"},
            headers=admin_headers,
        )
        assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


# ======================================================================
# GET /organizations/
# ======================================================================


def test_create_org_creates_its_admin_and_staff_roles(client: TestClient, admin_headers: dict, session: Session):
    """
    Verify that a new org gets its two system roles in the same commit.

    WHY: Adding the first member needs the role rows; an org without them has nothing to point at.
    """
    resp = client.post("/organizations/", json={"name": "Nueva", "slug": "nueva"}, headers=admin_headers)

    assert resp.status_code == status.HTTP_201_CREATED
    rows = session.exec(select(OrgRoleRow).where(col(OrgRoleRow.org_id) == uuid.UUID(resp.json()["id"]))).all()
    assert sorted((r.system_key, r.name, r.permissions) for r in rows) == [
        ("ADMIN", "Admin", []),
        ("STAFF", "Staff", ["door:checkin", "guests:edit", "meetups:import"]),
    ]


class TestListOrganizations:
    """Tests for GET /organizations/."""

    def test_list_orgs_as_site_admin_returns_200(self, client: TestClient, admin_headers: dict, session: Session):
        """
        SITE_ADMIN can list all organizations.

        WHY: Admins need an overview of all orgs to manage the system.
        """
        make_org(session, name="Org A", slug="org-a")
        make_org(session, name="Org B", slug="org-b")

        resp = client.get("/organizations/", headers=admin_headers)
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        assert data["total"] >= 2
        assert "organizations" in data

    def test_list_orgs_without_token_returns_401(self, client: TestClient):
        """Unauthenticated requests are rejected."""
        resp = client.get("/organizations/")
        assert resp.status_code == status.HTTP_401_UNAUTHORIZED

    def test_list_orgs_as_regular_user_returns_403(self, client: TestClient, staff_headers: dict):
        """Regular users cannot list all organizations."""
        resp = client.get("/organizations/", headers=staff_headers)
        assert resp.status_code == status.HTTP_403_FORBIDDEN


# ======================================================================
# GET /organizations/{org_id}
# ======================================================================


class TestGetOrganization:
    """Tests for GET /organizations/{org_id}."""

    def test_get_org_as_site_admin_returns_200(self, client: TestClient, admin_headers: dict, session: Session):
        """SITE_ADMIN can get any org."""
        org = make_org(session, name="Target Org", slug="target-org")

        resp = client.get(f"/organizations/{org.id}", headers=admin_headers)
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        assert data["name"] == "Target Org"
        assert data["slug"] == "target-org"

    def test_get_org_as_member_returns_200(
        self, client: TestClient, staff_headers: dict, session: Session, staff_user: User
    ):
        """
        Org members can get their org.

        WHY: Members need to see org details but shouldn't
        be able to list all orgs.
        """
        org = make_org(session, name="Member Org", slug="member-org")
        make_org_member(session, org=org, user=staff_user, role=OrgRole.STAFF)

        resp = client.get(f"/organizations/{org.id}", headers=staff_headers)
        assert resp.status_code == status.HTTP_200_OK

    def test_get_org_as_non_member_returns_403(self, client: TestClient, staff_headers: dict, session: Session):
        """Non-members cannot view an org."""
        org = make_org(session, name="Private Org", slug="private-org")

        resp = client.get(f"/organizations/{org.id}", headers=staff_headers)
        assert resp.status_code == status.HTTP_403_FORBIDDEN

    def test_get_nonexistent_org_returns_404(self, client: TestClient, admin_headers: dict):
        """Nonexistent org returns 404."""
        fake_id = uuid.uuid4()
        resp = client.get(f"/organizations/{fake_id}", headers=admin_headers)
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_get_org_without_token_returns_401(self, client: TestClient, session: Session):
        """Unauthenticated requests are rejected."""
        org = make_org(session)
        resp = client.get(f"/organizations/{org.id}")
        assert resp.status_code == status.HTTP_401_UNAUTHORIZED


class TestUpdateOrganization:
    """Tests for PATCH /organizations/{org_id}."""

    def test_update_org_returns_200_with_new_name_and_slug(
        self, client: TestClient, admin_headers: dict, session: Session
    ):
        """SITE_ADMIN can rename an org and change its slug."""
        org = make_org(session, name="Old Name", slug="old-name")

        resp = client.patch(
            f"/organizations/{org.id}", json={"name": "New Name", "slug": "new-name"}, headers=admin_headers
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["name"] == "New Name"
        assert resp.json()["slug"] == "new-name"

    def test_update_org_returns_409_for_taken_name_and_slug(
        self, client: TestClient, admin_headers: dict, session: Session
    ):
        """A name or slug that another org uses is rejected."""
        make_org(session, name="Taken", slug="taken")
        org = make_org(session, name="Mine", slug="mine")

        by_name = client.patch(f"/organizations/{org.id}", json={"name": "Taken"}, headers=admin_headers)
        by_slug = client.patch(f"/organizations/{org.id}", json={"slug": "taken"}, headers=admin_headers)
        assert by_name.status_code == status.HTTP_409_CONFLICT
        assert by_slug.status_code == status.HTTP_409_CONFLICT

    def test_update_nonexistent_org_returns_404(self, client: TestClient, admin_headers: dict):
        """Nonexistent org returns 404."""
        resp = client.patch(f"/organizations/{uuid.uuid4()}", json={"name": "Renamed"}, headers=admin_headers)
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_update_org_without_token_returns_401(self, client: TestClient, session: Session):
        """Unauthenticated requests are rejected."""
        org = make_org(session)
        resp = client.patch(f"/organizations/{org.id}", json={"name": "Renamed"})
        assert resp.status_code == status.HTTP_401_UNAUTHORIZED


# ======================================================================
# GET /organizations/{org_id}/members
# ======================================================================


class TestListOrgMembers:
    """Tests for GET /organizations/{org_id}/members."""

    def test_list_members_as_site_admin_returns_200(
        self, client: TestClient, admin_headers: dict, session: Session, staff_user: User
    ):
        """
        SITE_ADMIN can list org members.

        WHY: Site admins need global visibility for access control management.
        """
        org = make_org(session)
        make_org_member(session, org=org, user=staff_user, role=OrgRole.STAFF)

        resp = client.get(f"/organizations/{org.id}/members", headers=admin_headers)
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        assert data["total"] == 1
        assert "members" in data

    def test_list_members_as_org_admin_returns_200(self, client: TestClient, session: Session, staff_user: User):
        """
        Org ADMIN can list members of their own org.

        WHY: Org admins need to see who is in their org to manage access,
        without requiring site-wide admin privileges.
        """
        org = make_org(session)
        org_admin_user = make_user(session, username="org_admin_user")
        make_org_member(session, org=org, user=org_admin_user, role=OrgRole.ADMIN)
        make_org_member(session, org=org, user=staff_user, role=OrgRole.STAFF)

        resp = client.get(
            f"/organizations/{org.id}/members",
            headers=get_auth_headers(client, org_admin_user.username, "a-very-secure-passphrase"),
        )
        assert resp.status_code == status.HTTP_200_OK
        data = resp.json()
        assert data["total"] == 2

    def test_list_members_as_org_staff_returns_403(self, client: TestClient, session: Session, staff_user: User):
        """
        Org STAFF member cannot list org members - only ADMIN or SITE_ADMIN can.

        WHY: Prevents regular members from enumerating org membership.
        """
        org = make_org(session)
        make_org_member(session, org=org, user=staff_user, role=OrgRole.STAFF)

        resp = client.get(
            f"/organizations/{org.id}/members",
            headers=get_auth_headers(client, staff_user.username, "a-very-secure-passphrase"),
        )
        assert resp.status_code == status.HTTP_403_FORBIDDEN

    def test_list_members_nonexistent_org_returns_404(self, client: TestClient, admin_headers: dict):
        """Nonexistent org returns 404 when listing members."""
        fake_id = uuid.uuid4()
        resp = client.get(f"/organizations/{fake_id}/members", headers=admin_headers)
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_list_members_as_non_member_returns_403(self, client: TestClient, staff_headers: dict, session: Session):
        """Users with no membership in the org cannot list members."""
        org = make_org(session)
        resp = client.get(f"/organizations/{org.id}/members", headers=staff_headers)
        assert resp.status_code == status.HTTP_403_FORBIDDEN

    def test_list_members_without_token_returns_401(self, client: TestClient, session: Session):
        """Unauthenticated requests are rejected."""
        org = make_org(session)
        resp = client.get(f"/organizations/{org.id}/members")
        assert resp.status_code == status.HTTP_401_UNAUTHORIZED


# ======================================================================
# POST /organizations/{org_id}/members/{user_id}
# ======================================================================


class TestAddOrgMember:
    """Tests for POST /organizations/{org_id}/members/{user_id}."""

    def test_add_member_as_site_admin_returns_201(
        self, client: TestClient, admin_headers: dict, session: Session, staff_user: User
    ):
        """
        SITE_ADMIN can add a user to an org.

        WHY: Only site admins should be able to grant org access -
        this prevents privilege escalation.
        """
        org = make_org(session)

        resp = client.post(
            f"/organizations/{org.id}/members/{staff_user.id}",
            json={"role": "STAFF"},
            headers=admin_headers,
        )
        assert resp.status_code == status.HTTP_201_CREATED
        data = resp.json()
        assert data["user_id"] == staff_user.id
        assert data["role"] == "STAFF"

    def test_add_member_as_admin_returns_201(
        self, client: TestClient, admin_headers: dict, session: Session, staff_user: User
    ):
        """Can add an org ADMIN role member."""
        org = make_org(session)

        resp = client.post(
            f"/organizations/{org.id}/members/{staff_user.id}",
            json={"role": "ADMIN"},
            headers=admin_headers,
        )
        assert resp.status_code == status.HTTP_201_CREATED
        assert resp.json()["role"] == "ADMIN"

    def test_add_member_nonexistent_org_returns_404(
        self, client: TestClient, admin_headers: dict, session: Session, staff_user: User
    ):
        """Adding to a nonexistent org returns 404."""
        fake_id = uuid.uuid4()
        resp = client.post(
            f"/organizations/{fake_id}/members/{staff_user.id}",
            json={"role": "STAFF"},
            headers=admin_headers,
        )
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_add_member_nonexistent_user_returns_404(self, client: TestClient, admin_headers: dict, session: Session):
        """Adding a nonexistent user returns 404."""
        org = make_org(session)
        resp = client.post(
            f"/organizations/{org.id}/members/99999",
            json={"role": "STAFF"},
            headers=admin_headers,
        )
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_add_duplicate_member_returns_409(
        self, client: TestClient, admin_headers: dict, session: Session, staff_user: User
    ):
        """
        Adding an existing member returns 409 Conflict.

        WHY: A user can only have one role per org. If they need a
        different role, use PATCH to update it.
        """
        org = make_org(session)
        make_org_member(session, org=org, user=staff_user, role=OrgRole.STAFF)

        resp = client.post(
            f"/organizations/{org.id}/members/{staff_user.id}",
            json={"role": "ADMIN"},
            headers=admin_headers,
        )
        assert resp.status_code == status.HTTP_409_CONFLICT
        assert "already a member" in resp.json()["detail"]

    def test_add_member_as_regular_user_returns_403(self, client: TestClient, staff_headers: dict, session: Session):
        """Regular users cannot add org members."""
        org = make_org(session)
        resp = client.post(
            f"/organizations/{org.id}/members/1",
            json={"role": "STAFF"},
            headers=staff_headers,
        )
        assert resp.status_code == status.HTTP_403_FORBIDDEN


# ======================================================================
# PATCH /organizations/{org_id}/members/{user_id}
# ======================================================================


def test_add_member_points_role_id_at_the_system_role(
    client: TestClient, admin_headers: dict, session: Session, staff_user: User
):
    """WHY: The legacy role in the body maps to the org's system role; role_id is what access reads now."""
    org = make_org(session)

    resp = client.post(
        f"/organizations/{org.id}/members/{staff_user.id}", json={"role": "ADMIN"}, headers=admin_headers
    )

    assert resp.status_code == status.HTTP_201_CREATED
    assert _membership(session, org, staff_user).role_id == get_system_role(session, org.id, OrgRole.ADMIN).id


def test_add_member_creates_the_system_roles_when_the_org_has_none(
    client: TestClient, admin_headers: dict, session: Session, staff_user: User
):
    """WHY: An org created by the old image during the deploy has no roles, and adding a member must still work."""
    org = make_org(session)
    session.exec(delete(OrgRoleRow).where(col(OrgRoleRow.org_id) == org.id))

    resp = client.post(
        f"/organizations/{org.id}/members/{staff_user.id}", json={"role": "STAFF"}, headers=admin_headers
    )

    assert resp.status_code == status.HTTP_201_CREATED
    assert resp.json()["role"] == "STAFF"
    assert _membership(session, org, staff_user).role_id == get_system_role(session, org.id, OrgRole.STAFF).id


def test_add_member_waits_for_org_lock(client: TestClient, admin_headers: dict, session: Session, staff_user: User):
    """WHY: Making the missing system roles of an org is only safe under its lock."""
    org = make_org(session)

    _assert_waits_for_org_lock(
        session,
        org,
        lambda: client.post(
            f"/organizations/{org.id}/members/{staff_user.id}", json={"role": "STAFF"}, headers=admin_headers
        ),
    )

    session.expire_all()
    assert session.get(UserOrganization, (staff_user.id, org.id)) is None


class TestUpdateOrgMemberRole:
    """Tests for PATCH /organizations/{org_id}/members/{user_id}."""

    def test_update_member_role_returns_200(
        self, client: TestClient, admin_headers: dict, session: Session, staff_user: User
    ):
        """
        SITE_ADMIN can change a member's org role.

        WHY: Users may be promoted to org admin or demoted back to staff.
        """
        org = make_org(session)
        make_org_member(session, org=org, user=staff_user, role=OrgRole.STAFF)

        resp = client.patch(
            f"/organizations/{org.id}/members/{staff_user.id}",
            json={"role": "ADMIN"},
            headers=admin_headers,
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["role"] == "ADMIN"

    def test_update_role_nonexistent_member_returns_404(
        self, client: TestClient, admin_headers: dict, session: Session
    ):
        """Updating a non-member's role returns 404."""
        org = make_org(session)
        resp = client.patch(
            f"/organizations/{org.id}/members/99999",
            json={"role": "ADMIN"},
            headers=admin_headers,
        )
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_update_role_as_regular_user_returns_403(
        self, client: TestClient, staff_headers: dict, session: Session, staff_user: User
    ):
        """Regular users cannot change org roles."""
        org = make_org(session)
        make_org_member(session, org=org, user=staff_user, role=OrgRole.STAFF)

        new_user = make_user(session, username="other")
        make_org_member(session, org=org, user=new_user, role=OrgRole.STAFF)

        resp = client.patch(
            f"/organizations/{org.id}/members/{new_user.id}",
            json={"role": "ADMIN"},
            headers=staff_headers,
        )
        assert resp.status_code == status.HTTP_403_FORBIDDEN


# ======================================================================
# DELETE /organizations/{org_id}/members/{user_id}
# ======================================================================


def test_update_member_role_moves_role_id_and_push_recipients(
    client: TestClient, admin_headers: dict, session: Session, staff_user: User
):
    """
    Verify that demoting an ADMIN changes role_id, the members list and the push recipients.

    WHY: The old role column is no longer written; anything still reading it would keep the person as admin.
    """
    org = make_org(session)
    make_org_member(session, org=org, user=staff_user, role=OrgRole.ADMIN)
    # A second admin, so the demotion is not blocked by the last-admin rule.
    other = make_user(session, username="other_admin")
    make_org_member(session, org=org, user=other, role=OrgRole.ADMIN)
    assert org_admin_recipient_ids(session, org.id) == sorted([staff_user.id, other.id])

    resp = client.patch(
        f"/organizations/{org.id}/members/{staff_user.id}", json={"role": "STAFF"}, headers=admin_headers
    )

    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["role"] == "STAFF"
    assert _membership(session, org, staff_user).role_id == get_system_role(session, org.id, OrgRole.STAFF).id
    assert org_admin_recipient_ids(session, org.id) == [other.id]
    members = client.get(f"/organizations/{org.id}/members", headers=admin_headers).json()["members"]
    assert sorted((m["username"], m["role"]) for m in members) == [("other_admin", "ADMIN"), ("staff", "STAFF")]


def test_update_member_role_waits_for_org_lock(
    client: TestClient, admin_headers: dict, session: Session, staff_user: User
):
    """WHY: Making the missing system roles of an org is only safe under its lock."""
    org = make_org(session)
    make_org_member(session, org=org, user=staff_user, role=OrgRole.STAFF)

    _assert_waits_for_org_lock(
        session,
        org,
        lambda: client.patch(
            f"/organizations/{org.id}/members/{staff_user.id}", json={"role": "ADMIN"}, headers=admin_headers
        ),
    )

    assert _membership(session, org, staff_user).role_id == get_system_role(session, org.id, OrgRole.STAFF).id


def test_org_admin_who_demotes_themselves_loses_admin_access(
    client: TestClient, org_admin_headers: dict, session: Session, staff_user: User, org: Organization
):
    """
    Verify that an org admin moving their own membership to STAFF is STAFF on the next request.

    WHY: Their membership was loaded with its role by get_org_access in the same request;
    the new role_id must win over that loaded role.
    """
    make_org_member(session, org=org, user=make_user(session, username="other_admin"), role=OrgRole.ADMIN)

    resp = client.patch(
        f"/organizations/{org.id}/members/{staff_user.id}", json={"role": "STAFF"}, headers=org_admin_headers
    )

    assert resp.status_code == status.HTTP_200_OK
    assert _membership(session, org, staff_user).role_id == get_system_role(session, org.id, OrgRole.STAFF).id
    again = client.get(f"/organizations/{org.id}/members", headers=org_admin_headers)
    assert again.status_code == status.HTTP_403_FORBIDDEN


def _custom_role_member(session: Session, org: Organization, user: User) -> None:
    """user is a member of org with a custom role (no system_key) that stores some permissions."""
    role = OrgRoleRow(org_id=org.id, name="Caja", permissions=["payments:manage", "guests:contact"])
    session.add(role)
    session.flush()
    make_org_member(session, org=org, user=user, role=role)


def test_custom_role_is_not_org_admin(client: TestClient, session: Session, staff_user: User, org: Organization):
    """
    Verify that a member whose role is not the ADMIN system role gets 403 on an admin route.

    WHY: Until PR 2 checks permissions, only system_key ADMIN is admin; a custom role must not pass as one.
    """
    _custom_role_member(session, org, staff_user)
    headers = get_auth_headers(client, "staff", "a-very-secure-passphrase")

    resp = client.get(f"/organizations/{org.id}/members", headers=headers)

    assert resp.status_code == status.HTTP_403_FORBIDDEN


def test_custom_role_shows_as_staff_in_members_and_userinfo(
    client: TestClient, admin_headers: dict, session: Session, staff_user: User, org: Organization
):
    """WHY: The legacy role field only knows ADMIN and STAFF, and a role other than ADMIN is STAFF (spec 4.2)."""
    _custom_role_member(session, org, staff_user)

    members = client.get(f"/organizations/{org.id}/members", headers=admin_headers).json()["members"]
    userinfo = client.get("/auth/userinfo", headers=get_auth_headers(client, "staff", "a-very-secure-passphrase"))

    assert [(m["username"], m["role"]) for m in members] == [("staff", "STAFF")]
    assert [(m["org_id"], m["role"]) for m in userinfo.json()["org_memberships"]] == [(str(org.id), "STAFF")]


class TestRemoveOrgMember:
    """Tests for DELETE /organizations/{org_id}/members/{user_id}."""

    def test_remove_member_as_site_admin_returns_204(
        self, client: TestClient, admin_headers: dict, session: Session, staff_user: User
    ):
        """
        SITE_ADMIN can remove a user from an org.

        WHY: Admins need to revoke org access when a user leaves or
        their role changes.
        """
        org = make_org(session)
        make_org_member(session, org=org, user=staff_user, role=OrgRole.STAFF)

        resp = client.delete(
            f"/organizations/{org.id}/members/{staff_user.id}",
            headers=admin_headers,
        )
        assert resp.status_code == status.HTTP_204_NO_CONTENT

    def test_remove_nonexistent_member_returns_404(self, client: TestClient, admin_headers: dict, session: Session):
        """Removing a non-member returns 404."""
        org = make_org(session)
        resp = client.delete(
            f"/organizations/{org.id}/members/99999",
            headers=admin_headers,
        )
        assert resp.status_code == status.HTTP_404_NOT_FOUND

    def test_remove_member_as_regular_user_returns_403(
        self, client: TestClient, staff_headers: dict, session: Session, staff_user: User
    ):
        """Regular users cannot remove org members."""
        org = make_org(session)
        make_org_member(session, org=org, user=staff_user, role=OrgRole.STAFF)

        resp = client.delete(
            f"/organizations/{org.id}/members/{staff_user.id}",
            headers=staff_headers,
        )
        assert resp.status_code == status.HTTP_403_FORBIDDEN

    def test_remove_member_without_token_returns_401(self, client: TestClient, session: Session, staff_user: User):
        """Unauthenticated requests are rejected."""
        org = make_org(session)
        make_org_member(session, org=org, user=staff_user, role=OrgRole.STAFF)

        resp = client.delete(f"/organizations/{org.id}/members/{staff_user.id}")
        assert resp.status_code == status.HTTP_401_UNAUTHORIZED

    def test_remove_and_readd_member_works(
        self, client: TestClient, admin_headers: dict, session: Session, staff_user: User
    ):
        """
        A removed member can be re-added.

        WHY: The delete should fully remove the membership row,
        allowing a fresh add without 409 conflict.
        """
        org = make_org(session)
        make_org_member(session, org=org, user=staff_user, role=OrgRole.STAFF)

        # Remove
        client.delete(
            f"/organizations/{org.id}/members/{staff_user.id}",
            headers=admin_headers,
        )

        # Re-add
        resp = client.post(
            f"/organizations/{org.id}/members/{staff_user.id}",
            json={"role": "ADMIN"},
            headers=admin_headers,
        )
        assert resp.status_code == status.HTTP_201_CREATED
        assert resp.json()["role"] == "ADMIN"
