"""
Organizations router

POST   /organizations/                                   -> create org (SITE_ADMIN)
GET    /organizations/                                   -> list orgs (SITE_ADMIN)
GET    /organizations/{org_id}                           -> get org (site_admin or member; token: organization:read)
PATCH  /organizations/{org_id}                           -> update org name/slug (SITE_ADMIN)
POST   /organizations/{org_id}/members/{user_id}         -> add member with a role (members:manage)
PATCH  /organizations/{org_id}/members/{user_id}         -> change member role (members:manage)
DELETE /organizations/{org_id}/members/{user_id}         -> remove member (members:manage)
GET    /organizations/{org_id}/members                   -> list members (members:manage; token: members:read)
GET    /organizations/{org_id}/guests/banned             -> list banned guests in org (org member; token: bans:read)
GET    /organizations/{org_id}/guests/{id}/meetups       -> a guest's meetups, attendance (member; token: guests:read)
PATCH  /organizations/{org_id}/guests/{id}/ban           -> ban a guest in org (guests:ban; token: bans:edit)
PATCH  /organizations/{org_id}/guests/{id}/unban         -> unban a guest in org (guests:ban; token: bans:edit)
GET    /organizations/{org_id}/geocode                   -> address search (meetups:manage; token: meetups:edit)
"""

import uuid
from datetime import UTC, datetime
from typing import Annotated

import structlog
from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from pydantic import StringConstraints
from sqlalchemy.orm import selectinload
from sqlmodel import Session, select

from app.core.config import Settings, get_settings
from app.core.contact import contact_scope, contact_scope_user, redact_phone_in_reason
from app.core.database import get_session
from app.core.deps import (
    OrgAccess,
    OrgActor,
    get_org_access,
    get_site_admin,
    require_org_access,
    require_org_permission,
)
from app.core.permissions import OrgPermission
from app.core.token_permissions import ApiTokenPermission
from app.models.models import (
    EventLog,
    EventType,
    Guest,
    GuestType,
    Organization,
    OrganizationBan,
    OrgRole,
    OrgRoleRow,
    User,
    UserOrganization,
)
from app.openapi_examples.api_tokens_examples import with_token_errors
from app.openapi_examples.organizations_examples import (
    ADD_MEMBER_REQUEST_EXAMPLES,
    ADD_MEMBER_RESPONSES,
    BAN_GUEST_REQUEST_EXAMPLES,
    BAN_GUEST_RESPONSES,
    CREATE_ORG_REQUEST_EXAMPLES,
    CREATE_ORG_RESPONSES,
    GEOCODE_RESPONSES,
    GET_GUEST_MEETUPS_IN_ORG_RESPONSES,
    GET_ORG_RESPONSES,
    LIST_BANNED_IN_ORG_RESPONSES,
    LIST_ORG_MEMBERS_RESPONSES,
    LIST_ORGS_RESPONSES,
    REMOVE_MEMBER_RESPONSES,
    UNBAN_GUEST_RESPONSES,
    UPDATE_MEMBER_ROLE_REQUEST_EXAMPLES,
    UPDATE_MEMBER_ROLE_RESPONSES,
    UPDATE_ORG_REQUEST_EXAMPLES,
    UPDATE_ORG_RESPONSES,
)
from app.routers.guest_access import get_guest_in_org_or_404, get_org_or_404
from app.schemas import (
    AddOrgMemberRequest,
    BanGuestRequest,
    BannedGuestListResponse,
    BannedGuestPublic,
    CheckedInByPublic,
    GeocodeResult,
    GuestAttendanceSummary,
    GuestMazmoProfilePublic,
    GuestMeetupAttendanceListResponse,
    GuestMeetupAttendancePublic,
    GuestPublic,
    OrgCreate,
    OrgListResponse,
    OrgMemberListResponse,
    OrgMemberPublic,
    OrgPublic,
    OrgUpdate,
)
from app.schemas.events import EventActorTokenPublic
from app.services.attendance import list_guest_attendance, summarize_attendance
from app.services.geocoding import (
    GEOCODING_TIMEOUT_DETAIL,
    GEOCODING_UNAVAILABLE_DETAIL,
    GeocodingTimeoutError,
    GeocodingUnavailableError,
    PhotonClient,
)
from app.services.org_lock import lock_org
from app.services.org_role_admin import (
    LastAdminError,
    PermissionEscalationError,
    RoleNotFoundError,
    add_member,
    change_member_role,
    find_member_role,
    remove_member,
)
from app.services.org_roles import ensure_system_roles

