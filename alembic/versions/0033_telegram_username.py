"""
Telegram username on registration requests (required) and guests.

No backfill: when this shipped there were no registration requests in
production and no alter was open to them.

Revision ID: 0033
Revises: 0032
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0033"
down_revision: str = "0032"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    requests = op.get_bind().execute(sa.text("SELECT count(*) FROM registration_requests")).scalar_one()
    if requests:
        raise RuntimeError(
            f"Cannot add registration_requests.telegram_username as NOT NULL: there are {requests} requests "
            "without one. Decide what they get (delete them, or backfill a value) in a migration before this one."
        )
    op.add_column("registration_requests", sa.Column("telegram_username", sa.String(length=32), nullable=False))
    op.add_column("guests", sa.Column("telegram_username", sa.String(length=32), nullable=True))
    op.create_index("ix_guests_org_telegram", "guests", ["org_id", "telegram_username"])


def downgrade() -> None:
    op.drop_index("ix_guests_org_telegram", table_name="guests")
    op.drop_column("guests", "telegram_username")
    op.drop_column("registration_requests", "telegram_username")
