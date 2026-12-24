"""
Guests router - guest identity management within an organization.

A guest belongs to one organization. Every route takes a member of that
organization with the route's permission (SITE_ADMIN passes for any org), or
an API token of the organization with the route's token permission
(require_org_access, token scopes spec 6.5). A guest of another organization
answers 404, the same as one that does not exist.

POST  /organizations/{org_id}/guests/mazmo                          -> create a guest by Mazmo username
POST  /organizations/{org_id}/guests/manual                         -> create a guest without a Mazmo account
GET   /organizations/{org_id}/guests/                               -> list the org's guests, optional ?q= search
POST  /organizations/{org_id}/guests/refresh-mazmo                  -> refresh the org's Mazmo-linked guests
GET   /organizations/{org_id}/guests/{guest_id}                     -> get a single guest by internal id
GET   /organizations/{org_id}/guests/by-mazmo-handle/{mazmo_handle} -> get a single guest by Mazmo handle
PATCH /organizations/{org_id}/guests/{guest_id}/link-mazmo          -> link an existing guest to a Mazmo account
PATCH /organizations/{org_id}/guests/{guest_id}/unlink-mazmo        -> unlink a guest's Mazmo account
PATCH /organizations/{org_id}/guests/{guest_id}                     -> edit name and contact data
POST  /organizations/{org_id}/guests/{keep_id}/merge                -> merge another guest of the org into this one
GET   /organizations/{org_id}/guests/{guest_id}/displayname-history -> get a guest's displayname history

Ban management lives in the organizations router, under the same prefix.
"""

import uuid
from datetime import UTC, datetime
from typing import Annotated

import httpx
import structlog
from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload
from sqlmodel import Session, select

from app.core.config import Settings, get_settings
from app.core.contact import contact_scope, redact_phone_in_reason
from app.core.database import get_session
from app.core.db_errors import violated_constraint
from app.core.deps import OrgActor, RequestPrincipal, can_see_contact, require_org_access
from app.core.permissions import OrgPermission
from app.core.token_permissions import ApiTokenPermission
from app.models.models import (
    EventLog,
    EventType,
    Guest,
    GuestDisplaynameHistory,
    GuestDisplaynameSource,
    OrganizationBan,
)
from app.openapi_examples.api_tokens_examples import with_token_errors
from app.openapi_examples.guests_examples import (
    CREATE_MANUAL_GUEST_REQUEST_EXAMPLES,
    CREATE_MANUAL_GUEST_RESPONSES,
    CREATE_MAZMO_GUEST_REQUEST_EXAMPLES,
    CREATE_MAZMO_GUEST_RESPONSES,
    GET_DISPLAYNAME_HISTORY_RESPONSES,
    GET_GUEST_BY_MAZMO_HANDLE_RESPONSES,
    GET_GUEST_RESPONSES,
    LINK_MAZMO_REQUEST_EXAMPLES,
    LINK_MAZMO_RESPONSES,
    LIST_GUESTS_RESPONSES,
    MERGE_GUESTS_REQUEST_EXAMPLES,
    MERGE_GUESTS_RESPONSES,
    REFRESH_MAZMO_GUESTS_RESPONSES,
    UNLINK_MAZMO_RESPONSES,
    UPDATE_GUEST_REQUEST_EXAMPLES,
    UPDATE_GUEST_RESPONSES,
)
from app.routers.guest_access import get_guest_in_org_or_404, get_org_or_404
from app.schemas import (
    CreateGuestRequest,
    CreateManualGuestRequest,
    GuestDisplaynameHistoryListResponse,
    GuestDisplaynameHistoryPublic,
    GuestListResponse,
    GuestMazmoRefreshResponse,
    GuestPublic,
    LinkMazmoRequest,
    MergeGuestsRequest,
    UpdateGuestRequest,
)
from app.schemas.events import EventActorPublic, EventActorTokenPublic
from app.services.guest_merge import MergeConflictError, MergeSummary, merge_guests
from app.services.mazmo import MazmoAPIError, MazmoClient, MazmoNetworkError, MazmoUserWithId
from app.services.org_lock import lock_org
from app.services.phone import InvalidPhoneError, mask_phone, normalize_phone
from app.services.sync import refresh_mazmo_guests, write_mazmo_profiles
from app.services.telegram import InvalidTelegramError, normalize_telegram, telegram_change_reason

log = structlog.get_logger(__name__)
router = APIRouter(prefix="/organizations/{org_id}/guests", tags=["guests"], dependencies=[Depends(contact_scope)])

# Who may call each route (token scopes spec 6.5): the user's permission (None: any member), the
# API token's, and the weight in the token's external quota of the routes that call Mazmo.
OP, TP = OrgPermission, ApiTokenPermission
GUESTS_READ = require_org_access(None, TP.GUESTS_READ)
GUESTS_EDIT = require_org_access(OP.GUESTS_EDIT, TP.GUESTS_EDIT)
GUESTS_EDIT_MAZMO = require_org_access(OP.GUESTS_EDIT, TP.GUESTS_EDIT, external=1)
GUESTS_REFRESH = require_org_access(OP.GUESTS_EDIT, TP.GUESTS_EDIT, external=5)
GUESTS_MERGE = require_org_access(OP.GUESTS_MERGE, TP.MERGES_EDIT)

