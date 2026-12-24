"""
Meetups router - org-scoped meetup management.

POST  /organizations/{org_id}/meetups/                           -> create meetup (org member)
GET   /organizations/{org_id}/meetups/                           -> list meetups (org member)
GET   /organizations/{org_id}/meetups/{meetup_id}                -> get meetup (org member)
POST  /organizations/{org_id}/meetups/{meetup_id}/sync           -> sync from Mazmo (org member)
GET   /organizations/{org_id}/meetups/{meetup_id}/guests         -> list RSVP guests (org member)
POST  /organizations/{org_id}/meetups/{meetup_id}/guests/{id}/add-walkin  -> add walk-in (org member)
POST  /organizations/{org_id}/meetups/{meetup_id}/guests/{id}/checkin     -> check in (org member)
PATCH /organizations/{org_id}/meetups/{meetup_id}/guests/{id}/undo-checkin -> undo check-in (org member)
PATCH /organizations/{org_id}/meetups/{meetup_id}/guests/{id}/type        -> change guest type (org admin)
GET   /organizations/{org_id}/meetups/{meetup_id}/stats                  -> meetup stats (org member)
PATCH /organizations/{org_id}/meetups/{meetup_id}/guests/{id}/payment      -> mark paid (org admin)
PATCH /organizations/{org_id}/meetups/{meetup_id}/guests/{id}/payment/undo -> undo payment mark (org admin)
PATCH /organizations/{org_id}/meetups/{meetup_id}/enable-payment  -> mark event as paid (org admin)
PATCH /organizations/{org_id}/meetups/{meetup_id}/disable-payment -> mark event as free (org admin)
PATCH /organizations/{org_id}/meetups/{meetup_id}/location       -> set or clear the venue (org admin)
GET   /organizations/{org_id}/meetups/{meetup_id}/weather        -> weather of the meetup (org member)
POST  /organizations/{org_id}/meetups/{meetup_id}/weather/refresh -> fetch the weather again (org admin)
PATCH /organizations/{org_id}/meetups/{meetup_id}/finalize       -> finalize (org admin)
PATCH /organizations/{org_id}/meetups/{meetup_id}/unfinalize     -> unfinalize (org admin)

Every route also takes an API token with the permission of its constant below (token scopes
spec 6.5). A token's check-in and payment are recorded in checked_in_by_token_id and
paid_by_token_id, and its events in actor_token_id: each pair names a user or a token.
"""

import time
import uuid
from collections import Counter
from datetime import UTC, datetime
from typing import Annotated

import httpx
import structlog
from fastapi import APIRouter, Body, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload
from sqlmodel import Session, col, delete, select

from app.core.config import Settings, get_settings
from app.core.contact import contact_scope
from app.core.database import SessionFactory, get_session, get_session_factory
from app.core.db_errors import violated_constraint
from app.core.deps import OrgActor, require_org_access
from app.core.permissions import OrgPermission
from app.core.token_permissions import ApiTokenPermission
from app.models.models import (
    EventLog,
    EventType,
    Guest,
    GuestType,
    Meetup,
    MeetupRsvp,
    MeetupWeather,
    OrganizationBan,
    RsvpSource,
)
from app.openapi_examples.api_tokens_examples import with_token_errors
from app.openapi_examples.meetups_examples import (
    ADD_WALKIN_RESPONSES,
    CHECKIN_RESPONSES,
    CREATE_MEETUP_REQUEST_EXAMPLES,
    CREATE_MEETUP_RESPONSES,
    DISABLE_PAYMENT_RESPONSES,
    ENABLE_PAYMENT_RESPONSES,
    FINALIZE_MEETUP_RESPONSES,
    GET_MEETUP_RESPONSES,
    LIST_MEETUP_GUESTS_RESPONSES,
    LIST_MEETUPS_RESPONSES,
    MARK_PAYMENT_RESPONSES,
    MEETUP_STATS_RESPONSES,
    READ_WEATHER_RESPONSES,
    REFRESH_WEATHER_RESPONSES,
    SYNC_MEETUP_RESPONSES,
    UNDO_CHECKIN_REQUEST_EXAMPLES,
    UNDO_CHECKIN_RESPONSES,
    UNDO_PAYMENT_REQUEST_EXAMPLES,
    UNDO_PAYMENT_RESPONSES,
    UNFINALIZE_MEETUP_RESPONSES,
    UPDATE_GUEST_TYPE_REQUEST_EXAMPLES,
    UPDATE_GUEST_TYPE_RESPONSES,
    UPDATE_LOCATION_REQUEST_EXAMPLES,
    UPDATE_LOCATION_RESPONSES,
)
from app.routers.guest_access import get_guest_in_org_or_404
from app.schemas import (
    AttendanceStats,
    CancellationStats,
    CheckedInByPublic,
    CheckInResponse,
    EventActorTokenPublic,
    GuestMazmoProfilePublic,
    GuestPublic,
    GuestTypeStats,
    GuestTypeUpdateRequest,
    GuestWithBanPublic,
    MeetupCreate,
    MeetupGuestListResponse,
    MeetupGuestPublic,
    MeetupListResponse,
    MeetupLocationUpdate,
    MeetupPublic,
    MeetupStatsPublic,
    MeetupWeatherPublic,
    MeetupWeatherStatusPublic,
    PaymentResponse,
    PaymentStats,
    RsvpPublic,
    SyncResponse,
)
from app.services.mazmo import MazmoAPIError, MazmoClient, MazmoNetworkError
from app.services.payment import PaymentStanding, payment_standing
from app.services.registrations import expire_pending_requests, pending_requests_counts
from app.services.sync import sync_guests
from app.services.visits import prior_visits_by_guest
from app.services.weather import (
    WEATHER_NO_DATA_DETAIL,
    WEATHER_REFRESH_NO_LOCATION_DETAIL,
    WEATHER_TIMEOUT_DETAIL,
    WEATHER_UNAVAILABLE_DETAIL,
    MissingLocationError,
    NoWeatherDataError,
    OpenMeteoClient,
    WeatherTimeoutError,
    WeatherUnavailableError,
    fetch_and_store_weather,
    is_weather_ready,
    weather_ready_at,
    weather_status,
    weather_too_early_detail,
)

RSVP_PKEY_CONSTRAINT = "meetup_rsvps_pkey"

log = structlog.get_logger(__name__)
router = APIRouter(tags=["meetups"], dependencies=[Depends(contact_scope)])

# Who may call each route (token scopes spec 6.5): the user's permission (None: any member), the
# API token's, and the weight in the token's external quota of the routes that call Mazmo or weather.
OP, TP = OrgPermission, ApiTokenPermission
MEETUPS_CREATE = require_org_access(OP.MEETUPS_IMPORT, TP.MEETUPS_EDIT, external=1)
MEETUPS_READ = require_org_access(None, TP.MEETUPS_READ)
SYNC_EDIT = require_org_access(OP.MEETUPS_IMPORT, TP.SYNC_EDIT, external=5)
RSVPS_READ = require_org_access(None, TP.RSVPS_READ)
DOOR_EDIT = require_org_access(OP.DOOR_CHECKIN, TP.RSVPS_EDIT)
GUEST_TYPE_EDIT = require_org_access(OP.DOOR_GUEST_TYPE, TP.PAYMENTS_EDIT)
PAYMENTS_EDIT = require_org_access(OP.PAYMENTS_MANAGE, TP.PAYMENTS_EDIT)
MEETUPS_EDIT = require_org_access(OP.MEETUPS_MANAGE, TP.MEETUPS_EDIT)
LOCATION_EDIT = require_org_access(OP.MEETUPS_MANAGE, TP.MEETUPS_EDIT, external=1)
WEATHER_READ = require_org_access(None, TP.WEATHER_READ)
WEATHER_EDIT = require_org_access(OP.MEETUPS_MANAGE, TP.WEATHER_EDIT, external=1)


