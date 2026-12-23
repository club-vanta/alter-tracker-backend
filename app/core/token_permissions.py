"""
The catalog of API token permissions: what a token of an organization can be allowed to do.

Modeled on Cloudflare's account API tokens (token scopes spec, section 4): each key is
resource:level, with level read or edit, and create only for the website's registration form.
The texts for people (names and descriptions) live in Velvet, with the rest of the UI texts.

Rules of the catalog (spec 4.3):

- Edit includes the Read of the same resource. Only what was asked is stored, normalized;
  effective_permissions adds the implied reads when the row is read.
- A key is only granted together with every key in its `requires`, checked on the
  effective permissions. On read, unknown keys and keys without their requires are dropped
  until nothing changes (a fixed point over the stored keys).
- No key manages tokens, members or roles (spec 8.1).
- creator_needs bridges to the roles catalog (spec 7.2): the OrgPermissions the person who
  grants the key must have.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum

from app.core.permissions import OrgPermission


class ApiTokenPermission(StrEnum):
    """What an org API token may do, as resource:level. The order is the order of the catalog."""

    ORGANIZATION_READ = "organization:read"
    MEETUPS_READ = "meetups:read"
    MEETUPS_EDIT = "meetups:edit"
    RSVPS_READ = "rsvps:read"
    RSVPS_EDIT = "rsvps:edit"
    PAYMENTS_EDIT = "payments:edit"
    GUESTS_READ = "guests:read"
    GUESTS_EDIT = "guests:edit"
    MERGES_EDIT = "merges:edit"
    CONTACT_READ = "contact:read"
    CONTACT_EDIT = "contact:edit"
    BANS_READ = "bans:read"
    BANS_EDIT = "bans:edit"
    REGISTRATIONS_READ = "registrations:read"
    REGISTRATIONS_EDIT = "registrations:edit"
    REGISTRATIONS_CREATE = "registrations:create"
    EVENTS_READ = "events:read"
    STATS_READ = "stats:read"
    WEATHER_READ = "weather:read"
    WEATHER_EDIT = "weather:edit"
    SYNC_EDIT = "sync:edit"
    MEMBERS_READ = "members:read"


class TokenResource(StrEnum):
    """What a token permission is about: always inside the token's own organization."""

    ORGANIZATION = "organization"
    MEETUPS = "meetups"
    RSVPS = "rsvps"
    PAYMENTS = "payments"
    GUESTS = "guests"
    MERGES = "merges"
    CONTACT = "contact"
    BANS = "bans"
    REGISTRATIONS = "registrations"
    EVENTS = "events"
    STATS = "stats"
    WEATHER = "weather"
    SYNC = "sync"
    MEMBERS = "members"


class TokenLevel(StrEnum):
    """read views; edit changes and includes read; create is only the website's registration form."""

    READ = "read"
    EDIT = "edit"
    CREATE = "create"


@dataclass(frozen=True)
class TokenPermissionSpec:
    """The rules of one token permission."""

    resource: TokenResource
    level: TokenLevel
    requires: frozenset[ApiTokenPermission] = frozenset()
    creator_needs: frozenset[OrgPermission] = frozenset()


type TokenCatalog = Mapping[ApiTokenPermission, TokenPermissionSpec]

P = ApiTokenPermission
R = TokenResource
L = TokenLevel
OP = OrgPermission

