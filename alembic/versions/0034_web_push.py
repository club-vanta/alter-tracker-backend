"""
Web push: the push_subscriptions table and registration_requests.notified_at.

notified_at marks a request whose new-request push was claimed (or skipped).
The backfill sets it to created_at for every existing row, so turning push on
never announces old requests. Using created_at, not now(), also keeps the rule
"only a real push counts as the last notice of the meetup" true: a real push
always has notified_at later than created_at.

Revision ID: 0034
Revises: 0033
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0034"
down_revision: str = "0033"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "push_subscriptions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("endpoint", sa.String(length=2048), nullable=False),
        sa.Column("p256dh", sa.String(length=128), nullable=False),
        sa.Column("auth", sa.String(length=64), nullable=False),
        sa.Column("lang", sa.String(length=2), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("endpoint"),
    )
    op.create_index("ix_push_subscriptions_user_id", "push_subscriptions", ["user_id"])

    op.add_column("registration_requests", sa.Column("notified_at", sa.DateTime(timezone=True), nullable=True))
    op.execute("UPDATE registration_requests SET notified_at = created_at")
    op.create_index(
        "ix_registration_requests_unnotified",
        "registration_requests",
        ["meetup_id"],
        postgresql_where=sa.text("notified_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_registration_requests_unnotified", table_name="registration_requests")
    op.drop_column("registration_requests", "notified_at")
    op.drop_index("ix_push_subscriptions_user_id", table_name="push_subscriptions")
    op.drop_table("push_subscriptions")