# -- Helpers ------------------------------------------------------------------


def _get_meetup_or_404_in_org(
    session: Session, meetup_id: uuid.UUID, org_id: uuid.UUID, *, for_update: bool = False
) -> Meetup:
    """Fetch a meetup by ID, verify it belongs to org_id, or raise 404. for_update locks the row (FOR UPDATE)."""
    if for_update:
        meetup = session.exec(
            select(Meetup)
            .where(Meetup.id == meetup_id, Meetup.org_id == org_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).first()
    else:
        meetup = session.get(Meetup, meetup_id)
    if not meetup or meetup.org_id != org_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"Meetup with id={meetup_id} does not exist in this organization. "
                f"List this org's meetups via GET /organizations/{org_id}/meetups/."
            ),
        )
    return meetup


def _meetup_public(session: Session, meetup: Meetup, *, pending_requests_count: int | None = None) -> MeetupPublic:
    """A meetup as every meetup route returns it, with its pending registration requests counted."""
    if pending_requests_count is None:
        pending_requests_count = pending_requests_counts(session, [meetup.id])[meetup.id]
    fields = {name: getattr(meetup, name) for name in MeetupPublic.model_fields if name != "pending_requests_count"}
    return MeetupPublic(**fields, pending_requests_count=pending_requests_count)


def _raise_if_finalized(meetup: Meetup) -> None:
    """Raise 409 if the meetup has been finalized."""
    if meetup.is_finalized:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot perform this action: meetup '{meetup.name}' "
                f"{_describe_finalization(meetup)}. "
                "Finalized meetups no longer accept check-ins, walk-ins, syncs, payments, "
                "guest type changes, or payment requirement changes. "
                f"An org admin can reopen it via "
                f"PATCH /organizations/{meetup.org_id}/meetups/{meetup.id}/unfinalize."
            ),
        )


def _describe_finalization(meetup: Meetup) -> str:
    """
    Describe when a meetup was finalized, for error messages.

    finalized_at can be NULL on a finalized meetup when the row was set
    up outside the finalize endpoint (seed data, manual SQL), so this
    never renders a literal "None".
    """
    if meetup.finalized_at is None:
        return "has been finalized"
    return f"was finalized on {meetup.finalized_at}"


def _refetch_guest_or_500(session: Session, guest_id: uuid.UUID, *, action: str) -> Guest:
    """Fetch a guest right after a commit succeeded, or raise 500 (should never happen)."""
    guest = session.get(Guest, guest_id)
    if not guest:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=(
                f"Internal error: {action} succeeded but guest record "
                f"(id={guest_id}) could not be fetched. "
                f"This should never happen - please report this bug. "
                f"The {action} WAS recorded in the database."
            ),
        )
    return guest


def _user_public(actor: OrgActor) -> CheckedInByPublic | None:
    """The user who acted, for checked_in_by and paid_by; None when an API token did."""
    return CheckedInByPublic.model_validate(actor.user) if actor.user is not None else None


def _token_public(actor: OrgActor) -> EventActorTokenPublic | None:
    """The API token that acted, for checked_in_by_token and paid_by_token; None when a user did."""
    return EventActorTokenPublic(id=actor.token.token_id, name=actor.token.name) if actor.token is not None else None


def _meetup_guest_public(rsvp: MeetupRsvp, guest: Guest, *, is_banned: bool, prior_visits: int) -> MeetupGuestPublic:
    """One guest at a meetup as every guest endpoint returns it."""
    return MeetupGuestPublic(
        guest=GuestWithBanPublic(
            id=guest.id,
            mazmo_user_id=guest.mazmo_user_id,
            mazmo_handle=guest.mazmo_handle,
            displayname=guest.displayname,
            instagram_username=guest.instagram_username,
            phone=guest.phone,
            telegram_username=guest.telegram_username,
            is_banned=is_banned,
            mazmo_profile=GuestMazmoProfilePublic.model_validate(guest.mazmo_profile) if guest.mazmo_profile else None,
        ),
        rsvp=RsvpPublic.model_validate(rsvp),
        prior_visits=prior_visits,
    )


# -- Create meetup ------------------------------------------------------------


@router.post(
    "/organizations/{org_id}/meetups/",
    response_model=MeetupPublic,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new meetup",
    responses=with_token_errors(CREATE_MEETUP_RESPONSES, MEETUPS_CREATE, "Create a new meetup"),
)
async def create_meetup(
    org_id: uuid.UUID,
    payload: Annotated[MeetupCreate, Body(openapi_examples=CREATE_MEETUP_REQUEST_EXAMPLES)],
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(MEETUPS_CREATE),
    settings: Settings = Depends(get_settings),
) -> MeetupPublic:
    """
    Create a new meetup linked to a Mazmo event thread.

    The Mazmo URL is validated and the event date is fetched from Mazmo.
    Returns 422 if URL format is invalid, 502 if Mazmo returns an error,
    504 if Mazmo is unreachable.
    """
    mazmo_url = str(payload.mazmo_meetup_url)

    existing = session.exec(select(Meetup).where(Meetup.mazmo_meetup_url == mazmo_url)).first()
    if existing and existing.org_id != org_id:
        # Mazmo URLs are unique across orgs: never name a meetup of another org.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Cannot create meetup: this Mazmo event is already tracked by another organization. "
                "Each Mazmo event can only be tracked once. Check the URL, or ask a site admin."
            ),
        )
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot create meetup: a meetup with this Mazmo URL already exists. "
                f"Existing meetup: id={existing.id}, name='{existing.name}', date={existing.date}. "
                f"Each Mazmo event can only be tracked once."
            ),
        )

    try:
        async with MazmoClient(settings) as client:
            event = await client.fetch_event_details(mazmo_url)
    except MazmoNetworkError as exc:
        log.error("Mazmo network error", error=str(exc), mazmo_url=mazmo_url)
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail=(
                f"Cannot create meetup: failed to connect to Mazmo API. "
                f"This is likely a temporary network issue. Error: {exc}. "
                f"Try again in a few moments, or check if Mazmo is experiencing an outage."
            ),
        ) from exc
    except MazmoAPIError as exc:
        log.error("Mazmo API error", error=str(exc), mazmo_url=mazmo_url)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=(
                f"Cannot create meetup: Mazmo API returned an error. "
                f"Frontend URL: {mazmo_url}. {exc}. "
                f"This could mean the Mazmo URL is invalid or the event doesn't exist. "
                f"Verify the URL is correct and points to a valid Mazmo event page."
            ),
        ) from exc

    meetup = Meetup(
        org_id=org_id,
        name=payload.name,
        mazmo_meetup_url=mazmo_url,
        date=event.date,
        cover_url=event.cover_url,
        excerpt=event.excerpt,
        requires_payment=payload.requires_payment,
    )
    session.add(meetup)
    session.commit()
    session.refresh(meetup)

    log.info(
        "Meetup created",
        **actor.log_fields("staff"),
        meetup_id=str(meetup.id),
        meetup_name=meetup.name,
        org_id=str(org_id),
        requires_payment=meetup.requires_payment,
    )

    return _meetup_public(session, meetup)


# -- List meetups -------------------------------------------------------------


