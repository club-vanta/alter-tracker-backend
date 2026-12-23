"""
Alembic autogenerate against the test database.

The event_log composite FKs are raw DDL (models.py, migration 0027), so they
are not in SQLModel.metadata. Without the include_object filter that
alembic/env.py uses, autogenerate would propose dropping them.
"""

from typing import Any

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlmodel import Session, SQLModel

from app.core.alembic_filters import RAW_DDL_FOREIGN_KEYS, include_object
from tests.migration_helpers import run_downgrades_after, run_upgrades_after


def _diff_mentions(diff: list[Any], names: frozenset[str]) -> set[str]:
    return {name for name in names if name in repr(diff)}


def test_autogenerate_does_not_drop_raw_event_log_foreign_keys(session: Session):
    """
    WHY: A later `alembic revision --autogenerate` must not ship a migration
    that silently removes the cross-org integrity of event_log.
    """
    unfiltered = compare_metadata(MigrationContext.configure(session.connection()), SQLModel.metadata)
    filtered = compare_metadata(
        MigrationContext.configure(session.connection(), opts={"include_object": include_object}),
        SQLModel.metadata,
    )

    # Control: the raw FKs are really seen as extra without the filter.
    assert _diff_mentions(unfiltered, RAW_DDL_FOREIGN_KEYS) == RAW_DDL_FOREIGN_KEYS
    assert _diff_mentions(filtered, RAW_DDL_FOREIGN_KEYS) == set()


def test_migration_chain_from_0034_leaves_no_drift(session: Session):
    """
    WHY: 0035 kept user_organizations.role for expand and contract, and 0037 drops it.
    After the real chain the database matches the models with no exception for that column.
    This is the guard for 0037; the drift tests of 0028 to 0031 also run to head.
    """
    run_downgrades_after(session, "0034")
    run_upgrades_after(session, "0034")

    diff = compare_metadata(
        MigrationContext.configure(session.connection(), opts={"include_object": include_object, "compare_type": True}),
        SQLModel.metadata,
    )

    assert diff == []
