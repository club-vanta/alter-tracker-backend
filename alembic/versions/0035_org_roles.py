"""
Org roles: the org_roles table and user_organizations.role_id (roles PR 1).

Every org gets its two system roles, Admin and Staff, and every member points
at one of them through role_id, filled from the old role column. Staff gets the
three permissions every member had before roles, so nobody gains or loses access.

The old role column stays, nullable and unused: the old image may still read it
until compose replaces the app container, and roles PR 6 drops it (expand and
contract). The downgrade rebuilds it from system_key for every row, because the
value left in the column may be stale (an ADMIN moved to STAFF by role_id only).

Revision ID: 0035
Revises: 0034
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0035"
down_revision: str = "0034"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Written out on purpose: a migration never imports app code, which keeps changing.
# tests/test_permission_catalog.py checks it against app/core/permissions.py.
STAFF_DEFAULT_PERMISSIONS = ("door:checkin", "guests:edit", "meetups:import")


def upgrade() -> None:
    op.create_table(
        "org_roles",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("system_key", sa.String(length=16), nullable=True),
        sa.Column("name", sa.String(length=40), nullable=False),
        sa.Column("permissions", postgresql.ARRAY(sa.String(length=64)), server_default="{}", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by_id", sa.Integer(), nullable=True),
        sa.CheckConstraint("system_key IS NULL OR system_key IN ('ADMIN', 'STAFF')", name="ck_org_roles_system_key"),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"]),
        sa.ForeignKeyConstraint(["created_by_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "org_id", name="uq_org_roles_id_org_id"),
    )
    op.create_index("ix_org_roles_org_id", "org_roles", ["org_id"])
    op.create_index(
        "uq_org_roles_org_system_key",
        "org_roles",
        ["org_id", "system_key"],
        unique=True,
        postgresql_where=sa.text("system_key IS NOT NULL"),
    )
    op.create_index("uq_org_roles_org_name", "org_roles", ["org_id", sa.text("lower(name)")], unique=True)

    staff_permissions = "{" + ",".join(STAFF_DEFAULT_PERMISSIONS) + "}"
    op.execute(f"""
        INSERT INTO org_roles (id, org_id, system_key, name, permissions, created_at)
        SELECT gen_random_uuid(), o.id, r.system_key, r.name, r.permissions::varchar[], now()
        FROM organizations o
        CROSS JOIN (VALUES ('ADMIN', 'Admin', '{{}}'), ('STAFF', 'Staff', '{staff_permissions}'))
            AS r (system_key, name, permissions)
    """)

    op.add_column("user_organizations", sa.Column("role_id", sa.Uuid(), nullable=True))
    op.execute("""
        UPDATE user_organizations uo
        SET role_id = r.id
        FROM org_roles r
        WHERE r.org_id = uo.org_id AND r.system_key = uo.role
    """)
    # A role other than ADMIN or STAFF has no system role to map to: stop the
    # deploy with the rows to fix instead of guessing an access level.
    op.execute("""
        DO $$
        DECLARE
            unmapped_count integer;
            unmapped_roles text;
        BEGIN
            SELECT count(*), string_agg(DISTINCT coalesce(role, 'NULL'), ', ')
            INTO unmapped_count, unmapped_roles
            FROM user_organizations
            WHERE role_id IS NULL;
            IF unmapped_count > 0 THEN
                RAISE EXCEPTION 'Cannot migrate to org roles: % user_organizations rows have a role other '
                    'than ADMIN or STAFF (%). Set those rows to ADMIN or STAFF, then run the migration again.',
                    unmapped_count, unmapped_roles;
            END IF;
        END
        $$;
    """)
    op.alter_column("user_organizations", "role_id", nullable=False)
    op.create_index("ix_user_organizations_role_id", "user_organizations", ["role_id"])
    op.create_foreign_key(
        "fk_user_organizations_role_org",
        "user_organizations",
        "org_roles",
        ["role_id", "org_id"],
        ["id", "org_id"],
    )
    op.alter_column("user_organizations", "role", existing_type=sa.String(length=32), nullable=True)


def downgrade() -> None:
    # The test database comes from create_all, whose model has no role column.
    op.execute("ALTER TABLE user_organizations ADD COLUMN IF NOT EXISTS role VARCHAR(32)")
    op.execute("""
        UPDATE user_organizations uo
        SET role = CASE WHEN r.system_key = 'ADMIN' THEN 'ADMIN' ELSE 'STAFF' END
        FROM org_roles r
        WHERE r.id = uo.role_id
    """)
    op.alter_column("user_organizations", "role", existing_type=sa.String(length=32), nullable=False)
    op.drop_constraint("fk_user_organizations_role_org", "user_organizations", type_="foreignkey")
    op.drop_index("ix_user_organizations_role_id", table_name="user_organizations")
    op.drop_column("user_organizations", "role_id")
    op.drop_table("org_roles")