@router.get(
    "/organizations/{org_id}/meetups/",
    response_model=MeetupListResponse,
    summary="List all meetups in this organization",
    responses=with_token_errors(LIST_MEETUPS_RESPONSES, MEETUPS_READ, "List all meetups in this organization"),
)
async def list_meetups(
    org_id: uuid.UUID,
    session: Session = Depends(get_session),
    _actor: OrgActor = Depends(MEETUPS_READ),
) -> MeetupListResponse:
    """List all meetups for this org ordered by date descending."""
    meetups = session.exec(
        select(Meetup).where(Meetup.org_id == org_id).order_by(Meetup.date.desc())  # type: ignore[attr-defined]
    ).all()
    pending = pending_requests_counts(session, [m.id for m in meetups])
    return MeetupListResponse(
        total=len(meetups),
        meetups=[_meetup_public(session, m, pending_requests_count=pending[m.id]) for m in meetups],
    )


# -- Get single meetup --------------------------------------------------------


@router.get(
    "/organizations/{org_id}/meetups/{meetup_id}",
    response_model=MeetupPublic,
    summary="Get a single meetup",
    responses=with_token_errors(GET_MEETUP_RESPONSES, MEETUPS_READ, "Get a single meetup"),
)
async def get_meetup(
    org_id: uuid.UUID,
    meetup_id: uuid.UUID,
    session: Session = Depends(get_session),
    _actor: OrgActor = Depends(MEETUPS_READ),
) -> MeetupPublic:
    """Get a single meetup by ID."""
    return _meetup_public(session, _get_meetup_or_404_in_org(session, meetup_id, org_id))


# -- Sync guests --------------------------------------------------------------


@router.post(
    "/organizations/{org_id}/meetups/{meetup_id}/sync",
    response_model=SyncResponse,
    summary="Sync guest list from Mazmo for this meetup",
    responses=with_token_errors(SYNC_MEETUP_RESPONSES, SYNC_EDIT, "Sync guest list from Mazmo for this meetup"),
)
async def sync_meetup_guests(
    org_id: uuid.UUID,
    meetup_id: uuid.UUID,
    session: Session = Depends(get_session),
    _actor: OrgActor = Depends(SYNC_EDIT),
    settings: Settings = Depends(get_settings),
) -> SyncResponse:
    """
    Fetches the latest RSVP list from Mazmo and upserts it into the local DB.

    Safe to call at any time:
      - New guests are inserted.
      - Existing RSVPs have their rsvp_time updated.
      - `has_arrived`, `arrival_time`, and `arrival_order` are NEVER modified.
    """
    meetup = _get_meetup_or_404_in_org(session, meetup_id, org_id)
    _raise_if_finalized(meetup)

    try:
        return await sync_guests(session, settings, meetup)
    except httpx.HTTPStatusError as exc:
        log.error(
            "Mazmo HTTP error during sync",
            status_code=exc.response.status_code,
            meetup_id=str(meetup_id),
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=(
                f"Sync failed: Mazmo API returned HTTP error {exc.response.status_code}. "
                f"The event may have been deleted on Mazmo, or their API is having issues. "
                f"Check if the meetup URL is still valid on Mazmo's website."
            ),
        ) from exc
    except httpx.RequestError as exc:
        log.error(
            "Mazmo network error during sync",
            error=str(exc),
            meetup_id=str(meetup_id),
        )
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail=(
                f"Sync failed: could not connect to Mazmo API. Error: {exc}. "
                f"This is likely a temporary network issue. Try again in a few moments."
            ),
        ) from exc
    except ValueError as exc:
        log.error(
            "Mazmo response parse error",
            error=str(exc),
            meetup_id=str(meetup_id),
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=(
                f"Sync failed: Mazmo returned data in an unexpected format. Error: {exc}. "
                f"This could indicate Mazmo changed their API. Please report this issue."
            ),
        ) from exc


# -- List guests for meetup ---------------------------------------------------


@router.get(
    "/organizations/{org_id}/meetups/{meetup_id}/guests",
    response_model=MeetupGuestListResponse,
    summary="List guests RSVPed to this meetup",
    responses=with_token_errors(LIST_MEETUP_GUESTS_RESPONSES, RSVPS_READ, "List guests RSVPed to this meetup"),
)
async def list_meetup_guests(
    org_id: uuid.UUID,
    meetup_id: uuid.UUID,
    session: Session = Depends(get_session),
    _actor: OrgActor = Depends(RSVPS_READ),
) -> MeetupGuestListResponse:
    """List all guests who have RSVPed to this meetup with their RSVP state and org ban status."""
    meetup = _get_meetup_or_404_in_org(session, meetup_id, org_id)

    rsvps = session.exec(
        select(MeetupRsvp)
        .where(MeetupRsvp.meetup_id == meetup_id)
        .options(selectinload(MeetupRsvp.guest).selectinload(Guest.mazmo_profile))  # type: ignore[arg-type]
        .order_by(MeetupRsvp.rsvp_time)  # type: ignore[attr-defined]
    ).all()

    # Batch-load bans to avoid N+1 queries
    guest_ids = [rsvp.guest_id for rsvp in rsvps]
    banned_ids: set[uuid.UUID] = set()
    if guest_ids:
        bans = session.exec(
            select(OrganizationBan)
            .where(OrganizationBan.org_id == org_id)
            .where(OrganizationBan.guest_id.in_(guest_ids))  # type: ignore[union-attr]
        ).all()
        banned_ids = {ban.guest_id for ban in bans}

    prior_visits = prior_visits_by_guest(session, meetup, guest_ids)

    guests = [
        _meetup_guest_public(
            rsvp,
            rsvp.guest,
            is_banned=rsvp.guest_id in banned_ids,
            prior_visits=prior_visits[rsvp.guest_id],
        )
        for rsvp in rsvps
    ]

    return MeetupGuestListResponse(total=len(guests), guests=guests)


# -- Meetup stats ---------------------------------------------------------


@router.get(
    "/organizations/{org_id}/meetups/{meetup_id}/stats",
    response_model=MeetupStatsPublic,
    summary="Get grouped attendance/payment/guest-type statistics for this meetup",
    responses=with_token_errors(
        MEETUP_STATS_RESPONSES, MEETUPS_READ, "Get grouped attendance/payment/guest-type statistics for this meetup"
    ),
)
async def get_meetup_stats(
    org_id: uuid.UUID,
    meetup_id: uuid.UUID,
    session: Session = Depends(get_session),
    _actor: OrgActor = Depends(MEETUPS_READ),
) -> MeetupStatsPublic:
    """
    Return grouped attendance, cancellation, guest-type, and payment stats
    for this meetup.

    All counts except cancellations.* exclude cancelled RSVPs.
    payment.paid_count and payment.unpaid_count are scoped to
    guest_type=NORMAL only, so guest_types.normal_count always equals
    payment.paid_count + payment.unpaid_count, and attendance.total_rsvps
    always equals the sum of all four guest_types.* counts and also the
    sum of all three payment.* counts.
    """
    _get_meetup_or_404_in_org(session, meetup_id, org_id)

    rows = session.exec(
        select(  # type: ignore[call-overload]  # sqlmodel's select() overloads stop at 4 typed columns
            MeetupRsvp.cancelled_rsvp,
            MeetupRsvp.has_arrived,
            MeetupRsvp.source,
            MeetupRsvp.guest_type,
            MeetupRsvp.has_paid,
        ).where(MeetupRsvp.meetup_id == meetup_id)
    ).all()

    total_rsvps = 0
    arrived_count = 0
    not_arrived_count = 0
    walkin_count = 0
    cancelled_count = 0
    cancelled_but_paid_count = 0
    guest_types: Counter[str] = Counter()
    payments: Counter[PaymentStanding] = Counter()

    for cancelled_rsvp, has_arrived, source, guest_type, has_paid in rows:
        if cancelled_rsvp:
            cancelled_count += 1
            if has_paid:
                cancelled_but_paid_count += 1
            continue

        total_rsvps += 1
        if has_arrived:
            arrived_count += 1
        else:
            not_arrived_count += 1
        if source == RsvpSource.WALKIN:
            walkin_count += 1

        guest_types[guest_type] += 1
        payments[payment_standing(guest_type, has_paid)] += 1

    return MeetupStatsPublic(
        attendance=AttendanceStats(
            total_rsvps=total_rsvps,
            arrived_count=arrived_count,
            not_arrived_count=not_arrived_count,
            walkin_count=walkin_count,
        ),
        cancellations=CancellationStats(
            cancelled_count=cancelled_count,
            cancelled_but_paid_count=cancelled_but_paid_count,
        ),
        guest_types=GuestTypeStats(
            normal_count=guest_types[GuestType.NORMAL],
            invited_count=guest_types[GuestType.INVITED],
            vendor_count=guest_types[GuestType.VENDOR],
            staff_count=guest_types[GuestType.STAFF],
        ),
        payment=PaymentStats(
            paid_count=payments[PaymentStanding.PAID],
            unpaid_count=payments[PaymentStanding.PENDING],
            exempt_from_payment_count=payments[PaymentStanding.EXEMPT],
        ),
    )


