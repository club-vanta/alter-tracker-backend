"""
Migration 0033: Telegram username on registration requests (required) and guests.

Same pattern as the 0032 tests: back to the schema right after 0032, run
0033's upgrade or downgrade, check. The test rollback restores the schema.
"""

import pytest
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
        getattr(load_migration("0033"), step)()


def _columns(session: Session, table: str) -> dict[str, bool]:
    """Column name to nullable."""
    return {c["name"]: c["nullable"] for c in sa_inspect(session.connection()).get_columns(table)}


def test_downgrade_and_upgrade(session: Session):
    """WHY: Production gets the columns from this migration, and the way back must work."""
    run_downgrades_after(session, "0033")
    _run(session, "downgrade")
    assert "telegram_username" not in _columns(session, "registration_requests")
    assert "telegram_username" not in _columns(session, "guests")

    _run(session, "upgrade")

    assert _columns(session, "registration_requests")["telegram_username"] is False
    assert _columns(session, "guests")["telegram_username"] is True
    indexes = sa_inspect(session.connection()).get_indexes("guests")
    assert {"name": "ix_guests_org_telegram", "columns": ["org_id", "telegram_username"]} in [
        {"name": i["name"], "columns": i["column_names"]} for i in indexes
    ]


def test_upgrade_refuses_when_requests_exist(session: Session, org: Organization, meetup: Meetup, admin_user: User):
    """WHY: A NOT NULL column without backfill must stop the deploy with a clear message, not a bare SQL error."""
    token, _ = make_api_token(session, org=org, created_by=admin_user)
    make_registration_request(session, meetup=meetup, token=token, phone="+5491144445555")
    run_downgrades_after(session, "0033")
    _run(session, "downgrade")

    with pytest.raises(RuntimeError, match="there are 1 requests"):
        _run(session, "upgrade")

    session.execute(text("DELETE FROM registration_requests"))
    _run(session, "upgrade")
    assert "telegram_username" in _columns(session, "registration_requests")
