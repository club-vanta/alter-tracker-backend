"""Tests of the push dispatch: which requests are due (claim) and how they are delivered."""

import json
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import event, text
from sqlmodel import Session, select
from structlog.testing import capture_logs

from app.models.models import (
    Meetup,
    Organization,
    OrgApiToken,
    OrgRole,
    PushLang,
    PushSubscription,
    RegistrationRequest,
    User,
)
from app.services.push import PushBatch, build_payload
from app.services.push_dispatch import PUSH_DISPATCH_LOCK, _claim_meetup, claim_due_batches, deliver_batch, run_tick
from tests.conftest import (
    make_api_token,
    make_meetup,
    make_org,
    make_org_member,
    make_push_subscription,
    make_registration_request,
    make_user,
    test_engine,
)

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


def test_claim_reads_the_meetup_for_share_before_any_of_its_rows_and_commits_per_meetup(
    session: Session, meetup: Meetup, token: OrgApiToken, org: Organization
):
    """
    Verify the lock order in the SQL, per meetup: the meetup FOR SHARE, then its stale rows FOR UPDATE
    SKIP LOCKED, then the UPDATEs, and a commit before the next meetup starts.

    WHY: finalizing takes the meetup FOR UPDATE and then updates its requests, and a guest merge
    updates requests of several meetups in one statement. Locking requests first, or holding the rows
    of two meetups in one transaction, could deadlock with them.
    """
    other = make_meetup(session, org=org, mazmo_meetup_url="https://mazmo.net/o/other-3")
    for each in sorted((meetup, other), key=lambda m: m.id):
        _request(session, each, token, age=timedelta(minutes=40))
        _request(session, each, token, age=timedelta(seconds=70))
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    def record_commit(_session: Session) -> None:
        statements.append("COMMIT")

    connection = session.connection()
    event.listen(connection, "before_cursor_execute", record)
    event.listen(session, "after_commit", record_commit)
    try:
        assert len(claim_due_batches(session, NOW)) == 2
    finally:
        event.remove(connection, "before_cursor_execute", record)
        event.remove(session, "after_commit", record_commit)

    shares = [i for i, sql in enumerate(statements) if "FROM meetups" in sql and "FOR SHARE" in sql]
    skips = [i for i, sql in enumerate(statements) if "FOR UPDATE SKIP LOCKED" in sql]
    updates = [i for i, sql in enumerate(statements) if sql.startswith("UPDATE registration_requests")]
    commits = [i for i, sql in enumerate(statements) if sql == "COMMIT"]
    assert len(shares) == len(skips) == 2
    assert len(updates) == 4
    # Meetup 1: share, then rows; a commit; only then meetup 2.
    assert shares[0] < skips[0] < updates[0] < updates[1] < commits[0] < shares[1] < skips[1] < updates[2]


def test_claim_stops_when_another_dispatcher_takes_the_lock_between_meetups(
    session: Session, meetup: Meetup, token: OrgApiToken, org: Organization
):
    """WHY: each meetup is its own transaction, so the lock is taken again."""
    other = make_meetup(session, org=org, mazmo_meetup_url="https://mazmo.net/o/other-4")
    _request(session, meetup, token, age=timedelta(seconds=70))
    late = _request(session, other, token, age=timedelta(seconds=70))

    with patch("app.services.push_dispatch._try_dispatch_lock", side_effect=[True, False]):
        batches = claim_due_batches(session, NOW)

    assert len(batches) == 1
    claimed_meetup = batches[0].meetup_id
    unclaimed = other if claimed_meetup == meetup.id else meetup
    assert (
        session.exec(select(RegistrationRequest.notified_at).where(RegistrationRequest.meetup_id == unclaimed.id)).one()
        is None
    )
    assert late is not None


# -- Payload ----------------------------------------------------------------------

MEETUP_ID = uuid.UUID("6f1c2d3e-0000-4000-8000-000000000001")
ORG_ID = uuid.UUID("2b9e0000-0000-4000-8000-000000000002")


