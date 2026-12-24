import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Optional

from sqlalchemy import (
    ARRAY,
    DDL,
    JSON,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    event,
    text,
)
from sqlmodel import Field, Relationship, SQLModel

if TYPE_CHECKING:
    pass

# Re-exported: the token catalog lives in app.core.token_permissions, old imports stay valid.
from app.core.token_permissions import ApiTokenPermission as ApiTokenPermission
from app.domain_types import MazmoUserId

# ── Global role enum (Python validation only, not a Postgres type) ────────────


class PossibleRoles(StrEnum):
    """
    Global roles stored in user_roles / users.role_id.

    USER:       Regular approved account. Actual capabilities come from
                the member's org role (user_organizations.role_id).
    SITE_ADMIN: Superadmin. Bypasses all org membership checks, can create
                and manage organizations.
    """

    USER = "USER"
    SITE_ADMIN = "SITE_ADMIN"


class OrgRole(StrEnum):
    """
    The two system roles every organization has, stored as org_roles.system_key.
    These are independent of the global PossibleRoles.
    """

    STAFF = "STAFF"
    ADMIN = "ADMIN"


class EventType(StrEnum):
    """
    Types of auditable events tracked in the event_log table.
    """

    CHECK_IN = "CHECK_IN"
    UNDO_CHECK_IN = "UNDO_CHECK_IN"
    BAN = "BAN"
    UNBAN = "UNBAN"
    MEETUP_FINALIZED = "MEETUP_FINALIZED"
    MEETUP_UNFINALIZED = "MEETUP_UNFINALIZED"
    WALKIN = "WALKIN"
    GUEST_CREATED = "GUEST_CREATED"
    GUEST_MAZMO_LINKED = "GUEST_MAZMO_LINKED"
    GUEST_MAZMO_UNLINKED = "GUEST_MAZMO_UNLINKED"
    GUEST_DISPLAYNAME_CHANGED = "GUEST_DISPLAYNAME_CHANGED"
    PAYMENT_RECORDED = "PAYMENT_RECORDED"
    PAYMENT_REVOKED = "PAYMENT_REVOKED"
    PAYMENT_REQUIREMENT_ENABLED = "PAYMENT_REQUIREMENT_ENABLED"
    PAYMENT_REQUIREMENT_DISABLED = "PAYMENT_REQUIREMENT_DISABLED"
    GUEST_TYPE_CHANGED = "GUEST_TYPE_CHANGED"
    GUEST_PHONE_CHANGED = "GUEST_PHONE_CHANGED"
    GUEST_TELEGRAM_CHANGED = "GUEST_TELEGRAM_CHANGED"
    GUESTS_MERGED = "GUESTS_MERGED"
    API_TOKEN_CREATED = "API_TOKEN_CREATED"
    API_TOKEN_ROLLED = "API_TOKEN_ROLLED"
    API_TOKEN_UPDATED = "API_TOKEN_UPDATED"
    API_TOKEN_DELETED = "API_TOKEN_DELETED"
    REGISTRATION_REQUESTED = "REGISTRATION_REQUESTED"
    REGISTRATION_APPROVED = "REGISTRATION_APPROVED"
    REGISTRATION_REJECTED = "REGISTRATION_REJECTED"
    REGISTRATION_CONTACTED = "REGISTRATION_CONTACTED"
    # The member affected by a member event is named in reason only (roles spec 8).
    ORG_ROLE_CREATED = "ORG_ROLE_CREATED"
    ORG_ROLE_UPDATED = "ORG_ROLE_UPDATED"
    ORG_ROLE_DELETED = "ORG_ROLE_DELETED"
    ORG_MEMBER_ADDED = "ORG_MEMBER_ADDED"
    ORG_MEMBER_ROLE_CHANGED = "ORG_MEMBER_ROLE_CHANGED"
    ORG_MEMBER_REMOVED = "ORG_MEMBER_REMOVED"


class GuestType(StrEnum):
    """Category of a guest's attendance at a specific meetup.

    NORMAL guests are subject to the meetup's requires_payment flag like
    any regular attendee. INVITED, VENDOR, and STAFF guests are exempt
    from the payment check-in gate regardless of has_paid: invited guests
    were personally invited by the meetup organizer and don't pay entry,
    vendors bring their own stand to sell goods and aren't attending as
    participants, and staff are working the event itself. This is set
    per-RSVP (not on the Guest) because these categories are decided
    event by event, not a persistent trait of the person.
    """

    NORMAL = "NORMAL"
    INVITED = "INVITED"
    VENDOR = "VENDOR"
    STAFF = "STAFF"


class ApiTokenStatus(StrEnum):
    """Lifecycle of an org API token. DELETED is logical: the row stays for the audit trail."""

    ACTIVE = "active"
    DISABLED = "disabled"
    DELETED = "deleted"


class PushLang(StrEnum):
    """Language of a push subscription: the language of the push text. Stored as VARCHAR(2)."""

    ES = "es"
    EN = "en"


class RegistrationStatus(StrEnum):
    """State of a registration request from the website. EXPIRED: still pending when the meetup was finalized."""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"


class RsvpSource(StrEnum):
    """Where an RSVP came from. Stored as a string in meetup_rsvps.source.

    MAZMO:  synced from the meetup's RSVP list on Mazmo. The sync cancels it
            when the guest leaves that list.
    WALKIN: added by staff at the door, without signing up.
    WEB:    a request from the website approved by staff. The guest signed
            up ahead of the night, so it counts like a Mazmo RSVP, but it is
            not on Mazmo: the sync never cancels it. If Mazmo lists the
            guest later, the sync turns it into MAZMO.
    """

    MAZMO = "MAZMO"
    WALKIN = "WALKIN"
    WEB = "WEB"


