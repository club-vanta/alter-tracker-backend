"""org api tokens and event_log.actor_token_id

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-10

Creates api_tokens (one row per org API token; only the SHA-256 of the
secret is stored) and event_log.actor_token_id, with a composite FK to
api_tokens (id, org_id) so an event never names another org's token.
Tokens are deleted logically, so the FK needs no ON DELETE.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0030"
down_revision: str = "0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "api_tokens",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("permissions", postgresql.ARRAY(sa.String(length=64)), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("secret_hash", sa.String(length=64), nullable=False),
        sa.Column("prev_secret_hash", sa.String(length=64), nullable=True),
        sa.Column("prev_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"]),
        sa.ForeignKeyConstraint(["created_by_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "org_id", name="uq_api_tokens_id_org_id"),
        sa.UniqueConstraint("secret_hash", name="uq_api_tokens_secret_hash"),
        sa.UniqueConstraint("prev_secret_hash", name="uq_api_tokens_prev_secret_hash"),
    )
    op.create_index("ix_api_tokens_org_id", "api_tokens", ["org_id"])
    op.add_column("event_log", sa.Column("actor_token_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_event_log_actor_token_org", "event_log", "api_tokens", ["actor_token_id", "org_id"], ["id", "org_id"]
    )


def downgrade() -> None:
    op.drop_constraint("fk_event_log_actor_token_org", "event_log", type_="foreignkey")
    op.drop_column("event_log", "actor_token_id")
    op.drop_index("ix_api_tokens_org_id", table_name="api_tokens")
    op.drop_table("api_tokens")