log = structlog.get_logger(__name__)
router = APIRouter(tags=["organizations"])

# Routes users and API tokens may call (token scopes spec 6.5). The other org routes are only for users.
ORGANIZATION_READ = require_org_access(None, ApiTokenPermission.ORGANIZATION_READ)
MEMBERS_READ = require_org_access(OrgPermission.MEMBERS_MANAGE, ApiTokenPermission.MEMBERS_READ)
BANS_READ = require_org_access(None, ApiTokenPermission.BANS_READ)
BANS_EDIT = require_org_access(OrgPermission.GUESTS_BAN, ApiTokenPermission.BANS_EDIT)
GUESTS_READ = require_org_access(None, ApiTokenPermission.GUESTS_READ)
# geocode calls Photon: it counts in a token's external quota.
GEOCODE = require_org_access(OrgPermission.MEETUPS_MANAGE, ApiTokenPermission.MEETUPS_EDIT, external=1)


# ── Create org ────────────────────────────────────────────────────────────────


@router.post(
    "/organizations/",
    response_model=OrgPublic,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new organization",
    responses=CREATE_ORG_RESPONSES,
)
async def create_organization(
    payload: Annotated[OrgCreate, Body(openapi_examples=CREATE_ORG_REQUEST_EXAMPLES)],
    session: Session = Depends(get_session),
    admin: User = Depends(get_site_admin),
) -> Organization:
    """Create a new organization. Only SITE_ADMIN can do this."""
    existing_name = session.exec(select(Organization).where(Organization.name == payload.name)).first()
    if existing_name:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot create organization: name '{payload.name}' is already taken.",
        )

    existing_slug = session.exec(select(Organization).where(Organization.slug == payload.slug)).first()
    if existing_slug:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot create organization: slug '{payload.slug}' is already taken.",
        )

    org = Organization(name=payload.name, slug=payload.slug, created_by_id=admin.id)
    session.add(org)
    # No lock_org: nobody can see the org until this commit.
    ensure_system_roles(session, org.id)
    session.commit()
    session.refresh(org)

    log.info("Organization created", org_id=str(org.id), slug=org.slug, admin=admin.username)
    return org


# ── List orgs ─────────────────────────────────────────────────────────────────


@router.get(
    "/organizations/",
    response_model=OrgListResponse,
    summary="List all organizations",
    responses=LIST_ORGS_RESPONSES,
)
async def list_organizations(
    session: Session = Depends(get_session),
    _admin: User = Depends(get_site_admin),
) -> OrgListResponse:
    """List all organizations. Only SITE_ADMIN can see all orgs."""
    orgs = session.exec(select(Organization).order_by(Organization.name)).all()  # type: ignore[attr-defined]
    return OrgListResponse(total=len(orgs), organizations=[OrgPublic.model_validate(o) for o in orgs])


# ── Get single org ────────────────────────────────────────────────────────────


@router.get(
    "/organizations/{org_id}",
    dependencies=[Depends(contact_scope)],
    response_model=OrgPublic,
    summary="Get a single organization",
    responses=with_token_errors(GET_ORG_RESPONSES, ORGANIZATION_READ, "Get a single organization"),
)
async def get_organization(
    org_id: uuid.UUID,
    session: Session = Depends(get_session),
    _actor: OrgActor = Depends(ORGANIZATION_READ),
) -> Organization:
    """Get an organization. Available to members, SITE_ADMIN and API tokens with organization:read."""
    org = session.get(Organization, org_id)
    if not org:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Organization {org_id} not found.",
        )
    return org


# ── Update org ───────────────────────────────────────────────────────────────


@router.patch(
    "/organizations/{org_id}",
    dependencies=[Depends(contact_scope_user)],
    response_model=OrgPublic,
    summary="Update an organization's name and/or slug",
    responses=UPDATE_ORG_RESPONSES,
)
async def update_organization(
    org_id: uuid.UUID,
    payload: Annotated[OrgUpdate, Body(openapi_examples=UPDATE_ORG_REQUEST_EXAMPLES)],
    session: Session = Depends(get_session),
    admin: User = Depends(get_site_admin),
) -> Organization:
    """Update name and/or slug of an organization. Only SITE_ADMIN can do this."""
    org = get_org_or_404(session, org_id)

    if payload.name is not None and payload.name != org.name:
        existing = session.exec(select(Organization).where(Organization.name == payload.name)).first()
        if existing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot update organization: name '{payload.name}' is already taken.",
            )
        org.name = payload.name

    if payload.slug is not None and payload.slug != org.slug:
        existing = session.exec(select(Organization).where(Organization.slug == payload.slug)).first()
        if existing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot update organization: slug '{payload.slug}' is already taken.",
            )
        org.slug = payload.slug

    session.add(org)
    session.commit()
    session.refresh(org)

    log.info("Organization updated", org_id=str(org_id), name=org.name, slug=org.slug, admin=admin.username)
    return org