class GuestAttendanceStatus(StrEnum):
    """
    Outcome of one guest's RSVP to one meetup. Derived from the RSVP and
    meetup flags, never stored: see app.services.attendance for the rule.

    ATTENDED:  checked in after signing up.
    WALKIN:    checked in at the door without signing up. Counts as attended.
    CANCELLED: withdrew the RSVP on Mazmo and never checked in.
    NO_SHOW:   signed up, did not cancel, and the meetup was finalized
               without a check-in.
    UPCOMING:  signed up and the meetup is not finalized yet, so not having
               arrived says nothing yet.
    """

    ATTENDED = "ATTENDED"
    WALKIN = "WALKIN"
    CANCELLED = "CANCELLED"
    NO_SHOW = "NO_SHOW"
    UPCOMING = "UPCOMING"


class StatsComparisonKind(StrEnum):
    """
    What an org statistics block is compared against.

    PREVIOUS_PERIOD: the period of the same length right before the selected one.
    PERIOD_AVERAGE:  one meetup compared with the whole selected period.
    """

    PREVIOUS_PERIOD = "PREVIOUS_PERIOD"
    PERIOD_AVERAGE = "PERIOD_AVERAGE"


class WeatherStatus(StrEnum):
    """
    Where the weather of a meetup stands.

    OK:           a weather row exists.
    NO_LOCATION:  the meetup has no coordinates, so there is nothing to look up.
    PENDING:      it has a location but its window is not over yet, plus the
                  provider delay (see is_weather_ready).
    NOT_FETCHED:  ready, but no row yet (the worker has not got to it, or the
                  provider failed); an org admin can refresh.
    """

    OK = "OK"
    NO_LOCATION = "NO_LOCATION"
    PENDING = "PENDING"
    NOT_FETCHED = "NOT_FETCHED"


class StatsLeadTimeBucket(StrEnum):
    """How many whole local days before the meetup an RSVP was made."""

    SAME_DAY = "SAME_DAY"
    ONE_DAY = "ONE_DAY"
    TWO_THREE = "TWO_THREE"
    FOUR_SEVEN = "FOUR_SEVEN"
    EIGHT_FOURTEEN = "EIGHT_FOURTEEN"
    FIFTEEN_PLUS = "FIFTEEN_PLUS"


class StatsTemperatureBand(StrEnum):
    """
    Band of an average temperature in degrees Celsius: a meetup's first 6 hours, or the 3 hours before it.
    The lower bound is inclusive.
    """

    BELOW_10 = "BELOW_10"
    FROM_10_TO_15 = "FROM_10_TO_15"
    FROM_15_TO_20 = "FROM_15_TO_20"
    FROM_20_TO_25 = "FROM_20_TO_25"
    FROM_25 = "FROM_25"


class StatsAgeBucket(StrEnum):
    """Age range of an attendee, from the Mazmo profile. UNKNOWN covers missing and implausible ages."""

    AGE_18_24 = "AGE_18_24"
    AGE_25_29 = "AGE_25_29"
    AGE_30_34 = "AGE_30_34"
    AGE_35_39 = "AGE_35_39"
    AGE_40_49 = "AGE_40_49"
    AGE_50_PLUS = "AGE_50_PLUS"
    UNKNOWN = "UNKNOWN"


class StatsFrequencyBucket(StrEnum):
    """How many times a guest attended in the selected period."""

    ONE = "ONE"
    TWO = "TWO"
    THREE_FIVE = "THREE_FIVE"
    SIX_PLUS = "SIX_PLUS"


class StatsVisitHistory(StrEnum):
    """
    Whether a guest had come before when they signed up for a meetup.

    FIRST_TIME: no attendance at an earlier finalized meetup of the org.
    RETURNING:  at least one.
    """

    FIRST_TIME = "FIRST_TIME"
    RETURNING = "RETURNING"


class StatsArrivalBand(StrEnum):
    """
    When an attendee got in, relative to the meetup start.

    EARLY:       before the start.
    FIRST_HOUR:  in the first hour.
    SECOND_HOUR: in the second hour.
    LATER:       two hours or more after the start.
    """

    EARLY = "EARLY"
    FIRST_HOUR = "FIRST_HOUR"
    SECOND_HOUR = "SECOND_HOUR"
    LATER = "LATER"


class StatsSegmentKind(StrEnum):
    """
    What a stats segment groups people by. The segment value is a member of
    the matching enum, or a Mazmo gender code for GENDER.

    GENDER:    Mazmo gender code, UNKNOWN when missing.
    AGE:       StatsAgeBucket of the Mazmo age.
    VISITS:    StatsFrequencyBucket of the attendances in the scope.
    LEAD_TIME: StatsLeadTimeBucket of at least one sign-up in the scope.
    ARRIVAL:   StatsArrivalBand of at least one arrival in the scope.
    """

    GENDER = "GENDER"
    AGE = "AGE"
    VISITS = "VISITS"
    LEAD_TIME = "LEAD_TIME"
    ARRIVAL = "ARRIVAL"


class GuestDisplaynameSource(StrEnum):
    """
    Origin of a recorded guest displayname value.

    SYNC: the Mazmo sync detected a different displayname than what we
    had stored, or inserted a brand new guest with this as its first
    value. MANUAL_EDIT: a staff/admin actively set it - either by
    editing an existing guest via PATCH /organizations/{org_id}/guests/{id}, or by registering
    a new one via POST /organizations/{org_id}/guests/mazmo or /organizations/{org_id}/guests/manual (there is no
    better-fitting source for "a human set this value directly").
    MAZMO_LINK: the value was set/overwritten by linking a Mazmo profile
    to a guest via PATCH /organizations/{org_id}/guests/{id}/link-mazmo. BACKFILL: historical
    entry created by the migration that introduced this table, for
    guests that already existed at that point; recorded_at is the
    migration's run time, not the guest's real creation time, because
    Guest has no created_at field to recover it from.
    """

    SYNC = "SYNC"
    MANUAL_EDIT = "MANUAL_EDIT"
    MAZMO_LINK = "MAZMO_LINK"
    BACKFILL = "BACKFILL"


# ── Role lookup table ─────────────────────────────────────────────────────────


