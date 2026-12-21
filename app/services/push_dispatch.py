"""
Which new registration requests are due for a push, and the delivery of it.

The design and the reason for each number are in
docs/superpowers/specs/2026-12-20-web-push-design.md ("Agrupado" and
"Que marca una solicitud como avisada").

A request is announced at most once: claim_due_batches marks the requests
(notified_at) and commits BEFORE anything is sent, so a crash between the
commit and the send loses that push and never repeats it.
"""

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

import structlog
from sqlalchemy import case, func, text
from sqlalchemy import update as sa_update
from sqlmodel import Session, col, delete, select

from app.core.database import SessionFactory
from app.models.models import Meetup, PushLang, PushSubscription, RegistrationRequest, RegistrationStatus
from app.services.org_admins import org_admin_recipient_ids
from app.services.push import PushBatch, PushSender, build_payload, endpoint_host

log = structlog.get_logger(__name__)

# How often each API worker looks for due requests.
TICK_SECONDS = 15

# Wait this long from the first unannounced request of a meetup, so a burst goes out as one push.
# A fixed window from the first, not "60 seconds of silence": a long burst cannot delay it forever.
BATCH_WINDOW = timedelta(seconds=60)

# At least this long between two pushes of the same meetup. What arrives in between goes out together.
MIN_GAP = timedelta(minutes=5)

# An unannounced request older than this is marked without a push, so turning push on
# (or back on) after a pause does not announce old requests.
STALE_AFTER = timedelta(minutes=30)

# Advisory lock so that only one API worker claims per tick. pg_try_advisory_xact_lock(int4, int4)
# has a key space apart from the single bigint key of lock_org (app/services/org_lock.py), so it
# cannot collide with the lock of any org. The class id is fixed: it is "WPSH" in ASCII.
PUSH_DISPATCH_LOCK = (0x57505348, 1)


def _try_dispatch_lock(session: Session) -> bool:
    """Take the dispatch lock for the current transaction; False when another worker holds it."""
    return bool(
        session.execute(
            text("SELECT pg_try_advisory_xact_lock(CAST(:class_id AS integer), CAST(:obj_id AS integer))"),
            {"class_id": PUSH_DISPATCH_LOCK[0], "obj_id": PUSH_DISPATCH_LOCK[1]},
        ).scalar_one()
    )


def claim_due_batches(session: Session, now: datetime) -> list[PushBatch]:
    """
    Mark the requests that are due and return one batch per meetup to announce. Commits.

    One transaction per meetup, so no transaction ever holds request rows of two meetups (a guest
    merge updates all the requests of a guest in one statement, and two such transactions in
    opposite order would deadlock). Each transaction takes the dispatch lock again: the commit of
    the one before released it. If another worker took it in between, this one stops: the rows the
    other worker marked are not claimed twice, because the claim only touches notified_at IS NULL.

    Returns [] without doing anything when another worker holds the dispatch lock (no rollback:
    the caller's session closes, and that releases the transaction).
    """
    if not _try_dispatch_lock(session):
        return []
    meetups = session.exec(
        select(col(RegistrationRequest.org_id), col(RegistrationRequest.meetup_id))
        .where(col(RegistrationRequest.notified_at).is_(None))
        .distinct()
        .order_by(col(RegistrationRequest.meetup_id))
    ).all()

    batches: list[PushBatch] = []
    for index, (org_id, meetup_id) in enumerate(meetups):
        if index > 0 and not _try_dispatch_lock(session):
            break
        batch = _claim_meetup(session, now, org_id, meetup_id)
        session.commit()
        if batch is None:
            continue
        batches.append(batch)
        log.info(
            "Push batch claimed",
            org_id=str(batch.org_id),
            meetup_id=str(batch.meetup_id),
            new=batch.new_pending,
            pending=batch.pending_total,
        )
    session.commit()
    return batches


def _discard_stale(session: Session, now: datetime, meetup_id: uuid.UUID) -> None:
    """
    Mark the unannounced requests of the meetup older than STALE_AFTER as done, without a push.

    The caller already holds the meetup FOR SHARE. The rows are taken FOR UPDATE SKIP LOCKED in id
    order: it never waits for a row that a guest merge holds (the next tick takes it).
    notified_at = created_at, not now: a discarded request must not count as a push for MIN_GAP.
    """
    stale_ids = session.exec(
        select(col(RegistrationRequest.id))
        .where(
            col(RegistrationRequest.meetup_id) == meetup_id,
            col(RegistrationRequest.notified_at).is_(None),
            col(RegistrationRequest.created_at) < now - STALE_AFTER,
        )
        .order_by(col(RegistrationRequest.id))
        .with_for_update(skip_locked=True)
    ).all()
    if not stale_ids:
        return
    session.execute(
        sa_update(RegistrationRequest)
        .where(col(RegistrationRequest.id).in_(stale_ids))
        .values(notified_at=RegistrationRequest.created_at)
    )
    log.info("Push skipped stale requests", meetup_id=str(meetup_id), count=len(stale_ids))


def _is_due(session: Session, now: datetime, meetup_id: uuid.UUID) -> bool:
    """True if the first unannounced request is BATCH_WINDOW old and the last real push is MIN_GAP old."""
    first_unannounced = session.exec(
        select(func.min(col(RegistrationRequest.created_at))).where(
            col(RegistrationRequest.meetup_id) == meetup_id, col(RegistrationRequest.notified_at).is_(None)
        )
    ).one()
    if first_unannounced is None or first_unannounced > now - BATCH_WINDOW:
        return False
    last_push = session.exec(
        select(func.max(col(RegistrationRequest.notified_at))).where(
            col(RegistrationRequest.meetup_id) == meetup_id,
            col(RegistrationRequest.notified_at) > col(RegistrationRequest.created_at),
        )
    ).one()
    return last_push is None or last_push <= now - MIN_GAP


