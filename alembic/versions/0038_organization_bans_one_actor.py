"""
A ban names a user or an API token as who banned, never both (token scopes spec 5.3, PR B).

From PR B a token with bans:edit bans, and records itself in banned_by_token_id.
The CHECK makes a row with both actors impossible. The upgrade first clears
banned_by_token_id where banned_by_id is set, so it never fails on rows an older
image left (it never writes the token column, but a rollback and a new deploy may
run this upgrade again).

Rollback: run this downgrade with the new image before starting the previous one;
it only drops the CHECK. Rows a token wrote keep banned_by_token_id.

Revision ID: 0038
Revises: 0037
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0038"
down_revision: str = "0037"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CONSTRAINT = "ck_organization_bans_one_actor"


def upgrade() -> None:
    op.execute("UPDATE organization_bans SET banned_by_token_id = NULL WHERE banned_by_id IS NOT NULL")
    op.create_check_constraint(CONSTRAINT, "organization_bans", "num_nonnulls(banned_by_id, banned_by_token_id) <= 1")


def downgrade() -> None:
    op.drop_constraint(CONSTRAINT, "organization_bans", type_="check")
