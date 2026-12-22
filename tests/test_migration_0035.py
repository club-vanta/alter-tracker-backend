"""
Migration 0035: org_roles and user_organizations.role_id.

Each test goes back to the schema right after 0034 (0035's downgrade), seeds
orgs and members in the old shape, and runs 0035's upgrade or downgrade.
The test rollback restores the schema.
"""

import uuid
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlmodel import Session

from app.models.models import Organization, OrgRole, User
from tests.conftest import make_user
from tests.migration_helpers import load_migration, make_member_pre_roles, make_org_pre_roles, run_downgrades_after


def _run(session: Session, step: str) -> None:
    with Operations.context(MigrationContext.configure(session.connection())):
        getattr(load_migration("0035"), step)()


def _to_0034(session: Session) -> None:
    run_downgrades_after(session, "0035")
    _run(session, "downgrade")


def _rows(session: Session, sql: str, **params: Any) -> list[Any]:
    return list(session.connection().execute(text(sql), params).all())


def _seed(session: Session) -> tuple[Organization, Organization, User, User]:
    """Two orgs: ana is ADMIN of club, bruno is STAFF of club and ADMIN of other."""
    club = make_org_pre_roles(session, name="Club", slug="club")
    other = make_org_pre_roles(session, name="Other", slug="other")
    ana = make_user(session, username="ana")
    bruno = make_user(session, username="bruno")
    make_member_pre_roles(session, org=club, user=ana, role=OrgRole.ADMIN)
    make_member_pre_roles(session, org=club, user=bruno, role=OrgRole.STAFF)
    make_member_pre_roles(session, org=other, user=bruno, role=OrgRole.ADMIN)
    return club, other, ana, bruno


def _member_roles(session: Session) -> dict[tuple[str, str], tuple[str | None, str]]:
    """(username, org slug) -> (system_key, role name) of each membership, through role_id."""
    rows = _rows(
        session,
        """
        SELECT u.username, o.slug, r.system_key, r.name
        FROM user_organizations uo
        JOIN users u ON u.id = uo.user_id
        JOIN organizations o ON o.id = uo.org_id
        JOIN org_roles r ON r.id = uo.role_id AND r.org_id = uo.org_id
        """,
    )
    return {(username, slug): (system_key, name) for username, slug, system_key, name in rows}


def test_upgrade_creates_the_system_roles_of_every_org(session: Session):
    """
    Verify that every org gets Admin with no stored permissions and Staff with the three member writes.

    WHY: Staff must keep exactly what every member could do before roles, and Admin's permissions are computed.
    """
    _to_0034(session)
    club, other, _, _ = _seed(session)

    _run(session, "upgrade")

    roles = _rows(
        session,
        "SELECT org_id, system_key, name, permissions FROM org_roles ORDER BY org_id, system_key",
    )
    by_org: dict[uuid.UUID, list[tuple[str, str, list[str]]]] = {}
    for org_id, system_key, name, permissions in roles:
        by_org.setdefault(org_id, []).append((system_key, name, permissions))
    expected = [("ADMIN", "Admin", []), ("STAFF", "Staff", ["door:checkin", "guests:edit", "meetups:import"])]
    assert by_org[club.id] == expected
    assert by_org[other.id] == expected


def test_upgrade_points_every_member_at_their_system_role(session: Session):
    """
    Verify that role_id matches the old role in each org, and that role_id is NOT NULL.

    WHY: Nobody may gain or lose access on the deploy day.
    """
    _to_0034(session)
    _seed(session)

    _run(session, "upgrade")

    assert _member_roles(session) == {
        ("ana", "club"): ("ADMIN", "Admin"),
        ("bruno", "club"): ("STAFF", "Staff"),
        ("bruno", "other"): ("ADMIN", "Admin"),
    }
    columns = {c["name"]: c["nullable"] for c in sa_inspect(session.connection()).get_columns("user_organizations")}
    assert columns["role_id"] is False
    assert columns["role"] is True


def test_upgrade_adds_the_composite_foreign_key_and_index(session: Session):
    """WHY: The composite FK is what keeps a member from having a role of another org."""
    _to_0034(session)

    _run(session, "upgrade")

    inspector = sa_inspect(session.connection())
    [fk] = [
        f for f in inspector.get_foreign_keys("user_organizations") if f["name"] == "fk_user_organizations_role_org"
    ]
    assert (fk["constrained_columns"], fk["referred_table"], fk["referred_columns"]) == (
        ["role_id", "org_id"],
        "org_roles",
        ["id", "org_id"],
    )
    assert "ix_user_organizations_role_id" in {i["name"] for i in inspector.get_indexes("user_organizations")}
    assert {"uq_org_roles_org_system_key", "uq_org_roles_org_name", "ix_org_roles_org_id"} <= {
        i["name"] for i in inspector.get_indexes("org_roles")
    }