def _batch(name: str = "Alter #12", new: int = 3, total: int = 5) -> PushBatch:
    return PushBatch(org_id=ORG_ID, meetup_id=MEETUP_ID, meetup_name=name, new_pending=new, pending_total=total)


def test_payload_has_only_the_contract_keys():
    """WHY: Velvet's service worker reads exactly these keys, and an extra one could leak data."""
    payload = build_payload(_batch(), PushLang.ES)

    assert set(payload) == {"v", "title", "body", "tag", "url"}
    assert payload["v"] == 1
    assert payload["tag"] == f"registration-requests:{MEETUP_ID}"
    assert payload["url"] == f"/meetups/{MEETUP_ID}?tab=requests&org={ORG_ID}"


def test_payload_never_contains_contact_data(session: Session, meetup: Meetup, token: OrgApiToken):
    """WHY: the push shows on the lock screen and goes through third party servers."""
    request = make_registration_request(
        session,
        meetup=meetup,
        token=token,
        phone="+5491177778888",
        telegram_username="secret_tg_handle",
        alias="SecretAlias",
        created_at=NOW - timedelta(seconds=70),
    )
    [batch] = claim_due_batches(session, NOW)

    for lang in PushLang:
        serialized = json.dumps(build_payload(batch, lang))
        for secret in (request.phone, "77778888", request.telegram_username, request.alias):
            assert secret not in serialized


@pytest.mark.parametrize(
    ("lang", "new", "title", "body"),
    [
        (PushLang.ES, 1, "1 solicitud nueva para Alter #12", "Pendientes de revisar: 5"),
        (PushLang.ES, 3, "3 solicitudes nuevas para Alter #12", "Pendientes de revisar: 5"),
        (PushLang.EN, 1, "1 new request for Alter #12", "Waiting for review: 5"),
        (PushLang.EN, 3, "3 new requests for Alter #12", "Waiting for review: 5"),
    ],
)
def test_payload_copy(lang: PushLang, new: int, title: str, body: str):
    """WHY: the text is the product; the service worker shows it as it comes."""
    payload = build_payload(_batch(new=new), lang)

    assert (payload["title"], payload["body"]) == (title, body)


def test_payload_truncates_a_long_meetup_name():
    """WHY: a long name would push the count off the lock screen."""
    payload = build_payload(_batch(name="A" * 80, new=1), PushLang.EN)

    assert payload["title"] == f"1 new request for {'A' * 57}..."


# -- Delivery ---------------------------------------------------------------------


class FakeSender:
    """Records every send and answers with the programmed statuses (201 by default)."""

    def __init__(
        self,
        statuses: dict[str, int | None | Exception] | None = None,
        on_send: Callable[[PushSubscription], None] | None = None,
    ) -> None:
        self.statuses = statuses or {}
        self.on_send = on_send
        self.calls: list[tuple[PushSubscription, dict, str]] = []
        self.closed = False

    def send(self, subscription: PushSubscription, payload: str, topic: str) -> int | None:
        self.calls.append((subscription, json.loads(payload), topic))
        if self.on_send is not None:
            self.on_send(subscription)
        result = self.statuses.get(subscription.endpoint, 201)
        if isinstance(result, Exception):
            raise result
        return result

    def close(self) -> None:
        self.closed = True


def _factory(session: Session) -> Callable[[], AbstractContextManager[Session]]:
    return lambda: nullcontext(session)


def _admin(session: Session, org: Organization, username: str, role: OrgRole = OrgRole.ADMIN) -> User:
    user = make_user(session, username=username)
    make_org_member(session, org=org, user=user, role=role)
    return user


def _deliver(session: Session, sender: FakeSender, org: Organization, meetup: Meetup, stop=lambda: False):
    batch = PushBatch(org_id=org.id, meetup_id=meetup.id, meetup_name="Alter", new_pending=1, pending_total=1)
    return deliver_batch(_factory(session), sender, batch, stop)  # type: ignore[arg-type]


