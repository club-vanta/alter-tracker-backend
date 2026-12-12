"""
Telegram handle of a guest: PATCH /organizations/{org_id}/guests/{guest_id} with telegram_username.

The backend normalizes it like a registration's, does not keep it unique,
and audits a real change with GUEST_TELEGRAM_CHANGED and the previous handle.
"""

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, select

from app.models.models import EventLog, EventType, Guest, Organization, User
from app.services.org_lock import org_lock_key
from tests.conftest import make_guest, test_engine

PHONE = "+5491144445555"


def _url(org: Organization, guest: Guest) -> str:
    return f"/organizations/{org.id}/guests/{guest.id}"


def _manual(session: Session, org: Organization, telegram: str | None = None, name: str = "Manual") -> Guest:
    return make_guest(
        session, org=org, mazmo_user_id=None, mazmo_handle=None, displayname=name, telegram_username=telegram
    )


def _telegram_events(session: Session, guest: Guest) -> list[EventLog]:
    return list(
        session.exec(
            select(EventLog)
            .where(EventLog.guest_id == guest.id)
            .where(EventLog.event_type == EventType.GUEST_TELEGRAM_CHANGED)
        ).all()
    )


def test_patch_telegram_normalizes_and_logs_the_change(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization, staff_user: User
):
    """WHY: "@Juan" and "t.me/juan" are one handle, and the audit log keeps the previous one."""
    guest = _manual(session, org, telegram="viejo_tg")

    resp = client.patch(
        _url(org, guest), json={"telegram_username": "https://t.me/@Nuevo_TG"}, headers=org_admin_headers
    )

    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["telegram_username"] == "nuevo_tg"
    [changed] = _telegram_events(session, guest)
    assert changed.reason == "Telegram changed from @viejo_tg to @nuevo_tg"
    assert changed.actor_id == staff_user.id
    assert changed.org_id == org.id


def test_patch_telegram_null_clears_it(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization
):
    """WHY: An admin can remove a wrong handle."""
    guest = _manual(session, org, telegram="viejo_tg")

    resp = client.patch(_url(org, guest), json={"telegram_username": None}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["telegram_username"] is None
    [changed] = _telegram_events(session, guest)
    assert changed.reason == "Telegram cleared (was @viejo_tg)"


def test_patch_telegram_same_handle_other_format_logs_nothing(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization
):
    """WHY: Only a real change is audited."""
    guest = _manual(session, org, telegram="juan_tg")

    resp = client.patch(_url(org, guest), json={"telegram_username": "@Juan_TG"}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_200_OK
    assert _telegram_events(session, guest) == []


@pytest.mark.parametrize("telegram", ["juan", "juan perez", "juan-perez", "", "@"])
def test_patch_telegram_invalid_returns_422_invalid_telegram(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization, telegram: str
):
    """WHY: Velvet shows a specific message for a handle that breaks Telegram's rules."""
    guest = _manual(session, org, telegram="juan_tg")

    resp = client.patch(_url(org, guest), json={"telegram_username": telegram}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert resp.json() == {"detail": "invalid_telegram"}
    session.refresh(guest)
    assert guest.telegram_username == "juan_tg"


def test_two_guests_can_share_a_telegram(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization
):
    """WHY: The phone is the only identity key; a shared handle is a signal for the admin, not an error."""
    _manual(session, org, telegram="juan_tg", name="Uno")
    other = _manual(session, org, name="Dos")

    resp = client.patch(_url(org, other), json={"telegram_username": "juan_tg"}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_200_OK


def test_patch_telegram_waits_for_org_lock_and_keeps_other_edits(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization
):
    """
    Verify a Telegram change waits for the org lock, and a displayname edit does not.

    WHY: An approval writes the handle under the same lock; without it the
    edit could overwrite it and log a stale "changed from".
    """
    guest = _manual(session, org)
    conn = test_engine.connect()
    try:
        conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": org_lock_key(org.id)})
        session.execute(text("SET LOCAL lock_timeout = '200ms'"))

        with pytest.raises(OperationalError), session.begin_nested():
            client.patch(_url(org, guest), json={"telegram_username": "juan_tg"}, headers=org_admin_headers)

        resp = client.patch(_url(org, guest), json={"displayname": "X"}, headers=org_admin_headers)
        assert resp.status_code == status.HTTP_200_OK
    finally:
        conn.rollback()
        conn.close()


def test_patch_telegram_with_other_fields_keeps_them(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization
):
    """WHY: Reloading the handle after the lock must not drop the other edits of the same request."""
    guest = _manual(session, org)

    resp = client.patch(
        _url(org, guest),
        json={"displayname": "Nuevo", "phone": "011 15 4444-5555", "telegram_username": "juan_tg"},
        headers=org_admin_headers,
    )

    assert resp.status_code == status.HTTP_200_OK
    body = resp.json()
    assert (body["displayname"], body["phone"], body["telegram_username"]) == ("Nuevo", PHONE, "juan_tg")


def _approval_in_flight(monkeypatch: pytest.MonkeyPatch, session: Session, guest: Guest, handle: str) -> None:
    """Make the org lock return after an approval wrote `handle` on the guest (the lock's reason to exist)."""
    from app.routers import guests as guests_router

    real_lock = guests_router.lock_org

    def lock_after_approval(lock_session: Session, org_id) -> None:
        real_lock(lock_session, org_id)
        lock_session.execute(
            text("UPDATE guests SET telegram_username = :h WHERE id = :id"), {"h": handle, "id": guest.id}
        )

    monkeypatch.setattr(guests_router, "lock_org", lock_after_approval)


def test_patch_telegram_compares_with_what_an_approval_left(
    client: TestClient,
    org_admin_headers: dict,
    session: Session,
    org: Organization,
    monkeypatch: pytest.MonkeyPatch,
):
    """WHY: The previous handle in the audit log must be the one the edit replaced, not a stale read."""
    guest = _manual(session, org, telegram="viejo_tg")
    _approval_in_flight(monkeypatch, session, guest, "aprobado_tg")

    resp = client.patch(_url(org, guest), json={"telegram_username": "nuevo_tg"}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_200_OK
    [changed] = _telegram_events(session, guest)
    assert changed.reason == "Telegram changed from @aprobado_tg to @nuevo_tg"


def test_patch_telegram_logs_nothing_when_an_approval_already_set_it(
    client: TestClient,
    org_admin_headers: dict,
    session: Session,
    org: Organization,
    monkeypatch: pytest.MonkeyPatch,
):
    """WHY: After the lock the edit is no change at all, so it must not log one."""
    guest = _manual(session, org, telegram="viejo_tg")
    _approval_in_flight(monkeypatch, session, guest, "nuevo_tg")

    resp = client.patch(_url(org, guest), json={"telegram_username": "nuevo_tg"}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_200_OK
    assert _telegram_events(session, guest) == []


def test_patch_invalid_telegram_with_a_phone_answers_422_before_the_lock(
    client: TestClient,
    org_admin_headers: dict,
    session: Session,
    org: Organization,
    monkeypatch: pytest.MonkeyPatch,
):
    """WHY: A request that is going to fail must not hold the org lock or query phone owners."""
    from app.routers import guests as guests_router

    def no_lock(*_args: object) -> None:
        raise AssertionError("took the org lock")

    monkeypatch.setattr(guests_router, "lock_org", no_lock)
    guest = _manual(session, org)

    resp = client.patch(_url(org, guest), json={"phone": PHONE, "telegram_username": "abc"}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert resp.json() == {"detail": "invalid_telegram"}
