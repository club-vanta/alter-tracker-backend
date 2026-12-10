"""
Migration 0028: RSVP source (MAZMO, WALKIN, WEB) replaces is_walkin.

Each test brings the create_all schema back to the shape right after 0027
(the downgrade of every later migration, then 0028's), seeds rows with raw
SQL, runs upgrade() and checks the result. Postgres DDL is transactional,
so the test rollback restores the schema.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text
from sqlmodel import Session, SQLModel

from app.core.alembic_filters import include_object
from app.models.models import Guest, Meetup, Organization
from tests.conftest import make_guest, make_meetup
from tests.migration_helpers import load_migration, run_downgrades_after, run_upgrades_after

T0 = datetime(2026, 1, 10, 22, 0, tzinfo=UTC)


def _columns(session: Session) -> set[str]:
    return {c["name"] for c in sa_inspect(session.connection()).get_columns("meetup_rsvps")}


def _run(session: Session, step: str) -> None:
    with Operations.context(MigrationContext.configure(session.connection())):
        getattr(load_migration("0028"), step)()


def _downgrade_to_0027(session: Session) -> None:
    run_downgrades_after(session, "0028")
    _run(session, "downgrade")


def _guests(session: Session, org: Organization, count: int) -> list[Guest]:
    # Created before any downgrade: the ORM inserts every column of the latest model.
    return [make_guest(session, org=org, mazmo_user_id=None, displayname=f"G{i}") for i in range(count)]


def _insert_rsvp(session: Session, meetup: Meetup, guest: Guest, column: str, value: Any) -> None:
    session.connection().execute(
        text(f"""
            INSERT INTO meetup_rsvps (
                meetup_id, guest_id, org_id, rsvp_time, cancelled_rsvp, has_arrived,
                has_paid, guest_type, {column}
            ) VALUES (:meetup_id, :guest_id, :org_id, :at, false, false, false, 'NORMAL', :value)
        """),
        {"meetup_id": meetup.id, "guest_id": guest.id, "org_id": meetup.org_id, "at": T0, "value": value},
    )


def _value(session: Session, guest_id: uuid.UUID, column: str) -> Any:
    return (
        session.connection()
        .execute(text(f"SELECT {column} FROM meetup_rsvps WHERE guest_id = :id"), {"id": guest_id})
        .scalar_one()
    )


def test_upgrade_maps_is_walkin_to_source(session: Session, org: Organization):
    """WHY: Existing walk-ins must keep counting as walk-ins; everything else came from Mazmo."""
    meetup = make_meetup(session, org=org)
    walkin, synced = _guests(session, org, 2)
    _downgrade_to_0027(session)
    _insert_rsvp(session, meetup, walkin, "is_walkin", True)
    _insert_rsvp(session, meetup, synced, "is_walkin", False)

    _run(session, "upgrade")

    assert _value(session, walkin.id, "source") == "WALKIN"
    assert _value(session, synced.id, "source") == "MAZMO"
    assert "is_walkin" not in _columns(session)


def test_downgrade_restores_is_walkin(session: Session, org: Organization):
    """WHY: The way back must keep walk-ins; a WEB RSVP becomes a regular sign-up."""
    meetup = make_meetup(session, org=org)
    walkin, synced, web = _guests(session, org, 3)
    _downgrade_to_0027(session)
    _run(session, "upgrade")
    _insert_rsvp(session, meetup, walkin, "source", "WALKIN")
    _insert_rsvp(session, meetup, synced, "source", "MAZMO")
    _insert_rsvp(session, meetup, web, "source", "WEB")

    _run(session, "downgrade")

    assert _value(session, walkin.id, "is_walkin") is True
    assert _value(session, synced.id, "is_walkin") is False
    assert _value(session, web.id, "is_walkin") is False
    assert "source" not in _columns(session)


def test_schema_matches_models_after_0028(session: Session):
    """WHY: Production gets its schema from the migrations and tests from create_all; they must not drift."""
    _downgrade_to_0027(session)
    _run(session, "upgrade")
    run_upgrades_after(session, "0028")

    context = MigrationContext.configure(
        session.connection(), opts={"include_object": include_object, "compare_type": True}
    )
    assert compare_metadata(context, SQLModel.metadata) == []
