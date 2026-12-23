"""
Migration 0036: not_before, IP filter, *_token_id columns and api_token_rate_windows.

Each test goes back to the schema right after 0035 (0036's downgrade), seeds a token
shaped like the production site token, and runs 0036's upgrade or downgrade.
The test rollback restores the schema.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text
from sqlmodel import Session

from app.models.models import Organization, User
from app.services.api_tokens import generate_secret, hash_secret
from tests.conftest import make_guest, make_meetup, make_rsvp
from tests.migration_helpers import load_migration, run_downgrades_after

TOKEN_COLUMNS = {
    "meetup_rsvps": {"checked_in_by_token_id", "paid_by_token_id"},
    "organization_bans": {"banned_by_token_id"},
    "registration_requests": {"decided_by_token_id", "contacted_by_token_id"},
    "guest_displayname_history": {"actor_token_id"},
}


def _run(session: Session, step: str) -> None:
    with Operations.context(MigrationContext.configure(session.connection())):
        getattr(load_migration("0036"), step)()


def _to_0035(session: Session) -> None:
    run_downgrades_after(session, "0036")
    _run(session, "downgrade")


def _rows(session: Session, sql: str, **params: Any) -> list[Any]:
    return list(session.connection().execute(text(sql), params).all())


def _seed_site_token(
    session: Session, org: Organization, user: User, *, status: str = "active", secret_hash: str | None = None
) -> uuid.UUID:
    """A token with the columns of 0035 only, like the site token in production."""
    token_id = uuid.uuid4()
    session.connection().execute(
        text(
            "INSERT INTO api_tokens (id, org_id, name, permissions, status, secret_hash, created_by_id, created_at) "
            "VALUES (:id, :org_id, 'Sitio', ARRAY['registrations:create'], :status, :hash, :user_id, now())"
        ),
        {
            "id": token_id,
            "org_id": org.id,
            "status": status,
            "hash": secret_hash or uuid.uuid4().hex * 2,
            "user_id": user.id,
        },
    )
    return token_id


def _columns(session: Session, table: str) -> set[str]:
    return {column["name"] for column in sa_inspect(session.connection()).get_columns(table)}


def test_upgrade_keeps_the_site_token_unrestricted(session: Session, org: Organization, admin_user: User):
    """
    Verify that a token of the old shape gets no window and empty IP lists, and its permissions stay.

    WHY: The production site token must keep working with no change to the Worker, the row or the secret.
    """
    _to_0035(session)
    token_id = _seed_site_token(session, org, admin_user)

    _run(session, "upgrade")

    assert _rows(
        session, "SELECT permissions, not_before, ip_in, ip_not_in FROM api_tokens WHERE id = :id", id=token_id
    ) == [(["registrations:create"], None, [], [])]
    for table, columns in TOKEN_COLUMNS.items():
        assert columns <= _columns(session, table)
    assert "api_token_rate_windows" in sa_inspect(session.connection()).get_table_names()


def test_upgrade_adds_composite_token_foreign_keys(session: Session):
    """WHY: A *_token_id must never name another org's token (spec 5.3)."""
    _to_0035(session)
    _run(session, "upgrade")

    inspector = sa_inspect(session.connection())
    fks = {fk["name"]: fk for fk in inspector.get_foreign_keys("meetup_rsvps")}
    assert fks["fk_meetup_rsvps_checkin_token_org"]["constrained_columns"] == ["checked_in_by_token_id", "org_id"]
    assert fks["fk_meetup_rsvps_checkin_token_org"]["referred_columns"] == ["id", "org_id"]
    history = {fk["name"]: fk for fk in inspector.get_foreign_keys("guest_displayname_history")}
    assert history["fk_guest_displayname_history_actor_token"]["constrained_columns"] == ["actor_token_id"]