class Role(SQLModel, table=True):
    """
    Lookup table for global staff roles (USER, SITE_ADMIN).
    Seeded by migrations. users.role_id is a FK to this table.
    """

    __tablename__ = "user_roles"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(unique=True, max_length=32)

    users: list["User"] = Relationship(back_populates="role")


# ── User table ────────────────────────────────────────────────────────────────


class User(SQLModel, table=True):
    """
    Staff/admin account.

    New registrations start with is_approved = False.
    Global role is USER or SITE_ADMIN. Per-org capabilities (STAFF/ADMIN)
    live in user_organizations.

    Soft-delete: disabled users cannot log in but their audit trail is preserved.
    """

    __tablename__ = "users"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    username: str = Field(unique=True, index=True, max_length=64)
    hashed_password: str
    is_approved: bool = Field(default=False)
    role_id: int = Field(foreign_key="user_roles.id")
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    is_disabled: bool = Field(default=False)
    disabled_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    disabled_by_id: int | None = Field(default=None, foreign_key="users.id")
    disabled_reason: str | None = Field(default=None, max_length=500)

    # ── Password recovery ──
    recovery_code: str | None = Field(default=None, max_length=6)
    recovery_code_created_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    recovery_code_used: bool = Field(default=False)

    role: Role | None = Relationship(back_populates="users")

    disabled_by: Optional["User"] = Relationship(
        sa_relationship_kwargs={"remote_side": "User.id", "foreign_keys": "[User.disabled_by_id]"}
    )

    org_memberships: list["UserOrganization"] = Relationship(back_populates="user")


# ── Organization ──────────────────────────────────────────────────────────────


class Organization(SQLModel, table=True):
    """
    An organization scopes guests, meetups, events, and bans.

    Each org has its own guest list, its own ban list, and its own event
    log. Users access orgs via user_organizations with a per-org role
    (STAFF or ADMIN).

    Guests belong to exactly one org: the same person in two orgs is two
    Guest rows, which may share a Mazmo account (and so a MazmoProfile).
    Composite foreign keys on (id, org_id) keep RSVPs, bans and events
    from pointing to a guest or meetup of another org.
    """

    __tablename__ = "organizations"  # type: ignore[assignment]

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    name: str = Field(unique=True, max_length=128)
    slug: str = Field(unique=True, max_length=64)
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC), sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    created_by_id: int | None = Field(default=None, foreign_key="users.id")

    memberships: list["UserOrganization"] = Relationship(back_populates="org")
    meetups: list["Meetup"] = Relationship(back_populates="org")
    bans: list["OrganizationBan"] = Relationship(back_populates="org")


# -- OrgRoleRow (a role of one organization) --


class OrgRoleRow(SQLModel, table=True):
    """
    A role of an organization: a name and the permissions it grants (app/core/permissions.py).

    Every org has two system roles, ADMIN and STAFF (system_key), and may have custom ones
    (system_key None). The ADMIN row stores no permissions: ADMIN has the whole catalog,
    computed. Named OrgRoleRow because OrgRole is the enum of the system roles.
    """

    __tablename__ = "org_roles"  # type: ignore[assignment]
    __table_args__ = (
        # Target of the composite FK from user_organizations (role_id, org_id).
        UniqueConstraint("id", "org_id", name="uq_org_roles_id_org_id"),
        # One ADMIN and one STAFF per org.
        Index(
            "uq_org_roles_org_system_key",
            "org_id",
            "system_key",
            unique=True,
            postgresql_where=text("system_key IS NOT NULL"),
        ),
        # Names are unique per org, case ignored (the request schema trims spaces).
        Index("uq_org_roles_org_name", "org_id", text("lower(name)"), unique=True),
        CheckConstraint("system_key IS NULL OR system_key IN ('ADMIN', 'STAFF')", name="ck_org_roles_system_key"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    org_id: uuid.UUID = Field(foreign_key="organizations.id", index=True)
    # OrgRole.ADMIN, OrgRole.STAFF or None for a custom role.
    system_key: str | None = Field(default=None, max_length=16)
    name: str = Field(max_length=40)
    permissions: list[str] = Field(
        default_factory=list, sa_column=Column(ARRAY(String(64)), nullable=False, server_default="{}")
    )
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC), sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    created_by_id: int | None = Field(default=None, foreign_key="users.id")

    @property
    def legacy_role(self) -> OrgRole:
        """The role as the API showed it before roles: ADMIN for the ADMIN system role, STAFF for any other."""
        return OrgRole.ADMIN if self.system_key == OrgRole.ADMIN else OrgRole.STAFF


# ── UserOrganization (per-org membership + role) ──────────────────────────────


class UserOrganization(SQLModel, table=True):
    """
    Membership of a user in an organization, with one role of that organization.

    The composite FK (role_id, org_id) keeps a member from having a role of another org.
    A user can be ADMIN in one org and STAFF in another.
    """

    __tablename__ = "user_organizations"  # type: ignore[assignment]
    __table_args__ = (
        ForeignKeyConstraint(
            ["role_id", "org_id"],
            ["org_roles.id", "org_roles.org_id"],
            name="fk_user_organizations_role_org",
        ),
    )

    user_id: int = Field(foreign_key="users.id", primary_key=True)
    org_id: uuid.UUID = Field(foreign_key="organizations.id", primary_key=True)
    # Indexed: counting the members of a role filters by it.
    role_id: uuid.UUID = Field(index=True)

    user: User = Relationship(back_populates="org_memberships")
    # Both relationships write org_id (it is in both FKs).
    org: Organization = Relationship(back_populates="memberships", sa_relationship_kwargs={"overlaps": "role_row"})
    role_row: OrgRoleRow = Relationship(sa_relationship_kwargs={"overlaps": "org,memberships"})


# ── PushSubscription (one browser or device of a user) ────────────────────────


class PushSubscription(SQLModel, table=True):
    """
    A browser's Web Push subscription: where to send the new-request push of a user.

    endpoint is a capability URL (whoever has it can push to that browser), so it is
    never logged whole. The row is physically deleted when the push service says the
    subscription is gone (404 or 410), when the user logs out of that device, or
    when the user goes over the per-user limit.
    """

    __tablename__ = "push_subscriptions"  # type: ignore[assignment]

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    endpoint: str = Field(max_length=2048, unique=True)
    p256dh: str = Field(max_length=128)
    auth: str = Field(max_length=64)
    lang: str = Field(max_length=2)
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC), sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC), sa_column=Column(DateTime(timezone=True), nullable=False)
    )