GUEST_ORG_MAZMO_UNIQUE_CONSTRAINT = "uq_guests_org_mazmo_user_id"
GUEST_ORG_PHONE_UNIQUE_CONSTRAINT = "uq_guests_org_phone"


def _upsert_profile_and_commit(
    session: Session, mazmo_user: MazmoUserWithId, now: datetime, *, conflict_detail: str
) -> None:
    """
    Upsert the Mazmo profile and commit the caller's pending guest changes.

    The profile is shared by every org's guest with this account, so it
    goes through the sync's write_mazmo_profiles: an account Mazmo
    anonymized keeps its last known avatar, age, gender and pronoun.
    The upsert autoflushes the pending guest insert or update, so both
    statements are inside the try. A violation of
    uq_guests_org_mazmo_user_id means a concurrent request gave this
    Mazmo account to another guest of the org after the caller's
    pre-check: that becomes a 409 with conflict_detail. Any other
    integrity error is a bug, not a conflict to report, and is re-raised.
    """
    try:
        write_mazmo_profiles(session, {mazmo_user.mazmo_user_id: mazmo_user.as_entry()}, now)
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        if violated_constraint(exc) != GUEST_ORG_MAZMO_UNIQUE_CONSTRAINT:
            raise
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=conflict_detail) from None


async def _lookup_mazmo_user(settings: Settings, username: str, action: str) -> MazmoUserWithId:
    """Look up a Mazmo user by handle, converting Mazmo errors to HTTP errors. `action` leads the 504 text."""
    try:
        async with MazmoClient(settings) as client:
            return await client.fetch_user_by_username(username)
    except MazmoNetworkError as exc:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail=(f"Cannot {action}: failed to connect to Mazmo API. Error: {exc}. Try again in a few moments."),
        ) from exc
    except MazmoAPIError as exc:
        if isinstance(exc.__cause__, httpx.HTTPStatusError) and exc.__cause__.response.status_code == 404:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=(f"Username '{username}' was not found on Mazmo. Check the spelling and try again."),
            ) from exc
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Mazmo API returned an error: {exc}",
        ) from exc


def _find_guest_by_mazmo_user_id(session: Session, org_id: uuid.UUID, mazmo_user_id: int) -> Guest | None:
    """The guest of this org linked to this Mazmo account, if any. Other orgs are never consulted."""
    return session.exec(select(Guest).where(Guest.org_id == org_id, Guest.mazmo_user_id == mazmo_user_id)).first()


# -- Create guest by Mazmo username --------------------------------------------


def _require_contact_access(actor: OrgActor) -> None:
    """
    403 for a call that writes contact data (phone, Instagram, Telegram), unless the actor may write it.

    A user: whoever may see contact (guests:contact). An API token: contact:edit (spec 8.2).
    """
    if actor.token is not None:
        allowed = ApiTokenPermission.CONTACT_EDIT in actor.token.permissions
    else:
        assert actor.user is not None
        allowed = can_see_contact(actor.org_id, RequestPrincipal(user=actor.user, token=None), actor.access)
    if not allowed:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="contact_admin_only")


@router.post(
    "/mazmo",
    response_model=GuestPublic,
    status_code=status.HTTP_201_CREATED,
    summary="Create a guest by Mazmo username",
    responses=with_token_errors(CREATE_MAZMO_GUEST_RESPONSES, GUESTS_EDIT_MAZMO, "Create a guest by Mazmo username"),
)
async def create_guest_from_mazmo(
    org_id: uuid.UUID,
    request: Annotated[CreateGuestRequest, Body(openapi_examples=CREATE_MAZMO_GUEST_REQUEST_EXAMPLES)],
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(GUESTS_EDIT_MAZMO),
    settings: Settings = Depends(get_settings),
) -> Guest:
    """
    Register a guest in this organization using their Mazmo username handle.

    Looks up the canonical Mazmo user ID and profile data automatically,
    so staff at the door only need to know the handle (e.g. "cindydark").

    Also upserts the account's MazmoProfile (avatar, age, gender,
    pronoun, mazmo_suspended, mazmo_banned) from the same Mazmo lookup
    response - same commit as the Guest and EventLog(GUEST_CREATED, ...)
    rows, no extra call to Mazmo. The profile may already exist when
    another organization has a guest with the same Mazmo account; an
    account Mazmo anonymized keeps its last known avatar, age, gender
    and pronoun.

    Returns 404 if the organization does not exist or the username doesn't exist on Mazmo.
    Returns 409 if that mazmo_user_id is already registered in this organization.
    Returns 403 "contact_admin_only" if an instagram_username is sent by someone
    whose role lacks guests:contact, or by an API token without contact:edit.
    Returns 504 if Mazmo is unreachable.
    """
    if request.instagram_username is not None:
        _require_contact_access(actor)
    get_org_or_404(session, org_id)
    mazmo_user = await _lookup_mazmo_user(settings, request.username, "create guest")

    existing = _find_guest_by_mazmo_user_id(session, org_id, mazmo_user.mazmo_user_id)
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot create guest: mazmo_user_id={mazmo_user.mazmo_user_id} already exists "
                f"in this organization as '{existing.displayname}' (id={existing.id}). "
                f"If you want to add them to a meetup, use "
                f"POST /organizations/{org_id}/meetups/{{meetup_id}}/guests/{existing.id}/add-walkin."
            ),
        )

    now = datetime.now(UTC)
    guest = Guest(
        org_id=org_id,
        mazmo_user_id=mazmo_user.mazmo_user_id,
        mazmo_handle=mazmo_user.username,
        displayname=mazmo_user.displayname,
        instagram_username=request.instagram_username,
    )
    event = EventLog(
        event_type=EventType.GUEST_CREATED,
        org_id=org_id,
        **actor.actor_ref().event_fields(),
        guest_id=guest.id,
        timestamp=now,
    )
    history = GuestDisplaynameHistory(
        guest_id=guest.id,
        displayname=guest.displayname,
        source=GuestDisplaynameSource.MAZMO_LINK,
        **actor.actor_ref().event_fields(),
        recorded_at=now,
    )

    session.add(guest)
    session.add(event)
    session.add(history)
    _upsert_profile_and_commit(
        session,
        mazmo_user,
        now,
        conflict_detail=(
            f"Cannot create guest: mazmo_user_id={mazmo_user.mazmo_user_id} was registered in this "
            f"organization by a concurrent request. Look it up via "
            f"GET /organizations/{org_id}/guests/by-mazmo-handle/{mazmo_user.username}."
        ),
    )
    session.refresh(guest)

    log.info(
        "Guest created by Mazmo username lookup",
        **actor.log_fields("staff"),
        org_id=str(org_id),
        guest_id=str(guest.id),
        mazmo_handle=guest.mazmo_handle,
    )

    return guest


