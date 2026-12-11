"""
Migration 0032: who wrote to an approved registration request, and when.

Same pattern as the 0031 tests: back to the schema right after 0031, run
0032's upgrade or downgrade, check. The test rollback restores the schema.
"""

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect as sa_inspect
from sqlmodel import Session

from tests.migration_helpers import load_migration, run_downgrades_after

COLUMNS = {"contacted_at", "contacted_by_id"}


def _run(session: Session, step: str) -> None:
    with Operations.context(MigrationContext.configure(session.connection())):
        getattr(load_migration("0032"), step)()


def _columns(session: Session) -> set[str]:
    return {c["name"] for c in sa_inspect(session.connection()).get_columns("registration_requests")}


def test_downgrade_and_upgrade(session: Session):
    """WHY: Production gets the columns from this migration, and the way back must work."""
    run_downgrades_after(session, "0032")
    _run(session, "downgrade")
    assert not COLUMNS & _columns(session)

    _run(session, "upgrade")

    assert COLUMNS <= _columns(session)
    foreign_keys = sa_inspect(session.connection()).get_foreign_keys("registration_requests")
    assert ["contacted_by_id"] in [fk["constrained_columns"] for fk in foreign_keys]
