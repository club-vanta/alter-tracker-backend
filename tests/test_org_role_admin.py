"""
Rules of role writes that no route can reach in v1 (roles spec 7.1, rule 2, and 10.1 "Escalada").

Only ADMIN and SITE_ADMIN manage roles and members today, and both have every
permission, so the escalation check is tested here with a fictional editor.
"""

import pytest
from sqlmodel import Session

from app.core.permissions import PERMISSIONS, OrgPermission
from app.models.models import EventType, Organization, OrgRole, OrgRoleRow
from app.services.org_role_admin import (
    InvalidRolePermissionsError,
    PermissionEscalationError,
    _event,  # pyright: ignore[reportPrivateUsage]
    create_role,
    find_member_role,
    normalize_permissions,
    update_role,
)
from app.services.org_roles import get_system_role

P = OrgPermission
EVERYTHING = frozenset(PERMISSIONS)
DOOR_ONLY = frozenset({P.DOOR_CHECKIN})


def test_normalize_permissions_drops_repeats_and_uses_catalog_order():
    """
    Verify that the stored list has no repeats and follows the catalog order.

    WHY: the role is stored whole and compared whole (roles spec 6.2); a different order would look like a change.
    """
    stored = normalize_permissions(
        [P.STATS_VIEW, P.DOOR_CHECKIN, P.STATS_VIEW], editor=EVERYTHING, action="create role 'x'"
    )

    assert stored == ["door:checkin", "stats:view"]


def test_normalize_permissions_rejects_a_grant_beyond_the_editor():
    """
    Verify that an editor cannot grant a permission their own role lacks.

    WHY: without it, whoever edits roles could give themselves anything (roles spec 7.1, rule 2).
    """
    with pytest.raises(PermissionEscalationError) as exc:
        normalize_permissions([P.DOOR_CHECKIN, P.STATS_VIEW], editor=DOOR_ONLY, action="create role 'Caja'")

    assert str(exc.value) == (
        "Cannot create role 'Caja': your own role lacks stats:view, so you cannot grant it. "
        "Ask an organization admin to make this change."
    )


def test_normalize_permissions_lets_an_editor_keep_or_revoke_what_they_lack():
    """
    Verify that keeping or revoking a permission the editor lacks is not escalation.

    WHY: only what a write adds can raise access; revoking it lowers it.
    """
    current = frozenset({P.DOOR_CHECKIN, P.STATS_VIEW, P.GUESTS_BAN})

    stored = normalize_permissions(
        [P.DOOR_CHECKIN, P.STATS_VIEW], editor=DOOR_ONLY, current=current, action="update role 'Caja'"
    )

    assert stored == ["door:checkin", "stats:view"]


def test_create_role_with_an_editor_short_of_a_permission_adds_nothing(session: Session, org: Organization):
    """
    Verify that a create beyond the editor fails before anything is added to the session.

    WHY: a rejected write must leave nothing pending that a later flush would write.
    """
    with pytest.raises(PermissionEscalationError):
        create_role(session, org.id, name="Caja", permissions=[P.STATS_VIEW], editor=DOOR_ONLY, actor_id=None)

    assert list(session.new) == []


def test_update_role_counts_a_dormant_key_made_effective_as_granted(session: Session, org: Organization):
    """
    Verify that adding guests:contact to a role storing guests:merge alone also needs guests:merge from the editor.

    WHY: resolve_permissions ignores the stored merge without contact; the write that makes it effective grants it.
    """
    role = OrgRoleRow(org_id=org.id, name="Fusion", permissions=["guests:merge"])
    session.add(role)
    session.flush()

    with pytest.raises(PermissionEscalationError) as exc:
        update_role(
            session,
            role,
            name=None,
            permissions=[P.GUESTS_MERGE, P.GUESTS_CONTACT],
            editor=frozenset({P.GUESTS_CONTACT}),
            actor_id=None,
        )

    assert "guests:merge" in str(exc.value)


def test_find_member_role_rejects_a_role_beyond_the_editor(session: Session, org: Organization):
    """
    Verify that a member write cannot assign a role that grants more than the editor has.

    WHY: once members:manage opens to other roles, assigning oneself a stronger role is the way up.
    """
    admin = get_system_role(session, org.id, OrgRole.ADMIN)

    with pytest.raises(PermissionEscalationError) as exc:
        find_member_role(session, org.id, role_id=admin.id, legacy=None, editor=DOOR_ONLY)

    assert str(exc.value).startswith("Cannot assign role 'Admin': it grants guests:edit, meetups:import, ")


@pytest.mark.parametrize(
    ("permissions", "message"),
    [
        pytest.param(
            [P.DOOR_CHECKIN, P.MEMBERS_MANAGE, P.ROLES_MANAGE],
            "Cannot create role 'x': only the Admin role can have members:manage, roles:manage. "
            "Remove them from permissions.",
            id="reserved",
        ),
        pytest.param(
            [P.REGISTRATIONS_REVIEW],
            "Cannot create role 'x': registrations:review cannot be on without guests:contact. "
            "Add guests:contact or remove registrations:review.",
            id="requires",
        ),
    ],
)
def test_normalize_permissions_enforces_the_catalog_rules(permissions: list[OrgPermission], message: str):
    """
    Verify the exact message for a reserved permission and for a permission without its requires.

    WHY: Velvet shows the detail as is; it must say what to change.
    """
    with pytest.raises(InvalidRolePermissionsError) as exc:
        normalize_permissions(permissions, editor=EVERYTHING, action="create role 'x'")

    assert str(exc.value) == message


def test_long_reasons_are_cut_to_the_column_size(org: Organization):
    """
    Verify that an event reason longer than 500 characters ends in "..." at 500.

    WHY: event_log.reason is 500 long; a longer one would fail the commit of the change (roles spec 8).
    """
    event = _event(EventType.ORG_ROLE_UPDATED, org.id, None, "x" * 600)

    assert event.reason == "x" * 497 + "..."


def test_find_member_role_needs_a_role(session: Session, org: Organization):
    """
    Verify that asking for a member role with neither an id nor a legacy name is an error, not a guess.

    WHY: the request schema always sends one; a caller that sends none has a bug.
    """
    with pytest.raises(ValueError):
        find_member_role(session, org.id, role_id=None, legacy=None, editor=EVERYTHING)
