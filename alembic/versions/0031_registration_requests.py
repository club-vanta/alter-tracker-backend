"""registration requests from the website

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-10

Creates registration_requests: requests to go to an org's next open alter,
sent by the website with the org's API token. Composite FKs keep the
meetup, the guest and the token in the request's org; one request per
(meetup, phone).
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0031"
down_revision: str = "0030"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "registration_requests",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("meetup_id", sa.Uuid(), nullable=False),
        sa.Column("phone", sa.String(length=16), nullable=False),
        sa.Column("alias", sa.String(length=64), nullable=False),
        sa.Column("referred_by", sa.String(length=200), nullable=True),
        sa.Column("accepted_rules_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("confirmed_adult_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("guest_id", sa.Uuid(), nullable=True),
        sa.Column("decided_by_id", sa.Integer(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_via_token_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(["org_id"], ["organizations.id"]),
        sa.ForeignKeyConstraint(["decided_by_id"], ["users.id"]),
        sa.ForeignKeyConstraint(
            ["meetup_id", "org_id"],
            ["meetups.id", "meetups.org_id"],
            name="fk_registration_requests_meetup_org",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["guest_id", "org_id"], ["guests.id", "guests.org_id"], name="fk_registration_requests_guest_org"
        ),
        sa.ForeignKeyConstraint(
            ["created_via_token_id", "org_id"],
            ["api_tokens.id", "api_tokens.org_id"],
            name="fk_registration_requests_token_org",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("meetup_id", "phone", name="uq_registration_requests_meetup_phone"),
    )
    op.create_index("ix_registration_requests_org_phone", "registration_requests", ["org_id", "phone"])


def downgrade() -> None:
    op.drop_index("ix_registration_requests_org_phone", table_name="registration_requests")
    op.drop_table("registration_requests")
