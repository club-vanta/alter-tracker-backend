"""rsvp source replaces is_walkin

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-10

Adds meetup_rsvps.source (MAZMO, WALKIN or WEB) and drops is_walkin, which
becomes source = 'WALKIN'. Every other existing RSVP came from Mazmo. The
server default only fills the existing rows: the model has none, so it is
dropped right after. The downgrade turns WEB RSVPs into regular sign-ups
(is_walkin = false).
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0028"
down_revision: str = "0027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "meetup_rsvps",
        sa.Column("source", sa.String(length=8), nullable=False, server_default="MAZMO"),
    )
    op.execute("UPDATE meetup_rsvps SET source = 'WALKIN' WHERE is_walkin")
    op.alter_column("meetup_rsvps", "source", server_default=None)
    op.drop_column("meetup_rsvps", "is_walkin")


def downgrade() -> None:
    op.add_column(
        "meetup_rsvps",
        sa.Column("is_walkin", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.execute("UPDATE meetup_rsvps SET is_walkin = (source = 'WALKIN')")
    op.drop_column("meetup_rsvps", "source")
