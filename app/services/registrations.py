"""
Registration requests from the website, for people without a Mazmo account.

The next open alter of an org is defined only here (next_open_meetup_id):
the public listing marks it with accepts_registrations, and a request is
accepted only for it.

Staff then list them with signals (is the number a known guest, banned,
already going, did it ask before, does another guest have the Telegram
handle) and approve or reject them. Approving
runs under the org lock (app.services.org_lock): it finds the guest by
phone or creates one, so it must not interleave with a merge, a sync, a
phone change or another approval of the org.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import Session, col, func, select, update

from app.models.models import (
    EventLog,
    EventType,
    Guest,
    GuestDisplaynameHistory,
    GuestDisplaynameSource,
    Meetup,
    MeetupRsvp,
    OrganizationBan,
    OrgApiToken,
    RegistrationRequest,
    RegistrationStatus,
    RsvpSource,
    User,
)
from app.services.actors import ActorRef
from app.services.api_tokens import TokenPrincipal
from app.services.org_lock import lock_org
from app.services.telegram import telegram_change_reason


class RegistrationClosedError(Exception):
    """The meetup is not the org's next open alter (or does not exist in the org)."""


class RequestNotFoundError(Exception):
    """No such request under this org and meetup."""


class AlreadyDecidedError(Exception):
    """The request is no longer pending: another staff member decided it, or it expired."""


class MeetupFinalizedError(Exception):
    """The request's meetup is finalized: nobody is added to its list anymore."""


class NotApprovedError(Exception):
    """Only an approved request has someone to write to."""


class GuestBannedError(Exception):
    """The guest with the request's phone is banned in the org."""


@dataclass(frozen=True)
class TelegramOwner:
    """Another guest of the org who already has a request's Telegram handle."""

    id: uuid.UUID
    displayname: str


@dataclass(frozen=True)
class RegistrationSignals:
    """
    What staff should know about a request before deciding.

    guest_telegram_username is the handle saved on the phone's guest, which
    approving replaces. telegram_owner is another guest with the request's
    handle: the phone stays the only key, so the admin decides.
    """

    guest_id: uuid.UUID | None
    guest_banned: bool
    already_rsvped: bool
    previous_requests: int
    previous_rejected: int
    guest_telegram_username: str | None
    telegram_owner: TelegramOwner | None


def next_open_meetup_id(session: Session, org_id: uuid.UUID, now: datetime) -> uuid.UUID | None:
    """The org's next open alter: not started, not finalized, the earliest (lowest id on a tie)."""
    return session.exec(
        select(Meetup.id)
        .where(Meetup.org_id == org_id, Meetup.date > now, col(Meetup.is_finalized).is_(False))
        .order_by(col(Meetup.date), col(Meetup.id))
        .limit(1)
    ).first()


def create_registration_request(
    session: Session,
    *,
    principal: TokenPrincipal,
    meetup_id: uuid.UUID,
    phone: str,
    telegram_username: str,
    alias: str,
    referred_by: str | None,
    now: datetime,
) -> bool:
    """
    Store a pending request of the token's org for meetup_id, without committing.

    phone is already E.164 and telegram_username normalized. Returns True if the row was created, False if
    that phone had already asked for this meetup (nothing changes, the
    caller answers the same). Writes EventLog(REGISTRATION_REQUESTED) with
    the token as actor, only for a new row.

    The meetup is read FOR SHARE and finalize takes it FOR UPDATE, so a
    request never lands as pending on a meetup finalized meanwhile. Raises
    RegistrationClosedError if it is not the org's next open alter.
    """
    meetup = session.exec(
        select(Meetup).where(Meetup.id == meetup_id, Meetup.org_id == principal.org_id).with_for_update(read=True)
    ).first()
    if meetup is None or meetup.id != next_open_meetup_id(session, principal.org_id, now):
        raise RegistrationClosedError(str(meetup_id))

    request_id = session.exec(
        pg_insert(RegistrationRequest)  # type: ignore[arg-type]
        .values(
            id=uuid.uuid4(),
            org_id=principal.org_id,
            meetup_id=meetup_id,
            phone=phone,
            telegram_username=telegram_username,
            alias=alias,
            referred_by=referred_by,
            accepted_rules_at=now,
            confirmed_adult_at=now,
            status=RegistrationStatus.PENDING.value,
            created_at=now,
            created_via_token_id=principal.token_id,
        )
        .on_conflict_do_nothing(index_elements=["meetup_id", "phone"])
        .returning(RegistrationRequest.id)  # type: ignore[arg-type]
    ).first()
    if request_id is None:
        return False

    session.add(
        EventLog(
            event_type=EventType.REGISTRATION_REQUESTED,
            org_id=principal.org_id,
            actor_token_id=principal.token_id,
            meetup_id=meetup_id,
            timestamp=now,
            reason=f"Registration request {request_id[0]}",
        )
    )
    return True


