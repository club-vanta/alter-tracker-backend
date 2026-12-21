"""Tests of the push dispatch: which requests are due (claim) and how they are delivered."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, text
from sqlmodel import Session

from app.models.models import Meetup, Organization, OrgApiToken, RegistrationRequest, User
from app.services.push_dispatch import PUSH_DISPATCH_LOCK, claim_due_batches
from tests.conftest import make_api_token, make_meetup, make_org, make_registration_request, test_engine

NOW = datetime(2026, 12, 20, 15, 0, tzinfo=UTC)

_phones = iter(range(1000, 100000))


def _request(
    session: Session,
    meetup: Meetup,
    token: OrgApiToken,
    *,
    age: timedelta,
    status: str = "pending",
    notified_at: datetime | None = None,
) -> RegistrationRequest:
    """A request created `age` before NOW, with a phone of its own."""
    return make_registration_request(
        session,
        meetup=meetup,
        token=token,
        phone=f"+54911{next(_phones):08d}",
        status=status,
        created_at=NOW - age,
        notified_at=notified_at,
    )


@pytest.fixture()
def token(session: Session, org: Organization, admin_user: User) -> OrgApiToken:
    return make_api_token(session, org=org, created_by=admin_user)[0]


def _reload(session: Session, request: RegistrationRequest) -> RegistrationRequest:
    session.refresh(request)
    return request


def test_claim_waits_for_the_batch_window(session: Session, meetup: Meetup, token: OrgApiToken):
    """WHY: the window is what lets a burst of requests go out as one push."""
    request = _request(session, meetup, token, age=timedelta(seconds=30))

    assert claim_due_batches(session, NOW) == []
    assert _reload(session, request).notified_at is None

    request.created_at = NOW - timedelta(seconds=61)
    session.flush()

    [batch] = claim_due_batches(session, NOW)
    assert batch.meetup_id == meetup.id


def test_claim_groups_requests_of_a_meetup_in_one_batch(session: Session, meetup: Meetup, token: OrgApiToken):
    """WHY: someone sharing the link in a group must produce one push, not three."""
    for age in (70, 50, 30):
        _request(session, meetup, token, age=timedelta(seconds=age))

    [batch] = claim_due_batches(session, NOW)

    assert (batch.org_id, batch.meetup_id, batch.meetup_name) == (meetup.org_id, meetup.id, meetup.name)
    assert (batch.new_pending, batch.pending_total) == (3, 3)


def test_claim_makes_one_batch_per_meetup(session: Session, meetup: Meetup, token: OrgApiToken, admin_user: User):
    """WHY: each meetup is announced on its own, also across orgs."""
    other_org = make_org(session, name="Other", slug="other")
    other_meetup = make_meetup(session, org=other_org, mazmo_meetup_url="https://mazmo.net/o/other-1")
    other_token = make_api_token(session, org=other_org, created_by=admin_user)[0]
    _request(session, meetup, token, age=timedelta(seconds=70))
    _request(session, other_meetup, other_token, age=timedelta(seconds=70))

    batches = claim_due_batches(session, NOW)

    assert {(b.org_id, b.meetup_id) for b in batches} == {
        (meetup.org_id, meetup.id),
        (other_org.id, other_meetup.id),
    }


def test_claim_marks_requests_so_a_second_claim_returns_nothing(session: Session, meetup: Meetup, token: OrgApiToken):
    """WHY: a request is announced at most once, also with two workers ticking."""
    request = _request(session, meetup, token, age=timedelta(seconds=70))

    assert len(claim_due_batches(session, NOW)) == 1
    assert claim_due_batches(session, NOW) == []
    assert _reload(session, request).notified_at == NOW


def test_claim_waits_min_gap_after_the_last_push_of_the_meetup(session: Session, meetup: Meetup, token: OrgApiToken):
    """WHY: at most 12 pushes an hour per meetup, whatever the pace of the requests."""
    _request(
        session, meetup, token, age=timedelta(minutes=10), notified_at=NOW - timedelta(minutes=2)
    )  # the last real push, 2 minutes ago
    waiting = _request(session, meetup, token, age=timedelta(seconds=70))

    assert claim_due_batches(session, NOW) == []
    assert _reload(session, waiting).notified_at is None

    later = NOW + timedelta(minutes=3, seconds=1)
    waiting.created_at = later - timedelta(seconds=70)
    session.flush()
    [batch] = claim_due_batches(session, later)
    assert batch.new_pending == 1


def test_claim_marks_stale_requests_without_a_batch(session: Session, meetup: Meetup, token: OrgApiToken):
    """WHY: turning push on after a pause must not announce old requests."""
    request = _request(session, meetup, token, age=timedelta(minutes=31))

    assert claim_due_batches(session, NOW) == []
    assert _reload(session, request).notified_at == request.created_at


def test_stale_and_decided_requests_do_not_delay_the_next_batch(session: Session, meetup: Meetup, token: OrgApiToken):
    """
    Verify that requests marked without a push do not count as a push for MIN_GAP.

    WHY: only a real push may hold back the next one.
    """
    stale = _request(session, meetup, token, age=timedelta(minutes=31))
    fresh = _request(session, meetup, token, age=timedelta(seconds=65))

    [batch] = claim_due_batches(session, NOW)

    assert batch.new_pending == 1
    assert _reload(session, stale).notified_at == stale.created_at
    assert _reload(session, fresh).notified_at == NOW


def test_decided_request_claimed_without_a_batch_does_not_delay_the_next_one(
    session: Session, meetup: Meetup, token: OrgApiToken
):
    """WHY: a request decided before its push was claimed is not a push, so it must not hold back the next one."""
    decided = _request(session, meetup, token, age=timedelta(seconds=70), status="approved")
    assert claim_due_batches(session, NOW) == []
    assert _reload(session, decided).notified_at == decided.created_at

    _request(session, meetup, token, age=timedelta(seconds=65))
    [batch] = claim_due_batches(session, NOW + timedelta(seconds=15))

    assert batch.new_pending == 1


def test_claim_skips_meetups_whose_new_requests_are_all_decided(session: Session, meetup: Meetup, token: OrgApiToken):
    """WHY: an admin who approved it in Velvet before the push does not need to hear about it."""
    approved = _request(session, meetup, token, age=timedelta(seconds=70), status="approved")
    rejected = _request(session, meetup, token, age=timedelta(seconds=70), status="rejected")

    assert claim_due_batches(session, NOW) == []
    assert _reload(session, approved).notified_at is not None
    assert _reload(session, rejected).notified_at is not None


def test_claim_counts_pending_total_including_older_notified_ones(session: Session, meetup: Meetup, token: OrgApiToken):
    """WHY: "waiting for review" is everything pending, not only the new ones."""
    for _ in range(2):
        _request(session, meetup, token, age=timedelta(hours=3), notified_at=NOW - timedelta(hours=2))
    _request(session, meetup, token, age=timedelta(seconds=70))

    [batch] = claim_due_batches(session, NOW)

    assert (batch.new_pending, batch.pending_total) == (1, 3)


def test_claim_returns_nothing_while_another_dispatcher_holds_the_lock(
    session: Session, meetup: Meetup, token: OrgApiToken
):
    """WHY: the API runs two workers, and only one may claim a tick."""
    request = _request(session, meetup, token, age=timedelta(seconds=70))
    conn = test_engine.connect()
    try:
        conn.execute(
            text("SELECT pg_advisory_xact_lock(CAST(:c AS integer), CAST(:o AS integer))"),
            {"c": PUSH_DISPATCH_LOCK[0], "o": PUSH_DISPATCH_LOCK[1]},
        )

        assert claim_due_batches(session, NOW) == []
    finally:
        conn.rollback()
        conn.close()

    assert _reload(session, request).notified_at is None
    assert len(claim_due_batches(session, NOW)) == 1


def test_claim_does_not_touch_other_meetups_requests(
    session: Session, meetup: Meetup, token: OrgApiToken, org: Organization
):
    """WHY: each meetup has its own window and its own marks."""
    _request(session, meetup, token, age=timedelta(seconds=70))
    other = make_meetup(session, org=org, mazmo_meetup_url="https://mazmo.net/o/other-2")
    young = _request(session, other, token, age=timedelta(seconds=10))

    [batch] = claim_due_batches(session, NOW)

    assert batch.meetup_id == meetup.id
    assert _reload(session, young).notified_at is None


def test_claim_reads_the_meetup_for_share_before_updating(session: Session, meetup: Meetup, token: OrgApiToken):
    """
    Verify the lock order in the SQL: stale rows FOR UPDATE SKIP LOCKED, then the meetup FOR SHARE, then the UPDATE.

    WHY: finalizing takes the meetup FOR UPDATE and then updates its requests, so the reverse order could deadlock.
    """
    _request(session, meetup, token, age=timedelta(minutes=40))
    _request(session, meetup, token, age=timedelta(seconds=70))
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    connection = session.connection()
    event.listen(connection, "before_cursor_execute", record)
    try:
        claim_due_batches(session, NOW)
    finally:
        event.remove(connection, "before_cursor_execute", record)

    def first(fragment: str) -> int:
        return next(i for i, sql in enumerate(statements) if fragment in sql)

    assert "FOR UPDATE SKIP LOCKED" in statements[first("FOR UPDATE SKIP LOCKED")]
    share = first("FOR SHARE")
    assert "FROM meetups" in statements[share]
    updates = [i for i, sql in enumerate(statements) if sql.startswith("UPDATE registration_requests")]
    assert len(updates) == 2
    assert first("FOR UPDATE SKIP LOCKED") < updates[0] < share < updates[1]