# -- Create guest without a Mazmo account --------------------------------------


@router.post(
    "/manual",
    response_model=GuestPublic,
    status_code=status.HTTP_201_CREATED,
    summary="Create a guest without a Mazmo account",
    responses=with_token_errors(CREATE_MANUAL_GUEST_RESPONSES, GUESTS_EDIT, "Create a guest without a Mazmo account"),
)
async def create_manual_guest(
    org_id: uuid.UUID,
    request: Annotated[CreateManualGuestRequest, Body(openapi_examples=CREATE_MANUAL_GUEST_REQUEST_EXAMPLES)],
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(GUESTS_EDIT),
) -> Guest:
    """
    Register a guest in this organization who does not have a Mazmo account.

    No dedup check is performed: there is no external identifier to
    deduplicate against, so two guests with the same displayname can
    coexist. Use PATCH /organizations/{org_id}/guests/{guest_id}/link-mazmo
    later if this guest turns out to have (or creates) a Mazmo account.

    Returns 404 if the organization does not exist, 403 "contact_admin_only"
    if an instagram_username is sent by someone whose role lacks guests:contact (a token: contact:edit).
    """
    if request.instagram_username is not None:
        _require_contact_access(actor)
    get_org_or_404(session, org_id)

    now = datetime.now(UTC)
    guest = Guest(
        org_id=org_id,
        displayname=request.displayname,
        instagram_username=request.instagram_username,
    )
    event = EventLog(
        event_type=EventType.GUEST_CREATED,
        org_id=org_id,
        **actor.actor_ref().event_fields(),
        guest_id=guest.id,
        timestamp=now,
    )
    history = GuestDisplaynameHistory(
        guest_id=guest.id,
        displayname=guest.displayname,
        source=GuestDisplaynameSource.MANUAL_EDIT,
        **actor.actor_ref().event_fields(),
        recorded_at=now,
    )

    session.add(guest)
    session.add(event)
    session.add(history)
    session.commit()
    session.refresh(guest)

    log.info(
        "Manual guest created",
        **actor.log_fields("staff"),
        org_id=str(org_id),
        guest_id=str(guest.id),
        displayname=guest.displayname,
    )

    return guest


# -- List guests ----------------------------------------------------------------


@router.get(
    "/",
    response_model=GuestListResponse,
    summary="List the organization's guests (identity only)",
    responses=with_token_errors(LIST_GUESTS_RESPONSES, GUESTS_READ, "List the organization's guests (identity only)"),
)
async def list_guests(
    org_id: uuid.UUID,
    q: str | None = Query(
        default=None,
        description="Filter by displayname or mazmo_handle (case-insensitive substring)",
    ),
    session: Session = Depends(get_session),
    _actor: OrgActor = Depends(GUESTS_READ),
) -> GuestListResponse:
    """List this organization's guests (identity only, no RSVP state)."""
    get_org_or_404(session, org_id)

    query = select(Guest).where(Guest.org_id == org_id).options(selectinload(Guest.mazmo_profile))  # type: ignore[arg-type]
    if q:
        pattern = f"%{q}%"
        query = query.where(or_(Guest.displayname.ilike(pattern), Guest.mazmo_handle.ilike(pattern)))  # type: ignore[union-attr]

    guests = session.exec(query.order_by(Guest.displayname)).all()  # type: ignore[attr-defined]
    return GuestListResponse(
        total=len(guests),
        guests=[GuestPublic.model_validate(g) for g in guests],
    )