def expire_pending_requests(session: Session, meetup_id: uuid.UUID, now: datetime) -> int:
    """Mark the meetup's pending requests as expired (finalize calls it). Returns how many."""
    expired = session.exec(
        update(RegistrationRequest)
        .where(col(RegistrationRequest.meetup_id) == meetup_id)
        .where(col(RegistrationRequest.status) == RegistrationStatus.PENDING.value)
        .values(status=RegistrationStatus.EXPIRED.value, decided_at=now)
        .returning(col(RegistrationRequest.id))
    ).all()
    return len(expired)


def _guest_with_phone(session: Session, org_id: uuid.UUID, phone: str) -> Guest | None:
    return session.exec(select(Guest).where(Guest.org_id == org_id, Guest.phone == phone)).first()


def _is_banned(session: Session, org_id: uuid.UUID, guest_id: uuid.UUID) -> bool:
    return (
        session.exec(
            select(OrganizationBan.id).where(OrganizationBan.org_id == org_id, OrganizationBan.guest_id == guest_id)
        ).first()
        is not None
    )


def _signals(session: Session, org_id: uuid.UUID, requests: Sequence[RegistrationRequest]) -> list[RegistrationSignals]:
    """
    Signals for requests of one org, in a fixed number of queries whatever
    their count: the guests with those phones, their bans, their RSVPs to
    the requests' meetups, every request of those phones, and the guests
    with those Telegram handles.
    """
    if not requests:
        return []
    phones = {r.phone for r in requests}
    guests = {
        g.phone: g
        for g in session.exec(select(Guest).where(Guest.org_id == org_id, col(Guest.phone).in_(phones))).all()
    }
    guest_ids = [g.id for g in guests.values()]
    banned = set(
        session.exec(
            select(OrganizationBan.guest_id).where(
                OrganizationBan.org_id == org_id, col(OrganizationBan.guest_id).in_(guest_ids)
            )
        ).all()
    )
    rsvps = session.exec(
        select(MeetupRsvp).where(
            col(MeetupRsvp.guest_id).in_(guest_ids),
            col(MeetupRsvp.meetup_id).in_({r.meetup_id for r in requests}),
        )
    ).all()
    active = {(r.meetup_id, r.guest_id) for r in rsvps if not r.cancelled_rsvp}
    history = session.exec(
        select(RegistrationRequest.phone, RegistrationRequest.status, RegistrationRequest.created_at).where(
            RegistrationRequest.org_id == org_id, col(RegistrationRequest.phone).in_(phones)
        )
    ).all()
    # Sorted, so the owner shown is the same on every load when several guests share a handle.
    telegram_guests = session.exec(
        select(Guest)
        .where(Guest.org_id == org_id, col(Guest.telegram_username).in_({r.telegram_username for r in requests}))
        .order_by(col(Guest.displayname), col(Guest.id))
    ).all()

    signals: list[RegistrationSignals] = []
    for request in requests:
        guest = guests.get(request.phone)
        earlier = [
            status
            for phone, status, created_at in history
            if phone == request.phone and created_at < request.created_at
        ]
        owner = next(
            (
                g
                for g in telegram_guests
                if g.telegram_username == request.telegram_username and (guest is None or g.id != guest.id)
            ),
            None,
        )
        signals.append(
            RegistrationSignals(
                guest_id=guest.id if guest else None,
                guest_banned=guest is not None and guest.id in banned,
                already_rsvped=guest is not None and (request.meetup_id, guest.id) in active,
                previous_requests=len(earlier),
                previous_rejected=earlier.count(RegistrationStatus.REJECTED.value),
                guest_telegram_username=guest.telegram_username if guest else None,
                telegram_owner=TelegramOwner(id=owner.id, displayname=owner.displayname) if owner else None,
            )
        )
    return signals


def signals_for(session: Session, request: RegistrationRequest) -> RegistrationSignals:
    """The signals of one request: its phone's guest in the org, ban, RSVP, and earlier requests."""
    return _signals(session, request.org_id, [request])[0]


def list_requests(
    session: Session, org_id: uuid.UUID, meetup_id: uuid.UUID, status: RegistrationStatus | None
) -> list[tuple[RegistrationRequest, RegistrationSignals]]:
    """The meetup's requests (optionally of one status), newest first, each with its signals."""
    query = select(RegistrationRequest).where(
        RegistrationRequest.org_id == org_id, RegistrationRequest.meetup_id == meetup_id
    )
    if status is not None:
        query = query.where(RegistrationRequest.status == status.value)
    requests = session.exec(
        query.order_by(col(RegistrationRequest.created_at).desc(), col(RegistrationRequest.id).desc())
    ).all()
    return list(zip(requests, _signals(session, org_id, requests), strict=True))


