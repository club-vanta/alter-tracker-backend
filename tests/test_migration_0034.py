"""
Migration 0034: push_subscriptions and registration_requests.notified_at.

Same pattern as the 0033 tests: back to the schema right after 0033's
successor is undone, run 0034's upgrade or downgrade, check. The test
rollback restores the schema.
"""

from datetime import UTC, datetime

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text
from sqlmodel import Session

from app.models.models import Meetup, Organization, User
from tests.conftest import make_api_token, make_registration_request
from tests.migration_helpers import load_migration, run_downgrades_after


def _run(session: Session, step: str) -> None:
    with Operations.context(MigrationContext.configure(session.connection())):
        getattr(load_migration("0034"), step)()


def _columns(session: Session, table: str) -> set[str]:
    return {c["name"] for c in sa_inspect(session.connection()).get_columns(table)}


def test_downgrade_and_upgrade(session: Session):
    """WHY: Production gets the table and the column from this migration, and the way back must work."""
    run_downgrades_after(session, "0034")
    _run(session, "downgrade")
    assert "push_subscriptions" not in sa_inspect(session.connection()).get_table_names()
    assert "notified_at" not in _columns(session, "registration_requests")

    _run(session, "upgrade")

    inspector = sa_inspect(session.connection())
    assert "push_subscriptions" in inspector.get_table_names()
    assert _columns(session, "push_subscriptions") == {
        "id",
        "user_id",
        "endpoint",
        "p256dh",
        "auth",
        "lang",
        "created_at",
        "updated_at",
    }
    assert "notified_at" in _columns(session, "registration_requests")
    index_names = {i["name"] for i in inspector.get_indexes("registration_requests")}
    assert "ix_registration_requests_unnotified" in index_names
    assert "ix_push_subscriptions_user_id" in {i["name"] for i in inspector.get_indexes("push_subscriptions")}


def test_upgrade_marks_existing_requests_as_notified(
    session: Session, org: Organization, meetup: Meetup, admin_user: User
):
    """
    Verify that existing requests come out of the upgrade already notified, at their created_at.

    WHY: turning push on must not announce old requests, and created_at (not now) keeps them
    from counting as a real push for the spacing rule.
    """
    token, _ = make_api_token(session, org=org, created_by=admin_user)
    created_at = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    make_registration_request(session, meetup=meetup, token=token, phone="+5491144445555", created_at=created_at)
    run_downgrades_after(session, "0034")
    _run(session, "downgrade")

    _run(session, "upgrade")

    row = session.execute(text("SELECT notified_at, created_at FROM registration_requests")).one()
    assert row.notified_at == created_at
    assert row.created_at == created_at
