"""Guardian tests for the org permission catalog (app/core/permissions.py)."""

from app.core.permissions import PERMISSIONS, STAFF_DEFAULT_PERMISSIONS, OrgPermission
from tests.migration_helpers import load_migration


def test_every_permission_has_a_spec():
    """
    Verify that every OrgPermission has its PermissionSpec.

    WHY: A permission without a spec has no group or rules, and the roles settings could not show it.
    """
    assert set(PERMISSIONS) == set(OrgPermission)


def test_requires_point_to_permissions_that_are_not_reserved():
    """
    Verify that no permission requires a permission reserved for ADMIN.

    WHY: A custom role could never satisfy such a requirement, so the permission would be unusable outside ADMIN.
    """
    for permission, spec in PERMISSIONS.items():
        assert permission not in spec.requires, permission
        for required in spec.requires:
            assert not PERMISSIONS[required].reserved_for_admin, (permission, required)


def test_reserved_permissions_are_not_staff_defaults():
    """
    Verify that no permission reserved for ADMIN is on by default for STAFF.

    WHY: The reserved permissions let a role raise its own access; STAFF must never start with them.
    """
    assert not any(spec.reserved_for_admin and spec.staff_default for spec in PERMISSIONS.values())


def test_staff_defaults_are_what_every_member_can_do_today():
    """
    Verify that the STAFF defaults are exactly the writes every member has before roles.

    WHY: The deploy must not give or take any access (spec section 1); any other set changes STAFF.
    """
    assert {
        OrgPermission.DOOR_CHECKIN,
        OrgPermission.GUESTS_EDIT,
        OrgPermission.MEETUPS_IMPORT,
    } == STAFF_DEFAULT_PERMISSIONS


def test_staff_defaults_satisfy_their_requires():
    """
    Verify that the STAFF defaults include what each of them requires.

    WHY: A role whose permissions miss their requires is invalid (spec 3.2).
    The default STAFF role must pass the same rule.
    """
    for permission in STAFF_DEFAULT_PERMISSIONS:
        assert PERMISSIONS[permission].requires <= STAFF_DEFAULT_PERMISSIONS, permission


def test_migration_0035_seeds_the_staff_defaults():
    """
    Verify that migration 0035 writes the same STAFF permissions as the catalog.

    WHY: The migration spells them out by hand (it must not import app code), so the two could drift apart.
    """
    seeded = set(load_migration("0035").STAFF_DEFAULT_PERMISSIONS)

    assert seeded == {permission.value for permission in STAFF_DEFAULT_PERMISSIONS}
