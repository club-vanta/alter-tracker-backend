"""
Merging two guests of one org into one.

The case: a person came through the website (guest A, with a phone), then
made a Mazmo account and RSVPed on the post, and the sync created guest B in
the same org. merge_guests moves everything of `absorb` to `keep` and
deletes `absorb`. It never commits: the router adds the GUESTS_MERGED event
and commits both together, under the org lock (app.services.org_lock), so a
sync of the same org never sees half a merge.

The order of the writes matters:
- The unique keys of absorb (mazmo_user_id, phone) are cleared and flushed
  before keep takes them, or uq_guests_org_mazmo_user_id and
  uq_guests_org_phone would fire.
- RSVP rows move with Core UPDATEs that never touch has_arrived: the
  trg_set_arrival_order trigger rewrites arrival_time and arrival_order when
  an UPDATE flips has_arrived to true, and the person would show up as
  having just arrived.
- The losing RSVP row of a shared meetup is deleted before the winner moves
  (the PK is (meetup_id, guest_id)), and the newer of two bans is deleted
  before the older one moves (uq_organization_bans_org_guest).
- Every row pointing at absorb moves before absorb is deleted: the event_log
  FK is ON DELETE SET NULL (guest_id) and would drop the link silently.
"""

import uuid
from dataclasses import dataclass
from typing import Any, Literal

from sqlmodel import Session, col, delete, select, update

from app.models.models import (
    EventLog,
    Guest,
    GuestDisplaynameHistory,
    GuestType,
    MeetupRsvp,
    OrganizationBan,
    RegistrationRequest,
    RsvpSource,
)

MergeField = Literal["mazmo_user_id", "phone"]
BAN_REASON_MAX_LENGTH = 500


class MergeConflictError(Exception):
    """Both guests have a different value of a field that identifies a person."""

    def __init__(self, field: MergeField) -> None:
        super().__init__(f"Both guests have a different {field}")
        self.field: MergeField = field


@dataclass(frozen=True)
class MergeSummary:
    """What the merge combined, for the GUESTS_MERGED audit entry."""

    rsvps_moved: int
    rsvps_combined: int
    ban: Literal["none", "moved", "combined"]
    fields_from_absorb: tuple[str, ...]


def merge_guests(session: Session, *, org_id: uuid.UUID, keep: Guest, absorb: Guest) -> MergeSummary:
    """
    Move everything of absorb to keep and delete absorb, without committing.

    The caller holds the org lock and checked that both guests belong to
    org_id. Raises MergeConflictError before writing anything if the two
    have different Mazmo accounts or different phones.
    """
    if keep.mazmo_user_id and absorb.mazmo_user_id and keep.mazmo_user_id != absorb.mazmo_user_id:
        raise MergeConflictError("mazmo_user_id")
    if keep.phone and absorb.phone and keep.phone != absorb.phone:
        raise MergeConflictError("phone")

    fields_from_absorb = _take_identity(session, keep, absorb)
    rsvps_moved, rsvps_combined = _move_rsvps(session, keep_id=keep.id, absorb_id=absorb.id)
    ban = _move_ban(session, org_id=org_id, keep_id=keep.id, absorb_id=absorb.id)

    session.execute(
        update(GuestDisplaynameHistory)
        .where(col(GuestDisplaynameHistory.guest_id) == absorb.id)
        .values(guest_id=keep.id)
    )
    session.execute(update(EventLog).where(col(EventLog.guest_id) == absorb.id).values(guest_id=keep.id))
    session.execute(
        update(RegistrationRequest).where(col(RegistrationRequest.guest_id) == absorb.id).values(guest_id=keep.id)
    )
    # Core DELETE: nothing points at absorb anymore, and the ORM would
    # otherwise load its (now empty) relationships to null them out.
    session.execute(delete(Guest).where(col(Guest.id) == absorb.id))
    session.expunge(absorb)
    session.flush()

    return MergeSummary(
        rsvps_moved=rsvps_moved,
        rsvps_combined=rsvps_combined,
        ban=ban,
        fields_from_absorb=fields_from_absorb,
    )


def _take_identity(session: Session, keep: Guest, absorb: Guest) -> tuple[str, ...]:
    """Give keep the identity fields it lacks from absorb. keep's displayname always stays."""
    taken: dict[str, Any] = {}
    if keep.mazmo_user_id is None and absorb.mazmo_user_id is not None:
        taken["mazmo_user_id"] = absorb.mazmo_user_id
        taken["mazmo_handle"] = absorb.mazmo_handle
    if keep.phone is None and absorb.phone is not None:
        taken["phone"] = absorb.phone
    if keep.instagram_username is None and absorb.instagram_username is not None:
        taken["instagram_username"] = absorb.instagram_username
    if keep.telegram_username is None and absorb.telegram_username is not None:
        taken["telegram_username"] = absorb.telegram_username

    # Free the unique keys first: absorb still holds them until this flush.
    absorb.mazmo_user_id = None
    absorb.mazmo_handle = None
    absorb.phone = None
    session.add(absorb)
    session.flush()

    for field, value in taken.items():
        setattr(keep, field, value)
    session.add(keep)
    session.flush()
    return tuple(taken)