# ── List members ──────────────────────────────────────────────────────────────


def _member_out(membership: UserOrganization, role: OrgRoleRow, username: str) -> OrgMemberPublic:
    return OrgMemberPublic(
        user_id=membership.user_id,
        org_id=membership.org_id,
        role=role.legacy_role,
        username=username,
        role_id=role.id,
        role_name=role.name,
        role_system_key=OrgRole(role.system_key) if role.system_key is not None else None,
    )


def _get_membership_or_404(session: Session, org_id: uuid.UUID, user_id: int) -> UserOrganization:
    membership = session.exec(
        select(UserOrganization).where(UserOrganization.user_id == user_id).where(UserOrganization.org_id == org_id)
    ).first()
    if not membership:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"Cannot find member: user {user_id} is not a member of organization {org_id}. "
                f"List its members with GET /organizations/{org_id}/members."
            ),
        )
    return membership


def _find_role(session: Session, org_id: uuid.UUID, payload: AddOrgMemberRequest, access: OrgAccess) -> OrgRoleRow:
    try:
        return find_member_role(
            session, org_id, role_id=payload.role_id, legacy=payload.role, editor=access.permissions
        )
    except RoleNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
    except PermissionEscalationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from None


@router.get(
    "/organizations/{org_id}/members",
    dependencies=[Depends(contact_scope)],
    response_model=OrgMemberListResponse,
    summary="List members of an organization",
    responses=with_token_errors(LIST_ORG_MEMBERS_RESPONSES, MEMBERS_READ, "List members of an organization"),
)
async def list_org_members(
    org_id: uuid.UUID,
    session: Session = Depends(get_session),
    _actor: OrgActor = Depends(MEMBERS_READ),
) -> OrgMemberListResponse:
    """List all members of an organization with their org roles."""
    get_org_or_404(session, org_id)
    memberships = session.exec(
        select(UserOrganization)
        .where(UserOrganization.org_id == org_id)
        .options(selectinload(UserOrganization.user), selectinload(UserOrganization.role_row))  # type: ignore[arg-type]
    ).all()
    return OrgMemberListResponse(
        total=len(memberships),
        members=[_member_out(m, m.role_row, m.user.username) for m in memberships],
    )


# ── Add member ────────────────────────────────────────────────────────────────


@router.post(
    "/organizations/{org_id}/members/{user_id}",
    dependencies=[Depends(contact_scope_user)],
    response_model=OrgMemberPublic,
    status_code=status.HTTP_201_CREATED,
    summary="Add a user to an organization",
    responses=ADD_MEMBER_RESPONSES,
)
async def add_org_member(
    org_id: uuid.UUID,
    user_id: int,
    payload: Annotated[AddOrgMemberRequest, Body(openapi_examples=ADD_MEMBER_REQUEST_EXAMPLES)],
    session: Session = Depends(get_session),
    admin: User = Depends(require_org_permission(OrgPermission.MEMBERS_MANAGE)),
    access: OrgAccess = Depends(get_org_access),
) -> OrgMemberPublic:
    """
    Add a user to an organization with a role: role_id (any role of the org) or the legacy role.

    Writes EventLog(ORG_MEMBER_ADDED) in the same commit. 404 for a role that is not of the org.
    """
    lock_org(session, org_id)
    get_org_or_404(session, org_id)

    target = session.get(User, user_id)
    if not target:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"User {user_id} not found.",
        )

    existing = session.exec(
        select(UserOrganization).where(UserOrganization.user_id == user_id).where(UserOrganization.org_id == org_id)
    ).first()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"User '{target.username}' is already a member of this organization "
                f"with role '{existing.role_row.name}'. Use PATCH to change their role."
            ),
        )

    role = _find_role(session, org_id, payload, access)
    membership = add_member(session, org_id, user=target, role=role, actor_id=admin.id)
    session.commit()

    log.info("Org member added", org_id=str(org_id), user=target.username, role_id=str(role.id), admin=admin.username)
    return _member_out(membership, role, target.username)


