"""
Alembic autogenerate against the test database.

The event_log composite FKs are raw DDL (models.py, migration 0027), so they
are not in SQLModel.metadata. Without the include_object filter that
alembic/env.py uses, autogenerate would propose dropping them.
"""

from typing import Any

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlmodel import Session, SQLModel

from app.core.alembic_filters import RAW_DDL_FOREIGN_KEYS, include_object
from tests.migration_helpers import load_migration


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


def _removes_role_column(diff: list[Any]) -> bool:
    # A remove_column op is ("remove_column", schema, table, column).
    return any(
        isinstance(op, tuple) and op[0] == "remove_column" and op[2] == "user_organizations" and op[3].name == "role"
        for op in diff
    )


def test_autogenerate_does_not_drop_the_unused_role_column(session: Session):
    """
    WHY: The old image reads user_organizations.role until compose replaces it; dropping it is roles PR 6,
    not an incidental autogenerate. The model has no such column on purpose.
    """
    migration = load_migration("0035")
    with Operations.context(MigrationContext.configure(session.connection())):
        migration.downgrade()
        migration.upgrade()

    unfiltered = compare_metadata(MigrationContext.configure(session.connection()), SQLModel.metadata)
    filtered = compare_metadata(
        MigrationContext.configure(session.connection(), opts={"include_object": include_object}),
        SQLModel.metadata,
    )

    # Control: after the real migration the column is there, and without the filter it shows as extra.
    assert _removes_role_column(unfiltered)
    assert not _removes_role_column(filtered)