# -- Refresh the org's Mazmo-linked guests -------------------------------------------


@router.post(
    "/refresh-mazmo",
    response_model=GuestMazmoRefreshResponse,
    summary="Refresh the organization's Mazmo-linked guests from Mazmo",
    responses=with_token_errors(
        REFRESH_MAZMO_GUESTS_RESPONSES, GUESTS_REFRESH, "Refresh the organization's Mazmo-linked guests from Mazmo"
    ),
)
async def refresh_guests_from_mazmo(
    org_id: uuid.UUID,
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(GUESTS_REFRESH),
    settings: Settings = Depends(get_settings),
) -> GuestMazmoRefreshResponse:
    """
    Re-fetch displayname and Mazmo profile (avatar, age, gender, pronoun,
    suspended, banned) for every guest of this organization linked to a
    Mazmo account. Guests of other organizations are not touched.

    Useful for guests synced before the Mazmo profile existed, or who
    haven't RSVPed to a recently synced meetup. RSVPs, check-ins, and
    payments are never touched. Mazmo is queried before anything is
    written, so a Mazmo failure leaves every guest as it was.

    Returns 404 if the organization does not exist.
    """
    get_org_or_404(session, org_id)

    try:
        result = await refresh_mazmo_guests(session, settings, org_id)
    except httpx.HTTPStatusError as exc:
        log.error("Mazmo HTTP error during guest refresh", status_code=exc.response.status_code)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=(
                f"Cannot refresh guests: Mazmo API returned HTTP error {exc.response.status_code}. "
                f"No guest data was changed. Try again in a few minutes."
            ),
        ) from exc
    except httpx.RequestError as exc:
        log.error("Mazmo network error during guest refresh", error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail=(
                f"Cannot refresh guests: could not connect to Mazmo API. Error: {exc}. "
                f"No guest data was changed. Try again in a few moments."
            ),
        ) from exc

    log.info("Guests refreshed from Mazmo", **actor.log_fields("staff"), org_id=str(org_id), **result.model_dump())
    return result


# -- Get single guest -------------------------------------------------------------


@router.get(
    "/{guest_id:uuid}",
    response_model=GuestPublic,
    summary="Get a single guest's identity",
    responses=with_token_errors(GET_GUEST_RESPONSES, GUESTS_READ, "Get a single guest's identity"),
)
async def get_guest(
    org_id: uuid.UUID,
    guest_id: uuid.UUID,
    session: Session = Depends(get_session),
    _actor: OrgActor = Depends(GUESTS_READ),
) -> Guest:
    """Get a single guest of this organization by their internal id."""
    return get_guest_in_org_or_404(session, org_id, guest_id, load_profile=True)


# -- Get guest by Mazmo handle ----------------------------------------------------


@router.get(
    "/by-mazmo-handle/{mazmo_handle}",
    response_model=GuestPublic,
    summary="Get a single guest by Mazmo handle",
    responses=with_token_errors(GET_GUEST_BY_MAZMO_HANDLE_RESPONSES, GUESTS_READ, "Get a single guest by Mazmo handle"),
)
async def get_guest_by_mazmo_handle(
    org_id: uuid.UUID,
    mazmo_handle: str,
    session: Session = Depends(get_session),
    _actor: OrgActor = Depends(GUESTS_READ),
) -> Guest:
    """Get a single guest of this organization by their Mazmo handle. Guests without Mazmo never match."""
    guest = session.exec(
        select(Guest)
        .where(Guest.org_id == org_id, Guest.mazmo_handle == mazmo_handle)
        .options(selectinload(Guest.mazmo_profile))  # type: ignore[arg-type]
    ).first()
    if not guest:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"No guest with Mazmo handle '{mazmo_handle}' found in this organization. "
                f"They may not have RSVPed to any of its meetups yet, or may not have a Mazmo "
                f"account at all. Use POST /organizations/{org_id}/guests/mazmo to register them by handle, "
                f"or POST /organizations/{org_id}/guests/manual if they don't use Mazmo."
            ),
        )
    return guest


# -- Link an existing guest to a Mazmo account -------------------------------------