# -- Add walk-in guest --------------------------------------------------------


@router.post(
    "/organizations/{org_id}/meetups/{meetup_id}/guests/{guest_id}/add-walkin",
    response_model=MeetupGuestPublic,
    status_code=status.HTTP_201_CREATED,
    summary="Add a walk-in guest to this meetup",
    responses=with_token_errors(ADD_WALKIN_RESPONSES, DOOR_EDIT, "Add a walk-in guest to this meetup"),
)
async def add_walkin_guest(
    org_id: uuid.UUID,
    meetup_id: uuid.UUID,
    guest_id: uuid.UUID,
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(DOOR_EDIT),
) -> MeetupGuestPublic:
    """
    Manually add a guest who has a Mazmo profile but didn't RSVP to this event.

    Creates a MeetupRsvp row with the current time as rsvp_time.
    The guest must already belong to this organization (fetched via a sync of
    one of its meetups, or registered via POST /organizations/{org_id}/guests/mazmo
    or /organizations/{org_id}/guests/manual).

    Returns 404 if the guest isn't in this organization.
    Returns 409 if the guest already has an RSVP for this meetup.
    Returns 409 if the meetup is finalized.
    """
    meetup = _get_meetup_or_404_in_org(session, meetup_id, org_id)
    _raise_if_finalized(meetup)

    guest = get_guest_in_org_or_404(session, org_id, guest_id)

    existing = session.exec(
        select(MeetupRsvp).where(MeetupRsvp.meetup_id == meetup_id).where(MeetupRsvp.guest_id == guest_id)
    ).first()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot add walk-in: guest '{guest.displayname}' (id={guest_id}) "
                f"already has an RSVP for this meetup. "
                f"They may have RSVPed on Mazmo or been added as a walk-in previously."
            ),
        )

    rsvp = MeetupRsvp(
        org_id=org_id,
        meetup_id=meetup_id,
        guest_id=guest_id,
        rsvp_time=datetime.now(UTC),
        cancelled_rsvp=False,
        source=RsvpSource.WALKIN,
    )

    event = EventLog(
        event_type=EventType.WALKIN,
        **actor.actor_ref().event_fields(),
        guest_id=guest_id,
        meetup_id=meetup_id,
        org_id=org_id,
    )

    session.add(rsvp)
    session.add(event)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        # Only the primary key means "already has an RSVP". Anything else, such
        # as fk_meetup_rsvps_guest_org, is a bug and must not read as a duplicate.
        if violated_constraint(exc) != RSVP_PKEY_CONSTRAINT:
            raise
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot add walk-in: guest '{guest.displayname}' (id={guest_id}) "
                f"already has an RSVP for this meetup (concurrent request)."
            ),
        ) from None
    session.refresh(rsvp)

    log.info(
        "Walk-in guest added",
        **actor.log_fields("staff"),
        guest=guest.displayname,
        guest_id=str(guest_id),
        meetup_id=str(meetup_id),
        org_id=str(org_id),
    )

    ban = session.exec(
        select(OrganizationBan).where(OrganizationBan.org_id == org_id).where(OrganizationBan.guest_id == guest_id)
    ).first()

    return _meetup_guest_public(
        rsvp,
        guest,
        is_banned=ban is not None,
        prior_visits=prior_visits_by_guest(session, meetup, [guest_id])[guest_id],
    )


# -- Check in a guest ---------------------------------------------------------


@router.post(
    "/organizations/{org_id}/meetups/{meetup_id}/guests/{guest_id}/checkin",
    response_model=CheckInResponse,
    summary="Check in a guest at this meetup",
    responses=with_token_errors(CHECKIN_RESPONSES, DOOR_EDIT, "Check in a guest at this meetup"),
)
async def checkin_guest(
    org_id: uuid.UUID,
    meetup_id: uuid.UUID,
    guest_id: uuid.UUID,
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(DOOR_EDIT),
) -> CheckInResponse:
    """
    Mark a guest as arrived at this meetup.

    The arrival_order and arrival_time are set automatically by a database trigger.
    The staff member performing the check-in is recorded for audit purposes.
    Returns 404 if guest not RSVPed, 409 if already checked in or meetup finalized.
    """
    meetup = _get_meetup_or_404_in_org(session, meetup_id, org_id)
    _raise_if_finalized(meetup)

    # SELECT FOR UPDATE locks the row for the duration of this transaction.
    # Without it, two concurrent check-in requests could both read has_arrived=False,
    # both pass the check below, and both commit -- producing two CHECK_IN event log
    # entries and an ambiguous audit trail. The lock ensures the second request
    # reads the already-committed state (has_arrived=True) and correctly gets a 409.
    rsvp = session.exec(
        select(MeetupRsvp)
        .where(MeetupRsvp.meetup_id == meetup_id)
        .where(MeetupRsvp.guest_id == guest_id)
        .with_for_update()
        .options(selectinload(MeetupRsvp.guest))  # type: ignore[arg-type]
    ).first()

    if not rsvp:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"Cannot check in: guest id={guest_id} is not RSVPed. "
                f"Either: (1) they haven't RSVPed on Mazmo yet, "
                f"(2) RSVP list needs syncing - try POST /organizations/{org_id}/meetups/{meetup_id}/sync, "
                f"or (3) wrong ID - check GET /organizations/{org_id}/meetups/{meetup_id}/guests."
            ),
        )

    if rsvp.has_arrived:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot check in: guest '{rsvp.guest.displayname}' (id={guest_id}) "
                f"is already checked in. They arrived at {rsvp.arrival_time} "
                f"(arrival #{rsvp.arrival_order}). "
                f"To undo this, use PATCH /organizations/{org_id}/meetups/{meetup_id}/guests/{guest_id}/undo-checkin."
            ),
        )

    if meetup.requires_payment and rsvp.guest_type == GuestType.NORMAL.value and not rsvp.has_paid:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot check in: guest '{rsvp.guest.displayname}' (id={guest_id}) "
                f"has not paid the entrance fee for '{meetup.name}'. "
                f"Mark the payment first via PATCH "
                f"/organizations/{org_id}/meetups/{meetup_id}/guests/{guest_id}/payment, "
                f"or reclassify them via PATCH /organizations/{org_id}/meetups/{meetup_id}/guests/{guest_id}/type "
                f"if they should be exempt."
            ),
        )

    rsvp.has_arrived = True
    who = actor.actor_ref()
    rsvp.checked_in_by_id = who.user_id
    rsvp.checked_in_by_token_id = who.token_id

    event = EventLog(
        event_type=EventType.CHECK_IN,
        **who.event_fields(),
        guest_id=guest_id,
        meetup_id=meetup_id,
        org_id=org_id,
    )

    session.add(rsvp)
    session.add(event)
    session.commit()
    session.refresh(rsvp)

    guest = _refetch_guest_or_500(session, guest_id, action="check-in")

    log.info(
        "Check-in recorded",
        **actor.log_fields("staff"),
        guest=guest.displayname,
        guest_id=str(guest_id),
        meetup_id=str(meetup_id),
        org_id=str(org_id),
        arrival_order=rsvp.arrival_order,
    )

    return CheckInResponse(
        guest=GuestPublic.model_validate(guest),
        arrival_order=rsvp.arrival_order,  # type: ignore[arg-type]
        arrival_time=rsvp.arrival_time,  # type: ignore[arg-type]
        checked_in_by=_user_public(actor),
        checked_in_by_token=_token_public(actor),
    )