# ── Guests, meetups and RSVPs ─────────────────────────────────────────────────
#
# These three models form a many-to-many relationship:
#
#   Guest <---- MeetupRsvp ----> Meetup
#
# MeetupRsvp is the association table but it also stores RSVP-specific data.
#
# ─────────────────────────────────────────────────────────────────────────────


class MeetupRsvp(SQLModel, table=True):
    """
    Association object representing a Guest's attendance at a specific Meetup.

    CRITICAL: The background sync upsert NEVER overwrites has_arrived,
    arrival_time, arrival_order, checked_in_by_id, checked_in_by_token_id,
    has_paid, paid_at, paid_by_id, paid_by_token_id, or guest_type. These
    are set ONLY by the door tracker check-in, payment, and
    guest-type-classification flows. A check-in and a payment name a user
    or an API token (the *_token_id sibling), never both.

    guest_type defaults to NORMAL and is curated by hand by an org admin,
    same as has_paid - the sync never sets or changes it.

    source says where the RSVP came from (see RsvpSource). The sync only
    cancels MAZMO RSVPs, and turns a WEB RSVP into MAZMO when Mazmo lists
    the guest. A walk-in is source == WALKIN.

    arrival_order represents the sequence of arrival for this specific meetup.
    """

    __tablename__ = "meetup_rsvps"  # type: ignore[assignment]
    __table_args__ = (
        ForeignKeyConstraint(
            ["meetup_id", "org_id"],
            ["meetups.id", "meetups.org_id"],
            name="fk_meetup_rsvps_meetup_org",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["guest_id", "org_id"],
            ["guests.id", "guests.org_id"],
            name="fk_meetup_rsvps_guest_org",
            ondelete="CASCADE",
        ),
        # When an API token, not a user, did the check-in or marked the payment (token scopes spec 5.3).
        # Composite, so the token is one of the RSVP's org. Tokens are deleted logically: no ON DELETE.
        ForeignKeyConstraint(
            ["checked_in_by_token_id", "org_id"],
            ["api_tokens.id", "api_tokens.org_id"],
            name="fk_meetup_rsvps_checkin_token_org",
        ),
        ForeignKeyConstraint(
            ["paid_by_token_id", "org_id"],
            ["api_tokens.id", "api_tokens.org_id"],
            name="fk_meetup_rsvps_paid_token_org",
        ),
        # A user or a token checked in, and marked the payment, never both (migration 0039).
        CheckConstraint(
            "num_nonnulls(checked_in_by_id, checked_in_by_token_id) <= 1", name="ck_meetup_rsvps_one_checkin_actor"
        ),
        CheckConstraint("num_nonnulls(paid_by_id, paid_by_token_id) <= 1", name="ck_meetup_rsvps_one_payment_actor"),
    )

    meetup_id: uuid.UUID = Field(primary_key=True)
    # Indexed on its own: the PK leads with meetup_id, so "all RSVPs of one
    # guest" (the guest profile attendance list) could not use it.
    guest_id: uuid.UUID = Field(primary_key=True, index=True)
    # Copy of the meetup's org. Both composite FKs include it, so the
    # meetup and the guest of an RSVP always belong to the same org.
    org_id: uuid.UUID = Field(index=True)

    rsvp_time: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    cancelled_rsvp: bool = Field(default=False)

    has_arrived: bool = Field(default=False, index=True)
    arrival_time: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    arrival_order: int | None = Field(default=None)

    # See RsvpSource. The sync only ever changes WEB to MAZMO.
    source: str = Field(default=RsvpSource.MAZMO.value, max_length=8)

    checked_in_by_id: int | None = Field(default=None, foreign_key="users.id")
    checked_in_by_token_id: uuid.UUID | None = Field(default=None)

    # Payment tracking - only relevant when the parent meetup.requires_payment
    # is True. Set manually by an org admin, never by Mazmo sync.
    has_paid: bool = Field(default=False, index=True)
    paid_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    paid_by_id: int | None = Field(default=None, foreign_key="users.id")
    paid_by_token_id: uuid.UUID | None = Field(default=None)

    # Guest category for this specific meetup - only relevant for the
    # payment gate. Set manually by an org admin, never by Mazmo sync.
    guest_type: str = Field(default=GuestType.NORMAL.value, max_length=16, index=True)

    # Both relationships write org_id (it is in both composite FKs).
    guest: "Guest" = Relationship(back_populates="rsvps", sa_relationship_kwargs={"overlaps": "meetup,rsvps"})
    meetup: "Meetup" = Relationship(back_populates="rsvps", sa_relationship_kwargs={"overlaps": "guest,rsvps"})
    # Two FKs to users.id on this table now (checked_in_by_id, paid_by_id),
    # so each relationship must explicitly pick its own FK column or
    # SQLAlchemy can't tell them apart.
    checked_in_by: Optional["User"] = Relationship(
        sa_relationship_kwargs={"foreign_keys": "[MeetupRsvp.checked_in_by_id]"}
    )
    paid_by: Optional["User"] = Relationship(sa_relationship_kwargs={"foreign_keys": "[MeetupRsvp.paid_by_id]"})


