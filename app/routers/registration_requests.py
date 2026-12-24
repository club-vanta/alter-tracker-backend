"""
Registration requests router (the org's staff list them; only its admins act)

GET  /organizations/{org_id}/meetups/{meetup_id}/registration-requests                     -> list with signals
POST /organizations/{org_id}/meetups/{meetup_id}/registration-requests/{request_id}/approve -> approve
POST /organizations/{org_id}/meetups/{meetup_id}/registration-requests/{request_id}/reject  -> reject
POST /organizations/{org_id}/meetups/{meetup_id}/registration-requests/{request_id}/contacted -> mark as written to

A request is found by its id, org and meetup together: under any other org
or meetup it answers 404, so admins of one org never decide another's.
"""

import uuid
from datetime import UTC, datetime

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlmodel import Session, select

from app.core.contact import contact_scope_user
from app.core.database import get_session
from app.core.deps import get_org_member, require_org_permission
from app.core.permissions import OrgPermission
from app.models.models import Meetup, RegistrationRequest, RegistrationStatus, User
from app.openapi_examples.registrations_examples import (
    CONTACT_REGISTRATION_RESPONSES,
    DECIDE_REGISTRATION_RESPONSES,
    LIST_REGISTRATION_REQUESTS_RESPONSES,
)
from app.schemas import CheckedInByPublic, RegistrationRequestOut, RegistrationSignalsPublic
from app.services.registrations import (
    AlreadyDecidedError,
    GuestBannedError,
    MeetupFinalizedError,
    NotApprovedError,
    RegistrationSignals,
    RequestNotFoundError,
    approve_request,
    list_requests,
    mark_contacted,
    reject_request,
    request_users,
    signals_for,
)

log = structlog.get_logger(__name__)
router = APIRouter(
    prefix="/organizations/{org_id}/meetups/{meetup_id:uuid}/registration-requests",
    tags=["registration-requests"],
    dependencies=[Depends(contact_scope_user)],
)


def _user(users: dict[int, User], user_id: int | None) -> CheckedInByPublic | None:
    user = users.get(user_id) if user_id is not None else None
    return CheckedInByPublic.model_validate(user) if user else None


def _out(request: RegistrationRequest, signals: RegistrationSignals, users: dict[int, User]) -> RegistrationRequestOut:
    return RegistrationRequestOut(
        id=request.id,
        alias=request.alias,
        phone=request.phone,
        telegram_username=request.telegram_username,
        referred_by=request.referred_by,
        status=RegistrationStatus(request.status),
        created_at=request.created_at,
        decided_at=request.decided_at,
        decided_by_id=request.decided_by_id,
        decided_by=_user(users, request.decided_by_id),
        contacted_at=request.contacted_at,
        contacted_by=_user(users, request.contacted_by_id),
        guest_id=request.guest_id,
        signals=RegistrationSignalsPublic.model_validate(signals),
    )


def _single_out(session: Session, request: RegistrationRequest) -> RegistrationRequestOut:
    return _out(request, signals_for(session, request), request_users(session, [request]))


def _not_found(org_id: uuid.UUID, meetup_id: uuid.UUID, request_id: uuid.UUID | None = None) -> HTTPException:
    what = f"registration request {request_id} in meetup {meetup_id}" if request_id else f"meetup {meetup_id}"
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=(
            f"Cannot find {what} in this organization. "
            f"List the meetup's requests via GET /organizations/{org_id}/meetups/{meetup_id}/registration-requests."
        ),
    )


def _decision_error(exc: Exception, org_id: uuid.UUID, meetup_id: uuid.UUID, request_id: uuid.UUID) -> HTTPException:
    if isinstance(exc, RequestNotFoundError):
        return _not_found(org_id, meetup_id, request_id)
    code = {
        AlreadyDecidedError: "already_decided",
        MeetupFinalizedError: "meetup_finalized",
        GuestBannedError: "guest_banned",
        NotApprovedError: "not_approved",
    }[type(exc)]
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=code)


@router.get(
    "",
    response_model=list[RegistrationRequestOut],
    summary="List a meetup's registration requests, with signals",
    responses=LIST_REGISTRATION_REQUESTS_RESPONSES,
)
async def list_registration_requests(
    org_id: uuid.UUID,
    meetup_id: uuid.UUID,
    status_filter: RegistrationStatus | None = Query(default=None, alias="status"),
    session: Session = Depends(get_session),
    _staff: User = Depends(get_org_member),
) -> list[RegistrationRequestOut]:
    """
    The meetup's requests, newest first; ?status= keeps one status.

    Each comes with signals about its phone: the org's guest with that
    number (if any), whether they are banned or already going, and how many
    times the number asked before (and was rejected). 404 if the meetup is
    not of this org.
    """
    if session.exec(select(Meetup.id).where(Meetup.id == meetup_id, Meetup.org_id == org_id)).first() is None:
        raise _not_found(org_id, meetup_id)
    rows = list_requests(session, org_id, meetup_id, status_filter)
    users = request_users(session, [request for request, _signals in rows])
    return [_out(request, signals, users) for request, signals in rows]