# -- Undo check-in ------------------------------------------------------------


class UndoCheckInRequest(BaseModel):
    """Request body for undoing a check-in."""

    reason: str = Field(min_length=5, max_length=500)


@router.patch(
    "/organizations/{org_id}/meetups/{meetup_id}/guests/{guest_id}/undo-checkin",
    response_model=GuestPublic,
    summary="Undo a guest check-in at this meetup",
    responses=with_token_errors(UNDO_CHECKIN_RESPONSES, DOOR_EDIT, "Undo a guest check-in at this meetup"),
)
async def undo_checkin_guest(
    org_id: uuid.UUID,
    meetup_id: uuid.UUID,
    guest_id: uuid.UUID,
    request: Annotated[UndoCheckInRequest, Body(openapi_examples=UNDO_CHECKIN_REQUEST_EXAMPLES)],
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(DOOR_EDIT),
) -> Guest:
    """
    Undo a check-in for a guest at this meetup.

    Use this when a guest was checked in by mistake. Requires a reason
    for the audit trail. Clears has_arrived, arrival_time, arrival_order,
    and checked_in_by_id or checked_in_by_token_id.

    Returns 404 if guest not RSVPed to this meetup.
    Returns 409 if guest is not currently checked in.
    """
    _get_meetup_or_404_in_org(session, meetup_id, org_id)

    # FOR UPDATE, like check-in: the undo clears both actor columns from a fresh read.
    rsvp = session.exec(
        select(MeetupRsvp)
        .where(MeetupRsvp.meetup_id == meetup_id)
        .where(MeetupRsvp.guest_id == guest_id)
        .with_for_update()
        .options(selectinload(MeetupRsvp.guest))  # type: ignore[arg-type]
    ).first()

    if not rsvp:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"Cannot undo check-in: guest id={guest_id} is not RSVPed "
                f"to this meetup. Verify the guest ID via GET /organizations/{org_id}/meetups/{meetup_id}/guests."
            ),
        )

    if not rsvp.has_arrived:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot undo check-in: guest '{rsvp.guest.displayname}' "
                f"(id={guest_id}) is not currently checked in. "
                f"They may have been un-checked by someone else. "
                f"See event log: GET /organizations/{org_id}/events/meetups/{meetup_id}?type=CHECK_IN,UNDO_CHECK_IN"
            ),
        )

    rsvp.has_arrived = False
    rsvp.arrival_time = None
    rsvp.arrival_order = None
    rsvp.checked_in_by_id = None
    rsvp.checked_in_by_token_id = None

    event = EventLog(
        event_type=EventType.UNDO_CHECK_IN,
        **actor.actor_ref().event_fields(),
        guest_id=guest_id,
        meetup_id=meetup_id,
        org_id=org_id,
        reason=request.reason,
    )

    session.add(rsvp)
    session.add(event)
    session.commit()

    guest = _refetch_guest_or_500(session, guest_id, action="undo")

    log.info(
        "Check-in undone",
        **actor.log_fields("staff"),
        guest=guest.displayname,
        guest_id=str(guest.id),
        meetup_id=str(meetup_id),
        org_id=str(org_id),
        reason=request.reason,
    )
    return guest


# -- Change guest type ---------------------------------------------------


@router.patch(
    "/organizations/{org_id}/meetups/{meetup_id}/guests/{guest_id}/type",
    response_model=MeetupGuestPublic,
    summary="Change a guest's category for this meetup (org admin only)",
    responses=with_token_errors(
        UPDATE_GUEST_TYPE_RESPONSES, GUEST_TYPE_EDIT, "Change a guest's category for this meetup (org admin only)"
    ),
)
async def update_guest_type(
    org_id: uuid.UUID,
    meetup_id: uuid.UUID,
    guest_id: uuid.UUID,
    payload: Annotated[GuestTypeUpdateRequest, Body(openapi_examples=UPDATE_GUEST_TYPE_REQUEST_EXAMPLES)],
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(GUEST_TYPE_EDIT),
) -> MeetupGuestPublic:
    """
    Change a guest's category (NORMAL/INVITED/VENDOR/STAFF) at this meetup.

    INVITED, VENDOR, and STAFF guests are exempt from the payment check-in
    gate regardless of has_paid - see checkin_guest(). This does not touch
    has_paid, paid_at, paid_by_id or paid_by_token_id.

    Returns 404 if the guest is not RSVPed to this meetup.
    Returns 409 if the meetup is finalized.
    """
    meetup = _get_meetup_or_404_in_org(session, meetup_id, org_id)
    _raise_if_finalized(meetup)

    rsvp = session.exec(
        select(MeetupRsvp)
        .where(MeetupRsvp.meetup_id == meetup_id)
        .where(MeetupRsvp.guest_id == guest_id)
        .with_for_update()
        .options(selectinload(MeetupRsvp.guest))  # type: ignore[arg-type]
    ).first()

    if not rsvp:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"Cannot change guest type: guest id={guest_id} is not RSVPed to this meetup. "
                f"Verify the guest ID via GET /organizations/{org_id}/meetups/{meetup_id}/guests."
            ),
        )

    old_guest_type = rsvp.guest_type
    new_guest_type = payload.guest_type.value
    rsvp.guest_type = new_guest_type

    event = EventLog(
        event_type=EventType.GUEST_TYPE_CHANGED,
        **actor.actor_ref().event_fields(),
        guest_id=guest_id,
        meetup_id=meetup_id,
        org_id=org_id,
        reason=f"Changed guest_type from {old_guest_type} to {new_guest_type}",
    )

    session.add(rsvp)
    session.add(event)
    session.commit()
    session.refresh(rsvp)

    guest = _refetch_guest_or_500(session, guest_id, action="guest type change")

    ban = session.exec(
        select(OrganizationBan).where(OrganizationBan.org_id == org_id).where(OrganizationBan.guest_id == guest_id)
    ).first()

    log.info(
        "Guest type changed",
        **actor.log_fields("admin"),
        guest=guest.displayname,
        guest_id=str(guest_id),
        meetup_id=str(meetup_id),
        org_id=str(org_id),
        old_guest_type=old_guest_type,
        new_guest_type=new_guest_type,
    )

    return _meetup_guest_public(
        rsvp,
        guest,
        is_banned=ban is not None,
        prior_visits=prior_visits_by_guest(session, meetup, [guest_id])[guest_id],
    )