class Guest(SQLModel, table=True):
    """
    A guest of one organization, optionally linked to a Mazmo account.

    PK is an internal UUID, independent of Mazmo - it never changes even
    if a guest is linked, unlinked, or re-linked to a different Mazmo
    account over time. mazmo_user_id/mazmo_handle are nullable: a manual
    guest has neither until someone links one via link-mazmo.

    Each org has its own guests: the same Mazmo account can be a guest of
    several orgs (one row per org, unique on (org_id, mazmo_user_id)).
    displayname, instagram_username, telegram_username, mazmo_handle and phone are the org's
    data. The Mazmo profile is shared by account (see MazmoProfile).

    phone is E.164 (app.services.phone.normalize_phone), unique per org
    like the Mazmo account. telegram_username is normalized
    (app.services.telegram.normalize_telegram) but not unique: the phone is
    the only identity key, and a handle another guest has is a signal for
    the admin who approves a request.

    displayname is highly mutable; mazmo_handle is effectively constant
    while a guest is linked.
    """

    __tablename__ = "guests"  # type: ignore[assignment]
    __table_args__ = (
        UniqueConstraint("org_id", "mazmo_user_id", name="uq_guests_org_mazmo_user_id"),
        UniqueConstraint("org_id", "phone", name="uq_guests_org_phone"),
        # Target of the composite FKs from meetup_rsvps, organization_bans
        # and event_log.
        UniqueConstraint("id", "org_id", name="uq_guests_id_org_id"),
        # For the approval signals: other guests of the org with a request's handle.
        Index("ix_guests_org_telegram", "org_id", "telegram_username"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    org_id: uuid.UUID = Field(foreign_key="organizations.id", index=True)
    mazmo_user_id: MazmoUserId | None = Field(default=None, index=True, sa_type=Integer)
    mazmo_handle: str | None = Field(default=None, index=True)
    displayname: str
    instagram_username: str | None = Field(default=None, max_length=64)
    phone: str | None = Field(default=None, max_length=16)
    telegram_username: str | None = Field(default=None, max_length=32)

    # rsvps and org_bans write org_id, which other relationships write too.
    rsvps: list["MeetupRsvp"] = Relationship(
        back_populates="guest", sa_relationship_kwargs={"overlaps": "meetup,rsvps"}
    )
    org_bans: list["OrganizationBan"] = Relationship(
        back_populates="guest", sa_relationship_kwargs={"overlaps": "bans,org"}
    )
    displayname_history: list["GuestDisplaynameHistory"] = Relationship(back_populates="guest")
    # Joined by Mazmo account, not by guest: guests of several orgs with the
    # same account share one profile. Read-only, written via MazmoProfile.
    mazmo_profile: Optional["MazmoProfile"] = Relationship(
        sa_relationship_kwargs={
            "primaryjoin": "foreign(Guest.mazmo_user_id) == MazmoProfile.mazmo_user_id",
            "uselist": False,
            "viewonly": True,
        }
    )


class Meetup(SQLModel, table=True):
    """
    An event tracked by the door tracker app, scoped to an organization.

    Linked to a specific Mazmo URL for syncing RSVPs.
    Once finalized, no further check-ins or syncs are allowed.
    """

    __tablename__ = "meetups"  # type: ignore[assignment]
    # Target of the composite FKs from meetup_rsvps and event_log.
    __table_args__ = (UniqueConstraint("id", "org_id", name="uq_meetups_id_org_id"),)

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    org_id: uuid.UUID = Field(foreign_key="organizations.id", index=True)
    mazmo_meetup_url: str = Field(unique=True)
    name: str = Field(index=True)
    date: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))

    is_finalized: bool = Field(default=False)
    finalized_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))

    requires_payment: bool = Field(default=False)

    # From the Mazmo event thread, refreshed on every sync. Never the address.
    cover_url: str | None = Field(default=None, max_length=512)
    excerpt: str | None = Field(default=None, max_length=320)

    # Venue, set or cleared together (see MeetupLocationUpdate).
    location_label: str | None = Field(default=None, max_length=255)
    latitude: float | None = Field(default=None)
    longitude: float | None = Field(default=None)

    org: Organization = Relationship(back_populates="meetups")

    # Writes org_id, which MeetupRsvp.guest and Guest.rsvps write too.
    rsvps: list["MeetupRsvp"] = Relationship(
        back_populates="meetup", sa_relationship_kwargs={"overlaps": "guest,rsvps"}
    )


# ── OrganizationBan ───────────────────────────────────────────────────────────


class OrganizationBan(SQLModel, table=True):
    """
    Records an active ban of a guest within a specific organization.

    One row = one active ban. Unban deletes the row (history is in event_log).
    Unique constraint on (org_id, guest_id) ensures one active ban per guest per org.
    """

    __tablename__ = "organization_bans"  # type: ignore[assignment]
    __table_args__ = (
        ForeignKeyConstraint(
            ["guest_id", "org_id"],
            ["guests.id", "guests.org_id"],
            name="fk_organization_bans_guest_org",
            ondelete="CASCADE",
        ),
        # Created by migrations 0012 and 0016; declared here so create_all
        # (the test database) has it too.
        UniqueConstraint("org_id", "guest_id", name="uq_organization_bans_org_guest"),
        # When an API token, not a user, banned (token scopes spec 5.3).
        ForeignKeyConstraint(
            ["banned_by_token_id", "org_id"],
            ["api_tokens.id", "api_tokens.org_id"],
            name="fk_organization_bans_token_org",
        ),
        # A user or a token banned, never both (migration 0038).
        CheckConstraint("num_nonnulls(banned_by_id, banned_by_token_id) <= 1", name="ck_organization_bans_one_actor"),
    )

    id: int | None = Field(default=None, primary_key=True)
    org_id: uuid.UUID = Field(foreign_key="organizations.id", index=True)
    # The composite FK above makes the guest a guest of this org.
    guest_id: uuid.UUID = Field(index=True)
    banned_by_id: int | None = Field(default=None, foreign_key="users.id")
    banned_by_token_id: uuid.UUID | None = Field(default=None)
    banned_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC), sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    reason: str = Field(max_length=500)

    # Both relationships write org_id (guest through the composite FK).
    org: Organization = Relationship(back_populates="bans", sa_relationship_kwargs={"overlaps": "guest,org_bans"})
    guest: Guest = Relationship(back_populates="org_bans", sa_relationship_kwargs={"overlaps": "bans,org"})
    banned_by: Optional["User"] = Relationship()
    # viewonly: the composite FK includes org_id, which the org and guest relationships write.
    banned_by_token: Optional["OrgApiToken"] = Relationship(
        sa_relationship_kwargs={
            "primaryjoin": "OrganizationBan.banned_by_token_id == OrgApiToken.id",
            "foreign_keys": "[OrganizationBan.banned_by_token_id]",
            "viewonly": True,
        }
    )