# ── Change member role ────────────────────────────────────────────────────────


@router.patch(
    "/organizations/{org_id}/members/{user_id}",
    dependencies=[Depends(contact_scope_user)],
    response_model=OrgMemberPublic,
    summary="Change a member's org role",
    responses=UPDATE_MEMBER_ROLE_RESPONSES,
)
async def update_org_member_role(
    org_id: uuid.UUID,
    user_id: int,
    payload: Annotated[AddOrgMemberRequest, Body(openapi_examples=UPDATE_MEMBER_ROLE_REQUEST_EXAMPLES)],
    session: Session = Depends(get_session),
    admin: User = Depends(require_org_permission(OrgPermission.MEMBERS_MANAGE)),
    access: OrgAccess = Depends(get_org_access),
) -> OrgMemberPublic:
    """
    Give a member another role of the organization.

    Writes EventLog(ORG_MEMBER_ROLE_CHANGED) in the same commit, and nothing if the role
    does not change. 409 if the member is the last active admin and the new role is not ADMIN.
    """
    lock_org(session, org_id)
    membership = _get_membership_or_404(session, org_id, user_id)
    role = _find_role(session, org_id, payload, access)
    try:
        changed = change_member_role(session, membership, role=role, actor_id=admin.id)
    except LastAdminError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    if changed:
        session.commit()
        log.info(
            "Org member role updated", org_id=str(org_id), user_id=user_id, role_id=str(role.id), admin=admin.username
        )
    return _member_out(membership, role, membership.user.username)


# ── Remove member ─────────────────────────────────────────────────────────────


@router.delete(
    "/organizations/{org_id}/members/{user_id}",
    dependencies=[Depends(contact_scope_user)],
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a user from an organization",
    responses=REMOVE_MEMBER_RESPONSES,
)
async def remove_org_member(
    org_id: uuid.UUID,
    user_id: int,
    session: Session = Depends(get_session),
    admin: User = Depends(require_org_permission(OrgPermission.MEMBERS_MANAGE)),
) -> None:
    """
    Remove a user from an organization. Writes EventLog(ORG_MEMBER_REMOVED) in the same commit.

    409 if the member is the last active admin of the organization.
    """
    lock_org(session, org_id)
    membership = _get_membership_or_404(session, org_id, user_id)
    try:
        remove_member(session, membership, actor_id=admin.id)
    except LastAdminError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    session.commit()

    log.info("Org member removed", org_id=str(org_id), user_id=user_id, admin=admin.username)


# ── List banned guests ────────────────────────────────────────────────────────


@router.get(
    "/organizations/{org_id}/guests/banned",
    dependencies=[Depends(contact_scope)],
    response_model=BannedGuestListResponse,
    summary="List all banned guests in this organization",
    responses=with_token_errors(LIST_BANNED_IN_ORG_RESPONSES, BANS_READ, "List all banned guests in this organization"),
)
async def list_banned_guests(
    org_id: uuid.UUID,
    session: Session = Depends(get_session),
    _actor: OrgActor = Depends(BANS_READ),
) -> BannedGuestListResponse:
    """List all guests currently banned in this organization."""
    get_org_or_404(session, org_id)

    bans = session.exec(
        select(OrganizationBan)
        .where(OrganizationBan.org_id == org_id)
        .options(
            selectinload(OrganizationBan.guest).selectinload(Guest.mazmo_profile),  # type: ignore[arg-type]
            selectinload(OrganizationBan.banned_by),  # type: ignore[arg-type]
            selectinload(OrganizationBan.banned_by_token),  # type: ignore[arg-type]
        )
    ).all()

    guests = [_to_banned_guest_public(ban.guest, ban) for ban in bans]

    return BannedGuestListResponse(total=len(guests), guests=guests)


# -- A guest's meetups and attendance -----------------------------------------


