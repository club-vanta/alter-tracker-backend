"""
Migration 0037: drop user_organizations.role (roles PR 6, contract).

Each test goes back to the schema right after 0036 (0037's downgrade, which adds the
column back), seeds members with the system roles and a custom role, and runs 0037's
upgrade or downgrade. The test rollback restores the schema.
"""

from typing import Any

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text
from sqlmodel import Session

from app.models.models import OrgRole, OrgRoleRow
from tests.conftest import make_org, make_org_member, make_user
from tests.migration_helpers import load_migration, run_downgrades_after


def _run(session: Session, step: str) -> None:
    with Operations.context(MigrationContext.configure(session.connection())):
        getattr(load_migration("0037"), step)()


def _role_column(session: Session) -> dict[str, Any] | None:
    columns = sa_inspect(session.connection()).get_columns("user_organizations")
    return next((dict(c) for c in columns if c["name"] == "role"), None)


def _legacy_roles(session: Session) -> dict[str, str | None]:
    rows = session.connection().execute(
        text("SELECT u.username, uo.role FROM user_organizations uo JOIN users u ON u.id = uo.user_id")
    )
    return {username: role for username, role in rows.all()}


def _seed(session: Session) -> None:
    """ana is ADMIN, bruno STAFF and carla has a custom role, all in one org."""
    org = make_org(session, name="Club", slug="club")
    make_org_member(session, org=org, user=make_user(session, username="ana"), role=OrgRole.ADMIN)
    make_org_member(session, org=org, user=make_user(session, username="bruno"), role=OrgRole.STAFF)
    custom = OrgRoleRow(org_id=org.id, name="Puerta", permissions=["door:checkin"])
    session.add(custom)
    session.flush()
    make_org_member(session, org=org, user=make_user(session, username="carla"), role=custom)


def test_upgrade_drops_the_role_column(session: Session):
    """
    Verify that the upgrade removes user_organizations.role.

    WHY: The column has been unused since roles PR 1; the contract step removes it.
    """
    # Arrange
    _seed(session)
    run_downgrades_after(session, "0036")
    assert _role_column(session) is not None

    # Act
    _run(session, "upgrade")

    # Assert
    assert _role_column(session) is None


def test_downgrade_adds_the_column_nullable_and_fills_it_from_system_key(session: Session):
    """
    Verify that the downgrade adds role back as a nullable VARCHAR(32) filled from the system role.

    WHY: The PR 1 to 5 images never write role, so NOT NULL would break every new member,
    and the 0035 downgrade needs a value per row. A custom role maps to STAFF, as the
    legacy role of the API does.
    """
    # Arrange
    _seed(session)

    # Act
    _run(session, "downgrade")

    # Assert
    column = _role_column(session)
    assert column is not None
    assert column["nullable"] is True
    assert str(column["type"]) == "VARCHAR(32)"
    assert _legacy_roles(session) == {"ana": "ADMIN", "bruno": "STAFF", "carla": "STAFF"}


def test_upgrade_after_downgrade_drops_the_column_again(session: Session):
    """
    Verify that downgrade then upgrade leaves the schema without the column and the members intact.

    WHY: A rollback followed by a redeploy of 0037 runs both steps in a row.
    """
    # Arrange
    _seed(session)
    _run(session, "downgrade")

    # Act
    _run(session, "upgrade")

    # Assert
    assert _role_column(session) is None
    count = session.connection().execute(text("SELECT count(*) FROM user_organizations")).scalar_one()
    assert count == 3