# ── Guest Displayname History ────────────────────────────────────────────────────


class GuestDisplaynameHistory(SQLModel, table=True):
    """
    Full timeline of every displayname value a guest has had.

    One row per value (including the first one, at creation), not
    before/after pairs - reconstructing "changed from X to Y" means
    looking at the previous row by recorded_at. source is stored as str
    (not the GuestDisplaynameSource StrEnum directly), same convention
    as EventType/role/guest_type elsewhere in this codebase: these
    domain enums are not mapped to a native Postgres ENUM type.

    actor_id and actor_token_id are NULL for SYNC and BACKFILL rows (no
    human triggered them); MANUAL_EDIT/MAZMO_LINK rows set one of them:
    actor_token_id when an API token made the change.

    Closest shape precedent in this codebase: OrganizationBan (int PK,
    guest_id FK, an actor FK, a timestamp) - same structure, unrelated
    to EventLog.
    """

    __tablename__ = "guest_displayname_history"  # type: ignore[assignment]
    __table_args__ = (
        ForeignKeyConstraint(["actor_token_id"], ["api_tokens.id"], name="fk_guest_displayname_history_actor_token"),
        # A user or a token made the change, never both (migration 0039).
        CheckConstraint("num_nonnulls(actor_id, actor_token_id) <= 1", name="ck_guest_displayname_history_one_actor"),
    )

    id: int | None = Field(default=None, primary_key=True)
    guest_id: uuid.UUID = Field(foreign_key="guests.id", index=True, ondelete="CASCADE")
    displayname: str
    source: str = Field(max_length=16)
    actor_id: int | None = Field(default=None, foreign_key="users.id")
    # When an API token, not a user, made the change (token scopes spec 5.3). A plain FK: the table
    # has no org_id, and the guest already ties the row to its org.
    actor_token_id: uuid.UUID | None = Field(default=None)
    recorded_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC), sa_column=Column(DateTime(timezone=True), nullable=False)
    )

    guest: Guest = Relationship(back_populates="displayname_history")
    actor: Optional["User"] = Relationship()
    # viewonly, like the other token actors: read by the history route, written through actor_token_id.
    actor_token: Optional["OrgApiToken"] = Relationship(
        sa_relationship_kwargs={
            "primaryjoin": "GuestDisplaynameHistory.actor_token_id == OrgApiToken.id",
            "foreign_keys": "[GuestDisplaynameHistory.actor_token_id]",
            "viewonly": True,
        }
    )


# -- Mazmo Profile ------------------------------------------------------------


class MazmoProfile(SQLModel, table=True):
    """
    Snapshot of the public Mazmo profile of one Mazmo account.

    Global by account, not per org: the data is public on Mazmo, and
    guests of several orgs with the same mazmo_user_id share this row
    (Guest.mazmo_profile joins by mazmo_user_id). mazmo_user_id is the
    primary key and is not a foreign key: a profile can exist while no
    guest is linked to the account, and unlink-mazmo does not delete it.

    No history/versioning - unlike GuestDisplaynameHistory, this is a
    plain snapshot that gets overwritten on every sync or link-mazmo.

    mazmo_suspended/mazmo_banned are prefixed even within this
    already-Mazmo-specific table: once this is flattened into a JSON API
    response, the field name travels without the table's context -
    {"banned": false} on its own could be confused with this app's own
    OrganizationBan, which has nothing to do with Mazmo's account state.

    gender/pronoun are free-text (str | None), not one of this
    codebase's own StrEnum values - Mazmo controls that vocabulary and
    can add values without this code needing to change, the same
    reasoning already applied to EventType/OrgRole not being native
    Postgres ENUMs.

    avatar_url stores only the "default" size/format of the avatar
    object Mazmo returns (which has 4 sizes x 2 formats) - sufficient
    for a single admin-page image, no responsive-image use case exists
    yet.

    synced_at records when this snapshot was last refreshed. It is
    internal and never leaves through the API: with a shared profile, it
    would tell one org when another org synced a meetup with this person.

    mazmo_deleted marks an account removed from Mazmo. Once set, the
    sync stops overwriting avatar/age/gender/pronoun (Mazmo clears them
    for deleted accounts), so the last known values stay visible.
    """

    __tablename__ = "mazmo_profiles"  # type: ignore[assignment]

    # An external id: no sequence, as in migration 0027.
    mazmo_user_id: MazmoUserId = Field(primary_key=True, sa_type=Integer, sa_column_kwargs={"autoincrement": False})
    avatar_url: str | None = Field(default=None)
    age: int | None = Field(default=None)
    gender: str | None = Field(default=None, max_length=32)
    pronoun: str | None = Field(default=None, max_length=32)
    mazmo_suspended: bool = Field(default=False)
    mazmo_banned: bool = Field(default=False)
    mazmo_deleted: bool = Field(default=False)
    synced_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC), sa_column=Column(DateTime(timezone=True), nullable=False)
    )


# -- Meetup Weather -----------------------------------------------------------