def test_upgrade_fails_when_a_member_has_an_unknown_role(session: Session):
    """
    Verify that a role other than ADMIN or STAFF stops the migration with a message that names it.

    WHY: Guessing an access level for an unknown role could give or take access silently.
    """
    _to_0034(session)
    club, _, _, _ = _seed(session)
    make_member_pre_roles(session, org=club, user=make_user(session, username="carla"), role="OWNER")

    expected = r"1 user_organizations rows have a role other than ADMIN or STAFF \(OWNER\)"
    with pytest.raises(DBAPIError, match=expected), session.begin_nested():
        _run(session, "upgrade")


def test_downgrade_rebuilds_role_from_the_role_id(session: Session):
    """
    Verify that the downgrade writes role from system_key for every row, not only the empty ones.

    WHY: An ADMIN moved to STAFF by role_id still has the stale 'ADMIN' in the old column;
    the old image would make them admin again after a rollback.
    """
    _to_0034(session)
    club, _, ana, _ = _seed(session)
    _run(session, "upgrade")
    session.connection().execute(
        text("""
            UPDATE user_organizations SET role_id = (
                SELECT id FROM org_roles WHERE org_id = :org_id AND system_key = 'STAFF'
            )
            WHERE user_id = :user_id AND org_id = :org_id
        """),
        {"org_id": club.id, "user_id": ana.id},
    )

    _run(session, "downgrade")

    roles = _rows(
        session,
        """
        SELECT u.username, o.slug, uo.role FROM user_organizations uo
        JOIN users u ON u.id = uo.user_id JOIN organizations o ON o.id = uo.org_id
        """,
    )
    assert {(username, slug): role for username, slug, role in roles} == {
        ("ana", "club"): "STAFF",
        ("bruno", "club"): "STAFF",
        ("bruno", "other"): "ADMIN",
    }
    inspector = sa_inspect(session.connection())
    assert "org_roles" not in inspector.get_table_names()
    columns = {c["name"]: c["nullable"] for c in inspector.get_columns("user_organizations")}
    assert "role_id" not in columns
    assert columns["role"] is False


def test_downgrade_turns_a_custom_role_into_staff(session: Session):
    """WHY: The old code only knows ADMIN and STAFF, and a custom role is never ADMIN."""
    _to_0034(session)
    club, _, _, bruno = _seed(session)
    _run(session, "upgrade")
    session.connection().execute(
        text("""
            INSERT INTO org_roles (id, org_id, name, permissions, created_at)
            VALUES (:id, :org_id, 'Caja', '{payments:manage}', now())
        """),
        {"id": (custom_id := uuid.uuid4()), "org_id": club.id},
    )
    session.connection().execute(
        text("UPDATE user_organizations SET role_id = :role_id WHERE user_id = :user_id AND org_id = :org_id"),
        {"role_id": custom_id, "user_id": bruno.id, "org_id": club.id},
    )

    _run(session, "downgrade")

    [(role,)] = _rows(
        session,
        "SELECT role FROM user_organizations WHERE user_id = :user_id AND org_id = :org_id",
        user_id=bruno.id,
        org_id=club.id,
    )
    assert role == "STAFF"


def test_upgrade_creates_the_partial_and_expression_indexes(session: Session):
    """
    Verify the WHERE clause of the system key index and the lower(name) of the name index.

    WHY: Alembic does not compare postgresql_where, so a drift test passes even if the clause is wrong.
    """
    _to_0034(session)

    _run(session, "upgrade")

    definitions = dict(
        _rows(
            session,
            """
            SELECT indexname, indexdef FROM pg_indexes
            WHERE indexname IN ('uq_org_roles_org_system_key', 'uq_org_roles_org_name')
            """,
        )
    )
    assert definitions["uq_org_roles_org_system_key"].endswith(
        "USING btree (org_id, system_key) WHERE (system_key IS NOT NULL)"
    )
    assert definitions["uq_org_roles_org_name"].endswith("USING btree (org_id, lower((name)::text))")
