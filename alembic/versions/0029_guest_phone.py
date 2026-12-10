"""guest phone, unique per org

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-10

Adds guests.phone (E.164, nullable) and uq_guests_org_phone: within an org
a phone identifies one guest, like a Mazmo account. No existing guest has a
phone, so there is nothing to backfill.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0029"
down_revision: str = "0028"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("guests", sa.Column("phone", sa.String(length=16), nullable=True))
    op.create_unique_constraint("uq_guests_org_phone", "guests", ["org_id", "phone"])


def downgrade() -> None:
    op.drop_constraint("uq_guests_org_phone", "guests", type_="unique")
    op.drop_column("guests", "phone")
