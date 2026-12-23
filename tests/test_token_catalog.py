"""
Guardians of the API token permission catalog (token scopes spec, sections 4 and 7.2).

The catalog is code: these tests fail when a key is added without its rules,
when a rule points at nothing, or when a key could manage tokens, members or roles.
"""

import pytest

from app.core.permissions import OrgPermission
from app.core.token_permissions import (
    TOKEN_PERMISSIONS,
    TOKEN_TEMPLATES,
    ApiTokenPermission,
    TokenLevel,
    TokenPermissionSpec,
    TokenResource,
    dropped_permissions,
    effective_permissions,
    implied_read,
    normalize_permissions,
)
from app.models.models import ApiTokenPermission as ReexportedApiTokenPermission

P = ApiTokenPermission

# The table of spec section 7.2, written out: a change to the bridge has to change this test too.
CREATOR_NEEDS: dict[ApiTokenPermission, set[OrgPermission]] = {
    P.ORGANIZATION_READ: set(),
    P.MEETUPS_READ: set(),
    P.MEETUPS_EDIT: {OrgPermission.MEETUPS_IMPORT, OrgPermission.MEETUPS_MANAGE},
    P.RSVPS_READ: set(),
    P.RSVPS_EDIT: {OrgPermission.DOOR_CHECKIN},
    P.PAYMENTS_EDIT: {OrgPermission.PAYMENTS_MANAGE, OrgPermission.DOOR_GUEST_TYPE},
    P.GUESTS_READ: set(),
    P.GUESTS_EDIT: {OrgPermission.GUESTS_EDIT},
    P.MERGES_EDIT: {OrgPermission.GUESTS_MERGE},
    P.CONTACT_READ: {OrgPermission.GUESTS_CONTACT},
    P.CONTACT_EDIT: {OrgPermission.GUESTS_CONTACT},
    P.BANS_READ: set(),
    P.BANS_EDIT: {OrgPermission.GUESTS_BAN},
    P.REGISTRATIONS_READ: set(),
    P.REGISTRATIONS_EDIT: {OrgPermission.REGISTRATIONS_REVIEW},
    P.REGISTRATIONS_CREATE: set(),
    P.EVENTS_READ: {OrgPermission.EVENTS_VIEW_ALL},
    P.STATS_READ: {OrgPermission.STATS_VIEW},
    P.WEATHER_READ: set(),
    P.WEATHER_EDIT: {OrgPermission.MEETUPS_MANAGE},
    P.SYNC_EDIT: {OrgPermission.MEETUPS_IMPORT},
    P.MEMBERS_READ: {OrgPermission.MEMBERS_MANAGE},
}


def test_catalog_has_the_22_keys_of_the_spec_in_order():
    """
    Verify that the enum lists the 22 keys of spec 4.2, in the order of the grid.

    WHY: Velvet shows the catalog in this order, and the site token's key must keep its value.
    """
    assert [p.value for p in ApiTokenPermission] == [
        "organization:read",
        "meetups:read",
        "meetups:edit",
        "rsvps:read",
        "rsvps:edit",
        "payments:edit",
        "guests:read",
        "guests:edit",
        "merges:edit",
        "contact:read",
        "contact:edit",
        "bans:read",
        "bans:edit",
        "registrations:read",
        "registrations:edit",
        "registrations:create",
        "events:read",
        "stats:read",
        "weather:read",
        "weather:edit",
        "sync:edit",
        "members:read",
    ]
    assert list(TOKEN_PERMISSIONS) == list(ApiTokenPermission)


def test_models_reexport_the_same_enum():
    """WHY: Old imports from app.models.models must keep naming the one catalog."""
    assert ReexportedApiTokenPermission is ApiTokenPermission


def test_every_key_is_resource_colon_level_of_its_spec():
    """WHY: The key format is the contract with Velvet; the spec must match the key."""
    for permission, spec in TOKEN_PERMISSIONS.items():
        assert permission.value == f"{spec.resource.value}:{spec.level.value}"


def test_no_key_manages_tokens_roles_or_push_and_members_is_read_only():
    """
    Verify that no resource lets a token manage tokens, roles or push, and members only reads.

    WHY: Spec 8.1: a leaked token must never mint tokens or change who belongs to the org.
    """
    resources = {spec.resource.value for spec in TOKEN_PERMISSIONS.values()}
    assert {"api_tokens", "tokens", "roles", "push"}.isdisjoint(resources)
    members = [p for p, spec in TOKEN_PERMISSIONS.items() if spec.resource == TokenResource.MEMBERS]
    assert members == [P.MEMBERS_READ]


def test_only_registrations_has_the_create_level():
    """WHY: create is the site form's level; it implies nothing and nothing else uses it."""
    creates = [p for p, spec in TOKEN_PERMISSIONS.items() if spec.level == TokenLevel.CREATE]
    assert creates == [P.REGISTRATIONS_CREATE]


def test_every_requires_points_at_a_key_of_the_catalog():
    """WHY: A requires on a missing key would drop the permission for every token on read."""
    for spec in TOKEN_PERMISSIONS.values():
        assert spec.requires <= set(TOKEN_PERMISSIONS)


def test_requires_are_the_ones_of_the_spec():
    """WHY: Each requires closes a leak (spec 4.3): payments exempt, merges copy contact, approve writes it."""
    requires = {p: set(spec.requires) for p, spec in TOKEN_PERMISSIONS.items() if spec.requires}
    assert requires == {
        P.PAYMENTS_EDIT: {P.RSVPS_READ},
        P.MERGES_EDIT: {P.GUESTS_EDIT, P.CONTACT_EDIT},
        P.CONTACT_EDIT: {P.GUESTS_EDIT},
        P.REGISTRATIONS_EDIT: {P.CONTACT_EDIT},
    }