class MeetupWeather(SQLModel, table=True):
    """
    Weather of a meetup from 3 hours before its start through its first 6 hours, from Open-Meteo.

    1:1 with Meetup - meetup_id IS the primary key.
    A row is a snapshot that gets overwritten on refresh and deleted when the
    meetup's coordinates change (it no longer describes that place).

    The four float columns summarize the hours in [floor_hour(date),
    date + 6h). NULL means the provider had no value for that series anywhere
    in the window (avg_temperature, avg_apparent_temperature,
    total_precipitation_mm, max_wind_kmh). rained is total_precipitation_mm >=
    0.2, so it is NULL exactly when total_precipitation_mm is NULL: unknown is
    not the same as dry. The before_* columns summarize the 3 hours
    [floor_hour(date) - 3h, floor_hour(date)) the same way (no wind), NULL per
    series without a value there. A row is never written when every series is
    empty in both windows.

    hourly stores the raw hourly arrays (time, temperature_2m,
    apparent_temperature, precipitation, wind_speed_10m, weather_code, is_day)
    restricted to the before and during hours, nulls included, not the whole
    day the provider returned. That keeps the row small and lets the summary be
    audited against exactly the data behind it.
    """

    __tablename__ = "meetup_weather"  # type: ignore[assignment]

    meetup_id: uuid.UUID = Field(foreign_key="meetups.id", primary_key=True, ondelete="CASCADE")
    avg_temperature: float | None = Field(default=None)
    avg_apparent_temperature: float | None = Field(default=None)
    total_precipitation_mm: float | None = Field(default=None)
    max_wind_kmh: float | None = Field(default=None)
    rained: bool | None = Field(default=None)
    before_avg_temperature: float | None = Field(default=None)
    before_avg_apparent_temperature: float | None = Field(default=None)
    before_total_precipitation_mm: float | None = Field(default=None)
    before_rained: bool | None = Field(default=None)
    hourly: dict[str, list[str | int | float | None]] = Field(sa_column=Column(JSON, nullable=False))
    fetched_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC), sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    source: str = Field(max_length=64)


# ── Event Log ─────────────────────────────────────────────────────────────────


class OrgApiToken(SQLModel, table=True):
    """
    An API token of an organization, for integrations (the website's Worker).

    Modeled on Cloudflare's account API tokens: owned by the org, not by a
    user; permissions from ApiTokenPermission; optional expiry; the secret
    is shown once and only its SHA-256 is stored (app.services.api_tokens).
    A roll keeps the previous secret valid until prev_expires_at.

    Named OrgApiToken because ApiToken is the response schema. Deleting is
    logical (status = deleted) so events keep pointing at the row.
    """

    __tablename__ = "api_tokens"  # type: ignore[assignment]
    __table_args__ = (
        # Target of the composite FK from event_log.actor_token_id.
        UniqueConstraint("id", "org_id", name="uq_api_tokens_id_org_id"),
        UniqueConstraint("secret_hash", name="uq_api_tokens_secret_hash"),
        UniqueConstraint("prev_secret_hash", name="uq_api_tokens_prev_secret_hash"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    org_id: uuid.UUID = Field(foreign_key="organizations.id", index=True)
    name: str = Field(max_length=100)
    permissions: list[str] = Field(sa_column=Column(ARRAY(String(64)), nullable=False))
    expires_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    # Before this time the token answers 401, like an expired one. NULL: valid since it was created.
    not_before: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    # IP filter as normalized CIDR text (token scopes spec 9.1). Empty in: any IP; not_in always wins.
    # server_default in the model too: the test database comes from create_all.
    ip_in: list[str] = Field(
        default_factory=list, sa_column=Column(ARRAY(String(49)), nullable=False, server_default="{}")
    )
    ip_not_in: list[str] = Field(
        default_factory=list, sa_column=Column(ARRAY(String(49)), nullable=False, server_default="{}")
    )
    status: str = Field(default=ApiTokenStatus.ACTIVE.value, max_length=16)
    secret_hash: str = Field(max_length=64)
    prev_secret_hash: str | None = Field(default=None, max_length=64)
    prev_expires_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    created_by_id: int = Field(foreign_key="users.id")
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC), sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    last_used_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))


class ApiTokenRateWindow(SQLModel, table=True):
    """
    How many units of one quota a token used in one fixed 5-minute window (token scopes spec 5.4 and 10).

    Counted in Postgres because the app runs two uvicorn workers. One upsert per request
    (app.services.api_tokens); windows older than an hour are deleted when a new one starts.
    """

    __tablename__ = "api_token_rate_windows"  # type: ignore[assignment]

    token_id: uuid.UUID = Field(foreign_key="api_tokens.id", primary_key=True)
    # "general", "external" or "verify".
    bucket: str = Field(max_length=16, primary_key=True)
    window_start: datetime = Field(sa_column=Column(DateTime(timezone=True), primary_key=True))
    count: int


