"""
Filters for Alembic autogenerate, used by alembic/env.py.

Some schema objects exist in the database but not in SQLModel.metadata, so
`alembic revision --autogenerate` would propose dropping them:

- The event_log composite foreign keys use ON DELETE SET NULL (column), which
  SQLAlchemy cannot express, so they are created as raw DDL
  (app/models/models.py and migration 0027).
- The audit tables of migration 0027 have no model on purpose.
"""

from sqlalchemy.schema import SchemaItem

RAW_DDL_FOREIGN_KEYS = frozenset({"fk_event_log_guest_org", "fk_event_log_meetup_org"})
AUDIT_TABLES = frozenset({"guest_org_split_map", "guest_org_split_orphans"})


def include_object(
    _object: SchemaItem,
    name: str | None,
    type_: str,
    _reflected: bool,
    _compare_to: SchemaItem | None,
) -> bool:
    """Alembic include_object hook: skip the objects above, keep everything else."""
    if type_ == "foreign_key_constraint":
        return name not in RAW_DDL_FOREIGN_KEYS
    if type_ == "table":
        return name not in AUDIT_TABLES
    return True