def _move_rsvps(session: Session, *, keep_id: uuid.UUID, absorb_id: uuid.UUID) -> tuple[int, int]:
    """Move absorb's RSVPs to keep, combining the rows of meetups both have. Returns (moved, combined)."""
    absorb_rsvps = session.exec(
        select(MeetupRsvp)
        .where(MeetupRsvp.guest_id == absorb_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    shared_meetups = [r.meetup_id for r in absorb_rsvps]
    keep_rsvps = {
        r.meetup_id: r
        for r in session.exec(
            select(MeetupRsvp)
            .where(MeetupRsvp.guest_id == keep_id, col(MeetupRsvp.meetup_id).in_(shared_meetups))
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    }

    combined = 0
    for absorb_rsvp in absorb_rsvps:
        keep_rsvp = keep_rsvps.get(absorb_rsvp.meetup_id)
        if keep_rsvp is None:
            continue
        winner, loser = _pick_winner(keep_rsvp, absorb_rsvp)
        values = _combined_values(winner, loser)
        meetup_id, winner_guest_id = winner.meetup_id, winner.guest_id
        session.expunge(winner)
        session.expunge(loser)
        session.execute(
            delete(MeetupRsvp).where(col(MeetupRsvp.meetup_id) == meetup_id, col(MeetupRsvp.guest_id) == loser.guest_id)
        )
        # Never has_arrived: see the module docstring.
        session.execute(
            update(MeetupRsvp)
            .where(col(MeetupRsvp.meetup_id) == meetup_id, col(MeetupRsvp.guest_id) == winner_guest_id)
            .values(**values, guest_id=keep_id)
        )
        combined += 1

    moved = len(absorb_rsvps) - combined
    for rsvp in absorb_rsvps:
        if rsvp in session:
            session.expunge(rsvp)
    session.execute(update(MeetupRsvp).where(col(MeetupRsvp.guest_id) == absorb_id).values(guest_id=keep_id))
    return moved, combined


def _pick_winner(keep_rsvp: MeetupRsvp, absorb_rsvp: MeetupRsvp) -> tuple[MeetupRsvp, MeetupRsvp]:
    """The row with the earliest check-in wins; if neither checked in, keep's row."""
    if absorb_rsvp.has_arrived and (
        not keep_rsvp.has_arrived
        or (
            absorb_rsvp.arrival_time is not None
            and (keep_rsvp.arrival_time is None or absorb_rsvp.arrival_time < keep_rsvp.arrival_time)
        )
    ):
        return absorb_rsvp, keep_rsvp
    return keep_rsvp, absorb_rsvp


def _combined_values(winner: MeetupRsvp, loser: MeetupRsvp) -> dict[str, Any]:
    """What the surviving row takes from the deleted one. Never check-in fields."""
    values: dict[str, Any] = {}
    if not winner.has_paid and loser.has_paid:
        values.update(
            has_paid=True, paid_at=loser.paid_at, paid_by_id=loser.paid_by_id, paid_by_token_id=loser.paid_by_token_id
        )
    if winner.guest_type == GuestType.NORMAL and loser.guest_type != GuestType.NORMAL:
        values["guest_type"] = loser.guest_type

    # A cancelled MAZMO row does not beat an active WEB one: that person
    # cancelled on Mazmo, and the sync would cancel the approved RSVP.
    active_sources = {r.source for r in (winner, loser) if not r.cancelled_rsvp}
    if RsvpSource.MAZMO in active_sources:
        values["source"] = RsvpSource.MAZMO.value
    elif RsvpSource.WEB in active_sources:
        values["source"] = RsvpSource.WEB.value

    values["cancelled_rsvp"] = winner.cancelled_rsvp and loser.cancelled_rsvp
    return values


def _move_ban(
    session: Session, *, org_id: uuid.UUID, keep_id: uuid.UUID, absorb_id: uuid.UUID
) -> Literal["none", "moved", "combined"]:
    """Move absorb's ban to keep; if both are banned, keep the oldest with both reasons."""
    bans = {
        ban.guest_id: ban
        for ban in session.exec(
            select(OrganizationBan)
            .where(OrganizationBan.org_id == org_id, col(OrganizationBan.guest_id).in_([keep_id, absorb_id]))
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    }
    absorb_ban = bans.get(absorb_id)
    if absorb_ban is None:
        return "none"
    keep_ban = bans.get(keep_id)
    if keep_ban is None:
        session.expunge(absorb_ban)
        session.execute(
            update(OrganizationBan).where(col(OrganizationBan.id) == absorb_ban.id).values(guest_id=keep_id)
        )
        return "moved"

    older, newer = sorted((keep_ban, absorb_ban), key=lambda ban: ban.banned_at)
    reason = f"{older.reason} | Merged ban: {newer.reason}"[:BAN_REASON_MAX_LENGTH]
    older_id, newer_id = older.id, newer.id
    session.expunge(older)
    session.expunge(newer)
    session.execute(delete(OrganizationBan).where(col(OrganizationBan.id) == newer_id))
    session.flush()
    session.execute(
        update(OrganizationBan).where(col(OrganizationBan.id) == older_id).values(reason=reason, guest_id=keep_id)
    )
    return "combined"