class RegistrationRequest(SQLModel, table=True):
    """
    A request from the website to go to the org's next open alter, by
    someone without a Mazmo account. Staff approve or reject it; approving
    links it to a guest (found by phone, or created) and gives them a WEB
    RSVP.

    One row per (meetup, phone): the same person asking twice is one
    request. The composite FKs keep the meetup, the guest and the token in
    the request's org. Phones are kept, also for rejected or expired ones.
    """

    __tablename__ = "registration_requests"  # type: ignore[assignment]
    __table_args__ = (
        UniqueConstraint("meetup_id", "phone", name="uq_registration_requests_meetup_phone"),
        ForeignKeyConstraint(
            ["meetup_id", "org_id"],
            ["meetups.id", "meetups.org_id"],
            name="fk_registration_requests_meetup_org",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["guest_id", "org_id"], ["guests.id", "guests.org_id"], name="fk_registration_requests_guest_org"
        ),
        ForeignKeyConstraint(
            ["created_via_token_id", "org_id"],
            ["api_tokens.id", "api_tokens.org_id"],
            name="fk_registration_requests_token_org",
        ),
        # When an API token, not a user, decided or marked contacted (token scopes spec 5.3).
        ForeignKeyConstraint(
            ["decided_by_token_id", "org_id"],
            ["api_tokens.id", "api_tokens.org_id"],
            name="fk_registration_requests_decided_token_org",
        ),
        ForeignKeyConstraint(
            ["contacted_by_token_id", "org_id"],
            ["api_tokens.id", "api_tokens.org_id"],
            name="fk_registration_requests_contacted_token_org",
        ),
        # A user or a token decided, and marked contacted, never both (migration 0039).
        CheckConstraint(
            "num_nonnulls(decided_by_id, decided_by_token_id) <= 1", name="ck_registration_requests_one_decider"
        ),
        CheckConstraint(
            "num_nonnulls(contacted_by_id, contacted_by_token_id) <= 1",
            name="ck_registration_requests_one_contact_actor",
        ),
        # For the approval signals: earlier requests of the same phone in the org.
        Index("ix_registration_requests_org_phone", "org_id", "phone"),
        # For the push dispatcher: the meetups with requests not yet announced.
        Index("ix_registration_requests_unnotified", "meetup_id", postgresql_where=text("notified_at IS NULL")),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    org_id: uuid.UUID = Field(foreign_key="organizations.id")
    meetup_id: uuid.UUID
    phone: str = Field(max_length=16)
    telegram_username: str = Field(max_length=32)
    alias: str = Field(max_length=64)
    referred_by: str | None = Field(default=None, max_length=200)
    accepted_rules_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    confirmed_adult_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    status: str = Field(default=RegistrationStatus.PENDING.value, max_length=16)
    guest_id: uuid.UUID | None = Field(default=None)
    decided_by_id: int | None = Field(default=None, foreign_key="users.id")
    decided_by_token_id: uuid.UUID | None = Field(default=None)
    decided_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    # The first admin who wrote to the approved person, and when.
    contacted_by_id: int | None = Field(default=None, foreign_key="users.id")
    contacted_by_token_id: uuid.UUID | None = Field(default=None)
    contacted_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC), sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    created_via_token_id: uuid.UUID
    # Set when the new-request push for it was claimed (or skipped as stale); NULL means not yet.
    # A row marked without a push has notified_at == created_at, so only a real push counts as the
    # last notice of its meetup.
    notified_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))


class EventLog(SQLModel, table=True):
    """
    Audit log entry for trackable events, scoped to an organization.

    Every event has an org_id, guest events included (the guest's org).

    guest_id and meetup_id reference guests (id, org_id) and meetups
    (id, org_id) through composite FKs, so an event never names a guest or
    meetup of another org. Those FKs use ON DELETE SET NULL (guest_id) and
    SET NULL (meetup_id): deleting a guest or meetup keeps the event and
    its org_id. SQLAlchemy cannot express that column list, so the FKs are
    created as raw DDL after create_all (see below) and the guest/meetup
    relationships spell out their join.

    actor_token_id is set when an API token, not a user, did the action.
    Its composite FK to api_tokens (id, org_id) keeps an event from naming
    another org's token; tokens are deleted logically, so it needs no
    ON DELETE and is a plain ForeignKeyConstraint.
    """

    __tablename__ = "event_log"  # type: ignore[assignment]
    __table_args__ = (
        ForeignKeyConstraint(
            ["actor_token_id", "org_id"],
            ["api_tokens.id", "api_tokens.org_id"],
            name="fk_event_log_actor_token_org",
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    event_type: str = Field(max_length=32, index=True)
    timestamp: datetime = Field(
        default_factory=lambda: datetime.now(UTC), sa_column=Column(DateTime(timezone=True), index=True, nullable=False)
    )

    org_id: uuid.UUID = Field(foreign_key="organizations.id", index=True)
    actor_id: int | None = Field(default=None, foreign_key="users.id")
    guest_id: uuid.UUID | None = Field(default=None, index=True)
    meetup_id: uuid.UUID | None = Field(default=None, index=True)
    reason: str | None = Field(default=None, max_length=500)
    actor_token_id: uuid.UUID | None = Field(default=None)

    org: Organization = Relationship()
    actor: Optional["User"] = Relationship()
    # viewonly: the composite FK includes org_id, which EventLog.org writes.
    actor_token: Optional["OrgApiToken"] = Relationship(
        sa_relationship_kwargs={
            "primaryjoin": "EventLog.actor_token_id == OrgApiToken.id",
            "foreign_keys": "[EventLog.actor_token_id]",
            "viewonly": True,
        }
    )
    guest: Optional["Guest"] = Relationship(
        sa_relationship_kwargs={"primaryjoin": "EventLog.guest_id == Guest.id", "foreign_keys": "[EventLog.guest_id]"}
    )
    meetup: Optional["Meetup"] = Relationship(
        sa_relationship_kwargs={
            "primaryjoin": "EventLog.meetup_id == Meetup.id",
            "foreign_keys": "[EventLog.meetup_id]",
        }
    )


# Composite FKs of event_log with a per-column ON DELETE SET NULL (PostgreSQL
# 15+), which SQLAlchemy rejects in ForeignKeyConstraint. Hooked to the
# metadata, not the table, so guests and meetups (and their (id, org_id)
# unique constraints) already exist. Production gets them from migration
# 0027. The constraints are dropped before drop_all: the metadata does not
# know event_log depends on guests and meetups, so it may drop those first.
event.listen(
    SQLModel.metadata,
    "after_create",
    DDL(
        "ALTER TABLE event_log "
        "ADD CONSTRAINT fk_event_log_guest_org FOREIGN KEY (guest_id, org_id) "
        "REFERENCES guests (id, org_id) ON DELETE SET NULL (guest_id), "
        "ADD CONSTRAINT fk_event_log_meetup_org FOREIGN KEY (meetup_id, org_id) "
        "REFERENCES meetups (id, org_id) ON DELETE SET NULL (meetup_id)"
    ),
)
event.listen(
    SQLModel.metadata,
    "before_drop",
    DDL(
        "ALTER TABLE IF EXISTS event_log "
        "DROP CONSTRAINT IF EXISTS fk_event_log_guest_org, "
        "DROP CONSTRAINT IF EXISTS fk_event_log_meetup_org"
    ),
)
