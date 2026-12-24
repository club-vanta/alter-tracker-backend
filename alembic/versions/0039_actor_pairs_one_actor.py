"""
Check-ins, payments, decisions, contacts and displayname changes name a user or an API token,
never both (token scopes spec 5.3, PR C).

From PR C a token checks in, marks payments, decides and contacts registration requests, and
records itself in the *_token_id sibling of each user column. Each pair gets a CHECK.

The upgrade first cleans what an older image may have left, every time it runs: during a
rollback the old code undoes a token check-in or payment without clearing the token column,
and a person's check-in or payment then fills the user column too. So it clears each token
column where its user column is set, and the token of a check-in or a payment that is no longer
there (has_arrived or has_paid false). Then it adds the CHECKs, so migrate never fails on them.

Rollback: run this downgrade with the new image before starting the previous one; it only
drops the CHECKs. Rows a token wrote keep their *_token_id.

Revision ID: 0039
Revises: 0038
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0039"
down_revision: str = "0038"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (table, constraint, user column, token column)
PAIRS = [
    ("meetup_rsvps", "ck_meetup_rsvps_one_checkin_actor", "checked_in_by_id", "checked_in_by_token_id"),
    ("meetup_rsvps", "ck_meetup_rsvps_one_payment_actor", "paid_by_id", "paid_by_token_id"),
    ("registration_requests", "ck_registration_requests_one_decider", "decided_by_id", "decided_by_token_id"),
    ("registration_requests", "ck_registration_requests_one_contact_actor", "contacted_by_id", "contacted_by_token_id"),
    ("guest_displayname_history", "ck_guest_displayname_history_one_actor", "actor_id", "actor_token_id"),
]


def upgrade() -> None:
    op.execute(
        "UPDATE meetup_rsvps SET checked_in_by_token_id = NULL "
        "WHERE checked_in_by_token_id IS NOT NULL AND (checked_in_by_id IS NOT NULL OR NOT has_arrived)"
    )
    op.execute(
        "UPDATE meetup_rsvps SET paid_by_token_id = NULL "
        "WHERE paid_by_token_id IS NOT NULL AND (paid_by_id IS NOT NULL OR NOT has_paid)"
    )
    for table, _constraint, user_column, token_column in PAIRS[2:]:
        op.execute(
            f"UPDATE {table} SET {token_column} = NULL WHERE {token_column} IS NOT NULL AND {user_column} IS NOT NULL"
        )
    for table, constraint, user_column, token_column in PAIRS:
        op.create_check_constraint(constraint, table, f"num_nonnulls({user_column}, {token_column}) <= 1")


def downgrade() -> None:
    for table, constraint, _user_column, _token_column in reversed(PAIRS):
        op.drop_constraint(constraint, table, type_="check")
