"""Tests for app/services/org_roles.py: system roles and the one rule for who is an org admin."""

import pytest
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, delete, select

from app.core.deps import can_see_contact
from app.models.models import Organization, OrgRole, OrgRoleRow, PossibleRoles, UserOrganization
from app.services.org_roles import (
    ensure_system_roles,
    get_system_role,
    is_org_admin,
    org_admin_recipient_ids,
    user_admin_org_ids,
)
from tests.conftest import make_org, make_org_member, make_user


def _system_roles(session: Session, org: Organization) -> list[tuple[str | None, str, list[str]]]:
    rows = session.exec(
        select(OrgRoleRow).where(col(OrgRoleRow.org_id) == org.id).order_by(col(OrgRoleRow.system_key))
    ).all()
    return [(row.system_key, row.name, row.permissions) for row in rows]


def _violated_constraint(session: Session, row: OrgRoleRow | UserOrganization) -> str:
    with pytest.raises(IntegrityError) as exc, session.begin_nested():
        session.add(row)
        session.flush()
    return exc.value.orig.diag.constraint_name  # type: ignore[union-attr]


STAFF_DEFAULTS = ["door:checkin", "guests:edit", "meetups:import"]


# -- System roles --


def test_ensure_system_roles_creates_admin_and_staff(session: Session, org: Organization):
    """
    Verify that an org without roles gets Admin (no stored permissions) and Staff (the member writes).

    WHY: Every membership needs a role row, and Staff must keep what every member could do before roles.
    """
    session.exec(delete(OrgRoleRow).where(col(OrgRoleRow.org_id) == org.id))

    roles = ensure_system_roles(session, org.id)

    assert set(roles) == {OrgRole.ADMIN, OrgRole.STAFF}
    assert _system_roles(session, org) == [("ADMIN", "Admin", []), ("STAFF", "Staff", STAFF_DEFAULTS)]


def test_ensure_system_roles_is_idempotent(session: Session, org: Organization):
    """WHY: It runs as a safety net on writes, so calling it on an org that has its roles must change nothing."""
    before = ensure_system_roles(session, org.id)

    after = ensure_system_roles(session, org.id)

    assert {key: row.id for key, row in after.items()} == {key: row.id for key, row in before.items()}
    assert len(_system_roles(session, org)) == 2


def test_ensure_system_roles_adds_only_the_missing_one(session: Session, org: Organization):
    """WHY: An existing role keeps its id, or the members pointing at it would move."""
    staff = get_system_role(session, org.id, OrgRole.STAFF)
    session.exec(delete(OrgRoleRow).where(col(OrgRoleRow.org_id) == org.id, col(OrgRoleRow.system_key) == "ADMIN"))

    roles = ensure_system_roles(session, org.id)

    assert roles[OrgRole.STAFF].id == staff.id
    assert _system_roles(session, org) == [("ADMIN", "Admin", []), ("STAFF", "Staff", STAFF_DEFAULTS)]


def test_get_system_role_creates_the_roles_when_missing(session: Session, org: Organization):
    """WHY: An org created by the old image during the deploy has no roles, and adding a member must still work."""
    session.exec(delete(OrgRoleRow).where(col(OrgRoleRow.org_id) == org.id))

    admin = get_system_role(session, org.id, OrgRole.ADMIN)

    assert (admin.system_key, admin.org_id) == ("ADMIN", org.id)
    assert len(_system_roles(session, org)) == 2


# -- Constraints of org_roles and user_organizations --


def test_member_cannot_have_a_role_of_another_org(session: Session, org: Organization):
    """WHY: The composite FK is the database guard against a role of another org giving access here."""
    other = make_org(session, name="Other", slug="other")
    user = make_user(session, username="carla")
    foreign_role = get_system_role(session, other.id, OrgRole.ADMIN)

    membership = UserOrganization(user_id=user.id, org_id=org.id, role_id=foreign_role.id)  # type: ignore[arg-type]

    assert _violated_constraint(session, membership) == "fk_user_organizations_role_org"


def test_role_names_are_unique_per_org_ignoring_case(session: Session, org: Organization):
    """WHY: Two roles called "Caja" and "caja" in one org could not be told apart in the settings."""
    session.add(OrgRoleRow(org_id=org.id, name="Caja"))
    session.flush()

    assert _violated_constraint(session, OrgRoleRow(org_id=org.id, name="caja")) == "uq_org_roles_org_name"