# -- Mark payment ---------------------------------------------------------


@router.patch(
    "/organizations/{org_id}/meetups/{meetup_id}/guests/{guest_id}/payment",
    response_model=PaymentResponse,
    summary="Mark a guest's entrance as paid for this meetup (org admin only)",
    responses=with_token_errors(
        MARK_PAYMENT_RESPONSES, PAYMENTS_EDIT, "Mark a guest's entrance as paid for this meetup (org admin only)"
    ),
)
async def mark_guest_paid(
    org_id: uuid.UUID,
    meetup_id: uuid.UUID,
    guest_id: uuid.UUID,
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(PAYMENTS_EDIT),
) -> PaymentResponse:
    """
    Mark a guest's entrance fee as paid for this specific meetup.

    Payment is handled externally by the organizer (cash, transfer, etc.);
    this just records that it happened so check-in can be enforced for
    NORMAL guests. INVITED/VENDOR/STAFF guests (see PATCH .../guests/{id}
    /type) skip the payment check-in gate entirely regardless of has_paid.

    Returns 409 if the meetup doesn't require payment, if the guest already
    paid, or if the meetup is finalized. Returns 404 if not RSVPed.
    """
    meetup = _get_meetup_or_404_in_org(session, meetup_id, org_id)
    _raise_if_finalized(meetup)

    if not meetup.requires_payment:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot mark payment: meetup '{meetup.name}' does not require payment. "
                f"Enable it first via PATCH /organizations/{org_id}/meetups/{meetup_id}/enable-payment."
            ),
        )

    rsvp = session.exec(
        select(MeetupRsvp)
        .where(MeetupRsvp.meetup_id == meetup_id)
        .where(MeetupRsvp.guest_id == guest_id)
        .with_for_update()
        .options(selectinload(MeetupRsvp.guest))  # type: ignore[arg-type]
    ).first()

    if not rsvp:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"Cannot mark payment: guest id={guest_id} is not RSVPed. "
                f"Either: (1) they haven't RSVPed on Mazmo yet, "
                f"(2) RSVP list needs syncing - try POST /organizations/{org_id}/meetups/{meetup_id}/sync, "
                f"or (3) wrong ID - check GET /organizations/{org_id}/meetups/{meetup_id}/guests."
            ),
        )

    if rsvp.has_paid:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot mark payment: guest '{rsvp.guest.displayname}' (id={guest_id}) "
                f"already paid at {rsvp.paid_at}. "
                f"To undo this, use PATCH /organizations/{org_id}/meetups/{meetup_id}/guests/{guest_id}/payment/undo."
            ),
        )

    rsvp.has_paid = True
    rsvp.paid_at = datetime.now(UTC)
    who = actor.actor_ref()
    rsvp.paid_by_id = who.user_id
    rsvp.paid_by_token_id = who.token_id

    # Capture what the response/log need before commit expires rsvp's
    # attributes (including the .guest relationship). paid_at is set in
    # Python above, not by a DB trigger, so there's nothing to refresh.
    guest_public = GuestPublic.model_validate(rsvp.guest)
    guest_displayname = rsvp.guest.displayname
    paid_at = rsvp.paid_at

    event = EventLog(
        event_type=EventType.PAYMENT_RECORDED,
        **who.event_fields(),
        guest_id=guest_id,
        meetup_id=meetup_id,
        org_id=org_id,
    )

    session.add(rsvp)
    session.add(event)
    session.commit()

    log.info(
        "Payment recorded",
        **actor.log_fields("admin"),
        guest=guest_displayname,
        guest_id=str(guest_id),
        meetup_id=str(meetup_id),
        org_id=str(org_id),
    )

    return PaymentResponse(
        guest=guest_public,
        paid_at=paid_at,
        paid_by=_user_public(actor),
        paid_by_token=_token_public(actor),
    )


# -- Undo payment ---------------------------------------------------------


class UndoPaymentRequest(BaseModel):
    """Request body for undoing a payment mark."""

    reason: str = Field(min_length=5, max_length=500)


@router.patch(
    "/organizations/{org_id}/meetups/{meetup_id}/guests/{guest_id}/payment/undo",
    response_model=GuestPublic,
    summary="Undo a guest's payment mark for this meetup (org admin only)",
    responses=with_token_errors(
        UNDO_PAYMENT_RESPONSES, PAYMENTS_EDIT, "Undo a guest's payment mark for this meetup (org admin only)"
    ),
)
async def undo_guest_payment(
    org_id: uuid.UUID,
    meetup_id: uuid.UUID,
    guest_id: uuid.UUID,
    request: Annotated[UndoPaymentRequest, Body(openapi_examples=UNDO_PAYMENT_REQUEST_EXAMPLES)],
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(PAYMENTS_EDIT),
) -> Guest:
    """
    Undo a payment mark for a guest at this meetup.

    Use this when a payment was marked by mistake. Requires a reason for
    the audit trail. Clears has_paid, paid_at, paid_by_id and paid_by_token_id.

    Returns 404 if guest not RSVPed to this meetup.
    Returns 409 if the guest is not currently marked as paid.
    """
    _get_meetup_or_404_in_org(session, meetup_id, org_id)

    rsvp = session.exec(
        select(MeetupRsvp)
        .where(MeetupRsvp.meetup_id == meetup_id)
        .where(MeetupRsvp.guest_id == guest_id)
        .with_for_update()
        .options(selectinload(MeetupRsvp.guest))  # type: ignore[arg-type]
    ).first()

    if not rsvp:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"Cannot undo payment: guest id={guest_id} is not RSVPed "
                f"to this meetup. Verify the guest ID via GET /organizations/{org_id}/meetups/{meetup_id}/guests."
            ),
        )

    if not rsvp.has_paid:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot undo payment: guest '{rsvp.guest.displayname}' "
                f"(id={guest_id}) is not currently marked as paid. "
                f"They may have had their payment undone by someone else. "
                f"See event log: GET /organizations/{org_id}/events/meetups/{meetup_id}"
                f"?type=PAYMENT_RECORDED,PAYMENT_REVOKED"
            ),
        )

    rsvp.has_paid = False
    rsvp.paid_at = None
    rsvp.paid_by_id = None
    rsvp.paid_by_token_id = None

    event = EventLog(
        event_type=EventType.PAYMENT_REVOKED,
        **actor.actor_ref().event_fields(),
        guest_id=guest_id,
        meetup_id=meetup_id,
        org_id=org_id,
        reason=request.reason,
    )

    session.add(rsvp)
    session.add(event)
    session.commit()

    guest = _refetch_guest_or_500(session, guest_id, action="undo")

    log.info(
        "Payment undone",
        **actor.log_fields("admin"),
        guest=guest.displayname,
        guest_id=str(guest.id),
        meetup_id=str(meetup_id),
        org_id=str(org_id),
        reason=request.reason,
    )
    return guest


# -- Enable payment requirement ------------------------------------------------