def test_deliver_sends_to_every_subscription_of_every_admin(session: Session, org: Organization, meetup: Meetup):
    """WHY: each admin wants the notice on every device."""
    first = _admin(session, org, "first")
    second = _admin(session, org, "second")
    for user, count in ((first, 2), (second, 1)):
        for _ in range(count):
            make_push_subscription(session, user=user)
    sender = FakeSender()

    summary = _deliver(session, sender, org, meetup)

    assert (summary.sent, summary.removed, summary.failed) == (3, 0, 0)
    assert len(sender.calls) == 3
    assert {topic for _, _, topic in sender.calls} == {meetup.id.hex}


def test_deliver_skips_staff_and_admins_of_other_orgs(session: Session, org: Organization, meetup: Meetup):
    """WHY: only the admins of the org of the meetup are told about its requests."""
    admin = _admin(session, org, "admin_in")
    staff = _admin(session, org, "staff_in", OrgRole.STAFF)
    other_org = make_org(session, name="Other", slug="other")
    outsider = _admin(session, other_org, "admin_out")
    wanted = make_push_subscription(session, user=admin)
    for user in (staff, outsider):
        make_push_subscription(session, user=user)
    sender = FakeSender()

    _deliver(session, sender, org, meetup)

    assert [call[0].id for call in sender.calls] == [wanted.id]


@pytest.mark.parametrize("status", [404, 410])
def test_deliver_deletes_the_subscription_on_gone(session: Session, org: Organization, meetup: Meetup, status: int):
    """WHY: the push service says the browser unsubscribed, so there is nothing to keep."""
    admin = _admin(session, org, "admin_gone")
    gone = make_push_subscription(session, user=admin, endpoint="https://fcm.googleapis.com/fcm/send/gone")
    kept = make_push_subscription(session, user=admin, endpoint="https://fcm.googleapis.com/fcm/send/kept")
    sender = FakeSender({gone.endpoint: status})

    summary = _deliver(session, sender, org, meetup)

    assert (summary.sent, summary.removed, summary.failed) == (1, 1, 0)
    session.expire_all()
    assert [row.id for row in session.exec(select(PushSubscription)).all()] == [kept.id]


@pytest.mark.parametrize("status", [400, 403, 429, 500, None])
def test_deliver_keeps_the_subscription_on_other_failures(
    session: Session, org: Organization, meetup: Meetup, status: int | None
):
    """WHY: a push service that is down or limiting must not make us forget a good subscription."""
    admin = _admin(session, org, "admin_fail")
    subscription = make_push_subscription(session, user=admin)
    sender = FakeSender({subscription.endpoint: status})

    summary = _deliver(session, sender, org, meetup)

    assert (summary.sent, summary.removed, summary.failed) == (0, 0, 1)
    session.expire_all()
    assert session.get(PushSubscription, subscription.id) is not None


def test_deliver_continues_after_an_unexpected_error(session: Session, org: Organization, meetup: Meetup):
    """WHY: one broken device must not take the notice away from the others."""
    admin = _admin(session, org, "admin_boom")
    boom = make_push_subscription(session, user=admin, endpoint="https://fcm.googleapis.com/fcm/send/boom")
    make_push_subscription(session, user=admin, endpoint="https://fcm.googleapis.com/fcm/send/fine")
    sender = FakeSender({boom.endpoint: RuntimeError("boom")})

    summary = _deliver(session, sender, org, meetup)

    assert (summary.sent, summary.removed, summary.failed) == (1, 0, 1)
    assert len(sender.calls) == 2


def test_deliver_uses_each_subscription_language(session: Session, org: Organization, meetup: Meetup):
    """WHY: each device gets the text in the language it subscribed with."""
    admin = _admin(session, org, "admin_lang")
    spanish = make_push_subscription(session, user=admin, lang="es")
    english = make_push_subscription(session, user=admin, lang="en")
    sender = FakeSender()

    _deliver(session, sender, org, meetup)

    titles = {call[0].id: call[1]["title"] for call in sender.calls}
    assert titles[spanish.id] == "1 solicitud nueva para Alter"
    assert titles[english.id] == "1 new request for Alter"