@router.post(
    "/{request_id:uuid}/approve",
    response_model=RegistrationRequestOut,
    summary="Approve a registration request: the person goes on the list",
    responses=DECIDE_REGISTRATION_RESPONSES,
)
async def approve_registration_request(
    org_id: uuid.UUID,
    meetup_id: uuid.UUID,
    request_id: uuid.UUID,
    session: Session = Depends(get_session),
    admin: User = Depends(require_org_permission(OrgPermission.REGISTRATIONS_REVIEW)),
) -> RegistrationRequestOut:
    """
    Approve a pending request, under the org lock: the guest with that
    phone (created from the alias if none) gets a WEB RSVP to the meetup.
    The guest takes the request's Telegram handle; replacing a different
    one writes EventLog(GUEST_TELEGRAM_CHANGED) with the previous handle.
    Velvet asks before replacing, but the server does not check what the
    admin saw: an edit between loading and approving is replaced too, and
    stays in the audit log.

    409 "already_decided" if another admin decided it first,
    "meetup_finalized" after the night, "guest_banned" if the phone's
    guest is banned (lift the ban first). 404 if the request is not of
    this org and meetup.
    """
    assert admin.id is not None
    try:
        request = approve_request(
            session, org_id=org_id, meetup_id=meetup_id, request_id=request_id, actor_id=admin.id, now=datetime.now(UTC)
        )
    except (RequestNotFoundError, AlreadyDecidedError, MeetupFinalizedError, GuestBannedError) as exc:
        raise _decision_error(exc, org_id, meetup_id, request_id) from None

    log.info(
        "Registration request approved",
        admin=admin.username,
        org_id=str(org_id),
        meetup_id=str(meetup_id),
        request_id=str(request_id),
        guest_id=str(request.guest_id),
    )
    return _single_out(session, request)


@router.post(
    "/{request_id:uuid}/reject",
    response_model=RegistrationRequestOut,
    summary="Reject a registration request",
    responses=DECIDE_REGISTRATION_RESPONSES,
)
async def reject_registration_request(
    org_id: uuid.UUID,
    meetup_id: uuid.UUID,
    request_id: uuid.UUID,
    session: Session = Depends(get_session),
    admin: User = Depends(require_org_permission(OrgPermission.REGISTRATIONS_REVIEW)),
) -> RegistrationRequestOut:
    """Reject a pending request. Only its status changes; nobody is told. 409 "already_decided", 404 as approve."""
    assert admin.id is not None
    try:
        request = reject_request(
            session, org_id=org_id, meetup_id=meetup_id, request_id=request_id, actor_id=admin.id, now=datetime.now(UTC)
        )
    except (RequestNotFoundError, AlreadyDecidedError) as exc:
        raise _decision_error(exc, org_id, meetup_id, request_id) from None

    log.info(
        "Registration request rejected",
        admin=admin.username,
        org_id=str(org_id),
        meetup_id=str(meetup_id),
        request_id=str(request_id),
    )
    return _single_out(session, request)


@router.post(
    "/{request_id:uuid}/contacted",
    response_model=RegistrationRequestOut,
    summary="Record that an admin wrote to the approved person (org admin only)",
    responses=CONTACT_REGISTRATION_RESPONSES,
)
async def mark_registration_request_contacted(
    org_id: uuid.UUID,
    meetup_id: uuid.UUID,
    request_id: uuid.UUID,
    session: Session = Depends(get_session),
    admin: User = Depends(require_org_permission(OrgPermission.REGISTRATIONS_REVIEW)),
) -> RegistrationRequestOut:
    """
    Keep who wrote to an approved request first, and when. Repeating it
    changes nothing and answers 200.

    409 "not_approved" for any other status, "meetup_finalized" after the
    night. 404 if the request is not of this org and meetup.
    """
    assert admin.id is not None
    try:
        request = mark_contacted(
            session, org_id=org_id, meetup_id=meetup_id, request_id=request_id, actor_id=admin.id, now=datetime.now(UTC)
        )
    except (RequestNotFoundError, NotApprovedError, MeetupFinalizedError) as exc:
        raise _decision_error(exc, org_id, meetup_id, request_id) from None

    log.info(
        "Registration request contacted",
        admin=admin.username,
        org_id=str(org_id),
        meetup_id=str(meetup_id),
        request_id=str(request_id),
    )
    return _single_out(session, request)