@router.get(
    "/organizations/{org_id}/guests/{guest_id:uuid}/meetups",
    dependencies=[Depends(contact_scope)],
    response_model=GuestMeetupAttendanceListResponse,
    summary="List the meetups of this organization a guest signed up for, with attendance",
    responses=with_token_errors(
        GET_GUEST_MEETUPS_IN_ORG_RESPONSES,
        GUESTS_READ,
        "List the meetups of this organization a guest signed up for, with attendance",
    ),
)
async def list_guest_meetups(
    org_id: uuid.UUID,
    guest_id: uuid.UUID,
    session: Session = Depends(get_session),
    _actor: OrgActor = Depends(GUESTS_READ),
) -> GuestMeetupAttendanceListResponse:
    """
    Every meetup of this organization the guest signed up for on Mazmo or
    was checked in to as a walk-in, newest first, each with its attendance
    status, plus totals. Meetups of other organizations never appear.

    A meetup only counts as a NO_SHOW once it is finalized; before that a
    guest who has not arrived is UPCOMING. Cancelling is not a no-show.
    The rule lives in app.services.attendance.

    Returns 404 if the organization doesn't exist or the guest isn't in it. A guest
    with no RSVPs in this organization gets an empty list.
    """
    get_org_or_404(session, org_id)
    get_guest_in_org_or_404(session, org_id, guest_id)

    attendance = list_guest_attendance(session, org_id, guest_id)
    counts = summarize_attendance(a.status for a in attendance)

    return GuestMeetupAttendanceListResponse(
        total=len(attendance),
        summary=GuestAttendanceSummary.model_validate(counts),
        meetups=[
            GuestMeetupAttendancePublic(
                meetup_id=a.meetup.id,
                name=a.meetup.name,
                date=a.meetup.date,
                status=a.status,
                rsvp_time=a.rsvp.rsvp_time,
                arrival_time=a.rsvp.arrival_time,
                guest_type=GuestType(a.rsvp.guest_type),
            )
            for a in attendance
        ],
    )


# ── Ban guest ─────────────────────────────────────────────────────────────────


@router.patch(
    "/organizations/{org_id}/guests/{guest_id:uuid}/ban",
    dependencies=[Depends(contact_scope)],
    response_model=BannedGuestPublic,
    summary="Ban a guest in this organization (org admin only)",
    responses=with_token_errors(BAN_GUEST_RESPONSES, BANS_EDIT, "Ban a guest in this organization (org admin only)"),
)
async def ban_guest(
    org_id: uuid.UUID,
    guest_id: uuid.UUID,
    payload: Annotated[BanGuestRequest, Body(openapi_examples=BAN_GUEST_REQUEST_EXAMPLES)],
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(BANS_EDIT),
) -> BannedGuestPublic:
    """
    Ban a guest in this organization. Records who banned (a user, or an API token with bans:edit) and the reason.

    Returns 404 if the guest isn't in this organization.
    Returns 409 if the guest is already banned in this organization.
    """
    get_org_or_404(session, org_id)

    guest = get_guest_in_org_or_404(session, org_id, guest_id)

    existing_ban = session.exec(
        select(OrganizationBan).where(OrganizationBan.org_id == org_id).where(OrganizationBan.guest_id == guest_id)
    ).first()
    if existing_ban:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot ban guest: '{guest.displayname}' (id={guest_id}) "
                f"is already banned in this organization. They were banned on {existing_ban.banned_at} "
                f"for reason: '{redact_phone_in_reason(existing_ban.reason)}'. "
                f"To update the ban reason, unban first via "
                f"PATCH /organizations/{org_id}/guests/{guest_id}/unban, then re-ban."
            ),
        )

    who = actor.actor_ref()
    ban = OrganizationBan(
        org_id=org_id,
        guest_id=guest_id,
        banned_by_id=who.user_id,
        banned_by_token_id=who.token_id,
        banned_at=datetime.now(UTC),
        reason=payload.reason,
    )
    event = EventLog(
        event_type=EventType.BAN,
        **who.event_fields(),
        guest_id=guest_id,
        org_id=org_id,
        reason=payload.reason,
    )

    session.add(ban)
    session.add(event)
    session.commit()
    session.refresh(ban)

    log.info(
        "Guest banned",
        **actor.log_fields("admin"),
        guest=guest.displayname,
        guest_id=str(guest_id),
        org_id=str(org_id),
        reason=payload.reason,
    )

    return _to_banned_guest_public(guest, ban)


# ── Unban guest ───────────────────────────────────────────────────────────────


