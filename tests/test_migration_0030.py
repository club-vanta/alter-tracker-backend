"""
Migration 0030: api_tokens and event_log.actor_token_id.

Same pattern as the 0029 tests: back to the schema right after 0029, run
0030's upgrade or downgrade, check. The test rollback restores the schema.
"""

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text
from sqlmodel import Session, SQLModel

from app.core.alembic_filters import include_object
from tests.migration_helpers import load_migration, run_downgrades_after, run_upgrades_after

TOKEN_UNIQUES = {"uq_api_tokens_id_org_id", "uq_api_tokens_secret_hash", "uq_api_tokens_prev_secret_hash"}


def _run(session: Session, step: str) -> None:
    with Operations.context(MigrationContext.configure(session.connection())):
        getattr(load_migration("0030"), step)()


def _downgrade_to_0029(session: Session) -> None:
    run_downgrades_after(session, "0030")
    _run(session, "downgrade")


def _constraint_names(session: Session) -> set[str]:
    return set(session.execute(text("SELECT conname FROM pg_constraint")).scalars())


def _event_log_columns(session: Session) -> set[str]:
    return {c["name"] for c in sa_inspect(session.connection()).get_columns("event_log")}


def test_upgrade_creates_api_tokens_and_actor_token_fk(session: Session):
    """WHY: Production gets the table, its unique keys and the audit FK from this migration."""
    _downgrade_to_0029(session)

    _run(session, "upgrade")

    assert sa_inspect(session.connection()).has_table("api_tokens")
    assert TOKEN_UNIQUES <= _constraint_names(session)
    assert "fk_event_log_actor_token_org" in _constraint_names(session)
    assert "actor_token_id" in _event_log_columns(session)


def test_downgrade_drops_them(session: Session):
    """WHY: The way back must leave the pre-0030 schema."""
    _downgrade_to_0029(session)

    assert not sa_inspect(session.connection()).has_table("api_tokens")
    assert "fk_event_log_actor_token_org" not in _constraint_names(session)
    assert "actor_token_id" not in _event_log_columns(session)


def test_schema_matches_models_after_0030(session: Session):
    """WHY: Production gets its schema from the migrations and tests from create_all; they must not drift."""
    _downgrade_to_0029(session)
    _run(session, "upgrade")
    run_upgrades_after(session, "0030")

    context = MigrationContext.configure(
        session.connection(), opts={"include_object": include_object, "compare_type": True}
    )
    assert compare_metadata(context, SQLModel.metadata) == []