def _find_request(
    session: Session, org_id: uuid.UUID, meetup_id: uuid.UUID, request_id: uuid.UUID
) -> RegistrationRequest:
    request = session.exec(
        select(RegistrationRequest).where(
            RegistrationRequest.id == request_id,
            RegistrationRequest.org_id == org_id,
            RegistrationRequest.meetup_id == meetup_id,
        )
    ).first()
    if request is None:
        raise RequestNotFoundError(str(request_id))
    return request


def _get_request(
    session: Session, org_id: uuid.UUID, meetup_id: uuid.UUID, request_id: uuid.UUID
) -> RegistrationRequest:
    """The request, only while it is still pending."""
    request = _find_request(session, org_id, meetup_id, request_id)
    if request.status != RegistrationStatus.PENDING:
        raise AlreadyDecidedError(str(request_id))
    return request


def _decide(
    session: Session, request_id: uuid.UUID, decision: RegistrationStatus, actor: ActorRef, now: datetime
) -> None:
    """The guarded write: only a still pending request changes. The first write of a decision."""
    decided = session.exec(
        update(RegistrationRequest)
        .where(col(RegistrationRequest.id) == request_id)
        .where(col(RegistrationRequest.status) == RegistrationStatus.PENDING.value)
        .values(status=decision.value, decided_by_id=actor.user_id, decided_by_token_id=actor.token_id, decided_at=now)
        .returning(col(RegistrationRequest.id))
    ).first()
    if decided is None:
        raise AlreadyDecidedError(str(request_id))


def approve_request(
    session: Session, *, org_id: uuid.UUID, meetup_id: uuid.UUID, request_id: uuid.UUID, actor: ActorRef, now: datetime
) -> RegistrationRequest:
    """
    Approve a pending request and commit: the phone's guest (found or
    created) gets a WEB RSVP to the meetup and the request's Telegram
    handle. A guest found with another handle gets it replaced, with
    EventLog(GUEST_TELEGRAM_CHANGED) keeping the previous one; Velvet asks
    the admin first.

    Under the org lock. Every check happens before the first write, so an
    error leaves nothing to roll back: RequestNotFoundError,
    AlreadyDecidedError, MeetupFinalizedError, GuestBannedError. The first
    write is the guarded status change, so two staff never both approve.

    The RSVP: created if missing (rsvp_time = when the person asked); a
    cancelled one becomes WEB and active, keeping check-in and payment; an
    active one is left as it is.
    """
    lock_org(session, org_id)
    request = _get_request(session, org_id, meetup_id, request_id)
    # FOR SHARE: finalize takes it FOR UPDATE, so it cannot finalize under us.
    meetup = session.exec(select(Meetup).where(Meetup.id == meetup_id).with_for_update(read=True)).one()
    if meetup.is_finalized:
        raise MeetupFinalizedError(str(meetup_id))
    guest = _guest_with_phone(session, org_id, request.phone)
    if guest is not None and _is_banned(session, org_id, guest.id):
        raise GuestBannedError(str(guest.id))
    rsvp = session.get(MeetupRsvp, (meetup_id, guest.id)) if guest is not None else None

    _decide(session, request_id, RegistrationStatus.APPROVED, actor, now)
    if guest is None:
        guest = Guest(
            org_id=org_id,
            displayname=request.alias,
            phone=request.phone,
            telegram_username=request.telegram_username,
        )
        session.add(guest)
        session.add(
            GuestDisplaynameHistory(
                guest_id=guest.id,
                displayname=guest.displayname,
                source=GuestDisplaynameSource.MANUAL_EDIT,
                **actor.event_fields(),
                recorded_at=now,
            )
        )
        session.add(
            EventLog(
                event_type=EventType.GUEST_CREATED,
                org_id=org_id,
                **actor.event_fields(),
                guest_id=guest.id,
                timestamp=now,
                reason=f"Created by approving registration request {request.id}",
            )
        )
        session.flush()
    elif guest.telegram_username != request.telegram_username:
        session.add(
            EventLog(
                event_type=EventType.GUEST_TELEGRAM_CHANGED,
                org_id=org_id,
                **actor.event_fields(),
                guest_id=guest.id,
                timestamp=now,
                reason=telegram_change_reason(guest.telegram_username, request.telegram_username),
            )
        )
        guest.telegram_username = request.telegram_username
        session.add(guest)
    if rsvp is None:
        session.add(
            MeetupRsvp(
                meetup_id=meetup_id,
                guest_id=guest.id,
                org_id=org_id,
                rsvp_time=request.created_at,
                cancelled_rsvp=False,
                source=RsvpSource.WEB,
            )
        )
    elif rsvp.cancelled_rsvp:
        rsvp.source = RsvpSource.WEB
        rsvp.cancelled_rsvp = False
        session.add(rsvp)

    request.guest_id = guest.id
    session.add(request)
    session.add(
        EventLog(
            event_type=EventType.REGISTRATION_APPROVED,
            org_id=org_id,
            **actor.event_fields(),
            guest_id=guest.id,
            meetup_id=meetup_id,
            timestamp=now,
            reason=f"Registration request {request.id} approved",
        )
    )
    session.commit()
    session.refresh(request)
    return request


