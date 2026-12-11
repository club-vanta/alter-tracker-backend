"""
Who wrote to an approved registration request, and when.

Revision ID: 0032
Revises: 0031
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0032"
down_revision: str = "0031"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("registration_requests", sa.Column("contacted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("registration_requests", sa.Column("contacted_by_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "registration_requests_contacted_by_id_fkey", "registration_requests", "users", ["contacted_by_id"], ["id"]
    )


def downgrade() -> None:
    op.drop_constraint("registration_requests_contacted_by_id_fkey", "registration_requests", type_="foreignkey")
    op.drop_column("registration_requests", "contacted_by_id")
    op.drop_column("registration_requests", "contacted_at")