@router.patch(
    "/{guest_id:uuid}/link-mazmo",
    response_model=GuestPublic,
    summary="Link an existing guest to a Mazmo account",
    responses=with_token_errors(LINK_MAZMO_RESPONSES, GUESTS_EDIT_MAZMO, "Link an existing guest to a Mazmo account"),
)
async def link_guest_to_mazmo(
    org_id: uuid.UUID,
    guest_id: uuid.UUID,
    request: Annotated[LinkMazmoRequest, Body(openapi_examples=LINK_MAZMO_REQUEST_EXAMPLES)],
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(GUESTS_EDIT_MAZMO),
    settings: Settings = Depends(get_settings),
) -> Guest:
    """
    Attach a Mazmo account to a guest created without one.

    Overwrites mazmo_user_id, mazmo_handle, and displayname with the
    Mazmo profile data. instagram_username is left untouched.

    If the incoming Mazmo displayname differs from the guest's previous
    value, writes a GuestDisplaynameHistory row (source=MAZMO_LINK) and
    an EventLog(GUEST_DISPLAYNAME_CHANGED) entry, alongside the existing
    EventLog(GUEST_MAZMO_LINKED) - same commit, same timestamp.

    Also upserts the account's MazmoProfile (avatar, age, gender,
    pronoun, mazmo_suspended, mazmo_banned) from the same Mazmo lookup
    response - unconditionally, not just when the displayname changed,
    and without any extra call to Mazmo. Same commit as everything else.
    An account Mazmo anonymized keeps its last known avatar, age, gender
    and pronoun.

    Returns 404 if the guest doesn't exist in this organization.
    Returns 409 (detail string) if the guest is already linked. Returns
    409 {"code": "mazmo_taken", "guest_id": ...} if the Mazmo account
    belongs to another guest of this organization: the client can offer
    to merge the two (POST .../guests/{keep_id}/merge). Guests of other
    organizations never conflict.
    """
    guest = get_guest_in_org_or_404(session, org_id, guest_id)

    if guest.mazmo_user_id is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot link: guest '{guest.displayname}' (id={guest_id}) is already "
                f"linked to Mazmo handle '@{guest.mazmo_handle}'. Unlink first via "
                f"PATCH /organizations/{org_id}/guests/{guest_id}/unlink-mazmo if you need to change it."
            ),
        )

    mazmo_user = await _lookup_mazmo_user(settings, request.username, "link")

    existing = _find_guest_by_mazmo_user_id(session, org_id, mazmo_user.mazmo_user_id)
    if existing:
        # Structured so the client can offer to merge the two guests.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "mazmo_taken", "guest_id": str(existing.id)},
        )

    old_displayname = guest.displayname
    guest.mazmo_user_id = mazmo_user.mazmo_user_id
    guest.mazmo_handle = mazmo_user.username
    guest.displayname = mazmo_user.displayname

    now = datetime.now(UTC)
    event = EventLog(
        event_type=EventType.GUEST_MAZMO_LINKED,
        org_id=org_id,
        **actor.actor_ref().event_fields(),
        guest_id=guest.id,
        timestamp=now,
    )

    session.add(guest)
    session.add(event)

    if guest.displayname != old_displayname:
        session.add(
            GuestDisplaynameHistory(
                guest_id=guest.id,
                displayname=guest.displayname,
                source=GuestDisplaynameSource.MAZMO_LINK,
                **actor.actor_ref().event_fields(),
                recorded_at=now,
            )
        )
        session.add(
            EventLog(
                event_type=EventType.GUEST_DISPLAYNAME_CHANGED,
                org_id=org_id,
                **actor.actor_ref().event_fields(),
                guest_id=guest.id,
                timestamp=now,
                reason=f"Displayname changed from '{old_displayname[:200]}' to '{guest.displayname[:200]}'",
            )
        )

    _upsert_profile_and_commit(
        session,
        mazmo_user,
        now,
        conflict_detail=(
            f"Cannot link: mazmo_user_id={mazmo_user.mazmo_user_id} was linked to "
            f"another guest of this organization by a concurrent request. Look it up via "
            f"GET /organizations/{org_id}/guests/by-mazmo-handle/{mazmo_user.username} to see who has it now."
        ),
    )
    session.refresh(guest)

    log.info(
        "Guest linked to Mazmo",
        **actor.log_fields("staff"),
        org_id=str(org_id),
        guest_id=str(guest.id),
        mazmo_handle=guest.mazmo_handle,
    )

    return guest


# -- Unlink a guest's Mazmo account -----------------------------------------------


