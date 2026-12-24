"""
Guest and RSVP-related schemas.

A guest may or may not have a Mazmo account: mazmo_user_id and
mazmo_handle are both nullable. instagram_username is optional
regardless of Mazmo linkage. Guest identity is separate from ban status
- bans are per-org. GuestPublic contains identity only (no is_banned).
GuestWithBanPublic adds org-scoped ban status for endpoints that need it.
"""

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_serializer, field_validator

from app.core.contact import contact_value, redact_phone_in_reason
from app.models.models import GuestAttendanceStatus, GuestType, RsvpSource
from app.schemas.events import EventActorPublic, EventActorTokenPublic


def _strip_leading_at(value: str | None) -> str | None:
    """Normalizes an Instagram handle so '@user' and 'user' store the same way."""
    if value is None:
        return None
    return value.removeprefix("@")


class GuestMazmoProfilePublic(BaseModel):
    """
    Snapshot of extended Mazmo profile data for a linked, synced guest.

    mazmo_suspended/mazmo_banned are Mazmo's own account-level flags -
    unrelated to this app's own ban system (OrganizationBan / the
    is_banned field on GuestWithBanPublic). Prefixed even here to avoid
    that confusion once this is flattened into JSON. mazmo_deleted means
    the account no longer exists on Mazmo (its mazmo.net link 404s).

    The profile is shared by every org with a guest on this account, so
    the last-sync time is left out: it would tell one org when another synced.
    """

    model_config = ConfigDict(from_attributes=True)

    avatar_url: str | None
    age: int | None
    gender: str | None
    pronoun: str | None
    mazmo_suspended: bool
    mazmo_banned: bool
    mazmo_deleted: bool


class GuestPublic(BaseModel):
    """
    A guest's identity (cached locally, may or may not have a Mazmo account).

    Identity-only - no RSVP or ban state. Bans are per-org and are
    included only in org-scoped endpoints via GuestWithBanPublic.

    mazmo_profile is None both for guests never linked to Mazmo, and for
    linked guests that haven't appeared in a sync or link-mazmo call yet
    - two different situations, same null result here.

    phone is E.164, or None when staff never set one. telegram_username is
    lowercase without @, or None.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    mazmo_user_id: int | None
    mazmo_handle: str | None
    displayname: str
    instagram_username: str | None
    phone: str | None
    telegram_username: str | None
    mazmo_profile: GuestMazmoProfilePublic | None = None

    @field_serializer("phone", "instagram_username", "telegram_username")
    def _contact(self, value: str | None) -> str | None:
        return contact_value(value)


class GuestWithBanPublic(GuestPublic):
    """
    Guest identity with org-scoped ban status.

    Used in meetup guest lists and org-specific guest endpoints where
    the frontend needs to know if this guest is banned in the current org.
    """

    is_banned: bool = False


class GuestListResponse(BaseModel):
    """
    Response for listing the guests of one organization.

    Returns identity-only data. For RSVP state at a specific meetup,
    use the /organizations/{org_id}/meetups/{id}/guests endpoint instead.
    """

    total: int
    guests: list[GuestPublic]


class RsvpPublic(BaseModel):
    """
    Event-specific RSVP state for a guest at a meetup.

    arrival_time and arrival_order are set by a database trigger when
    has_arrived flips to True during check-in. guest_type defaults to
    NORMAL and is only ever changed via PATCH .../guests/{id}/type.
    source says where the RSVP came from; is_walkin is derived from it
    (source == WALKIN) and kept for clients that predate source.
    """

    model_config = ConfigDict(from_attributes=True)

    rsvp_time: datetime
    cancelled_rsvp: bool
    has_arrived: bool
    arrival_time: datetime | None = None
    arrival_order: int | None = None
    source: RsvpSource
    has_paid: bool = False
    paid_at: datetime | None = None
    guest_type: str = "NORMAL"

    @computed_field
    @property
    def is_walkin(self) -> bool:
        """True for an RSVP added by staff at the door (source WALKIN)."""
        return self.source == RsvpSource.WALKIN


class GuestTypeUpdateRequest(BaseModel):
    """Request body for changing a guest's category at a specific meetup."""

    guest_type: GuestType


class MeetupGuestPublic(BaseModel):
    """
    Combined view of a guest at a specific meetup.

    guest includes ban status for this org (is_banned) so the frontend
    can render warnings at the door.
    """

    guest: GuestWithBanPublic
    rsvp: RsvpPublic
    prior_visits: int = Field(
        ge=0,
        description=(
            "Finalized meetups of the org, started before this one, that the guest attended as an "
            "audience guest (NORMAL or INVITED). 0 means this is their first time: the same rule as "
            "the stats FIRST_TIME visit history."
        ),
    )


class MeetupGuestListResponse(BaseModel):
    """Response for listing guests at a specific meetup."""

    total: int
    guests: list[MeetupGuestPublic]


class CheckedInByPublic(BaseModel):
    """Minimal staff representation for check-in attribution."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str


class CheckInResponse(BaseModel):
    """Response after successfully checking in a guest. One of checked_in_by and checked_in_by_token is set."""

    guest: GuestPublic
    arrival_order: int
    arrival_time: datetime
    checked_in_by: CheckedInByPublic | None
    checked_in_by_token: EventActorTokenPublic | None


class PaymentResponse(BaseModel):
    """Response after successfully marking a guest's entrance as paid. One of paid_by and paid_by_token is set."""

    guest: GuestPublic
    paid_at: datetime
    paid_by: CheckedInByPublic | None
    paid_by_token: EventActorTokenPublic | None


# -- Guest creation and editing -------------------------------------------------