def test_downgrade_with_only_site_tokens_restores_0035(session: Session, org: Organization, admin_user: User):
    """WHY: Rollback of PR A has to work while the only tokens are the ones the old code understands."""
    _seed_site_token(session, org, admin_user)

    run_downgrades_after(session, "0036")
    _run(session, "downgrade")

    assert {"not_before", "ip_in", "ip_not_in"}.isdisjoint(_columns(session, "api_tokens"))
    for table, columns in TOKEN_COLUMNS.items():
        assert columns.isdisjoint(_columns(session, table))
    assert "api_token_rate_windows" not in sa_inspect(session.connection()).get_table_names()


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("UPDATE api_tokens SET permissions = ARRAY['meetups:read']", "permission other than registrations:create"),
        ("UPDATE api_tokens SET not_before = now()", "validity window or an IP filter"),
        ("UPDATE api_tokens SET ip_in = ARRAY['203.0.113.0/24']", "validity window or an IP filter"),
        ("UPDATE api_tokens SET ip_not_in = ARRAY['203.0.113.7/32']", "validity window or an IP filter"),
        ("UPDATE api_tokens SET status = 'disabled', ip_in = ARRAY['203.0.113.0/24']", "validity window"),
    ],
)
def test_downgrade_refuses_tokens_the_old_code_cannot_handle(
    session: Session, org: Organization, admin_user: User, change: str, message: str
):
    """
    Verify that the downgrade stops with a message while a live token uses something new.

    WHY: The old code answers 500 listing a new key, and would use a filtered token unrestricted.
    """
    _seed_site_token(session, org, admin_user)
    session.connection().execute(text(change))

    with pytest.raises(RuntimeError, match=message):
        _run(session, "downgrade")


def test_downgrade_ignores_deleted_tokens(session: Session, org: Organization, admin_user: User):
    """WHY: A deleted token is never listed nor used, so it blocks nothing."""
    _seed_site_token(session, org, admin_user)
    session.connection().execute(text("UPDATE api_tokens SET status = 'deleted', permissions = ARRAY['meetups:read']"))

    run_downgrades_after(session, "0036")
    _run(session, "downgrade")

    assert "not_before" not in _columns(session, "api_tokens")


def test_downgrade_refuses_rows_written_by_a_token(session: Session, org: Organization, admin_user: User):
    """WHY: Dropping a *_token_id column would lose who checked a guest in; it needs an explicit decision."""
    token_id = _seed_site_token(session, org, admin_user)
    session.connection().execute(text("UPDATE api_tokens SET status = 'deleted'"))
    rsvp = make_rsvp(session, meetup=make_meetup(session, org=org), guest=make_guest(session, org=org))
    session.connection().execute(
        text("UPDATE meetup_rsvps SET checked_in_by_token_id = :t WHERE meetup_id = :m"),
        {"t": token_id, "m": rsvp.meetup_id},
    )

    with pytest.raises(RuntimeError, match=r"meetup_rsvps\.checked_in_by_token_id"):
        _run(session, "downgrade")


def test_migrated_schema_matches_the_models_for_this_change(session: Session):
    """
    Verify that compare_metadata on the migrated schema shows nothing about the objects of 0036.

    WHY: The test database comes from create_all; a drift here means production differs from the tests.
    """
    from alembic.autogenerate import compare_metadata
    from sqlmodel import SQLModel

    _to_0035(session)
    _run(session, "upgrade")

    names = {"not_before", "ip_in", "ip_not_in", "api_token_rate_windows"}
    names |= {column for columns in TOKEN_COLUMNS.values() for column in columns}
    names |= {fk for _, _, fk in load_migration("0036").TOKEN_ACTOR_COLUMNS}
    diff = compare_metadata(MigrationContext.configure(session.connection()), SQLModel.metadata)
    assert [op for op in diff if any(name in repr(op) for name in names)] == []


def test_site_token_seeded_before_0036_still_works_after_it(
    client: TestClient, session: Session, org: Organization, admin_user: User, org_admin_headers: dict
):
    """
    Verify that a site token written in the 0035 shape verifies, creates requests and lists after the upgrade.

    WHY: The production site token (club-vanta.com /anotate) must keep working with no change at all.
    """
    _to_0035(session)
    secret = generate_secret()
    token_id = _seed_site_token(session, org, admin_user, secret_hash=hash_secret(secret))
    _run(session, "upgrade")
    meetup = make_meetup(
        session,
        org=org,
        name="Proximo",
        mazmo_meetup_url="https://mazmo.net/c/p-1",
        date=datetime.now(UTC) + timedelta(days=3),
    )
    headers = {"Authorization": f"Bearer {secret}"}
    body = {
        "meetup_id": str(meetup.id),
        "alias": "Lu",
        "phone": "011 15 4444-5555",
        "telegram_username": "lu_tg_1",
        "accepted_rules": True,
        "confirmed_adult": True,
    }

    assert client.get("/api-tokens/verify", headers=headers).status_code == status.HTTP_200_OK
    assert (
        client.post("/integrations/registrations", json=body, headers=headers).status_code == status.HTTP_202_ACCEPTED
    )
    listed = client.get(f"/organizations/{org.id}/api-tokens", headers=org_admin_headers).json()
    (row,) = [entry for entry in listed if entry["id"] == str(token_id)]
    assert row["permissions"] == ["registrations:create"]
    assert row["not_before"] is None
    assert row["ip_filter"] == {"in": [], "not_in": []}
