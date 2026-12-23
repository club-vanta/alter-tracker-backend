"""
The pieces of token authentication below the routes: the IP filter, the quota counter and its commits.

The counter must count every request across the two uvicorn workers, so two tests here
use their own connections and committed rows: the fixture session's rows are invisible
from another connection. They delete what they commit in a finally, newest first.
"""

import threading
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
import structlog
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlmodel import Session, col, delete, select

from app.core.config import get_settings
from app.core.database import get_session
from app.core.deps import warn_if_client_ip_unknown
from app.main import app
from app.models.models import ApiTokenRateWindow, Organization, OrgApiToken, User
from app.services.api_tokens import (
    RateBucket,
    RateState,
    _count_use,  # pyright: ignore[reportPrivateUsage]
    _increment_rate,  # pyright: ignore[reportPrivateUsage]
    consume_rate,
    generate_secret,
    hash_secret,
    ip_allowed,
    rate_limit_headers,
    rate_window_start,
)
from tests.conftest import make_api_token, make_user, test_engine

# -- IP filter -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ip_in", "ip_not_in", "caller", "allowed"),
    [
        ([], [], None, True),
        ([], [], "testclient", True),
        (["203.0.113.0/24"], [], None, False),
        (["203.0.113.0/24"], [], "testclient", False),
        ([], ["198.51.100.0/24"], None, False),
        (["203.0.113.0/24"], [], " 203.0.113.9 ", True),
        (["203.0.113.0/24"], [], "::ffff:203.0.113.9", True),
        (["203.0.113.0/24", "2001:db8::/32"], [], "2001:db8::1", True),
        (["2001:db8::/32"], [], "203.0.113.9", False),
        (["0.0.0.0/0"], ["203.0.113.9/32"], "203.0.113.9", False),
    ],
)
def test_ip_allowed(ip_in: list[str], ip_not_in: list[str], caller: str | None, allowed: bool):
    """WHY: No filter passes anyone; with a filter, an unknown IP fails closed and not_in always wins (spec 9.1)."""
    assert ip_allowed(ip_in, ip_not_in, caller) is allowed


# -- Windows and headers -----------------------------------------------------------


def test_rate_window_start_rounds_down_to_five_minutes():
    """WHY: A fixed window: every worker computes the same row for the same moment."""
    assert rate_window_start(datetime(2027, 1, 1, 10, 7, 59, tzinfo=UTC)) == datetime(2027, 1, 1, 10, 5, tzinfo=UTC)


def test_rate_limit_headers_list_every_quota_and_retry_after_when_exceeded():
    """WHY: Clients read Ratelimit like Cloudflare's; Retry-After only comes with a 429."""
    general = RateState(RateBucket.GENERAL, limit=1200, used=10, reset_seconds=30)
    external = RateState(RateBucket.EXTERNAL, limit=30, used=31, reset_seconds=30)

    assert rate_limit_headers([general]) == {
        "Ratelimit": '"general";r=1190;t=30',
        "Ratelimit-Policy": '"general";q=1200;w=300',
    }
    assert rate_limit_headers([general, external]) == {
        "Ratelimit": '"general";r=1190;t=30, "external";r=0;t=30',
        "Ratelimit-Policy": '"general";q=1200;w=300, "external";q=30;w=300',
        "Retry-After": "30",
    }


def test_weight_counts_as_many_units(session: Session, org: Organization, admin_user: User):
    """WHY: refresh-mazmo and sync weigh 5 in the external quota (spec 10.1): a weight-5 call leaves limit - 5."""
    token, _ = make_api_token(session, org=org, created_by=admin_user)

    state = _count_use(session, token.id, RateBucket.EXTERNAL, datetime.now(UTC), limit=30, weight=5)

    assert state.remaining == 25


def test_new_window_deletes_this_bucket_windows_older_than_an_hour(
    session: Session, org: Organization, admin_user: User
):
    """WHY: The table must not grow forever, and a cleanup of other buckets could deadlock across workers."""
    token, _ = make_api_token(session, org=org, created_by=admin_user)
    now = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)
    session.add_all(
        [
            ApiTokenRateWindow(token_id=token.id, bucket="general", window_start=now - timedelta(hours=2), count=3),
            ApiTokenRateWindow(token_id=token.id, bucket="general", window_start=now - timedelta(minutes=30), count=3),
            ApiTokenRateWindow(token_id=token.id, bucket="verify", window_start=now - timedelta(hours=2), count=3),
        ]
    )
    session.flush()

    _count_use(session, token.id, RateBucket.GENERAL, now, limit=10, weight=1)

    rows = session.exec(select(ApiTokenRateWindow.bucket, ApiTokenRateWindow.window_start)).all()
    assert sorted(rows) == sorted(
        [
            ("general", now - timedelta(minutes=30)),
            ("general", now),
            ("verify", now - timedelta(hours=2)),
        ]
    )


def test_startup_warns_without_client_ip_header_in_production():
    """WHY: In production without the setting every filtered token fails closed: the operator must see why."""
    with structlog.testing.capture_logs() as logs:
        warn_if_client_ip_unknown(get_settings().model_copy(update={"json_logs": True, "client_ip_header": None}))
        warn_if_client_ip_unknown(get_settings().model_copy(update={"json_logs": True, "client_ip_header": "X"}))
        warn_if_client_ip_unknown(get_settings().model_copy(update={"json_logs": False, "client_ip_header": None}))

    assert [entry["log_level"] for entry in logs] == ["warning"]


# -- Committed rows --------------------------------------------------------------------