def reject_request(
    session: Session, *, org_id: uuid.UUID, meetup_id: uuid.UUID, request_id: uuid.UUID, actor: ActorRef, now: datetime
) -> RegistrationRequest:
    """Reject a pending request and commit. Only the status changes; nobody is told."""
    request = _get_request(session, org_id, meetup_id, request_id)
    _decide(session, request_id, RegistrationStatus.REJECTED, actor, now)
    session.add(
        EventLog(
            event_type=EventType.REGISTRATION_REJECTED,
            org_id=org_id,
            **actor.event_fields(),
            meetup_id=meetup_id,
            timestamp=now,
            reason=f"Registration request {request.id} rejected",
        )
    )
    session.commit()
    session.refresh(request)
    return request


def mark_contacted(
    session: Session, *, org_id: uuid.UUID, meetup_id: uuid.UUID, request_id: uuid.UUID, actor: ActorRef, now: datetime
) -> RegistrationRequest:
    """
    Record that actor (a user or an API token) wrote to the approved person, and commit.

    Only the first time counts: the guarded write keeps who got there first,
    and later calls change nothing. Under the org lock, so a merge cannot
    delete the guest the event names. RequestNotFoundError, NotApprovedError,
    MeetupFinalizedError.
    """
    lock_org(session, org_id)
    request = _find_request(session, org_id, meetup_id, request_id)
    if request.status != RegistrationStatus.APPROVED:
        raise NotApprovedError(str(request_id))
    # FOR SHARE: finalize takes it FOR UPDATE, so it cannot finalize under us.
    meetup = session.exec(select(Meetup).where(Meetup.id == meetup_id).with_for_update(read=True)).one()
    if meetup.is_finalized:
        raise MeetupFinalizedError(str(meetup_id))
    first = session.exec(
        update(RegistrationRequest)
        .where(col(RegistrationRequest.id) == request_id)
        .where(col(RegistrationRequest.contacted_at).is_(None))
        .values(contacted_by_id=actor.user_id, contacted_by_token_id=actor.token_id, contacted_at=now)
        .returning(col(RegistrationRequest.id))
    ).first()
    if first is not None:
        session.add(
            EventLog(
                event_type=EventType.REGISTRATION_CONTACTED,
                org_id=org_id,
                **actor.event_fields(),
                meetup_id=meetup_id,
                guest_id=request.guest_id,
                timestamp=now,
                reason=f"Registration request {request.id} contacted",
            )
        )
    session.commit()
    session.refresh(request)
    return request


@dataclass(frozen=True)
class RequestActors:
    """Who decided or contacted a set of requests: users and API tokens, by id."""

    users: dict[int, User]
    tokens: dict[uuid.UUID, OrgApiToken]


def request_actors(session: Session, requests: Sequence[RegistrationRequest]) -> RequestActors:
    """The users and tokens who decided or contacted any of requests, one query per kind at most."""
    user_ids = {i for r in requests for i in (r.decided_by_id, r.contacted_by_id) if i is not None}
    token_ids = {i for r in requests for i in (r.decided_by_token_id, r.contacted_by_token_id) if i is not None}
    users = session.exec(select(User).where(col(User.id).in_(user_ids))).all() if user_ids else []
    tokens = session.exec(select(OrgApiToken).where(col(OrgApiToken.id).in_(token_ids))).all() if token_ids else []
    return RequestActors(
        users={user.id: user for user in users if user.id is not None},
        tokens={token.id: token for token in tokens},
    )


def pending_requests_counts(session: Session, meetup_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, int]:
    """Pending requests per meetup, in one query. Meetups without any get 0."""
    rows = session.exec(
        select(RegistrationRequest.meetup_id, func.count())
        .where(col(RegistrationRequest.meetup_id).in_(meetup_ids))
        .where(RegistrationRequest.status == RegistrationStatus.PENDING.value)
        .group_by(col(RegistrationRequest.meetup_id))
    ).all()
    counts = dict(rows)
    return {meetup_id: counts.get(meetup_id, 0) for meetup_id in meetup_ids}