@router.patch(
    "/organizations/{org_id}/meetups/{meetup_id}/enable-payment",
    response_model=MeetupPublic,
    summary="Mark a meetup as requiring payment (org admin only)",
    responses=with_token_errors(
        ENABLE_PAYMENT_RESPONSES, MEETUPS_EDIT, "Mark a meetup as requiring payment (org admin only)"
    ),
)
async def enable_payment_requirement(
    org_id: uuid.UUID,
    meetup_id: uuid.UUID,
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(MEETUPS_EDIT),
) -> MeetupPublic:
    """
    Mark a meetup as requiring payment. Check-in will be blocked for any
    guest without has_paid=True from this point forward.

    Existing RSVPs are left untouched - guests who already checked in
    before this change keep their check-in, and any has_paid data from a
    previous paid period (if this event toggled payment off and back on)
    stays valid.

    Returns 409 if the meetup already requires payment or is finalized.
    """
    meetup = _get_meetup_or_404_in_org(session, meetup_id, org_id)
    _raise_if_finalized(meetup)

    if meetup.requires_payment:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot enable payment: meetup '{meetup.name}' already requires payment. "
                f"To switch it back to free, use PATCH /organizations/{org_id}/meetups/{meetup_id}/disable-payment."
            ),
        )

    meetup.requires_payment = True

    event = EventLog(
        event_type=EventType.PAYMENT_REQUIREMENT_ENABLED,
        **actor.actor_ref().event_fields(),
        meetup_id=meetup_id,
        org_id=org_id,
    )

    session.add(meetup)
    session.add(event)
    session.commit()
    session.refresh(meetup)

    log.info(
        "Payment requirement enabled",
        **actor.log_fields("staff"),
        meetup_id=str(meetup_id),
        meetup_name=meetup.name,
        org_id=str(org_id),
    )
    return _meetup_public(session, meetup)


# -- Set or clear the meetup location -------------------------------------------


async def _fetch_weather_after_location_change(
    session_factory: SessionFactory, meetup_id: uuid.UUID, org_id: uuid.UUID, settings: Settings
) -> None:
    """Fetch the weather of a just-moved meetup; whatever goes wrong is logged and ignored.

    Saving the venue must never fail because of weather. The fetch runs in its
    own short session, so a database error in it cannot poison the request
    session. That session holds one pooled connection during the call, bounded
    by the 5 s provider timeout; org admins only, and a location is saved rarely.
    The caller has already committed, so its own session holds no connection
    meanwhile.
    """
    log_context = {"meetup_id": str(meetup_id), "org_id": str(org_id)}
    try:
        with session_factory() as fetch_session:
            meetup = fetch_session.get(Meetup, meetup_id)
            if meetup is None:
                return
            async with OpenMeteoClient(settings) as client:
                await fetch_and_store_weather(fetch_session, meetup, client)
    except (WeatherUnavailableError, MissingLocationError) as exc:
        log.warning("Inline weather fetch failed", error=type(exc).__name__, detail=str(exc), **log_context)
    except Exception:
        # Never fail the location save over weather; the worker retries later.
        log.exception("Inline weather fetch crashed", **log_context)


@router.patch(
    "/organizations/{org_id}/meetups/{meetup_id}/location",
    response_model=MeetupPublic,
    summary="Set or clear the venue of a meetup (org admin only)",
    responses=with_token_errors(
        UPDATE_LOCATION_RESPONSES, LOCATION_EDIT, "Set or clear the venue of a meetup (org admin only)"
    ),
)
async def update_meetup_location(
    org_id: uuid.UUID,
    meetup_id: uuid.UUID,
    payload: Annotated[MeetupLocationUpdate, Body(openapi_examples=UPDATE_LOCATION_REQUEST_EXAMPLES)],
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(LOCATION_EDIT),
    settings: Settings = Depends(get_settings),
    session_factory: SessionFactory = Depends(get_session_factory),
) -> MeetupPublic:
    """
    Set the venue of a meetup (label, latitude and longitude together) or
    clear it by sending all three as null.

    Allowed on finalized meetups: the venue is descriptive metadata and does
    not affect check-ins or payments. Returns 422 if the fields are not set
    or cleared together, or are out of range.

    Weather: when the coordinates change or are cleared, the stored weather
    is deleted in the same commit (it described the old place). If the meetup
    is then ready for weather (see GET .../weather), it is fetched inline.
    A provider failure is logged and ignored: this route still returns 200
    and the weather worker retries later. A label-only change keeps the
    stored weather.
    """
    meetup = _get_meetup_or_404_in_org(session, meetup_id, org_id)

    moved = (meetup.latitude, meetup.longitude) != (payload.latitude, payload.longitude)
    meetup.location_label = payload.location_label
    meetup.latitude = payload.latitude
    meetup.longitude = payload.longitude
    # Decided before the commit, from the attributes just set, so the request
    # session does not open a new transaction (and hold a connection) before the fetch.
    fetch_weather = moved and is_weather_ready(meetup, datetime.now(UTC))

    session.add(meetup)
    if moved:
        # sqlmodel's exec() overloads only accept select statements, not Delete.
        session.exec(delete(MeetupWeather).where(col(MeetupWeather.meetup_id) == meetup_id))  # type: ignore[arg-type]
    session.commit()

    if fetch_weather:
        await _fetch_weather_after_location_change(session_factory, meetup_id, org_id, settings)
    session.refresh(meetup)

    log.info(
        "Meetup location updated",
        **actor.log_fields("staff"),
        meetup_id=str(meetup_id),
        meetup_name=meetup.name,
        org_id=str(org_id),
        cleared=meetup.location_label is None,
    )
    return _meetup_public(session, meetup)


# -- Disable payment requirement ------------------------------------------------


@router.patch(
    "/organizations/{org_id}/meetups/{meetup_id}/disable-payment",
    response_model=MeetupPublic,
    summary="Mark a meetup as not requiring payment (org admin only)",
    responses=with_token_errors(
        DISABLE_PAYMENT_RESPONSES, MEETUPS_EDIT, "Mark a meetup as not requiring payment (org admin only)"
    ),
)
async def disable_payment_requirement(
    org_id: uuid.UUID,
    meetup_id: uuid.UUID,
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(MEETUPS_EDIT),
) -> MeetupPublic:
    """
    Mark a meetup as no longer requiring payment. Check-in is no longer
    blocked by has_paid for this meetup.

    Any has_paid data already recorded is left untouched (it becomes
    inert, not deleted) in case payment is re-enabled later.

    Returns 409 if the meetup doesn't currently require payment or is finalized.
    """
    meetup = _get_meetup_or_404_in_org(session, meetup_id, org_id)
    _raise_if_finalized(meetup)

    if not meetup.requires_payment:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot disable payment: meetup '{meetup.name}' does not currently require payment. "
                f"To make it a paid event, use PATCH /organizations/{org_id}/meetups/{meetup_id}/enable-payment."
            ),
        )

    meetup.requires_payment = False

    event = EventLog(
        event_type=EventType.PAYMENT_REQUIREMENT_DISABLED,
        **actor.actor_ref().event_fields(),
        meetup_id=meetup_id,
        org_id=org_id,
    )

    session.add(meetup)
    session.add(event)
    session.commit()
    session.refresh(meetup)

    log.info(
        "Payment requirement disabled",
        **actor.log_fields("staff"),
        meetup_id=str(meetup_id),
        meetup_name=meetup.name,
        org_id=str(org_id),
    )
    return _meetup_public(session, meetup)


# -- Finalize meetup ----------------------------------------------------------