def _claim_meetup(session: Session, now: datetime, org_id: uuid.UUID, meetup_id: uuid.UUID) -> PushBatch | None:
    """
    Claim every unannounced request of the meetup if it is due; the batch is None when it is not
    due or none of them is still pending.

    The meetup is read FOR SHARE first, before any of its requests: finalizing takes it FOR UPDATE
    and then updates its requests, so locking the requests first could deadlock with it.
    A request that is already decided is claimed too, but it does not count as a push for MIN_GAP
    (notified_at = created_at) and does not count in new_pending.
    """
    meetup = session.exec(
        select(Meetup).where(Meetup.id == meetup_id, Meetup.org_id == org_id).with_for_update(read=True)
    ).first()
    if meetup is None:
        return None
    _discard_stale(session, now, meetup_id)
    if not _is_due(session, now, meetup_id):
        return None
    pending = RegistrationStatus.PENDING.value
    statuses = (
        session.execute(
            sa_update(RegistrationRequest)
            .where(col(RegistrationRequest.meetup_id) == meetup_id, col(RegistrationRequest.notified_at).is_(None))
            .values(
                notified_at=case(
                    (col(RegistrationRequest.status) == pending, now),
                    else_=col(RegistrationRequest.created_at),
                )
            )
            .returning(col(RegistrationRequest.status))
        )
        .scalars()
        .all()
    )
    new_pending = sum(1 for status in statuses if status == pending)
    if new_pending == 0:
        return None
    pending_total = session.exec(
        select(func.count())
        .select_from(RegistrationRequest)
        .where(col(RegistrationRequest.meetup_id) == meetup_id, col(RegistrationRequest.status) == pending)
    ).one()
    return PushBatch(
        org_id=org_id,
        meetup_id=meetup_id,
        meetup_name=meetup.name,
        new_pending=new_pending,
        pending_total=pending_total,
    )


# -- Delivery ---------------------------------------------------------------------

# Statuses of a push service that say the subscription is gone for good.
GONE_STATUSES = (404, 410)
SENT_STATUSES = (200, 201, 202)


@dataclass(frozen=True)
class DeliverySummary:
    """What happened to the pushes of one batch."""

    sent: int
    removed: int
    failed: int


def deliver_batch(
    session_factory: SessionFactory,
    sender: PushSender,
    batch: PushBatch,
    should_stop: Callable[[], bool],
) -> DeliverySummary:
    """
    Send the batch to every subscription of every current admin of its org.

    The recipients are read now, not when the request came in: an admin who became STAFF or was
    disabled meanwhile gets nothing. A subscription the push service reports gone (404, 410) is
    deleted; any other failure is logged and the row stays. One failing send never stops the rest.
    should_stop is checked before each send, so a shutdown loses the rest of the batch (at most once).
    """
    with session_factory() as session:
        recipient_ids = org_admin_recipient_ids(session, batch.org_id)
        subscriptions = list(
            session.exec(
                select(PushSubscription)
                .where(col(PushSubscription.user_id).in_(recipient_ids))
                .order_by(col(PushSubscription.user_id), col(PushSubscription.id))
            ).all()
        )
    topic = batch.meetup_id.hex
    sent = removed = failed = 0
    for subscription in subscriptions:
        if should_stop():
            break
        lang = PushLang.EN if subscription.lang == PushLang.EN else PushLang.ES
        payload = json.dumps(build_payload(batch, lang), separators=(",", ":"))
        try:
            status = sender.send(subscription, payload, topic)
        except Exception:
            log.exception(
                "Push delivery crashed",
                subscription_id=str(subscription.id),
                endpoint_host=endpoint_host(subscription.endpoint),
            )
            failed += 1
            continue
        if status in SENT_STATUSES:
            sent += 1
        elif status in GONE_STATUSES:
            if _remove_subscription(session_factory, subscription, status):
                removed += 1
        else:
            failed += 1
            log.warning(
                "Push delivery failed",
                subscription_id=str(subscription.id),
                endpoint_host=endpoint_host(subscription.endpoint),
                status=status,
            )
    log.info("Push batch delivered", meetup_id=str(batch.meetup_id), sent=sent, removed=removed, failed=failed)
    return DeliverySummary(sent=sent, removed=removed, failed=failed)


def _remove_subscription(session_factory: SessionFactory, subscription: PushSubscription, status: int | None) -> bool:
    """
    Delete the subscription the push service reported gone, only if it is the one that was sent to.

    A browser can resubscribe with the same endpoint (new keys, new updated_at) while the send was
    in flight: that row is alive, so it stays. Returns whether a row was deleted.
    """
    with session_factory() as session:
        result = session.exec(
            delete(PushSubscription).where(
                col(PushSubscription.id) == subscription.id,
                col(PushSubscription.updated_at) == subscription.updated_at,
            )
        )
        session.commit()
    if result.rowcount == 0:
        return False
    log.info(
        "Push subscription removed",
        subscription_id=str(subscription.id),
        user_id=subscription.user_id,
        status=status,
    )
    return True


def run_tick(
    session_factory: SessionFactory,
    sender_factory: Callable[[], PushSender],
    now: datetime,
    should_stop: Callable[[], bool],
) -> int:
    """One pass of the dispatcher: claim the due batches, then deliver them. Returns how many batches."""
    with session_factory() as session:
        batches = claim_due_batches(session, now)
    if not batches:
        return 0
    sender = sender_factory()
    try:
        for batch in batches:
            deliver_batch(session_factory, sender, batch, should_stop)
    finally:
        sender.close()
    return len(batches)