@pytest.fixture
def committed_token(setup_test_database: None) -> Iterator[tuple[OrgApiToken, str]]:
    """A user, an org and a token committed for real, so other connections see them. Deleted afterwards."""
    secret = generate_secret()
    with Session(test_engine) as seed:
        user = make_user(seed, username=f"rate-{uuid.uuid4().hex[:8]}")
        org = Organization(name="Rate Org", slug=f"rate-{uuid.uuid4().hex[:8]}")
        seed.add(org)
        seed.flush()
        assert user.id is not None
        token = OrgApiToken(
            org_id=org.id,
            name="Rate",
            permissions=["registrations:create"],
            secret_hash=hash_secret(secret),
            created_by_id=user.id,
        )
        seed.add(token)
        seed.commit()
        seed.refresh(token)
        seed.expunge(token)
        user_id, org_id = user.id, org.id
    try:
        yield token, secret
    finally:
        with Session(test_engine) as cleanup:
            cleanup.exec(delete(ApiTokenRateWindow).where(col(ApiTokenRateWindow.token_id) == token.id))
            cleanup.exec(delete(OrgApiToken).where(col(OrgApiToken.id) == token.id))
            cleanup.exec(delete(Organization).where(col(Organization.id) == org_id))
            cleanup.exec(delete(User).where(col(User.id) == user_id))
            cleanup.commit()


def _committed_count(token_id: uuid.UUID, bucket: str) -> int:
    with test_engine.connect() as other:
        value = other.execute(
            text("SELECT coalesce(sum(count), 0) FROM api_token_rate_windows WHERE token_id = :t AND bucket = :b"),
            {"t": token_id, "b": bucket},
        ).scalar_one()
    return int(value)


def test_concurrent_increments_both_count(committed_token: tuple[OrgApiToken, str]):
    """
    Verify that a second increment of the same window waits for the first and then counts on top of it.

    WHY: Two workers serve the same token; two increments in sequence would give 2 even if the upsert lost one.
    """
    token, _ = committed_token
    window = rate_window_start(datetime.now(UTC))
    results: dict[str, int] = {}

    with Session(test_engine) as first, Session(test_engine) as second:
        assert _increment_rate(first, token.id, RateBucket.GENERAL, window, 1) == 1
        second_pid = second.execute(text("SELECT pg_backend_pid()")).scalar_one()
        second.execute(text("SET LOCAL lock_timeout = '10s'"))

        def run_second() -> None:
            results["second"] = _increment_rate(second, token.id, RateBucket.GENERAL, window, 1)
            second.commit()

        worker = threading.Thread(target=run_second)
        worker.start()
        deadline = time.monotonic() + 10
        with test_engine.connect() as watcher:
            while time.monotonic() < deadline:
                waiting = watcher.execute(
                    text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"), {"pid": second_pid}
                ).scalar_one_or_none()
                if waiting == "Lock":
                    break
                time.sleep(0.05)
            else:
                pytest.fail("The second increment never waited for the first one's row lock")
        first.commit()
        worker.join(timeout=10)

    assert results["second"] == 2
    assert _committed_count(token.id, "general") == 2


@pytest.fixture
def real_session_client(setup_test_database: None) -> Iterator[TestClient]:
    """A client whose requests use real sessions: a missing commit is then lost, as in production."""

    def real_session() -> Iterator[Session]:
        with Session(test_engine) as session:
            yield session

    app.dependency_overrides[get_session] = real_session
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def test_verify_commits_its_quota(real_session_client: TestClient, committed_token: tuple[OrgApiToken, str]):
    """WHY: The verify route never commits; without its own commit the verify quota would never fire."""
    token, secret = committed_token

    resp = real_session_client.get("/api-tokens/verify", headers={"Authorization": f"Bearer {secret}"})

    assert resp.status_code == status.HTTP_200_OK
    assert _committed_count(token.id, "verify") == 1


def test_a_429_still_counts(real_session_client: TestClient, committed_token: tuple[OrgApiToken, str]):
    """WHY: The request rejected by the limit counts too (spec 10.2): the increment is committed before the 429."""
    token, secret = committed_token
    settings = get_settings().model_copy(update={"api_token_rate_general": 0})
    app.dependency_overrides[get_settings] = lambda: settings

    resp = real_session_client.post(
        "/integrations/registrations", json={}, headers={"Authorization": f"Bearer {secret}"}
    )

    assert resp.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert _committed_count(token.id, "general") == 1


def test_a_failing_route_still_counts(real_session_client: TestClient, committed_token: tuple[OrgApiToken, str]):
    """WHY: A request that fails after authentication (here a 409) has used the quota all the same."""
    token, secret = committed_token
    body = {
        "meetup_id": str(uuid.uuid4()),
        "alias": "Lu",
        "phone": "011 15 4444-5555",
        "telegram_username": "lu_tg_1",
        "accepted_rules": True,
        "confirmed_adult": True,
    }

    resp = real_session_client.post(
        "/integrations/registrations", json=body, headers={"Authorization": f"Bearer {secret}"}
    )

    assert resp.status_code == status.HTTP_409_CONFLICT
    assert _committed_count(token.id, "general") == 1


def test_consume_rate_commits_the_increment(committed_token: tuple[OrgApiToken, str]):
    """WHY: The external quota of PR B must count even when the route fails after it (spec 10.2)."""
    token, _ = committed_token

    with Session(test_engine) as session:
        state = consume_rate(session, token.id, RateBucket.EXTERNAL, datetime.now(UTC), limit=30, weight=5)

    assert state.used == 5
    assert _committed_count(token.id, "external") == 5
