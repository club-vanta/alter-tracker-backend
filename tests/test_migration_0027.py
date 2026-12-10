"""
Migration 0027: guests per organization.

Each test runs the real downgrade() to turn the create_all schema back into
the pre-0027 shape, seeds old-shape rows with raw SQL, and runs upgrade().
Postgres DDL is transactional, so the test rollback restores the schema.
"""

import importlib.util
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlmodel import Session, SQLModel

from app.core.alembic_filters import include_object
from app.models.models import OrgRole, User
from tests.conftest import make_meetup, make_org, make_org_member, make_user

T0 = datetime(2026, 1, 10, 22, 0, tzinfo=UTC)
COPY_REASON = "Split from a shared guest when guests became per organization"


def _migration_0027() -> ModuleType:
    path = Path(__file__).parent.parent / "alembic" / "versions" / "0027_guests_per_organization.py"
    spec = importlib.util.spec_from_file_location("migration_0027", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _rows(session: Session, sql: str, **params: Any) -> list[Any]:
    return list(session.connection().execute(text(sql), params).all())


def _scalar(session: Session, sql: str, **params: Any) -> Any:
    return session.connection().execute(text(sql), params).scalar()


# -- Old-shape seed helpers ---------------------------------------------------


def _guest(session: Session, displayname: str, mazmo_user_id: int | None) -> uuid.UUID:
    guest_id = uuid.uuid4()
    session.connection().execute(
        text("""
            INSERT INTO guests (id, mazmo_user_id, mazmo_handle, displayname, instagram_username)
            VALUES (:id, :mazmo_user_id, :handle, :displayname, :instagram)
        """),
        {
            "id": guest_id,
            "mazmo_user_id": mazmo_user_id,
            "handle": f"handle{mazmo_user_id}" if mazmo_user_id else None,
            "displayname": displayname,
            "instagram": f"ig_{displayname.lower().replace(' ', '_')}",
        },
    )
    return guest_id


def _rsvp(
    session: Session,
    *,
    meetup_id: uuid.UUID,
    guest_id: uuid.UUID,
    rsvp_time: datetime,
    arrived_by: User | None = None,
    arrival_order: int | None = None,
    has_paid: bool = False,
    cancelled: bool = False,
) -> None:
    session.connection().execute(
        text("""
            INSERT INTO meetup_rsvps (
                meetup_id, guest_id, rsvp_time, cancelled_rsvp, has_arrived, arrival_time,
                arrival_order, is_walkin, checked_in_by_id, has_paid, paid_at, paid_by_id, guest_type
            ) VALUES (
                :meetup_id, :guest_id, :rsvp_time, :cancelled, :arrived, :arrival_time,
                :arrival_order, false, :checked_in_by_id, :has_paid, :paid_at, :paid_by_id, 'NORMAL'
            )
        """),
        {
            "meetup_id": meetup_id,
            "guest_id": guest_id,
            "rsvp_time": rsvp_time,
            "cancelled": cancelled,
            "arrived": arrived_by is not None,
            "arrival_time": rsvp_time + timedelta(days=1) if arrived_by else None,
            "arrival_order": arrival_order,
            "checked_in_by_id": arrived_by.id if arrived_by else None,
            "has_paid": has_paid,
            "paid_at": rsvp_time + timedelta(days=1) if has_paid else None,
            "paid_by_id": arrived_by.id if has_paid and arrived_by else None,
        },
    )


def _event(
    session: Session,
    *,
    event_type: str,
    org_id: uuid.UUID | None,
    guest_id: uuid.UUID,
    actor: User | None,
    at: datetime,
    meetup_id: uuid.UUID | None = None,
) -> int:
    return (
        session.connection()
        .execute(
            text("""
            INSERT INTO event_log (event_type, "timestamp", org_id, actor_id, guest_id, meetup_id)
            VALUES (:event_type, :at, :org_id, :actor_id, :guest_id, :meetup_id)
            RETURNING id
        """),
            {
                "event_type": event_type,
                "at": at,
                "org_id": org_id,
                "actor_id": actor.id if actor else None,
                "guest_id": guest_id,
                "meetup_id": meetup_id,
            },
        )
        .scalar_one()
    )


def _history(
    session: Session, guest_id: uuid.UUID, displayname: str, source: str, at: datetime, actor: User | None = None
) -> None:
    session.connection().execute(
        text("""
            INSERT INTO guest_displayname_history (guest_id, displayname, source, actor_id, recorded_at)
            VALUES (:guest_id, :displayname, :source, :actor_id, :at)
        """),
        {
            "guest_id": guest_id,
            "displayname": displayname,
            "source": source,
            "actor_id": actor.id if actor else None,
            "at": at,
        },
    )


def _profile(session: Session, guest_id: uuid.UUID, age: int) -> None:
    session.connection().execute(
        text("""
            INSERT INTO guest_mazmo_profile (guest_id, age, mazmo_suspended, mazmo_banned, mazmo_deleted, synced_at)
            VALUES (:guest_id, :age, false, false, false, :at)
        """),
        {"guest_id": guest_id, "age": age, "at": T0},
    )


def _seed_old_shape(session: Session) -> dict[str, Any]:
    """Seed the pre-0027 shape described in the task: two orgs, one shared guest, one orphan."""
    org_a = make_org(session, name="Org A", slug="org-a")
    org_b = make_org(session, name="Org B", slug="org-b")
    staff_a = make_user(session, username="staff_a")
    staff_b = make_user(session, username="staff_b")
    make_org_member(session, org=org_a, user=staff_a, role=OrgRole.STAFF)
    make_org_member(session, org=org_b, user=staff_b, role=OrgRole.STAFF)
    m_a = make_meetup(session, org=org_a, mazmo_meetup_url="https://mazmo.net/a/1", date=T0, is_finalized=True)
    m_b = make_meetup(session, org=org_b, mazmo_meetup_url="https://mazmo.net/b/1", date=T0 + timedelta(days=30))

    solo = _guest(session, "Solo", 100)
    _rsvp(
        session,
        meetup_id=m_a.id,
        guest_id=solo,
        rsvp_time=T0 - timedelta(days=3),
        arrived_by=staff_a,
        arrival_order=1,
        has_paid=True,
    )
    noshow = _guest(session, "Noshow", 101)
    _rsvp(session, meetup_id=m_a.id, guest_id=noshow, rsvp_time=T0 - timedelta(days=2))
    cancelled = _guest(session, "Cancelled", 102)
    _rsvp(session, meetup_id=m_a.id, guest_id=cancelled, rsvp_time=T0 - timedelta(days=2), cancelled=True)

    shared = _guest(session, "Shared B", 900)
    _rsvp(
        session,
        meetup_id=m_a.id,
        guest_id=shared,
        rsvp_time=T0 - timedelta(days=5),
        arrived_by=staff_a,
        arrival_order=2,
    )
    _rsvp(
        session,
        meetup_id=m_b.id,
        guest_id=shared,
        rsvp_time=T0 + timedelta(days=20),
        arrived_by=staff_b,
        arrival_order=1,
        has_paid=True,
    )
    session.connection().execute(
        text("""
            INSERT INTO organization_bans (org_id, guest_id, banned_by_id, banned_at, reason)
            VALUES (:org_id, :guest_id, :by, :at, 'Rude at the door')
        """),
        {"org_id": org_b.id, "guest_id": shared, "by": staff_b.id, "at": T0 + timedelta(days=31)},
    )
    check_in_a = _event(
        session,
        event_type="CHECK_IN",
        org_id=org_a.id,
        guest_id=shared,
        actor=staff_a,
        at=T0 + timedelta(hours=1),
        meetup_id=m_a.id,
    )
    check_in_b = _event(
        session,
        event_type="CHECK_IN",
        org_id=org_b.id,
        guest_id=shared,
        actor=staff_b,
        at=T0 + timedelta(days=30, hours=1),
        meetup_id=m_b.id,
    )
    _history(session, shared, "Shared Old", "BACKFILL", T0 - timedelta(days=10))
    _history(session, shared, "Shared Sync", "SYNC", T0 - timedelta(days=5))
    _history(session, shared, "Shared A", "MANUAL_EDIT", T0 + timedelta(days=1), actor=staff_a)
    _history(session, shared, "Shared B", "MANUAL_EDIT", T0 + timedelta(days=25), actor=staff_b)
    rename_by_a = _event(
        session,
        event_type="GUEST_DISPLAYNAME_CHANGED",
        org_id=None,
        guest_id=shared,
        actor=staff_a,
        at=T0 + timedelta(days=1),
    )
    rename_by_b = _event(
        session,
        event_type="GUEST_DISPLAYNAME_CHANGED",
        org_id=None,
        guest_id=shared,
        actor=staff_b,
        at=T0 + timedelta(days=25),
    )
    _profile(session, shared, age=33)

    orphan = _guest(session, "Orphan", 901)
    _history(session, orphan, "Orphan", "MANUAL_EDIT", T0, actor=staff_a)
    _profile(session, orphan, age=40)
    _event(session, event_type="GUEST_CREATED", org_id=None, guest_id=orphan, actor=staff_a, at=T0)

    # `triple`: guest of A (oldest), B and C. staff_bc is a member of B and C
    # only, so a null-org event of theirs is ambiguous and stays in A, where
    # they are foreign. Their CHECK_IN in A already had an org.
    org_c = make_org(session, name="Org C", slug="org-c")
    staff_bc = make_user(session, username="staff_bc")
    make_org_member(session, org=org_b, user=staff_bc, role=OrgRole.STAFF)
    make_org_member(session, org=org_c, user=staff_bc, role=OrgRole.STAFF)
    m_c = make_meetup(session, org=org_c, mazmo_meetup_url="https://mazmo.net/c/1", date=T0 + timedelta(days=40))
    triple = _guest(session, "Triple", 902)
    _rsvp(
        session,
        meetup_id=m_a.id,
        guest_id=triple,
        rsvp_time=T0 - timedelta(days=6),
        arrived_by=staff_bc,
        arrival_order=3,
    )
    _rsvp(session, meetup_id=m_b.id, guest_id=triple, rsvp_time=T0 + timedelta(days=21))
    _rsvp(session, meetup_id=m_c.id, guest_id=triple, rsvp_time=T0 + timedelta(days=35))
    triple_check_in_a = _event(
        session,
        event_type="CHECK_IN",
        org_id=org_a.id,
        guest_id=triple,
        actor=staff_bc,
        at=T0 + timedelta(hours=2),
        meetup_id=m_a.id,
    )
    triple_rename = _event(
        session,
        event_type="GUEST_DISPLAYNAME_CHANGED",
        org_id=None,
        guest_id=triple,
        actor=staff_bc,
        at=T0 + timedelta(days=22),
    )

    return {
        "org_a": org_a.id,
        "org_b": org_b.id,
        "staff_a": staff_a.id,
        "staff_b": staff_b.id,
        "m_a": m_a.id,
        "m_b": m_b.id,
        "solo": solo,
        "noshow": noshow,
        "cancelled": cancelled,
        "shared": shared,
        "orphan": orphan,
        "check_in_a": check_in_a,
        "check_in_b": check_in_b,
        "rename_by_a": rename_by_a,
        "rename_by_b": rename_by_b,
        "triple": triple,
        "staff_bc": staff_bc.id,
        "triple_check_in_a": triple_check_in_a,
        "triple_rename": triple_rename,
    }


def _downgrade_and_seed(session: Session) -> tuple[ModuleType, dict[str, Any]]:
    migration = _migration_0027()
    with Operations.context(MigrationContext.configure(session.connection())):
        migration.downgrade()
    return migration, _seed_old_shape(session)


def _upgrade(session: Session, migration: ModuleType) -> None:
    with Operations.context(MigrationContext.configure(session.connection())):
        migration.upgrade()


@pytest.fixture()
def migrated(session: Session) -> dict[str, Any]:
    migration, ids = _downgrade_and_seed(session)
    _upgrade(session, migration)
    return ids


def _copy_id(session: Session, ids: dict[str, Any]) -> uuid.UUID:
    return _scalar(session, "SELECT id FROM guests WHERE mazmo_user_id = 900 AND org_id = :org_b", org_b=ids["org_b"])


_RSVP_FIELDS = "has_arrived, arrival_time, arrival_order, has_paid, paid_at, guest_type, is_walkin, cancelled_rsvp"


# -- Tests --------------------------------------------------------------------


def test_single_org_guest_keeps_id_and_rsvps(session: Session, migrated: dict[str, Any]):
    """WHY: A guest of one org must not change: same id (Velvet links) and identical RSVP."""
    ids = migrated

    guest = _rows(session, "SELECT id, org_id FROM guests WHERE mazmo_user_id = 100")
    rsvp = _rows(session, f"SELECT {_RSVP_FIELDS} FROM meetup_rsvps WHERE guest_id = :g", g=ids["solo"])

    assert guest == [(ids["solo"], ids["org_a"])]
    assert len(rsvp) == 1
    assert rsvp[0].has_arrived is True
    assert rsvp[0].arrival_order == 1
    assert rsvp[0].has_paid is True


def test_no_show_and_cancelled_are_not_orphans(session: Session, migrated: dict[str, Any]):
    """WHY: Signing up and not coming is history (NO_SHOW, CANCELLED), not an orphan to delete."""
    ids = migrated

    for key, cancelled in (("noshow", False), ("cancelled", True)):
        assert _scalar(session, "SELECT org_id FROM guests WHERE id = :g", g=ids[key]) == ids["org_a"]
        rsvps = _rows(
            session, "SELECT meetup_id, has_arrived, cancelled_rsvp FROM meetup_rsvps WHERE guest_id = :g", g=ids[key]
        )
        assert rsvps == [(ids["m_a"], False, cancelled)]


def test_shared_guest_is_split_per_org(session: Session, migrated: dict[str, Any]):
    """WHY: Each org gets its own guest; the org with the oldest reference keeps the original id."""
    ids = migrated
    copy_id = _copy_id(session, ids)

    rows = _rows(
        session,
        """
        SELECT id, org_id, displayname, mazmo_user_id, mazmo_handle, instagram_username
        FROM guests WHERE mazmo_user_id = 900 ORDER BY id = :shared DESC
        """,
        shared=ids["shared"],
    )

    assert rows[0] == (ids["shared"], ids["org_a"], "Shared B", 900, "handle900", "ig_shared_b")
    assert rows[1] == (copy_id, ids["org_b"], "Shared B", 900, "handle900", "ig_shared_b")
    assert copy_id != ids["shared"]
    assert len(rows) == 2
    # mB also has the RSVP of `triple`: select the shared account's RSVP by
    # its mazmo id, never "the" RSVP of the meetup.
    assert _rows(
        session,
        """
        SELECT r.guest_id FROM meetup_rsvps r JOIN guests g ON g.id = r.guest_id
        WHERE r.meetup_id = :m AND g.mazmo_user_id = 900
        """,
        m=ids["m_b"],
    ) == [(copy_id,)]
    assert (
        _scalar(
            session,
            "SELECT guest_id FROM meetup_rsvps WHERE meetup_id = :m AND guest_id = :g",
            m=ids["m_a"],
            g=ids["shared"],
        )
        == ids["shared"]
    )
    assert _rows(session, "SELECT guest_id FROM organization_bans WHERE org_id = :o", o=ids["org_b"]) == [(copy_id,)]
    assert _scalar(session, "SELECT guest_id FROM event_log WHERE id = :e", e=ids["check_in_b"]) == copy_id
    assert _scalar(session, "SELECT guest_id FROM event_log WHERE id = :e", e=ids["check_in_a"]) == ids["shared"]
    split_map = _rows(
        session,
        "SELECT org_id, new_guest_id FROM guest_org_split_map WHERE old_guest_id = :g ORDER BY org_id = :a DESC",
        g=ids["shared"],
        a=ids["org_a"],
    )
    assert split_map == [(ids["org_a"], ids["shared"]), (ids["org_b"], copy_id)]


def test_copy_gets_created_event_and_sync_history_only(session: Session, migrated: dict[str, Any]):
    """
    WHY: The copy is new in org B: one GUEST_CREATED with no actor, and only the
    automatic history (SYNC/BACKFILL), ending with its current name (decision 8).
    """
    ids = migrated
    copy_id = _copy_id(session, ids)

    created = _rows(
        session,
        "SELECT actor_id, org_id, reason FROM event_log WHERE guest_id = :g AND event_type = 'GUEST_CREATED'",
        g=copy_id,
    )
    history = _rows(
        session,
        "SELECT displayname, source, actor_id FROM guest_displayname_history WHERE guest_id = :g "
        "ORDER BY recorded_at, id",
        g=copy_id,
    )

    assert created == [(None, ids["org_b"], COPY_REASON)]
    assert history == [
        ("Shared Old", "BACKFILL", None),
        ("Shared Sync", "SYNC", None),
        ("Shared B", "BACKFILL", None),
    ]


def test_null_org_events_go_to_actor_org(session: Session, migrated: dict[str, Any]):
    """WHY: Decision 10: a guest event without org belongs to the org of the staff who did it."""
    ids = migrated
    copy_id = _copy_id(session, ids)

    by_a = _rows(session, "SELECT org_id, guest_id, actor_id FROM event_log WHERE id = :e", e=ids["rename_by_a"])
    by_b = _rows(session, "SELECT org_id, guest_id, actor_id FROM event_log WHERE id = :e", e=ids["rename_by_b"])

    assert by_a == [(ids["org_a"], ids["shared"], ids["staff_a"])]
    assert by_b == [(ids["org_b"], copy_id, ids["staff_b"])]
    assert _scalar(session, "SELECT count(*) FROM event_log WHERE org_id IS NULL") == 0


def test_original_keeps_no_actor_from_other_org(session: Session, migrated: dict[str, Any]):
    """WHY: Decision 10: org A must not see which staff of org B renamed its guest."""
    ids = migrated

    edits = _rows(
        session,
        "SELECT displayname, actor_id FROM guest_displayname_history "
        "WHERE guest_id = :g AND source = 'MANUAL_EDIT' ORDER BY recorded_at",
        g=ids["shared"],
    )

    assert edits == [("Shared A", ids["staff_a"]), ("Shared B", None)]


def test_events_that_had_an_org_keep_their_actor(session: Session, migrated: dict[str, Any]):
    """
    WHY: A CHECK_IN in A was done by staff of A at the time, even if that person
    is now only in B and C; only guest events that had no org lose a foreign actor.
    """
    ids = migrated

    check_in = _rows(session, "SELECT org_id, actor_id FROM event_log WHERE id = :e", e=ids["triple_check_in_a"])
    rename = _rows(session, "SELECT org_id, guest_id, actor_id FROM event_log WHERE id = :e", e=ids["triple_rename"])

    assert check_in == [(ids["org_a"], ids["staff_bc"])]
    assert rename == [(ids["org_a"], ids["triple"], None)]


def test_orphan_is_deleted_with_its_data(session: Session, migrated: dict[str, Any]):
    """WHY: A guest with no RSVP, ban or org event belongs to no org; the user chose to delete it."""
    ids = migrated
    orphan = ids["orphan"]

    assert _scalar(session, "SELECT count(*) FROM guests WHERE id = :g", g=orphan) == 0
    assert _scalar(session, "SELECT count(*) FROM guest_displayname_history WHERE guest_id = :g", g=orphan) == 0
    assert _scalar(session, "SELECT count(*) FROM event_log WHERE guest_id = :g", g=orphan) == 0
    assert _scalar(session, "SELECT count(*) FROM mazmo_profiles WHERE mazmo_user_id = 901") == 0
    assert _rows(session, "SELECT guest_id, displayname, mazmo_user_id FROM guest_org_split_orphans") == [
        (orphan, "Orphan", 901)
    ]


def test_profile_moves_to_account_table(session: Session, migrated: dict[str, Any]):
    """WHY: The Mazmo profile is public data of the account, shared by the guests of every org."""
    assert _rows(session, "SELECT mazmo_user_id, age FROM mazmo_profiles") == [(900, 33)]
    assert "guest_mazmo_profile" not in sa_inspect(session.connection()).get_table_names()


def test_upgrade_aborts_when_verification_fails(session: Session):
    """
    WHY: The final check is the safety net for production data: if a repointed
    RSVP differs from its pre-migration state, the whole migration must roll back.
    """
    migration, _ids = _downgrade_and_seed(session)
    session.connection().execute(
        text("""
            CREATE FUNCTION _test_flip_has_paid() RETURNS trigger AS $$
            BEGIN
                NEW.has_paid := NOT NEW.has_paid;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql
        """)
    )
    session.connection().execute(
        text("""
            CREATE TRIGGER _test_flip_has_paid BEFORE UPDATE ON meetup_rsvps FOR EACH ROW
            WHEN (OLD.guest_id IS DISTINCT FROM NEW.guest_id) EXECUTE FUNCTION _test_flip_has_paid()
        """)
    )

    with pytest.raises(DBAPIError, match=r"verification failed: \d+ RSVP\(s\) differ"), session.begin_nested():
        _upgrade(session, migration)

    columns = {c["name"] for c in sa_inspect(session.connection()).get_columns("guests")}
    assert "org_id" not in columns


def test_upgrade_aborts_when_a_ban_changes(session: Session):
    """WHY: The ban branch of the final check must catch a ban altered while it is repointed."""
    migration, _ids = _downgrade_and_seed(session)
    session.connection().execute(
        text("""
            CREATE FUNCTION _test_change_ban_reason() RETURNS trigger AS $$
            BEGIN
                NEW.reason := NEW.reason || ' (changed)';
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql
        """)
    )
    session.connection().execute(
        text("""
            CREATE TRIGGER _test_change_ban_reason BEFORE UPDATE ON organization_bans FOR EACH ROW
            WHEN (OLD.guest_id IS DISTINCT FROM NEW.guest_id) EXECUTE FUNCTION _test_change_ban_reason()
        """)
    )

    with pytest.raises(DBAPIError, match=r"verification failed: \d+ ban\(s\) differ"), session.begin_nested():
        _upgrade(session, migration)


def test_downgrade_refuses_when_account_is_in_two_orgs(session: Session, migrated: dict[str, Any]):
    """WHY: Split guests cannot be merged back; the way back is the pre-migration backup."""
    migration = _migration_0027()

    with (
        pytest.raises(RuntimeError, match="Restore the pre-migration backup"),
        Operations.context(MigrationContext.configure(session.connection())),
    ):
        migration.downgrade()


def test_upgraded_schema_matches_the_models(session: Session, migrated: dict[str, Any]):
    """
    WHY: Production gets its schema from this migration and tests from create_all;
    autogenerate must see no difference, or the two drift apart.
    """
    context = MigrationContext.configure(
        session.connection(), opts={"include_object": include_object, "compare_type": True}
    )

    assert compare_metadata(context, SQLModel.metadata) == []
    raw_fks = _rows(
        session,
        """
        SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint
        WHERE conrelid = 'event_log'::regclass AND conname IN ('fk_event_log_guest_org', 'fk_event_log_meetup_org')
        ORDER BY conname
        """,
    )
    assert raw_fks == [
        (
            "fk_event_log_guest_org",
            "FOREIGN KEY (guest_id, org_id) REFERENCES guests(id, org_id) ON DELETE SET NULL (guest_id)",
        ),
        (
            "fk_event_log_meetup_org",
            "FOREIGN KEY (meetup_id, org_id) REFERENCES meetups(id, org_id) ON DELETE SET NULL (meetup_id)",
        ),
    ]
