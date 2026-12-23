"""
API token scopes: validity window, IP filter, token actors and the rate counter (token scopes PR A).

api_tokens gains not_before, ip_in and ip_not_in. Existing rows keep NULL and empty
lists, which mean "no restriction": the site token (registrations:create) works as before.
Five tables gain a *_token_id column next to their user actor (spec 5.3), with an FK to
api_tokens; nothing writes them until the PR that opens each route to tokens, and their
CHECKs come with those PRs. api_token_rate_windows counts the quotas (spec 5.4 and 10).

The downgrade refuses to run while it would lose something without warning: a live token
with a key other than registrations:create (the old code answers 500 when it lists it), a
validity window or an IP filter (the old code would use it unrestricted), or a row written
by a token in a *_token_id column. Delete those tokens first (disabling is not enough: a
disabled token is still listed).

Revision ID: 0036
Revises: 0035
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0036"
down_revision: str = "0035"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (table, column, FK name). The first three are composite with org_id; the last is plain.
TOKEN_ACTOR_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("meetup_rsvps", "checked_in_by_token_id", "fk_meetup_rsvps_checkin_token_org"),
    ("meetup_rsvps", "paid_by_token_id", "fk_meetup_rsvps_paid_token_org"),
    ("organization_bans", "banned_by_token_id", "fk_organization_bans_token_org"),
    ("registration_requests", "decided_by_token_id", "fk_registration_requests_decided_token_org"),
    ("registration_requests", "contacted_by_token_id", "fk_registration_requests_contacted_token_org"),
    ("guest_displayname_history", "actor_token_id", "fk_guest_displayname_history_actor_token"),
)
PLAIN_FK_TABLE = "guest_displayname_history"


def upgrade() -> None:
    op.add_column("api_tokens", sa.Column("not_before", sa.DateTime(timezone=True), nullable=True))
    for column in ("ip_in", "ip_not_in"):
        op.add_column(
            "api_tokens",
            sa.Column(column, postgresql.ARRAY(sa.String(length=49)), nullable=False, server_default="{}"),
        )

    for table, column, fk_name in TOKEN_ACTOR_COLUMNS:
        op.add_column(table, sa.Column(column, sa.Uuid(), nullable=True))
        if table == PLAIN_FK_TABLE:
            op.create_foreign_key(fk_name, table, "api_tokens", [column], ["id"])
        else:
            op.create_foreign_key(fk_name, table, "api_tokens", [column, "org_id"], ["id", "org_id"])

    op.create_table(
        "api_token_rate_windows",
        sa.Column("token_id", sa.Uuid(), nullable=False),
        sa.Column("bucket", sa.String(length=16), nullable=False),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["token_id"], ["api_tokens.id"]),
        sa.PrimaryKeyConstraint("token_id", "bucket", "window_start"),
    )


def _refuse_if(condition_sql: str, problem: str) -> None:
    if op.get_bind().execute(sa.text(f"SELECT EXISTS ({condition_sql})")).scalar():
        raise RuntimeError(
            f"Cannot downgrade 0036: {problem}. "
            "Delete those API tokens with DELETE /organizations/{org_id}/api-tokens/{token_id} "
            "(disabling is not enough), then run the downgrade again."
        )


def downgrade() -> None:
    live = "SELECT 1 FROM api_tokens WHERE status <> 'deleted'"
    _refuse_if(
        f"{live} AND NOT (permissions <@ ARRAY['registrations:create']::varchar[])",
        "a live API token has a permission other than registrations:create, which the old code cannot list",
    )
    _refuse_if(
        f"{live} AND (not_before IS NOT NULL OR cardinality(ip_in) > 0 OR cardinality(ip_not_in) > 0)",
        "a live API token has a validity window or an IP filter, which the old code would ignore",
    )
    for table, column, _ in TOKEN_ACTOR_COLUMNS:
        written = sa.text(f"SELECT EXISTS (SELECT 1 FROM {table} WHERE {column} IS NOT NULL)")
        if op.get_bind().execute(written).scalar():
            raise RuntimeError(
                f"Cannot downgrade 0036: {table}.{column} names the API token that did some actions, "
                "and dropping it loses that. event_log.actor_token_id keeps the same actions. "
                "Set the column to NULL with a script in scripts/ if losing it is accepted, "
                "then run the downgrade again."
            )

    op.drop_table("api_token_rate_windows")
    for table, column, fk_name in reversed(TOKEN_ACTOR_COLUMNS):
        op.drop_constraint(fk_name, table, type_="foreignkey")
        op.drop_column(table, column)
    for column in ("ip_not_in", "ip_in", "not_before"):
        op.drop_column("api_tokens", column)