def test_deliver_stops_between_sends_when_asked(session: Session, org: Organization, meetup: Meetup):
    """WHY: on shutdown the API must not keep sending past its grace period."""
    admin = _admin(session, org, "admin_stop")
    for _ in range(3):
        make_push_subscription(session, user=admin)
    sender = FakeSender()

    summary = _deliver(session, sender, org, meetup, stop=lambda: len(sender.calls) >= 1)

    assert summary.sent == 1
    assert len(sender.calls) == 1


def test_run_tick_claims_and_delivers_once(session: Session, org: Organization, meetup: Meetup, token: OrgApiToken):
    """WHY: two ticks in a row must send one push, not two."""
    admin = _admin(session, org, "admin_tick")
    make_push_subscription(session, user=admin)
    _request(session, meetup, token, age=timedelta(seconds=70))
    senders: list[FakeSender] = []

    def sender_factory() -> FakeSender:
        senders.append(FakeSender())
        return senders[-1]

    first = run_tick(_factory(session), sender_factory, NOW, lambda: False)  # type: ignore[arg-type]
    second = run_tick(_factory(session), sender_factory, NOW + timedelta(seconds=15), lambda: False)  # type: ignore[arg-type]

    assert (first, second) == (1, 0)
    assert len(senders) == 1
    assert len(senders[0].calls) == 1
    assert senders[0].closed


def test_claim_meetup_returns_none_when_the_meetup_is_gone(session: Session, org: Organization):
    """WHY: a meetup deleted between the selection and the lock must not crash the tick."""
    assert _claim_meetup(session, NOW, org.id, uuid.uuid4()) is None


def test_deliver_keeps_a_gone_subscription_that_was_renewed_during_the_send(
    session: Session, org: Organization, meetup: Meetup
):
    """
    Verify that a 410 deletes the row only if it is unchanged since it was read.

    WHY: the browser may resubscribe with the same endpoint while the send is in flight, and that
    row is alive with new keys.
    """
    admin = _admin(session, org, "admin_renew")
    subscription = make_push_subscription(session, user=admin)

    def renew(sub: PushSubscription) -> None:
        session.execute(
            text("UPDATE push_subscriptions SET updated_at = updated_at + interval '1 second' WHERE id = :id"),
            {"id": sub.id},
        )

    sender = FakeSender({subscription.endpoint: 410}, on_send=renew)

    summary = _deliver(session, sender, org, meetup)

    assert (summary.sent, summary.removed, summary.failed) == (0, 0, 0)
    session.expire_all()
    assert session.get(PushSubscription, subscription.id) is not None


def test_deliver_logs_failures_by_host_and_never_the_endpoint_or_keys(
    session: Session, org: Organization, meetup: Meetup
):
    """WHY: the endpoint is a capability URL and the keys are secrets: logs get the host and the id only."""
    admin = _admin(session, org, "admin_logs")
    failing = make_push_subscription(session, user=admin, endpoint="https://fcm.googleapis.com/fcm/send/secret-1")
    crashing = make_push_subscription(session, user=admin, endpoint="https://fcm.googleapis.com/fcm/send/secret-2")
    sender = FakeSender({failing.endpoint: 500, crashing.endpoint: RuntimeError("boom")})

    with capture_logs() as logs:
        _deliver(session, sender, org, meetup)

    events = {entry["event"]: entry for entry in logs}
    assert events["Push delivery failed"]["endpoint_host"] == "fcm.googleapis.com"
    assert events["Push delivery failed"]["status"] == 500
    assert events["Push delivery crashed"]["endpoint_host"] == "fcm.googleapis.com"
    text_logs = str(logs)
    for secret in ("secret-1", "secret-2", failing.p256dh, failing.auth, crashing.p256dh, crashing.auth):
        assert secret not in text_logs
