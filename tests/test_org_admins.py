"""Tests for app/services/org_admins.py: the one rule for who is an org admin."""

from sqlmodel import Session

from app.core.deps import can_see_contact
from app.models.models import Organization, OrgRole, PossibleRoles
from app.services.org_admins import is_org_admin, org_admin_recipient_ids, user_admin_org_ids
from tests.conftest import make_org, make_org_member, make_user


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
