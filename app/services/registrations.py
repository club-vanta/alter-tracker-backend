"""
Registration requests from the website, for people without a Mazmo account.

The next open alter of an org is defined only here (next_open_meetup_id):
the public listing marks it with accepts_registrations, and a request is
accepted only for it.
"""

import uuid
from datetime import datetime

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import Session, col, select, update

from app.models.models import EventLog, EventType, Meetup, RegistrationRequest, RegistrationStatus
from app.services.api_tokens import TokenPrincipal


class RegistrationClosedError(Exception):
    """The meetup is not the org's next open alter (or does not exist in the org)."""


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
    alias: str,
    referred_by: str | None,
    now: datetime,
) -> bool:
    """
    Store a pending request of the token's org for meetup_id, without committing.

    phone is already E.164. Returns True if the row was created, False if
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