@router.patch(
    "/{guest_id:uuid}/unlink-mazmo",
    response_model=GuestPublic,
    summary="Unlink a guest's Mazmo account",
    responses=with_token_errors(UNLINK_MAZMO_RESPONSES, GUESTS_EDIT, "Unlink a guest's Mazmo account"),
)
async def unlink_guest_mazmo(
    org_id: uuid.UUID,
    guest_id: uuid.UUID,
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(GUESTS_EDIT),
) -> Guest:
    """
    Detach a guest's Mazmo account, e.g. to undo a link made by mistake.

    displayname is NOT reverted to any prior value - it stays as whatever
    it was, and can be corrected afterward via
    PATCH /organizations/{org_id}/guests/{guest_id}. The freed
    mazmo_user_id can be linked to this guest again, or to a different
    guest of this organization.

    The account's MazmoProfile is kept: it belongs to the Mazmo account,
    and guests of other organizations may use it.

    Returns 404 if the guest doesn't exist in this organization.
    Returns 409 if the guest is not currently linked.
    Returns 409 if the guest has an active ban in this organization - see
    the ban-evasion guard below for why this is blocked.
    """
    guest = get_guest_in_org_or_404(session, org_id, guest_id)

    if guest.mazmo_user_id is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(f"Cannot unlink: guest '{guest.displayname}' (id={guest_id}) is not linked to a Mazmo account."),
        )

    # Ban-evasion guard.
    #
    # An active ban survives the unlink itself - the OrganizationBan row is
    # untouched by this endpoint. The danger is what unlinking enables next:
    # once mazmo_user_id/mazmo_handle are cleared, that Mazmo account is no
    # longer claimed by any guest of this org, so
    # POST /organizations/{org_id}/guests/mazmo with the SAME handle creates
    # a brand-new guest with no ban, who can check in at the door. Banning
    # requires org ADMIN, but this endpoint only requires membership, so
    # without this check any staff member could undo an admin's ban.
    #
    # Only this org's ban matters: a guest of another org with the same
    # Mazmo account is a separate row that keeps its own link and its own
    # ban, so unlinking here frees nothing there. Checking other orgs would
    # also tell this org that the person is banned elsewhere.
    active_ban = session.exec(
        select(OrganizationBan).where(OrganizationBan.org_id == org_id, OrganizationBan.guest_id == guest_id)
    ).first()
    if active_ban:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot unlink: guest '{guest.displayname}' (id={guest_id}) has an active ban "
                f"in this organization (reason: '{redact_phone_in_reason(active_ban.reason)}'). "
                f"Unlinking is blocked because it would free Mazmo handle "
                f"'@{guest.mazmo_handle}' to be re-registered via POST /organizations/{org_id}/guests/mazmo "
                f"as a brand-new, unbanned guest. "
                f"If you genuinely need to unlink, first unban them via "
                f"PATCH /organizations/{org_id}/guests/{guest_id}/unban, then retry."
            ),
        )

    previous_mazmo_user_id = guest.mazmo_user_id
    guest.mazmo_user_id = None
    guest.mazmo_handle = None

    event = EventLog(
        event_type=EventType.GUEST_MAZMO_UNLINKED,
        org_id=org_id,
        **actor.actor_ref().event_fields(),
        guest_id=guest.id,
    )

    session.add(guest)
    session.add(event)
    session.commit()
    session.refresh(guest)

    log.info(
        "Guest unlinked from Mazmo",
        **actor.log_fields("staff"),
        org_id=str(org_id),
        guest_id=str(guest.id),
        previous_mazmo_user_id=previous_mazmo_user_id,
    )

    return guest


# -- Edit guest -------------------------------------------------------------------


def _normalize_phone_or_422(raw: str | None) -> str | None:
    """None clears the phone; anything else must normalize to E.164."""
    if raw is None:
        return None
    try:
        return normalize_phone(raw)
    except InvalidPhoneError:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="invalid_phone") from None


def _normalize_telegram_or_422(raw: str | None) -> str | None:
    """None clears the handle; anything else must follow Telegram's rules."""
    if raw is None:
        return None
    try:
        return normalize_telegram(raw)
    except InvalidTelegramError:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="invalid_telegram") from None


def _phone_owner_id(
    session: Session, org_id: uuid.UUID, phone: str, *, exclude_guest_id: uuid.UUID
) -> uuid.UUID | None:
    """The id of the other guest of the org with this phone, if any."""
    # no_autoflush: after a failed commit the guest's own pending change is still in the session.
    with session.no_autoflush:
        return session.exec(
            select(Guest.id).where(Guest.org_id == org_id, Guest.phone == phone, Guest.id != exclude_guest_id)
        ).first()


def _phone_taken(owner_id: uuid.UUID) -> HTTPException:
    """409 naming the guest that has the number, so Velvet can offer to merge the two."""
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={"code": "phone_taken", "guest_id": str(owner_id)},
    )


