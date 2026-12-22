"""
Filters for Alembic autogenerate, used by alembic/env.py.

Some schema objects exist in the database but not in SQLModel.metadata, so
`alembic revision --autogenerate` would propose dropping them:

- The event_log composite foreign keys use ON DELETE SET NULL (column), which
  SQLAlchemy cannot express, so they are created as raw DDL
  (app/models/models.py and migration 0027).
- The audit tables of migration 0027 have no model on purpose.
- user_organizations.role is left in the database, nullable and unused, by
  migration 0035 (expand and contract). The model drops it so nothing reads it.
  Roles PR 6 drops the column and this exception with it.
"""

from sqlalchemy.schema import Column, SchemaItem

RAW_DDL_FOREIGN_KEYS = frozenset({"fk_event_log_guest_org", "fk_event_log_meetup_org"})
AUDIT_TABLES = frozenset({"guest_org_split_map", "guest_org_split_orphans"})
UNUSED_COLUMNS = frozenset({("user_organizations", "role")})


def include_object(
    object_: SchemaItem,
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
    if type_ == "column" and isinstance(object_, Column):
        return (object_.table.name, name) not in UNUSED_COLUMNS
    return True
