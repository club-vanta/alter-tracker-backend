"""guests per organization

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-09

Guests were global: one row per person, referenced by RSVPs, bans and events
of every org. From here on a guest belongs to exactly one org, and composite
foreign keys on (id, org_id) stop any RSVP, ban or event from naming a guest
or meetup of another org. The Mazmo profile moves to mazmo_profiles, keyed by
Mazmo account, because it is public data shared by the guests of every org.

Data migration, in one transaction (see the design spec, section
"Migracion de datos"):
  - A guest referenced by several orgs is split: the org with the oldest
    reference keeps the original row (same id), every other org gets a copy
    and its RSVPs, bans and events are repointed to it.
  - A guest with no RSVP, ban or org event (an orphan) is deleted with its
    history, profile and events. Never an error: a migration that aborts is
    restarted forever by the compose `restart: on-failure`.
  - Guest events without org go to the org of their actor, else to the
    original org. No org keeps the identity of another org's staff.
  - A final check compares every RSVP and ban with its pre-migration state
    and the row counts of event_log and guest_displayname_history. Any
    mismatch raises and rolls everything back.

Two audit tables stay: guest_org_split_map and guest_org_split_orphans.

The downgrade cannot merge split guests: the way back is the pre-migration
backup. It only reverts the schema, for tests.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision: str = "0027"
down_revision: str = "0026"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COPY_REASON = "Split from a shared guest when guests became per organization"

# Same DDL as the after_create listener in app/models/models.py.
EVENT_LOG_FKS_DDL = (
    "ALTER TABLE event_log "
    "ADD CONSTRAINT fk_event_log_guest_org FOREIGN KEY (guest_id, org_id) "
    "REFERENCES guests (id, org_id) ON DELETE SET NULL (guest_id), "
    "ADD CONSTRAINT fk_event_log_meetup_org FOREIGN KEY (meetup_id, org_id) "
    "REFERENCES meetups (id, org_id) ON DELETE SET NULL (meetup_id)"
)

# Single-column FKs replaced by the composite ones. Their names differ between
# production (migrations 0002, 0005, 0016) and a create_all database, so they
# are looked up by table and column.
OLD_SIMPLE_FKS = (
    ("meetup_rsvps", "meetup_id"),
    ("meetup_rsvps", "guest_id"),
    ("organization_bans", "guest_id"),
    ("event_log", "guest_id"),
    ("event_log", "meetup_id"),
)

TEMP_TABLES = ("_rsvps_before", "_bans_before", "_counts", "_guest_orgs", "_guest_original", "_null_org_events")


def _drop_simple_fks(table: str, column: str) -> None:
    names = (
        op.get_bind()
        .execute(
            sa.text("""
                SELECT c.conname
                FROM pg_constraint c
                JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
                WHERE c.contype = 'f'
                  AND c.conrelid = CAST(:table AS regclass)
                  AND cardinality(c.conkey) = 1
                  AND a.attname = :column
            """),
            {"table": table, "column": column},
        )
        .scalars()
        .all()
    )
    for name in names:
        op.drop_constraint(name, table, type_="foreignkey")


def upgrade() -> None:
    # -- 1. New nullable columns; mazmo_user_id is no longer unique ------------
    op.add_column("guests", sa.Column("org_id", UUID(as_uuid=True), nullable=True))
    op.add_column("meetup_rsvps", sa.Column("org_id", UUID(as_uuid=True), nullable=True))
    op.drop_index("ix_guests_mazmo_user_id", table_name="guests")
    op.create_index("ix_guests_mazmo_user_id", "guests", ["mazmo_user_id"])

    # -- 2. RSVP org from its meetup -------------------------------------------
    op.execute("UPDATE meetup_rsvps r SET org_id = m.org_id FROM meetups m WHERE m.id = r.meetup_id")

    # -- 3. State before, for the final verification ---------------------------
    op.execute("""
        CREATE TEMP TABLE _rsvps_before ON COMMIT DROP AS
        SELECT meetup_id, guest_id, org_id, rsvp_time, has_arrived, arrival_time, arrival_order,
               checked_in_by_id, has_paid, paid_at, paid_by_id, guest_type, is_walkin, cancelled_rsvp
        FROM meetup_rsvps
    """)
    op.execute("""
        CREATE TEMP TABLE _bans_before ON COMMIT DROP AS
        SELECT org_id, guest_id, banned_at, reason, banned_by_id FROM organization_bans
    """)
    op.execute("CREATE TEMP TABLE _counts (name text PRIMARY KEY, n bigint NOT NULL) ON COMMIT DROP")
    op.execute("""
        INSERT INTO _counts
        SELECT 'events_before', count(*) FROM event_log
        UNION ALL SELECT 'history_before', count(*) FROM guest_displayname_history
    """)

    # -- 4. Orgs of each guest, with the date of its first reference -----------
    op.execute("""
        CREATE TEMP TABLE _guest_orgs ON COMMIT DROP AS
        SELECT guest_id, org_id, min(first_ref) AS first_ref FROM (
          SELECT r.guest_id, r.org_id, r.rsvp_time FROM meetup_rsvps r
          UNION ALL SELECT guest_id, org_id, banned_at FROM organization_bans
          UNION ALL SELECT guest_id, org_id, "timestamp" FROM event_log
            WHERE guest_id IS NOT NULL AND org_id IS NOT NULL
        ) refs(guest_id, org_id, first_ref)
        GROUP BY guest_id, org_id
    """)

    # -- 5. Orphans: no RSVP, ban or org event. Deleted, never an error --------
    # Deleted explicitly, child rows first, not through CASCADE: the test
    # database (create_all) and production have different ON DELETE rules.
    op.execute("""
        CREATE TABLE guest_org_split_orphans (
            guest_id uuid PRIMARY KEY,
            displayname text,
            mazmo_user_id int,
            deleted_at timestamptz
        )
    """)
    op.execute("""
        INSERT INTO guest_org_split_orphans (guest_id, displayname, mazmo_user_id, deleted_at)
        SELECT g.id, g.displayname, g.mazmo_user_id, now()
        FROM guests g
        WHERE NOT EXISTS (SELECT 1 FROM _guest_orgs o WHERE o.guest_id = g.id)
    """)
    op.execute("""
        INSERT INTO _counts
        SELECT 'orphan_events', count(*) FROM event_log
          WHERE guest_id IN (SELECT guest_id FROM guest_org_split_orphans)
        UNION ALL SELECT 'orphan_history', count(*) FROM guest_displayname_history
          WHERE guest_id IN (SELECT guest_id FROM guest_org_split_orphans)
    """)
    for table in ("event_log", "guest_displayname_history", "guest_mazmo_profile"):
        op.execute(f"DELETE FROM {table} WHERE guest_id IN (SELECT guest_id FROM guest_org_split_orphans)")
    op.execute("DELETE FROM guests WHERE id IN (SELECT guest_id FROM guest_org_split_orphans)")

    # -- 6. One guest per org: the original row stays in its oldest org --------
    op.execute("""
        CREATE TEMP TABLE _guest_original ON COMMIT DROP AS
        SELECT DISTINCT ON (guest_id) guest_id, org_id
        FROM _guest_orgs
        ORDER BY guest_id, first_ref, org_id
    """)
    op.execute("""
        CREATE TABLE guest_org_split_map (
            old_guest_id uuid,
            org_id uuid,
            new_guest_id uuid NOT NULL,
            PRIMARY KEY (old_guest_id, org_id)
        )
    """)
    op.execute("""
        INSERT INTO guest_org_split_map (old_guest_id, org_id, new_guest_id)
        SELECT o.guest_id, o.org_id,
               CASE WHEN o.org_id = orig.org_id THEN o.guest_id ELSE gen_random_uuid() END
        FROM _guest_orgs o
        JOIN _guest_original orig ON orig.guest_id = o.guest_id
    """)
    op.execute("UPDATE guests g SET org_id = orig.org_id FROM _guest_original orig WHERE orig.guest_id = g.id")
    op.execute("""
        INSERT INTO guests (id, org_id, mazmo_user_id, mazmo_handle, displayname, instagram_username)
        SELECT m.new_guest_id, m.org_id, g.mazmo_user_id, g.mazmo_handle, g.displayname, g.instagram_username
        FROM guest_org_split_map m
        JOIN guests g ON g.id = m.old_guest_id
        WHERE m.new_guest_id <> m.old_guest_id
        ORDER BY g.mazmo_user_id, m.org_id
    """)

    # -- 7. Events without org, repointing, and actors of other orgs -----------
    # The guest events without org (GUEST_CREATED, GUEST_MAZMO_LINKED,
    # GUEST_MAZMO_UNLINKED, GUEST_DISPLAYNAME_CHANGED) are remembered: only
    # they can lose their actor below.
    op.execute("CREATE TEMP TABLE _null_org_events ON COMMIT DROP AS SELECT id FROM event_log WHERE org_id IS NULL")
    # The actor's org is the only org of the guest where the actor is a
    # member; none or several (ambiguous) fall back to the original org.
    op.execute("""
        UPDATE event_log e
        SET org_id = COALESCE(
            (
                SELECT (array_agg(m.org_id))[1]
                FROM guest_org_split_map m
                JOIN user_organizations uo ON uo.org_id = m.org_id AND uo.user_id = e.actor_id
                WHERE m.old_guest_id = e.guest_id
                HAVING count(*) = 1
            ),
            orig.org_id
        )
        FROM _guest_original orig
        WHERE e.org_id IS NULL AND e.guest_id = orig.guest_id
    """)
    for table in ("meetup_rsvps", "organization_bans", "event_log"):
        op.execute(f"""
            UPDATE {table} t
            SET guest_id = m.new_guest_id
            FROM guest_org_split_map m
            WHERE t.guest_id = m.old_guest_id AND t.org_id = m.org_id AND m.new_guest_id <> m.old_guest_id
        """)
    # An actor who is a member of another org of the guest and not of the
    # original org must not show up in the original org. For events this
    # applies only to those that had no org before this migration: an event
    # that already had an org (CHECK_IN, PAYMENT_RECORDED, BAN, ...) was done
    # by staff of that org at the time and keeps its actor.
    actor_of_other_org = """
        EXISTS (
            SELECT 1 FROM guest_org_split_map m
            JOIN user_organizations uo ON uo.org_id = m.org_id AND uo.user_id = {actor}
            WHERE m.old_guest_id = orig.guest_id AND m.org_id <> orig.org_id
        )
        AND NOT EXISTS (
            SELECT 1 FROM user_organizations uo WHERE uo.user_id = {actor} AND uo.org_id = orig.org_id
        )
    """
    op.execute(f"""
        UPDATE event_log e
        SET actor_id = NULL
        FROM _guest_original orig
        WHERE e.guest_id = orig.guest_id AND e.org_id = orig.org_id AND e.actor_id IS NOT NULL
          AND e.id IN (SELECT id FROM _null_org_events)
          AND {actor_of_other_org.format(actor="e.actor_id")}
    """)
    op.execute(f"""
        UPDATE guest_displayname_history h
        SET actor_id = NULL
        FROM _guest_original orig
        WHERE h.guest_id = orig.guest_id AND h.source IN ('MANUAL_EDIT', 'MAZMO_LINK') AND h.actor_id IS NOT NULL
          AND {actor_of_other_org.format(actor="h.actor_id")}
    """)

    # -- 8. One GUEST_CREATED per copy -----------------------------------------
    # Explicit now(): the test database has no server default on "timestamp".
    op.execute(
        sa.text("""
            INSERT INTO event_log (event_type, "timestamp", org_id, actor_id, guest_id, meetup_id, reason)
            SELECT 'GUEST_CREATED', now(), m.org_id, NULL, m.new_guest_id, NULL, :reason
            FROM guest_org_split_map m
            WHERE m.new_guest_id <> m.old_guest_id
        """).bindparams(reason=COPY_REASON)
    )

    # -- 9. Copies get the automatic history only, ending with their name ------
    op.execute("""
        WITH copied AS (
            INSERT INTO guest_displayname_history (guest_id, displayname, source, actor_id, recorded_at)
            SELECT m.new_guest_id, h.displayname, h.source, NULL, h.recorded_at
            FROM guest_org_split_map m
            JOIN guest_displayname_history h ON h.guest_id = m.old_guest_id
            WHERE m.new_guest_id <> m.old_guest_id AND h.source IN ('SYNC', 'BACKFILL')
            ORDER BY h.id
            RETURNING 1
        )
        INSERT INTO _counts SELECT 'copied_history', count(*) FROM copied
    """)
    op.execute("""
        WITH last_row AS (
            SELECT DISTINCT ON (h.guest_id) h.guest_id, h.displayname
            FROM guest_displayname_history h
            JOIN guest_org_split_map m ON m.new_guest_id = h.guest_id AND m.new_guest_id <> m.old_guest_id
            ORDER BY h.guest_id, h.recorded_at DESC, h.id DESC
        ),
        added AS (
            INSERT INTO guest_displayname_history (guest_id, displayname, source, actor_id, recorded_at)
            SELECT g.id, g.displayname, 'BACKFILL', NULL, now()
            FROM guest_org_split_map m
            JOIN guests g ON g.id = m.new_guest_id
            LEFT JOIN last_row l ON l.guest_id = g.id
            WHERE m.new_guest_id <> m.old_guest_id
              AND (l.guest_id IS NULL OR l.displayname <> g.displayname)
            RETURNING 1
        )
        INSERT INTO _counts SELECT 'added_history', count(*) FROM added
    """)

    # -- 10. Mazmo profile, global by account ----------------------------------
    op.create_table(
        "mazmo_profiles",
        sa.Column("mazmo_user_id", sa.Integer(), nullable=False),
        sa.Column("avatar_url", sa.String(), nullable=True),
        sa.Column("age", sa.Integer(), nullable=True),
        sa.Column("gender", sa.String(length=32), nullable=True),
        sa.Column("pronoun", sa.String(length=32), nullable=True),
        sa.Column("mazmo_suspended", sa.Boolean(), nullable=False),
        sa.Column("mazmo_banned", sa.Boolean(), nullable=False),
        sa.Column("mazmo_deleted", sa.Boolean(), nullable=False),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("mazmo_user_id"),
    )
    # One row per account: before this migration mazmo_user_id was unique,
    # and the copies made in step 6 have no profile row of their own.
    op.execute("""
        INSERT INTO mazmo_profiles (
            mazmo_user_id, avatar_url, age, gender, pronoun,
            mazmo_suspended, mazmo_banned, mazmo_deleted, synced_at
        )
        SELECT g.mazmo_user_id, p.avatar_url, p.age, p.gender, p.pronoun,
               p.mazmo_suspended, p.mazmo_banned, p.mazmo_deleted, p.synced_at
        FROM guest_mazmo_profile p
        JOIN guests g ON g.id = p.guest_id
        WHERE g.mazmo_user_id IS NOT NULL
        ORDER BY g.mazmo_user_id
    """)
    op.execute("""
        INSERT INTO _counts
        SELECT 'profiles_linked', count(*) FROM guest_mazmo_profile p
        JOIN guests g ON g.id = p.guest_id
        WHERE g.mazmo_user_id IS NOT NULL
    """)
    op.drop_table("guest_mazmo_profile")

    # -- 11. Constraints -------------------------------------------------------
    for table, column in OLD_SIMPLE_FKS:
        _drop_simple_fks(table, column)

    # A null org here can only be an event whose guest was already deleted
    # (guest_id NULL): fail with a clear message instead of a bare NOT NULL error.
    op.execute("""
        DO $$
        DECLARE
            n bigint;
        BEGIN
            SELECT count(*) INTO n FROM event_log WHERE org_id IS NULL;
            IF n > 0 THEN
                RAISE EXCEPTION 'Migration 0027 cannot continue: % event_log row(s) have no org_id and no guest '
                    'to take it from. List them with SELECT * FROM event_log WHERE org_id IS NULL '
                    'and assign an org before migrating.', n;
            END IF;
        END
        $$
    """)
    op.alter_column("guests", "org_id", nullable=False)
    op.alter_column("meetup_rsvps", "org_id", nullable=False)
    op.alter_column("event_log", "org_id", nullable=False)

    op.create_foreign_key("guests_org_id_fkey", "guests", "organizations", ["org_id"], ["id"])
    op.create_index("ix_guests_org_id", "guests", ["org_id"])
    op.create_index("ix_meetup_rsvps_org_id", "meetup_rsvps", ["org_id"])
    op.create_unique_constraint("uq_guests_org_mazmo_user_id", "guests", ["org_id", "mazmo_user_id"])
    op.create_unique_constraint("uq_guests_id_org_id", "guests", ["id", "org_id"])
    op.create_unique_constraint("uq_meetups_id_org_id", "meetups", ["id", "org_id"])
    op.create_foreign_key(
        "fk_meetup_rsvps_meetup_org",
        "meetup_rsvps",
        "meetups",
        ["meetup_id", "org_id"],
        ["id", "org_id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_meetup_rsvps_guest_org",
        "meetup_rsvps",
        "guests",
        ["guest_id", "org_id"],
        ["id", "org_id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_organization_bans_guest_org",
        "organization_bans",
        "guests",
        ["guest_id", "org_id"],
        ["id", "org_id"],
        ondelete="CASCADE",
    )
    op.execute(EVENT_LOG_FKS_DDL)

    # -- 12. Verification: any mismatch rolls the whole migration back ---------
    op.execute("""
        DO $$
        DECLARE
            mismatched bigint;
            expected bigint;
            actual bigint;
            example text;
        BEGIN
            -- Every RSVP before has exactly one identical RSVP after, on the
            -- guest of its org.
            SELECT count(*), min(b.meetup_id::text || '/' || b.guest_id::text) INTO mismatched, example
            FROM _rsvps_before b
            LEFT JOIN guest_org_split_map m ON m.old_guest_id = b.guest_id AND m.org_id = b.org_id
            WHERE m.new_guest_id IS NULL
               OR (
                   SELECT count(*) FROM meetup_rsvps r
                   WHERE r.meetup_id = b.meetup_id
                     AND r.guest_id = m.new_guest_id
                     AND r.org_id = b.org_id
                     AND r.rsvp_time IS NOT DISTINCT FROM b.rsvp_time
                     AND r.has_arrived IS NOT DISTINCT FROM b.has_arrived
                     AND r.arrival_time IS NOT DISTINCT FROM b.arrival_time
                     AND r.arrival_order IS NOT DISTINCT FROM b.arrival_order
                     AND r.checked_in_by_id IS NOT DISTINCT FROM b.checked_in_by_id
                     AND r.has_paid IS NOT DISTINCT FROM b.has_paid
                     AND r.paid_at IS NOT DISTINCT FROM b.paid_at
                     AND r.paid_by_id IS NOT DISTINCT FROM b.paid_by_id
                     AND r.guest_type IS NOT DISTINCT FROM b.guest_type
                     AND r.is_walkin IS NOT DISTINCT FROM b.is_walkin
                     AND r.cancelled_rsvp IS NOT DISTINCT FROM b.cancelled_rsvp
               ) <> 1;
            IF mismatched > 0 THEN
                RAISE EXCEPTION 'Migration 0027 verification failed: % RSVP(s) differ from their state before '
                    'the migration (first meetup_id/old guest_id: %)', mismatched, example;
            END IF;
            SELECT count(*) INTO expected FROM _rsvps_before;
            SELECT count(*) INTO actual FROM meetup_rsvps;
            IF actual <> expected THEN
                RAISE EXCEPTION 'Migration 0027 verification failed: % RSVPs before, % after', expected, actual;
            END IF;

            -- Same for bans.
            SELECT count(*), min(b.org_id::text || '/' || b.guest_id::text) INTO mismatched, example
            FROM _bans_before b
            LEFT JOIN guest_org_split_map m ON m.old_guest_id = b.guest_id AND m.org_id = b.org_id
            WHERE m.new_guest_id IS NULL
               OR (
                   SELECT count(*) FROM organization_bans x
                   WHERE x.org_id = b.org_id
                     AND x.guest_id = m.new_guest_id
                     AND x.banned_at IS NOT DISTINCT FROM b.banned_at
                     AND x.reason IS NOT DISTINCT FROM b.reason
                     AND x.banned_by_id IS NOT DISTINCT FROM b.banned_by_id
               ) <> 1;
            IF mismatched > 0 THEN
                RAISE EXCEPTION 'Migration 0027 verification failed: % ban(s) differ from their state before '
                    'the migration (first org_id/old guest_id: %)', mismatched, example;
            END IF;
            SELECT count(*) INTO expected FROM _bans_before;
            SELECT count(*) INTO actual FROM organization_bans;
            IF actual <> expected THEN
                RAISE EXCEPTION 'Migration 0027 verification failed: % bans before, % after', expected, actual;
            END IF;

            -- Events: before - orphan events + one GUEST_CREATED per copy.
            SELECT (SELECT n FROM _counts WHERE name = 'events_before')
                 - (SELECT n FROM _counts WHERE name = 'orphan_events')
                 + (SELECT count(*) FROM guest_org_split_map WHERE new_guest_id <> old_guest_id)
              INTO expected;
            SELECT count(*) INTO actual FROM event_log;
            IF actual <> expected THEN
                RAISE EXCEPTION 'Migration 0027 verification failed: expected % event_log rows, found %',
                    expected, actual;
            END IF;

            -- History: before - orphan history + copied rows + added BACKFILL rows.
            SELECT (SELECT n FROM _counts WHERE name = 'history_before')
                 - (SELECT n FROM _counts WHERE name = 'orphan_history')
                 + (SELECT n FROM _counts WHERE name = 'copied_history')
                 + (SELECT n FROM _counts WHERE name = 'added_history')
              INTO expected;
            SELECT count(*) INTO actual FROM guest_displayname_history;
            IF actual <> expected THEN
                RAISE EXCEPTION 'Migration 0027 verification failed: expected % guest_displayname_history rows, '
                    'found %', expected, actual;
            END IF;

            -- Profiles: one per linked guest that had one.
            SELECT n INTO expected FROM _counts WHERE name = 'profiles_linked';
            SELECT count(*) INTO actual FROM mazmo_profiles;
            IF actual <> expected THEN
                RAISE EXCEPTION 'Migration 0027 verification failed: expected % mazmo_profiles rows, found %',
                    expected, actual;
            END IF;
        END
        $$
    """)

    # Dropped now, not at commit, so upgrade() can run again in the same
    # transaction (tests).
    op.execute(f"DROP TABLE {', '.join(TEMP_TABLES)}")


def downgrade() -> None:
    """
    Reverts the schema only, for tests. Split guests cannot be merged back.

    Refuses when any Mazmo account is a guest of more than one org, or when
    this migration made copies: the way back is the pre-migration backup.
    """
    bind = op.get_bind()
    shared_accounts = bind.execute(
        sa.text("""
            SELECT count(*) FROM (
                SELECT mazmo_user_id FROM guests WHERE mazmo_user_id IS NOT NULL
                GROUP BY mazmo_user_id HAVING count(*) > 1
            ) s
        """)
    ).scalar_one()
    copies = 0
    if bind.execute(sa.text("SELECT to_regclass('guest_org_split_map')")).scalar() is not None:
        copies = bind.execute(
            sa.text("SELECT count(*) FROM guest_org_split_map WHERE new_guest_id <> old_guest_id")
        ).scalar_one()
    if shared_accounts or copies:
        raise RuntimeError(
            "Cannot downgrade 0027: guests were split per organization. "
            "Restore the pre-migration backup instead (see docs/runbooks/guests-por-organizacion.md)."
        )

    op.execute(
        "ALTER TABLE event_log "
        "DROP CONSTRAINT IF EXISTS fk_event_log_guest_org, "
        "DROP CONSTRAINT IF EXISTS fk_event_log_meetup_org"
    )
    op.drop_constraint("fk_organization_bans_guest_org", "organization_bans", type_="foreignkey")
    op.drop_constraint("fk_meetup_rsvps_guest_org", "meetup_rsvps", type_="foreignkey")
    op.drop_constraint("fk_meetup_rsvps_meetup_org", "meetup_rsvps", type_="foreignkey")
    op.drop_constraint("uq_meetups_id_org_id", "meetups", type_="unique")
    op.drop_constraint("uq_guests_id_org_id", "guests", type_="unique")
    op.drop_constraint("uq_guests_org_mazmo_user_id", "guests", type_="unique")

    # Dropping the columns also drops their indexes and guests_org_id_fkey.
    op.drop_column("meetup_rsvps", "org_id")
    op.drop_column("guests", "org_id")
    op.alter_column("event_log", "org_id", nullable=True)
    op.drop_index("ix_guests_mazmo_user_id", table_name="guests")
    op.create_index("ix_guests_mazmo_user_id", "guests", ["mazmo_user_id"], unique=True)

    op.create_table(
        "guest_mazmo_profile",
        sa.Column("guest_id", UUID(as_uuid=True), nullable=False),
        sa.Column("avatar_url", sa.String(), nullable=True),
        sa.Column("age", sa.Integer(), nullable=True),
        sa.Column("gender", sa.String(length=32), nullable=True),
        sa.Column("pronoun", sa.String(length=32), nullable=True),
        sa.Column("mazmo_suspended", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("mazmo_banned", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("mazmo_deleted", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.PrimaryKeyConstraint("guest_id"),
        sa.ForeignKeyConstraint(["guest_id"], ["guests.id"], ondelete="CASCADE"),
    )
    op.execute("""
        INSERT INTO guest_mazmo_profile (
            guest_id, avatar_url, age, gender, pronoun, mazmo_suspended, mazmo_banned, synced_at, mazmo_deleted
        )
        SELECT g.id, p.avatar_url, p.age, p.gender, p.pronoun, p.mazmo_suspended, p.mazmo_banned,
               p.synced_at, p.mazmo_deleted
        FROM mazmo_profiles p
        JOIN guests g ON g.mazmo_user_id = p.mazmo_user_id
    """)
    op.drop_table("mazmo_profiles")

    op.create_foreign_key(
        "meetup_rsvps_meetup_id_fkey", "meetup_rsvps", "meetups", ["meetup_id"], ["id"], ondelete="CASCADE"
    )
    op.create_foreign_key(
        "meetup_rsvps_guest_id_fkey", "meetup_rsvps", "guests", ["guest_id"], ["id"], ondelete="CASCADE"
    )
    op.create_foreign_key(
        "organization_bans_guest_id_fkey", "organization_bans", "guests", ["guest_id"], ["id"], ondelete="CASCADE"
    )
    op.create_foreign_key("event_log_guest_id_fkey", "event_log", "guests", ["guest_id"], ["id"], ondelete="SET NULL")
    op.create_foreign_key(
        "event_log_meetup_id_fkey", "event_log", "meetups", ["meetup_id"], ["id"], ondelete="SET NULL"
    )

    op.execute("DROP TABLE IF EXISTS guest_org_split_map, guest_org_split_orphans")