@router.patch(
    "/{guest_id:uuid}",
    response_model=GuestPublic,
    summary="Edit a guest's displayname, phone, Instagram and Telegram handles",
    responses=with_token_errors(
        UPDATE_GUEST_RESPONSES, GUESTS_EDIT, "Edit a guest's displayname, phone, Instagram and Telegram handles"
    ),
)
async def update_guest(
    org_id: uuid.UUID,
    guest_id: uuid.UUID,
    payload: Annotated[UpdateGuestRequest, Body(openapi_examples=UPDATE_GUEST_REQUEST_EXAMPLES)],
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(GUESTS_EDIT),
) -> Guest:
    """
    Edit a guest's displayname, instagram_username, phone and/or telegram_username.

    A key omitted from the request body is left untouched. A key sent
    explicitly as null clears it - but only for instagram_username, phone
    and telegram_username.
    displayname is typed str | None on the request schema, so the schema
    itself accepts {"displayname": null} without a 422; it is this
    function's own guard (payload.displayname is not None) that silently
    ignores an explicit null for displayname instead of clearing it,
    because Guest.displayname is non-nullable and cannot actually be
    cleared. This distinction uses payload.model_fields_set, since
    payload.instagram_username is None in both the "omitted" and
    "explicitly cleared" cases.

    mazmo_user_id and mazmo_handle cannot be changed here - use
    link-mazmo/unlink-mazmo for that.

    A real displayname change (new value differs from the current one)
    writes a GuestDisplaynameHistory row (source=MANUAL_EDIT) and an
    EventLog(GUEST_DISPLAYNAME_CHANGED) entry, in the same commit as the
    guest update. Omitting displayname, or "changing" it to its current
    value, writes neither - only a real change is audited.

    phone is normalized to E.164 (422 "invalid_phone" if it is not a
    usable number). A real change (or clearing it) takes the org lock
    first, so it never races an approval creating a guest with the same
    number, then answers 409 phone_taken with the owner's id if another
    guest of the org has it, and writes EventLog(GUEST_PHONE_CHANGED)
    with the number masked. The same number in another format is no change.

    telegram_username is normalized like a registration's (422
    "invalid_telegram" if it breaks Telegram's rules). It is not unique: a
    real change writes EventLog(GUEST_TELEGRAM_CHANGED) with the previous
    handle.

    Sending the phone, instagram_username or telegram_username key at all
    (null clears) takes guests:contact (an API token: contact:edit): 403 "contact_admin_only" otherwise.
    """
    if payload.model_fields_set & {"phone", "instagram_username", "telegram_username"}:
        _require_contact_access(actor)
    guest = get_guest_in_org_or_404(session, org_id, guest_id)

    telegram_set = "telegram_username" in payload.model_fields_set
    new_telegram = _normalize_telegram_or_422(payload.telegram_username) if telegram_set else None
    if telegram_set and new_telegram != guest.telegram_username:
        # An approval writes the handle under the lock: wait for one in flight and reload the
        # column, before anything else changes, so the refresh has nothing pending to flush.
        lock_org(session, org_id)
        session.refresh(guest, attribute_names=["telegram_username"])

    phone_changed = False
    if "phone" in payload.model_fields_set:
        new_phone = _normalize_phone_or_422(payload.phone)
        if new_phone != guest.phone:
            lock_org(session, org_id)
            if new_phone is not None:
                owner_id = _phone_owner_id(session, org_id, new_phone, exclude_guest_id=guest.id)
                if owner_id is not None:
                    raise _phone_taken(owner_id)
            guest.phone = new_phone
            phone_changed = True
            session.add(
                EventLog(
                    event_type=EventType.GUEST_PHONE_CHANGED,
                    org_id=org_id,
                    **actor.actor_ref().event_fields(),
                    guest_id=guest.id,
                    reason=f"Phone set to {mask_phone(new_phone)}" if new_phone else "Phone cleared",
                )
            )

    if "displayname" in payload.model_fields_set and payload.displayname is not None:
        if payload.displayname != guest.displayname:
            old_displayname = guest.displayname
            guest.displayname = payload.displayname
            now = datetime.now(UTC)
            session.add(
                GuestDisplaynameHistory(
                    guest_id=guest.id,
                    displayname=guest.displayname,
                    source=GuestDisplaynameSource.MANUAL_EDIT,
                    **actor.actor_ref().event_fields(),
                    recorded_at=now,
                )
            )
            session.add(
                EventLog(
                    event_type=EventType.GUEST_DISPLAYNAME_CHANGED,
                    org_id=org_id,
                    **actor.actor_ref().event_fields(),
                    guest_id=guest.id,
                    timestamp=now,
                    reason=f"Displayname changed from '{old_displayname[:200]}' to '{guest.displayname[:200]}'",
                )
            )
    if "instagram_username" in payload.model_fields_set:
        guest.instagram_username = payload.instagram_username
    if telegram_set and new_telegram != guest.telegram_username:
        session.add(
            EventLog(
                event_type=EventType.GUEST_TELEGRAM_CHANGED,
                org_id=org_id,
                **actor.actor_ref().event_fields(),
                guest_id=guest.id,
                reason=telegram_change_reason(guest.telegram_username, new_telegram),
            )
        )
        guest.telegram_username = new_telegram

    session.add(guest)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        # A guest got the number after the check above, by a path outside the org lock.
        if not phone_changed or guest.phone is None or violated_constraint(exc) != GUEST_ORG_PHONE_UNIQUE_CONSTRAINT:
            raise
        owner_id = _phone_owner_id(session, org_id, guest.phone, exclude_guest_id=guest.id)
        if owner_id is None:
            raise
        raise _phone_taken(owner_id) from None
    session.refresh(guest)

    log.info(
        "Guest updated",
        **actor.log_fields("staff"),
        org_id=str(org_id),
        guest_id=str(guest.id),
        fields=sorted(payload.model_fields_set),
        phone=mask_phone(guest.phone) if phone_changed and guest.phone else None,
    )

    return guest


# -- Merge two guests -------------------------------------------------------------


def _merge_reason(
    absorb_name: str,
    absorb_id: uuid.UUID,
    summary: MergeSummary,
    phone: str | None,
    telegram: str | None,
    dropped_telegram: str | None,
) -> str:
    """
    GUESTS_MERGED reason: enough to undo the merge by hand, never the full phone.

    Telegram handles go whole, like in a Telegram change: the one keep took
    from absorb, or absorb's own when keep kept a different one.
    """
    labels = {"phone": f"phone {mask_phone(phone)}" if phone else "phone", "telegram_username": f"telegram @{telegram}"}
    taken = [labels.get(field, field) for field in summary.fields_from_absorb]
    dropped = f" Telegram dropped: @{dropped_telegram}." if dropped_telegram else ""
    return (
        f"Merged guest '{absorb_name[:80]}' (id={absorb_id}) into this guest. "
        f"From absorbed: {', '.join(taken) or 'nothing'}.{dropped} "
        f"RSVPs moved: {summary.rsvps_moved}, combined: {summary.rsvps_combined}. Ban: {summary.ban}."
    )[:500]


