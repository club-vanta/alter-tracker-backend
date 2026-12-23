"""
Drop user_organizations.role (roles PR 6, the contract step of 0035).

Since 0035 a member's role is role_id -> org_roles, and nothing reads or writes the
old column: it stayed only so the previous image could keep serving during the deploy.
The legacy role field of the API is computed from system_key and does not change.

The downgrade adds the column back nullable, because the code of roles PR 1 to 5 never
writes it and NOT NULL would make every new member fail. It fills every row from the
system role (a custom role maps to STAFF), so the 0035 downgrade finds a value per row.

Revision ID: 0037
Revises: 0036
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0037"
down_revision: str = "0036"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_column("user_organizations", "role")


def downgrade() -> None:
    op.add_column("user_organizations", sa.Column("role", sa.String(length=32), nullable=True))
    op.execute(
        """
        UPDATE user_organizations uo
        SET role = CASE WHEN r.system_key = 'ADMIN' THEN 'ADMIN' ELSE 'STAFF' END
        FROM org_roles r
        WHERE r.id = uo.role_id
        """
    )
