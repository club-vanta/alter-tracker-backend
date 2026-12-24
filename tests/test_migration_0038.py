"""
Migration 0038: a ban names a user or an API token, never both.

Each test goes back to the schema right after 0037 (0038's downgrade), seeds bans and
runs 0038's upgrade or downgrade. The test rollback restores the schema.
"""

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from app.models.models import OrganizationBan, User
from tests.conftest import make_api_token, make_ban, make_guest, make_org, make_user
from tests.migration_helpers import load_migration, run_downgrades_after

CONSTRAINT = "ck_organization_bans_one_actor"


def _run(session: Session, step: str) -> None:
    with Operations.context(MigrationContext.configure(session.connection())):
        getattr(load_migration("0038"), step)()


def _checks(session: Session) -> set[str]:
    return {c["name"] for c in sa_inspect(session.connection()).get_check_constraints("organization_bans") if c["name"]}


def _seed_ban(session: Session, admin: User, *, with_token: bool) -> OrganizationBan:
    org = make_org(session, name="Club", slug="club")
    ban = make_ban(session, org=org, guest=make_guest(session, org=org, mazmo_user_id=1), banned_by=admin)
    if with_token:
        token = make_api_token(session, org=org, created_by=admin, permissions=("bans:edit",))[0]
        session.connection().execute(
            text("UPDATE organization_bans SET banned_by_token_id = :t WHERE id = :id"), {"t": token.id, "id": ban.id}
        )
    return ban


def test_upgrade_clears_the_token_of_a_ban_with_both_actors_and_adds_the_check(session: Session):
    """
    Verify that the upgrade clears banned_by_token_id where banned_by_id is set, then adds the CHECK.

    WHY: a rollback window can leave rows with both actors; the upgrade must not fail on them (spec 17).
    """
    # Arrange
    run_downgrades_after(session, "0037")
    admin = make_user(session, username="boss")
    ban = _seed_ban(session, admin, with_token=True)
    assert CONSTRAINT not in _checks(session)

    # Act
    _run(session, "upgrade")

    # Assert
    row = session.connection().execute(
        text("SELECT banned_by_id, banned_by_token_id FROM organization_bans WHERE id = :id"), {"id": ban.id}
    )
    assert row.one() == (admin.id, None)
    assert CONSTRAINT in _checks(session)


def test_check_rejects_a_ban_with_a_user_and_a_token(session: Session):
    """
    Verify that, after the upgrade, a ban with both actors fails with the CHECK.

    WHY: ActorRef keeps the code from writing both; the CHECK keeps the data from having both.
    """
    admin = make_user(session, username="boss")
    ban = _seed_ban(session, admin, with_token=False)
    org_id = ban.org_id
    token = make_api_token(session, org=ban.org, created_by=admin, permissions=("bans:edit",))[0]

    with pytest.raises(IntegrityError) as exc, session.begin_nested():
        session.connection().execute(
            text("UPDATE organization_bans SET banned_by_token_id = :t WHERE org_id = :o"), {"t": token.id, "o": org_id}
        )

    assert exc.value.orig.diag.constraint_name == CONSTRAINT  # type: ignore[union-attr]


def test_downgrade_drops_the_check(session: Session):
    """
    Verify that the downgrade removes the CHECK and keeps a token's ban.

    WHY: the rollback of PR B runs this downgrade before starting the previous image.
    """
    # Arrange
    admin = make_user(session, username="boss")
    org = make_org(session, name="Club", slug="club")
    token = make_api_token(session, org=org, created_by=admin, permissions=("bans:edit",))[0]
    guest = make_guest(session, org=org, mazmo_user_id=1)
    session.add(OrganizationBan(org_id=org.id, guest_id=guest.id, banned_by_token_id=token.id, reason="spam"))
    session.flush()

    # Act
    _run(session, "downgrade")

    # Assert
    assert CONSTRAINT not in _checks(session)
    rows = session.connection().execute(text("SELECT banned_by_token_id FROM organization_bans"))
    assert rows.scalars().all() == [token.id]