def test_role_names_can_repeat_across_orgs(session: Session, org: Organization):
    """WHY: Each org names its own roles; every org has an "Admin" and a "Staff"."""
    other = make_org(session, name="Other", slug="other")
    session.add(OrgRoleRow(org_id=org.id, name="Caja"))
    session.add(OrgRoleRow(org_id=other.id, name="Caja"))
    session.flush()

    names = session.exec(select(OrgRoleRow.org_id).where(col(OrgRoleRow.name) == "Caja")).all()
    assert sorted(names) == sorted([org.id, other.id])


def test_an_org_has_one_role_per_system_key(session: Session, org: Organization):
    """WHY: Two ADMIN rows would make "the ADMIN role" of the org ambiguous."""
    duplicate = OrgRoleRow(org_id=org.id, system_key=OrgRole.ADMIN, name="Admin 2")

    assert _violated_constraint(session, duplicate) == "uq_org_roles_org_system_key"


def test_system_key_is_admin_staff_or_none(session: Session, org: Organization):
    """WHY: Any other key would be a system role the code does not know."""
    assert _violated_constraint(session, OrgRoleRow(org_id=org.id, system_key="OWNER", name="Owner")) == (
        "ck_org_roles_system_key"
    )


# -- Who is an org admin --


def test_recipients_are_the_org_admins_only(session: Session, org: Organization):
    """
    Verify that only ADMIN members of the org are recipients.

    WHY: STAFF cannot see contact data and an admin of another org has nothing to do here.
    """
    admin = make_user(session, username="admin_a")
    staff = make_user(session, username="staff_a")
    other_admin = make_user(session, username="admin_other")
    other_org = make_org(session, name="Other", slug="other")
    make_org_member(session, org=org, user=admin, role=OrgRole.ADMIN)
    make_org_member(session, org=org, user=staff, role=OrgRole.STAFF)
    make_org_member(session, org=other_org, user=other_admin, role=OrgRole.ADMIN)

    assert org_admin_recipient_ids(session, org.id) == [admin.id]


def test_recipients_skip_disabled_and_unapproved_admins(session: Session, org: Organization):
    """
    Verify that a disabled or not yet approved admin gets no push.

    WHY: a disabled account must not keep receiving notices of the org.
    """
    active = make_user(session, username="active")
    disabled = make_user(session, username="disabled")
    disabled.is_disabled = True
    unapproved = make_user(session, username="unapproved", is_approved=False)
    for user in (active, disabled, unapproved):
        make_org_member(session, org=org, user=user, role=OrgRole.ADMIN)
    session.flush()

    assert org_admin_recipient_ids(session, org.id) == [active.id]


def test_recipients_skip_site_admin_without_membership(session: Session, org: Organization):
    """
    Verify that a SITE_ADMIN who is not a member of the org is not a recipient.

    WHY: the SITE_ADMIN bypass is for access, and the push of every org of the database would be noise.
    """
    make_user(session, username="boss", role=PossibleRoles.SITE_ADMIN)

    assert org_admin_recipient_ids(session, org.id) == []


def test_recipients_include_site_admin_who_is_org_admin(session: Session, org: Organization):
    """
    Verify that a SITE_ADMIN with an ADMIN membership is a recipient.

    WHY: the real admins of the org include the site admin who runs it.
    """
    boss = make_user(session, username="boss", role=PossibleRoles.SITE_ADMIN)
    make_org_member(session, org=org, user=boss, role=OrgRole.ADMIN)

    assert org_admin_recipient_ids(session, org.id) == [boss.id]


def test_user_admin_org_ids_lists_only_admin_memberships(session: Session, org: Organization):
    """
    Verify that only the orgs where the user is ADMIN count, and a SITE_ADMIN gets no bypass.

    WHY: this decides who is eligible to turn push on.
    """
    user = make_user(session, username="mixed")
    staff_org = make_org(session, name="Staff Org", slug="staff-org")
    make_org_member(session, org=org, user=user, role=OrgRole.ADMIN)
    make_org_member(session, org=staff_org, user=user, role=OrgRole.STAFF)
    boss = make_user(session, username="boss", role=PossibleRoles.SITE_ADMIN)

    assert user_admin_org_ids(session, user.id or 0) == [org.id]
    assert user_admin_org_ids(session, boss.id or 0) == []


def test_is_org_admin_still_lets_site_admin_through(session: Session, org: Organization):
    """
    Verify that is_org_admin keeps the SITE_ADMIN bypass.

    WHY: can_see_contact depends on it, and a site admin must keep seeing contact data of every org.
    """
    boss = make_user(session, username="boss", role=PossibleRoles.SITE_ADMIN)
    staff = make_user(session, username="staff_b")
    make_org_member(session, org=org, user=staff, role=OrgRole.STAFF)

    assert is_org_admin(session, boss, org.id) is True
    assert can_see_contact(boss, org.id, session) is True
    assert is_org_admin(session, staff, org.id) is False