@router.patch(
    "/organizations/{org_id}/meetups/{meetup_id}/finalize",
    response_model=MeetupPublic,
    summary="Finalize a meetup (org admin only)",
    responses=with_token_errors(FINALIZE_MEETUP_RESPONSES, MEETUPS_EDIT, "Finalize a meetup (org admin only)"),
)
async def finalize_meetup(
    org_id: uuid.UUID,
    meetup_id: uuid.UUID,
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(MEETUPS_EDIT),
) -> MeetupPublic:
    """
    Mark a meetup as finalized. No further check-ins or syncs will be allowed.

    Its pending registration requests expire in the same commit. The meetup
    is read FOR UPDATE: a registration request reads it FOR SHARE, so none
    can land as pending once this commits.

    Returns 409 if the meetup is already finalized.
    """
    meetup = _get_meetup_or_404_in_org(session, meetup_id, org_id, for_update=True)

    if meetup.is_finalized:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot finalize: meetup '{meetup.name}' is already finalized ({_describe_finalization(meetup)})."
            ),
        )

    now = datetime.now(UTC)
    meetup.is_finalized = True
    meetup.finalized_at = now
    expired = expire_pending_requests(session, meetup_id, now)

    event = EventLog(
        event_type=EventType.MEETUP_FINALIZED,
        **actor.actor_ref().event_fields(),
        meetup_id=meetup_id,
        org_id=org_id,
    )

    session.add(meetup)
    session.add(event)
    session.commit()
    session.refresh(meetup)

    log.info(
        "Meetup finalized",
        **actor.log_fields("staff"),
        meetup_id=str(meetup_id),
        meetup_name=meetup.name,
        org_id=str(org_id),
        expired_requests=expired,
    )
    return _meetup_public(session, meetup)


# -- Un-finalize meetup -------------------------------------------------------


@router.patch(
    "/organizations/{org_id}/meetups/{meetup_id}/unfinalize",
    response_model=MeetupPublic,
    summary="Un-finalize a meetup (org admin only)",
    responses=with_token_errors(UNFINALIZE_MEETUP_RESPONSES, MEETUPS_EDIT, "Un-finalize a meetup (org admin only)"),
)
async def unfinalize_meetup(
    org_id: uuid.UUID,
    meetup_id: uuid.UUID,
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(MEETUPS_EDIT),
) -> MeetupPublic:
    """
    Revert a meetup's finalized status (for example, finalized by accident).

    Registration requests that expired at finalize stay expired: nobody
    wrote to those people, and there is no one to tell.

    Returns 409 if the meetup is not finalized.
    """
    meetup = _get_meetup_or_404_in_org(session, meetup_id, org_id)

    if not meetup.is_finalized:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot un-finalize: meetup '{meetup.name}' is not currently finalized.",
        )

    meetup.is_finalized = False
    meetup.finalized_at = None

    event = EventLog(
        event_type=EventType.MEETUP_UNFINALIZED,
        **actor.actor_ref().event_fields(),
        meetup_id=meetup_id,
        org_id=org_id,
    )

    session.add(meetup)
    session.add(event)
    session.commit()
    session.refresh(meetup)

    log.info(
        "Meetup un-finalized",
        **actor.log_fields("staff"),
        meetup_id=str(meetup_id),
        meetup_name=meetup.name,
        org_id=str(org_id),
    )
    return _meetup_public(session, meetup)


# -- Weather ------------------------------------------------------------------


@router.get(
    "/organizations/{org_id}/meetups/{meetup_id}/weather",
    response_model=MeetupWeatherStatusPublic,
    summary="Weather of a meetup (org member)",
    responses=with_token_errors(READ_WEATHER_RESPONSES, WEATHER_READ, "Weather of a meetup (org member)"),
)
async def get_meetup_weather(
    org_id: uuid.UUID,
    meetup_id: uuid.UUID,
    session: Session = Depends(get_session),
    _actor: OrgActor = Depends(WEATHER_READ),
) -> MeetupWeatherStatusPublic:
    """
    Weather during the first 6 hours of a meetup, plus where it stands.

    status is NO_LOCATION without coordinates, OK when a row exists, PENDING
    while the window is not over plus 2 hours, otherwise NOT_FETCHED (an org
    admin can fetch it via POST .../weather/refresh). weather is null unless
    status is OK; ready is true once the meetup has coordinates and its
    window ended at least 2 hours ago.
    """
    meetup = _get_meetup_or_404_in_org(session, meetup_id, org_id)
    row = session.get(MeetupWeather, meetup_id)
    now = datetime.now(UTC)
    return MeetupWeatherStatusPublic(
        status=weather_status(meetup, row is not None, now),
        weather=MeetupWeatherPublic.model_validate(row) if row else None,
        ready=is_weather_ready(meetup, now),
    )


_WEATHER_REFRESH_FAILURES: dict[str, tuple[int, str]] = {
    "no_data": (status.HTTP_502_BAD_GATEWAY, WEATHER_NO_DATA_DETAIL),
    "timeout": (status.HTTP_504_GATEWAY_TIMEOUT, WEATHER_TIMEOUT_DETAIL),
    "unavailable": (status.HTTP_502_BAD_GATEWAY, WEATHER_UNAVAILABLE_DETAIL),
}


def _weather_refresh_failure(
    cause: str, exc: WeatherUnavailableError, meetup_id: uuid.UUID, started: float
) -> HTTPException:
    """Log a failed provider call once, with the meetup, and return the matching HTTP error."""
    log.warning(
        "Weather refresh failed",
        cause=cause,
        meetup_id=str(meetup_id),
        detail=str(exc),
        elapsed=time.monotonic() - started,
    )
    http_status, detail = _WEATHER_REFRESH_FAILURES[cause]
    return HTTPException(status_code=http_status, detail=detail)


@router.post(
    "/organizations/{org_id}/meetups/{meetup_id}/weather/refresh",
    response_model=MeetupWeatherPublic,
    summary="Fetch the weather of a meetup again (org admin only)",
    responses=with_token_errors(
        REFRESH_WEATHER_RESPONSES, WEATHER_EDIT, "Fetch the weather of a meetup again (org admin only)"
    ),
)
async def refresh_meetup_weather(
    org_id: uuid.UUID,
    meetup_id: uuid.UUID,
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(WEATHER_EDIT),
    settings: Settings = Depends(get_settings),
) -> MeetupWeatherPublic:
    """
    Fetch the weather from Open-Meteo and overwrite the stored snapshot.

    Returns 409 when the meetup has no location, or before the weather is
    available (8 hours after the event starts; the message gives the time).
    Returns 504 when the provider does not respond in time, and 502 when it
    has no data for that place and time or is otherwise unavailable; the
    stored snapshot, if any, is left untouched.
    """
    meetup = _get_meetup_or_404_in_org(session, meetup_id, org_id)

    if meetup.latitude is None or meetup.longitude is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=WEATHER_REFRESH_NO_LOCATION_DETAIL)
    if not is_weather_ready(meetup, datetime.now(UTC)):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=weather_too_early_detail(weather_ready_at(meetup))
        )

    # The session (one pooled connection) stays checked out during the provider
    # call, bounded by the 5 s timeout. Acceptable: org admins only, and nothing
    # is written before the call. Releasing it early would mean rollback/close
    # on the request session, which the test fixtures' shared transaction does
    # not tolerate cleanly.
    started = time.monotonic()
    try:
        async with OpenMeteoClient(settings) as client:
            row = await fetch_and_store_weather(session, meetup, client)
    except NoWeatherDataError as exc:
        raise _weather_refresh_failure("no_data", exc, meetup_id, started) from exc
    except WeatherTimeoutError as exc:
        raise _weather_refresh_failure("timeout", exc, meetup_id, started) from exc
    except WeatherUnavailableError as exc:
        raise _weather_refresh_failure("unavailable", exc, meetup_id, started) from exc

    log.info(
        "Meetup weather refreshed",
        **actor.log_fields("staff"),
        meetup_id=str(meetup_id),
        meetup_name=meetup.name,
        org_id=str(org_id),
    )
    return MeetupWeatherPublic.model_validate(row)