class CreateGuestRequest(BaseModel):
    """Request body for creating a guest by Mazmo username (POST /organizations/{org_id}/guests/mazmo)."""

    username: str = Field(
        min_length=1,
        max_length=255,
        description="Mazmo username to look up (e.g. 'cindydark')",
    )
    instagram_username: str | None = Field(default=None, max_length=64)

    _normalize_instagram = field_validator("instagram_username")(_strip_leading_at)


class CreateManualGuestRequest(BaseModel):
    """Request body for creating a guest without a Mazmo account (POST /organizations/{org_id}/guests/manual)."""

    displayname: str = Field(min_length=1, max_length=255)
    instagram_username: str | None = Field(default=None, max_length=64)

    _normalize_instagram = field_validator("instagram_username")(_strip_leading_at)


class LinkMazmoRequest(BaseModel):
    """Request body for linking an existing guest to a Mazmo account."""

    username: str = Field(min_length=1, max_length=255, description="Mazmo username to link")


class MergeGuestsRequest(BaseModel):
    """Request body for merging a guest of the org (absorb_id) into the one in the path."""

    absorb_id: uuid.UUID = Field(description="Guest of the same org to merge in and delete")


class UpdateGuestRequest(BaseModel):
    """
    Request body for editing a guest's displayname, Instagram handle, phone and/or Telegram handle.

    Every field is optional (partial update). Whether an omitted key
    means "don't touch" or an explicit null means "clear it" is
    resolved by the router via payload.model_fields_set, not by this
    schema - see update_guest() in app/routers/guests.py.

    phone and telegram_username are taken in any format the person wrote
    them in; the router normalizes them (app.services.phone,
    app.services.telegram).
    """

    displayname: str | None = Field(default=None, min_length=1, max_length=255)
    instagram_username: str | None = Field(default=None, max_length=64)
    phone: str | None = Field(default=None, max_length=32)
    # Room for a pasted t.me link: normalize_telegram decides, with its own 422.
    telegram_username: str | None = Field(default=None, max_length=256)

    _normalize_instagram = field_validator("instagram_username")(_strip_leading_at)


# -- Ban-related schemas ---------------------------------------------------------


class BanGuestRequest(BaseModel):
    """Request body for banning a guest within an organization."""

    reason: str = Field(min_length=5, max_length=500)


class BannedGuestPublic(BaseModel):
    """
    Guest info with ban details, sourced from organization_bans.

    Used in the org-scoped banned guests list endpoint. mazmo_profile
    follows the same rules as GuestPublic.mazmo_profile.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    mazmo_user_id: int | None
    mazmo_handle: str | None
    displayname: str
    instagram_username: str | None
    mazmo_profile: GuestMazmoProfilePublic | None = None
    banned_at: datetime
    banned_reason: str
    banned_by_id: int | None
    # None when the ban predates attribution, the admin's row is gone, or an API token banned.
    banned_by: CheckedInByPublic | None
    # The API token that banned, when no user did.
    banned_by_token: EventActorTokenPublic | None

    # The admin's free text: a phone typed there is contact data too.
    @field_serializer("banned_reason")
    def _ban_reason(self, value: str) -> str:
        # Never None for a str; "or" only narrows the type, so the contract stays a string.
        return redact_phone_in_reason(value) or ""

    @field_serializer("instagram_username")
    def _contact(self, value: str | None) -> str | None:
        return contact_value(value)


class BannedGuestListResponse(BaseModel):
    """Response for listing all banned guests in an organization."""

    total: int
    guests: list[BannedGuestPublic]


# -- Displayname history ---------------------------------------------------------


class GuestDisplaynameHistoryPublic(BaseModel):
    """
    One entry in a guest's displayname history.

    A full timeline (one row per value the displayname ever had,
    including the first), not before/after pairs. actor and actor_token
    are None for SYNC and BACKFILL entries - no human triggered them;
    actor_token names the API token that made the change, when no user did.
    """

    model_config = ConfigDict(from_attributes=True)

    displayname: str
    source: str
    recorded_at: datetime
    actor: EventActorPublic | None = None
    actor_token: EventActorTokenPublic | None


class GuestDisplaynameHistoryListResponse(BaseModel):
    """
    Full displayname history for a guest, newest first.

    Not paginated: a displayname changes rarely over a guest's lifetime,
    so the complete list is always returned.
    """

    total: int
    history: list[GuestDisplaynameHistoryPublic]


# -- Meetup attendance -------------------------------------------------------------


class GuestMeetupAttendancePublic(BaseModel):
    """
    One meetup of the org that a guest signed up for or walked into, with
    its attendance outcome (see app.services.attendance).

    rsvp_time for a WALKIN is when staff added them at the door, not a
    sign-up. Every field is always present so generated clients get them
    as required.
    """

    model_config = ConfigDict(from_attributes=True)

    meetup_id: uuid.UUID
    name: str
    date: datetime
    status: GuestAttendanceStatus
    rsvp_time: datetime
    arrival_time: datetime | None
    guest_type: GuestType


class GuestAttendanceSummary(BaseModel):
    """
    Counts of a guest's meetups in one org by status.

    attended includes walk-ins; walkin is the subset of attended who came
    without signing up. attended + no_show + cancelled + upcoming == total.
    """

    model_config = ConfigDict(from_attributes=True)

    attended: int
    walkin: int
    no_show: int
    cancelled: int
    upcoming: int


class GuestMeetupAttendanceListResponse(BaseModel):
    """
    Every meetup of one org a guest has an RSVP row for, newest first.

    Not paginated: a guest attends at most a few dozen meetups of one org.
    """

    total: int
    summary: GuestAttendanceSummary
    meetups: list[GuestMeetupAttendancePublic]