TOKEN_PERMISSIONS: dict[ApiTokenPermission, TokenPermissionSpec] = {
    P.ORGANIZATION_READ: TokenPermissionSpec(R.ORGANIZATION, L.READ),
    P.MEETUPS_READ: TokenPermissionSpec(R.MEETUPS, L.READ),
    P.MEETUPS_EDIT: TokenPermissionSpec(
        R.MEETUPS, L.EDIT, creator_needs=frozenset({OP.MEETUPS_IMPORT, OP.MEETUPS_MANAGE})
    ),
    P.RSVPS_READ: TokenPermissionSpec(R.RSVPS, L.READ),
    P.RSVPS_EDIT: TokenPermissionSpec(R.RSVPS, L.EDIT, creator_needs=frozenset({OP.DOOR_CHECKIN})),
    # Changing the guest type exempts the guest from paying, and the payment is seen in the list.
    P.PAYMENTS_EDIT: TokenPermissionSpec(
        R.PAYMENTS,
        L.EDIT,
        requires=frozenset({P.RSVPS_READ}),
        creator_needs=frozenset({OP.PAYMENTS_MANAGE, OP.DOOR_GUEST_TYPE}),
    ),
    P.GUESTS_READ: TokenPermissionSpec(R.GUESTS, L.READ),
    P.GUESTS_EDIT: TokenPermissionSpec(R.GUESTS, L.EDIT, creator_needs=frozenset({OP.GUESTS_EDIT})),
    # A merge copies the phone, Instagram and Telegram of the absorbed guest.
    P.MERGES_EDIT: TokenPermissionSpec(
        R.MERGES,
        L.EDIT,
        requires=frozenset({P.GUESTS_EDIT, P.CONTACT_EDIT}),
        creator_needs=frozenset({OP.GUESTS_MERGE}),
    ),
    P.CONTACT_READ: TokenPermissionSpec(R.CONTACT, L.READ, creator_needs=frozenset({OP.GUESTS_CONTACT})),
    # Contact is written on the guest routes, which are guests:edit.
    P.CONTACT_EDIT: TokenPermissionSpec(
        R.CONTACT, L.EDIT, requires=frozenset({P.GUESTS_EDIT}), creator_needs=frozenset({OP.GUESTS_CONTACT})
    ),
    P.BANS_READ: TokenPermissionSpec(R.BANS, L.READ),
    P.BANS_EDIT: TokenPermissionSpec(R.BANS, L.EDIT, creator_needs=frozenset({OP.GUESTS_BAN})),
    P.REGISTRATIONS_READ: TokenPermissionSpec(R.REGISTRATIONS, L.READ),
    # Approving creates a guest with the request's phone and replaces a guest's Telegram.
    P.REGISTRATIONS_EDIT: TokenPermissionSpec(
        R.REGISTRATIONS,
        L.EDIT,
        requires=frozenset({P.CONTACT_EDIT}),
        creator_needs=frozenset({OP.REGISTRATIONS_REVIEW}),
    ),
    # The website's form. Exclusive (spec 4.2): with any other key it would be a phone oracle.
    P.REGISTRATIONS_CREATE: TokenPermissionSpec(R.REGISTRATIONS, L.CREATE),
    P.EVENTS_READ: TokenPermissionSpec(R.EVENTS, L.READ, creator_needs=frozenset({OP.EVENTS_VIEW_ALL})),
    P.STATS_READ: TokenPermissionSpec(R.STATS, L.READ, creator_needs=frozenset({OP.STATS_VIEW})),
    P.WEATHER_READ: TokenPermissionSpec(R.WEATHER, L.READ),
    P.WEATHER_EDIT: TokenPermissionSpec(R.WEATHER, L.EDIT, creator_needs=frozenset({OP.MEETUPS_MANAGE})),
    P.SYNC_EDIT: TokenPermissionSpec(R.SYNC, L.EDIT, creator_needs=frozenset({OP.MEETUPS_IMPORT})),
    P.MEMBERS_READ: TokenPermissionSpec(R.MEMBERS, L.READ, creator_needs=frozenset({OP.MEMBERS_MANAGE})),
}