@router.patch(
    "/organizations/{org_id}/guests/{guest_id:uuid}/unban",
    dependencies=[Depends(contact_scope)],
    response_model=GuestPublic,
    summary="Unban a guest in this organization (org admin only)",
    responses=with_token_errors(
        UNBAN_GUEST_RESPONSES, BANS_EDIT, "Unban a guest in this organization (org admin only)"
    ),
)
async def unban_guest(
    org_id: uuid.UUID,
    guest_id: uuid.UUID,
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(BANS_EDIT),
) -> GuestPublic:
    """
    Unban a guest in this organization. Removes the ban record (history stays in event log).

    Returns 404 if the guest isn't in this organization.
    Returns 409 if the guest is not currently banned in this organization.
    """
    get_org_or_404(session, org_id)

    guest = get_guest_in_org_or_404(session, org_id, guest_id)

    ban = session.exec(
        select(OrganizationBan).where(OrganizationBan.org_id == org_id).where(OrganizationBan.guest_id == guest_id)
    ).first()
    if not ban:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot unban guest: '{guest.displayname}' (id={guest_id}) "
                f"is not currently banned in this organization. "
                f"They may have been unbanned by another admin. "
                f"Check audit trail at GET /organizations/{org_id}/events/guests/{guest_id}."
            ),
        )

    event = EventLog(
        event_type=EventType.UNBAN,
        **actor.actor_ref().event_fields(),
        guest_id=guest_id,
        org_id=org_id,
    )

    session.delete(ban)
    session.add(event)
    session.commit()

    log.info(
        "Guest unbanned",
        **actor.log_fields("admin"),
        guest=guest.displayname,
        guest_id=str(guest_id),
        org_id=str(org_id),
    )

    return GuestPublic.model_validate(guest)


# -- Address search -----------------------------------------------------------


@router.get(
    "/organizations/{org_id}/geocode",
    dependencies=[Depends(contact_scope)],
    response_model=list[GeocodeResult],
    summary="Search addresses in Argentina to set a meetup's location",
    responses=with_token_errors(GEOCODE_RESPONSES, GEOCODE, "Search addresses in Argentina to set a meetup's location"),
)
async def geocode_address(
    org_id: uuid.UUID,
    q: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=3, max_length=200),
        Query(description="Address text to search for"),
    ],
    session: Session = Depends(get_session),
    _actor: OrgActor = Depends(GEOCODE),
    settings: Settings = Depends(get_settings),
) -> list[GeocodeResult]:
    """
    Proxies the query to Photon (OpenStreetMap data), biased toward Buenos
    Aires, and returns at most 5 matches in Argentina, best first. Results
    in other countries are dropped. The query is trimmed before the length
    check, so 3 to 200 characters of real text are required.

    Photon is called at most once per second per process; concurrent
    searches wait their turn. Returns 504 if Photon does not respond in
    time and 502 if it fails or answers with something unreadable; setting
    a location by hand is unaffected.
    """
    get_org_or_404(session, org_id)
    # The session (one pooled connection) stays checked out during the limiter
    # wait and the Photon call. Acceptable: org admins only, the UI debounces
    # searches, and the call is bounded by the 5 s timeout. Releasing it early
    # would mean rollback/close on the request session, which the test
    # fixtures' shared transaction does not tolerate cleanly.
    try:
        async with PhotonClient(settings) as client:
            return await client.search(q)
    except GeocodingTimeoutError as exc:
        log.warning("Address search timed out", org_id=str(org_id), detail=str(exc))
        raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=GEOCODING_TIMEOUT_DETAIL) from exc
    except GeocodingUnavailableError as exc:
        log.warning("Address search failed", org_id=str(org_id), detail=str(exc))
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=GEOCODING_UNAVAILABLE_DETAIL) from exc


# ── Helper ────────────────────────────────────────────────────────────────────


def _to_banned_guest_public(guest: Guest, ban: OrganizationBan) -> BannedGuestPublic:
    """Combine a guest's identity (incl. Mazmo profile snapshot) with its ban row."""
    return BannedGuestPublic(
        id=guest.id,
        mazmo_user_id=guest.mazmo_user_id,
        mazmo_handle=guest.mazmo_handle,
        displayname=guest.displayname,
        instagram_username=guest.instagram_username,
        mazmo_profile=GuestMazmoProfilePublic.model_validate(guest.mazmo_profile) if guest.mazmo_profile else None,
        banned_at=ban.banned_at,
        banned_reason=ban.reason,
        banned_by_id=ban.banned_by_id,
        banned_by=CheckedInByPublic.model_validate(ban.banned_by) if ban.banned_by else None,
        banned_by_token=(
            EventActorTokenPublic(id=ban.banned_by_token.id, name=ban.banned_by_token.name)
            if ban.banned_by_token
            else None
        ),
    )


# Re-export for use in other routers
__all__ = ["OrgRole"]