def test_creator_needs_bridge_matches_spec_table():
    """
    Verify that every token key has creator_needs, equal to the table of spec 7.2.

    WHY: The creator cap (8.1 rule 3) is only as good as this bridge: a missing entry grants for free.
    """
    assert {p: set(spec.creator_needs) for p, spec in TOKEN_PERMISSIONS.items()} == CREATOR_NEEDS


def test_shared_key_guests_edit_needs_the_same_role_key():
    """WHY: guests:edit exists in both catalogs and must mean the same thing (spec 4.3)."""
    shared = {p.value for p in ApiTokenPermission} & {p.value for p in OrgPermission}
    assert shared == {"guests:edit"}
    assert TOKEN_PERMISSIONS[P.GUESTS_EDIT].creator_needs == {OrgPermission.GUESTS_EDIT}


@pytest.mark.parametrize("key", list(TOKEN_TEMPLATES))
def test_every_template_meets_requires_without_repeats(key: str):
    """WHY: A template only fills the form; it must never produce a token that create rejects."""
    permissions = TOKEN_TEMPLATES[key]
    assert len(set(permissions)) == len(permissions)
    assert normalize_permissions(permissions) == list(permissions)
    assert effective_permissions(permissions) >= set(permissions)
    assert dropped_permissions(permissions) == []


def test_templates_are_the_ones_of_the_spec():
    """WHY: Spec 4.5 and decision 18.13: no read template brings contact or members."""
    assert TOKEN_TEMPLATES == {
        "website_registrations": (P.REGISTRATIONS_CREATE,),
        "door_app": (P.MEETUPS_READ, P.RSVPS_EDIT, P.GUESTS_READ, P.BANS_READ),
        "cashier": (P.MEETUPS_READ, P.RSVPS_READ, P.PAYMENTS_EDIT),
        "read_only": tuple(
            p
            for p, spec in TOKEN_PERMISSIONS.items()
            if spec.level == TokenLevel.READ and p not in {P.CONTACT_READ, P.MEMBERS_READ}
        ),
        "analytics": (P.MEETUPS_READ, P.STATS_READ, P.WEATHER_READ),
        "audit_export": (P.EVENTS_READ,),
        "mazmo_sync_cron": (P.MEETUPS_READ, P.SYNC_EDIT),
        "registrations_bot": (P.GUESTS_EDIT, P.CONTACT_EDIT, P.REGISTRATIONS_EDIT),
    }


def test_edit_implies_the_read_of_its_resource_when_there_is_one():
    """WHY: Edit includes Read (spec 4.3), but payments, merges and sync have no read."""
    assert implied_read(P.GUESTS_EDIT) == P.GUESTS_READ
    assert implied_read(P.PAYMENTS_EDIT) is None
    assert implied_read(P.GUESTS_READ) is None
    assert implied_read(P.REGISTRATIONS_CREATE) is None
    assert effective_permissions(["guests:edit"]) == {P.GUESTS_EDIT, P.GUESTS_READ}
    assert effective_permissions(["registrations:create"]) == {P.REGISTRATIONS_CREATE}


def test_payments_edit_is_satisfied_by_rsvps_edit():
    """WHY: requires are checked on effective permissions: rsvps:edit includes rsvps:read."""
    assert effective_permissions(["rsvps:edit", "payments:edit"]) == {P.RSVPS_EDIT, P.RSVPS_READ, P.PAYMENTS_EDIT}


def test_unknown_keys_are_dropped():
    """WHY: A code rollback with newer rows must not grant anything nor fail typed responses."""
    assert effective_permissions(["registrations:create", "future:edit"]) == {P.REGISTRATIONS_CREATE}
    assert dropped_permissions(["registrations:create", "future:edit"]) == ["future:edit"]


def test_contact_edit_alone_gives_an_empty_set():
    """
    Verify that a stored {contact:edit} without guests:edit grants nothing, not even contact:read.

    WHY: Spec 4.3: implied reads are added after the fixed point, or the token would keep seeing phones.
    """
    assert effective_permissions(["contact:edit"]) == frozenset()
    assert effective_permissions(["merges:edit", "contact:edit"]) == frozenset()


def test_fixed_point_drops_a_key_whose_requirement_falls_later():
    """
    Verify the fixed point with a fake catalog where X comes before Y, X requires Y, and Y misses its own.

    WHY: A single pass in catalog order would keep X (checked while Y was alive) and then drop Y.
    """
    x, y, z = P.ORGANIZATION_READ, P.MEETUPS_READ, P.MEETUPS_EDIT
    fake = {
        x: TokenPermissionSpec(TokenResource.ORGANIZATION, TokenLevel.READ, requires=frozenset({y})),
        y: TokenPermissionSpec(TokenResource.MEETUPS, TokenLevel.READ, requires=frozenset({z})),
        z: TokenPermissionSpec(TokenResource.MEETUPS, TokenLevel.EDIT),
    }

    assert effective_permissions([x.value, y.value], catalog=fake) == frozenset()
    assert dropped_permissions([x.value, y.value], catalog=fake) == [x.value, y.value]


def test_normalize_drops_reads_covered_by_edits_and_sorts_by_catalog():
    """WHY: Only what is asked is stored (spec 4.3): guests:read with guests:edit stores guests:edit."""
    assert normalize_permissions([P.GUESTS_EDIT, P.MEETUPS_READ, P.GUESTS_READ]) == [P.MEETUPS_READ, P.GUESTS_EDIT]