# Templates only fill Velvet's form (spec 4.5); names, descriptions and suggested restrictions live there.
TOKEN_TEMPLATES: dict[str, tuple[ApiTokenPermission, ...]] = {
    "website_registrations": (P.REGISTRATIONS_CREATE,),
    "door_app": (P.MEETUPS_READ, P.RSVPS_EDIT, P.GUESTS_READ, P.BANS_READ),
    "cashier": (P.MEETUPS_READ, P.RSVPS_READ, P.PAYMENTS_EDIT),
    "read_only": (
        P.ORGANIZATION_READ,
        P.MEETUPS_READ,
        P.RSVPS_READ,
        P.GUESTS_READ,
        P.BANS_READ,
        P.REGISTRATIONS_READ,
        P.EVENTS_READ,
        P.STATS_READ,
        P.WEATHER_READ,
    ),
    "analytics": (P.MEETUPS_READ, P.STATS_READ, P.WEATHER_READ),
    "audit_export": (P.EVENTS_READ,),
    "mazmo_sync_cron": (P.MEETUPS_READ, P.SYNC_EDIT),
    "registrations_bot": (P.GUESTS_EDIT, P.CONTACT_EDIT, P.REGISTRATIONS_EDIT),
}

# Limits of a token (spec 5.2 and 8.2).
MAX_IP_ENTRIES = 20
CONTACT_MAX_DAYS = 365
MAX_TOKENS_PER_ORG = 50

CONTACT_PERMISSIONS: frozenset[ApiTokenPermission] = frozenset({P.CONTACT_READ, P.CONTACT_EDIT})


def implied_read(
    permission: ApiTokenPermission, catalog: TokenCatalog = TOKEN_PERMISSIONS
) -> ApiTokenPermission | None:
    """The :read that an :edit includes, if its resource has one."""
    spec = catalog[permission]
    if spec.level != TokenLevel.EDIT:
        return None
    for other, other_spec in catalog.items():
        if other_spec.resource == spec.resource and other_spec.level == TokenLevel.READ:
            return other
    return None


def _with_implied(keys: Iterable[ApiTokenPermission], catalog: TokenCatalog) -> set[ApiTokenPermission]:
    result = set(keys)
    for key in list(result):
        read = implied_read(key, catalog)
        if read is not None:
            result.add(read)
    return result


def _surviving(stored: Iterable[str], catalog: TokenCatalog) -> set[ApiTokenPermission]:
    """
    The stored keys that the catalog knows and whose requires hold, repeated until nothing changes.

    The fixed point runs over the stored keys: a key survives if its requires are met by the
    surviving stored keys plus the reads those imply. Implied reads are only added at the end,
    so a dropped edit never leaves its read behind.
    """
    alive = {ApiTokenPermission(key) for key in stored if key in ApiTokenPermission}
    alive = {key for key in alive if key in catalog}
    while missing := {key for key in alive if not catalog[key].requires <= _with_implied(alive, catalog)}:
        alive -= missing
    return alive


def effective_permissions(
    stored: Iterable[str], catalog: TokenCatalog = TOKEN_PERMISSIONS
) -> frozenset[ApiTokenPermission]:
    """What a token with these stored keys may do: the surviving keys plus the reads their edits include."""
    return frozenset(_with_implied(_surviving(list(stored), catalog), catalog))


def dropped_permissions(stored: Iterable[str], catalog: TokenCatalog = TOKEN_PERMISSIONS) -> list[str]:
    """The stored keys that grant nothing: unknown, or without their requires. In stored order."""
    keys = list(stored)
    alive = {key.value for key in _surviving(keys, catalog)}
    return [key for key in keys if key not in alive]


def in_catalog_order(permissions: Iterable[ApiTokenPermission]) -> list[ApiTokenPermission]:
    """The permissions without repeats, in the order of the catalog."""
    wanted = set(permissions)
    return [permission for permission in TOKEN_PERMISSIONS if permission in wanted]


def normalize_permissions(requested: Iterable[ApiTokenPermission]) -> list[ApiTokenPermission]:
    """How a token stores what was asked: without a :read that an asked :edit includes, in catalog order."""
    asked = set(requested)
    covered = {read for key in asked if (read := implied_read(key)) is not None}
    return in_catalog_order(asked - covered)


def shown_permissions(stored: Iterable[str]) -> list[ApiTokenPermission]:
    """What a token shows as chosen (spec 13.3): its effective keys that are stored, in catalog order."""
    keys = list(stored)
    effective = effective_permissions(keys)
    return [permission for permission in TOKEN_PERMISSIONS if permission in effective and permission.value in keys]
