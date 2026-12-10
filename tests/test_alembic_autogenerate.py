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
