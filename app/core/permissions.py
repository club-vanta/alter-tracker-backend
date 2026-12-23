"""
The catalog of org permissions: what a role of an organization can be allowed to do.

The keys live in code because each one needs code that checks it.
Which roles have which keys lives in the database (org_roles.permissions).
The texts for people (name and description) live in Velvet, with the rest of the UI texts.

Rules of the catalog (roles spec, section 3.2):

- A permission reserved for ADMIN is never on in a role other than the ADMIN system role.
- A permission is only on together with every permission in its `requires`.
- The ADMIN system role has every permission, computed, never stored.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum


class OrgPermission(StrEnum):
    """A permission of an org role, as resource:action (the format of ApiTokenPermission)."""

    DOOR_CHECKIN = "door:checkin"
    GUESTS_EDIT = "guests:edit"
    MEETUPS_IMPORT = "meetups:import"
    DOOR_GUEST_TYPE = "door:guest_type"
    PAYMENTS_MANAGE = "payments:manage"
    MEETUPS_MANAGE = "meetups:manage"
    GUESTS_BAN = "guests:ban"
    GUESTS_MERGE = "guests:merge"
    GUESTS_CONTACT = "guests:contact"
    REGISTRATIONS_REVIEW = "registrations:review"
    EVENTS_VIEW_ALL = "events:view_all"
    STATS_VIEW = "stats:view"
    API_TOKENS_MANAGE = "api_tokens:manage"
    MEMBERS_MANAGE = "members:manage"
    ROLES_MANAGE = "roles:manage"


class OrgPermissionGroup(StrEnum):
    """The section of the roles settings a permission is shown in."""

    DOOR = "door"
    GUESTS = "guests"
    MEETUPS = "meetups"
    REGISTRATIONS = "registrations"
    AUDIT = "audit"
    STATS = "stats"
    ADMIN = "admin"


@dataclass(frozen=True)
class PermissionSpec:
    """The rules of one permission."""

    group: OrgPermissionGroup
    reserved_for_admin: bool = False
    requires: frozenset[OrgPermission] = frozenset()
    staff_default: bool = False


PERMISSIONS: dict[OrgPermission, PermissionSpec] = {
    OrgPermission.DOOR_CHECKIN: PermissionSpec(OrgPermissionGroup.DOOR, staff_default=True),
    OrgPermission.GUESTS_EDIT: PermissionSpec(OrgPermissionGroup.GUESTS, staff_default=True),
    OrgPermission.MEETUPS_IMPORT: PermissionSpec(OrgPermissionGroup.MEETUPS, staff_default=True),
    # Changing the type to INVITED, VENDOR or STAFF exempts the guest from paying.
    OrgPermission.DOOR_GUEST_TYPE: PermissionSpec(
        OrgPermissionGroup.DOOR, requires=frozenset({OrgPermission.PAYMENTS_MANAGE})
    ),
    OrgPermission.PAYMENTS_MANAGE: PermissionSpec(OrgPermissionGroup.DOOR),
    OrgPermission.MEETUPS_MANAGE: PermissionSpec(OrgPermissionGroup.MEETUPS),
    OrgPermission.GUESTS_BAN: PermissionSpec(OrgPermissionGroup.GUESTS),
    # A merge copies the phone, Instagram and Telegram of the absorbed guest.
    OrgPermission.GUESTS_MERGE: PermissionSpec(
        OrgPermissionGroup.GUESTS, requires=frozenset({OrgPermission.GUESTS_CONTACT})
    ),
    OrgPermission.GUESTS_CONTACT: PermissionSpec(OrgPermissionGroup.GUESTS),
    # Reviewing a request means contacting the person by phone or Telegram.
    OrgPermission.REGISTRATIONS_REVIEW: PermissionSpec(
        OrgPermissionGroup.REGISTRATIONS, requires=frozenset({OrgPermission.GUESTS_CONTACT})
    ),
    OrgPermission.EVENTS_VIEW_ALL: PermissionSpec(OrgPermissionGroup.AUDIT),
    OrgPermission.STATS_VIEW: PermissionSpec(OrgPermissionGroup.STATS),
    OrgPermission.API_TOKENS_MANAGE: PermissionSpec(OrgPermissionGroup.ADMIN, reserved_for_admin=True),
    OrgPermission.MEMBERS_MANAGE: PermissionSpec(OrgPermissionGroup.ADMIN, reserved_for_admin=True),
    OrgPermission.ROLES_MANAGE: PermissionSpec(OrgPermissionGroup.ADMIN, reserved_for_admin=True),
}

STAFF_DEFAULT_PERMISSIONS: frozenset[OrgPermission] = frozenset(
    permission for permission, spec in PERMISSIONS.items() if spec.staff_default
)


def in_catalog_order(permissions: Iterable[OrgPermission]) -> list[OrgPermission]:
    """The permissions without repeats, in the order of the catalog: how a role stores and shows them."""
    wanted = set(permissions)
    return [permission for permission in PERMISSIONS if permission in wanted]
