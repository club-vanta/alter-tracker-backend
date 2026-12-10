"""
Migration 0031: registration_requests.

Same pattern as the 0030 tests: back to the schema right after 0030, run
0031's upgrade or downgrade, check. The test rollback restores the schema.
"""

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text
from sqlmodel import Session, SQLModel

from app.core.alembic_filters import include_object
from tests.migration_helpers import load_migration, run_downgrades_after, run_upgrades_after

REQUEST_CONSTRAINTS = {
    "uq_registration_requests_meetup_phone",
    "fk_registration_requests_meetup_org",
    "fk_registration_requests_guest_org",
    "fk_registration_requests_token_org",
}


def _run(session: Session, step: str) -> None:
    with Operations.context(MigrationContext.configure(session.connection())):
        getattr(load_migration("0031"), step)()


def _downgrade_to_0030(session: Session) -> None:
    run_downgrades_after(session, "0031")
    _run(session, "downgrade")


def _constraint_names(session: Session) -> set[str]:
    return set(session.execute(text("SELECT conname FROM pg_constraint")).scalars())


def _has_table(session: Session) -> bool:
    return sa_inspect(session.connection()).has_table("registration_requests")


def test_upgrade_creates_registration_requests(session: Session):
    """WHY: Production gets the table and its cross-org guards from this migration."""
    _downgrade_to_0030(session)

    _run(session, "upgrade")

    assert _has_table(session)
    assert REQUEST_CONSTRAINTS <= _constraint_names(session)
    indexes = {i["name"] for i in sa_inspect(session.connection()).get_indexes("registration_requests")}
    assert "ix_registration_requests_org_phone" in indexes


def test_downgrade_drops_it(session: Session):
    """WHY: The way back must leave the pre-0031 schema."""
    _downgrade_to_0030(session)

    assert not _has_table(session)
    assert not REQUEST_CONSTRAINTS & _constraint_names(session)


def test_schema_matches_models_after_0031(session: Session):
    """WHY: Production gets its schema from the migrations and tests from create_all; they must not drift."""
    _downgrade_to_0030(session)
    _run(session, "upgrade")
    run_upgrades_after(session, "0031")

    context = MigrationContext.configure(
        session.connection(), opts={"include_object": include_object, "compare_type": True}
    )
    assert compare_metadata(context, SQLModel.metadata) == []
