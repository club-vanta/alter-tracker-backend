"""
Migration 0029: guests.phone, unique per org.

Same pattern as the 0028 tests: back to the schema right after 0028, run
0029's upgrade or downgrade, check. The test rollback restores the schema.
"""

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect as sa_inspect
from sqlmodel import Session, SQLModel

from app.core.alembic_filters import include_object
from tests.migration_helpers import load_migration, run_downgrades_after, run_upgrades_after


def _run(session: Session, step: str) -> None:
    with Operations.context(MigrationContext.configure(session.connection())):
        getattr(load_migration("0029"), step)()


def _downgrade_to_0028(session: Session) -> None:
    run_downgrades_after(session, "0029")
    _run(session, "downgrade")


def _columns(session: Session) -> set[str]:
    return {c["name"] for c in sa_inspect(session.connection()).get_columns("guests")}


def _uniques(session: Session) -> set[str]:
    return {u["name"] for u in sa_inspect(session.connection()).get_unique_constraints("guests") if u["name"]}


def test_upgrade_adds_phone_and_unique(session: Session):
    """WHY: Production gets the column and the per-org uniqueness from this migration."""
    _downgrade_to_0028(session)
    assert "phone" not in _columns(session)

    _run(session, "upgrade")

    assert "phone" in _columns(session)
    assert "uq_guests_org_phone" in _uniques(session)


def test_downgrade_drops_phone(session: Session):
    """WHY: The way back must leave the pre-0029 schema."""
    _downgrade_to_0028(session)

    assert "phone" not in _columns(session)
    assert "uq_guests_org_phone" not in _uniques(session)


def test_schema_matches_models_after_0029(session: Session):
    """WHY: Production gets its schema from the migrations and tests from create_all; they must not drift."""
    _downgrade_to_0028(session)
    _run(session, "upgrade")
    run_upgrades_after(session, "0029")

    context = MigrationContext.configure(
        session.connection(), opts={"include_object": include_object, "compare_type": True}
    )
    assert compare_metadata(context, SQLModel.metadata) == []