@router.post(
    "/{keep_id:uuid}/merge",
    response_model=GuestPublic,
    summary="Merge another guest of the org into this one",
    responses=with_token_errors(MERGE_GUESTS_RESPONSES, GUESTS_MERGE, "Merge another guest of the org into this one"),
)
async def merge_guest(
    org_id: uuid.UUID,
    keep_id: uuid.UUID,
    payload: Annotated[MergeGuestsRequest, Body(openapi_examples=MERGE_GUESTS_REQUEST_EXAMPLES)],
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(GUESTS_MERGE),
) -> Guest:
    """
    Move everything of absorb_id to keep_id and delete absorb_id, in one commit.

    For the person who came through the website and then got a second
    guest from the Mazmo sync. keep takes absorb's Mazmo account, phone,
    Instagram and Telegram when it has none (its displayname stays), and every RSVP,
    ban, displayname history row and event of absorb (see
    app.services.guest_merge for how shared meetups and two bans combine).

    Runs under the org lock, so it never interleaves with a sync of the
    org. 409 {"code": "merge_conflict", "field": ...} if both guests have
    a different Mazmo account or phone; 422 if both ids are the same; 404
    if either guest is not of this org. Writes EventLog(GUESTS_MERGED) on
    keep with what was combined, and absorb's Telegram handle when keep
    kept a different one (redacted for staff, like a Telegram change).
    """
    lock_org(session, org_id)
    if keep_id == payload.absorb_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"Cannot merge: keep and absorb are the same guest (id={keep_id}). "
                f"Pick the duplicate guest of this organization as absorb_id."
            ),
        )
    # Read after the lock: they reflect any sync that finished before it.
    keep = get_guest_in_org_or_404(session, org_id, keep_id)
    absorb = get_guest_in_org_or_404(session, org_id, payload.absorb_id)
    absorb_id, absorb_name, absorb_phone = absorb.id, absorb.displayname, absorb.phone
    absorb_telegram = absorb.telegram_username
    dropped_telegram = absorb_telegram if keep.telegram_username not in (None, absorb_telegram) else None

    try:
        summary = merge_guests(session, org_id=org_id, keep=keep, absorb=absorb)
    except MergeConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "merge_conflict", "field": exc.field},
        ) from None

    session.add(
        EventLog(
            event_type=EventType.GUESTS_MERGED,
            org_id=org_id,
            **actor.actor_ref().event_fields(),
            guest_id=keep.id,
            reason=_merge_reason(absorb_name, absorb_id, summary, absorb_phone, absorb_telegram, dropped_telegram),
        )
    )
    session.commit()
    session.refresh(keep)

    log.info(
        "Guests merged",
        **actor.log_fields("staff"),
        org_id=str(org_id),
        keep_id=str(keep.id),
        absorb_id=str(absorb_id),
        rsvps_moved=summary.rsvps_moved,
        rsvps_combined=summary.rsvps_combined,
        ban=summary.ban,
        fields_from_absorb=list(summary.fields_from_absorb),
    )

    return keep


# -- Get a guest's displayname history ---------------------------------------------


@router.get(
    "/{guest_id:uuid}/displayname-history",
    response_model=GuestDisplaynameHistoryListResponse,
    summary="Get a guest's full displayname history",
    responses=with_token_errors(
        GET_DISPLAYNAME_HISTORY_RESPONSES, GUESTS_READ, "Get a guest's full displayname history"
    ),
)
async def get_guest_displayname_history(
    org_id: uuid.UUID,
    guest_id: uuid.UUID,
    session: Session = Depends(get_session),
    _actor: OrgActor = Depends(GUESTS_READ),
) -> GuestDisplaynameHistoryListResponse:
    """
    Get the full displayname history for a guest of this organization, newest first.

    Not paginated: a displayname changes rarely over a guest's lifetime,
    so the complete list is always returned. A guest with no changes
    since creation still has exactly one row (its initial value) - never
    an empty list, since every guest creation path writes one.
    """
    get_guest_in_org_or_404(session, org_id, guest_id)

    rows = session.exec(
        select(GuestDisplaynameHistory)
        .where(GuestDisplaynameHistory.guest_id == guest_id)
        .options(
            selectinload(GuestDisplaynameHistory.actor),  # type: ignore[arg-type]
            selectinload(GuestDisplaynameHistory.actor_token),  # type: ignore[arg-type]
        )
        .order_by(GuestDisplaynameHistory.recorded_at.desc())  # type: ignore[union-attr]
    ).all()

    return GuestDisplaynameHistoryListResponse(
        total=len(rows),
        history=[
            GuestDisplaynameHistoryPublic(
                displayname=row.displayname,
                source=row.source,
                recorded_at=row.recorded_at,
                actor=EventActorPublic.model_validate(row.actor) if row.actor else None,
                actor_token=(
                    EventActorTokenPublic(id=row.actor_token.id, name=row.actor_token.name) if row.actor_token else None
                ),
            )
            for row in rows
        ],
    )
