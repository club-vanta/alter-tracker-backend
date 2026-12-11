"""
Phone of a guest: PATCH /organizations/{org_id}/guests/{guest_id} with phone.

The backend normalizes to E.164, keeps it unique per org (uq_guests_org_phone)
and audits a real change with GUEST_PHONE_CHANGED, never with the full number.
"""

from types import SimpleNamespace

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlmodel import Session, select

from app.models.models import EventLog, EventType, Guest, Meetup, Organization, User
from app.services.org_lock import org_lock_key
from tests.conftest import make_guest, make_org, make_rsvp, test_engine

PHONE = "+5491144445555"


def _url(org: Organization, guest: Guest) -> str:
    return f"/organizations/{org.id}/guests/{guest.id}"


def _manual(session: Session, org: Organization, name: str = "Manual", phone: str | None = None) -> Guest:
    return make_guest(session, org=org, mazmo_user_id=None, mazmo_handle=None, displayname=name, phone=phone)


def _phone_events(session: Session, guest: Guest) -> list[EventLog]:
    return list(
        session.exec(
            select(EventLog)
            .where(EventLog.guest_id == guest.id)
            .where(EventLog.event_type == EventType.GUEST_PHONE_CHANGED)
        ).all()
    )


def _integrity_error(constraint: str) -> IntegrityError:
    return IntegrityError("UPDATE guests", {}, SimpleNamespace(diag=SimpleNamespace(constraint_name=constraint)))  # type: ignore[arg-type]


def test_patch_phone_normalizes_to_e164(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization
):
    """WHY: The same number written two ways must match one stored value."""
    guest = _manual(session, org)

    resp = client.patch(_url(org, guest), json={"phone": "011 15 4444-5555"}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["phone"] == PHONE


def test_patch_phone_invalid_returns_422_invalid_phone(
    client: TestClient, org_staff_headers: dict, session: Session, org: Organization
):
    """WHY: Velvet shows a specific message for a number it cannot use."""
    guest = _manual(session, org, phone=PHONE)

    resp = client.patch(_url(org, guest), json={"phone": "15 4444-5555"}, headers=org_staff_headers)

    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert resp.json() == {"detail": "invalid_phone"}
    session.refresh(guest)
    assert guest.phone == PHONE


def test_patch_phone_taken_returns_409_with_guest_id(
    client: TestClient, org_staff_headers: dict, session: Session, org: Organization
):
    """WHY: The 409 names the owner so Velvet can offer to merge the two guests."""
    other = _manual(session, org, name="Owner", phone=PHONE)
    guest = _manual(session, org)

    resp = client.patch(_url(org, guest), json={"phone": "+54 9 11 4444-5555"}, headers=org_staff_headers)

    assert resp.status_code == status.HTTP_409_CONFLICT
    assert resp.json()["detail"] == {"code": "phone_taken", "guest_id": str(other.id)}


def test_patch_phone_of_guest_in_other_org_is_allowed(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization
):
    """WHY: Guests are per org; another org's guest with that number is not a conflict."""
    other_org = make_org(session, name="Other Org", slug="other-org-phone")
    _manual(session, other_org, name="Elsewhere", phone=PHONE)
    guest = _manual(session, org)

    resp = client.patch(_url(org, guest), json={"phone": PHONE}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["phone"] == PHONE


def test_patch_phone_null_clears_it(client: TestClient, org_staff_headers: dict, session: Session, org: Organization):
    """WHY: Staff must be able to remove a wrong number."""
    guest = _manual(session, org, phone=PHONE)

    resp = client.patch(_url(org, guest), json={"phone": None}, headers=org_staff_headers)

    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["phone"] is None
    [event] = _phone_events(session, guest)
    assert event.reason == "Phone cleared"


def test_patch_without_phone_keeps_it(client: TestClient, org_admin_headers: dict, session: Session, org: Organization):
    """WHY: An omitted key is left untouched, like the other fields of the PATCH."""
    guest = _manual(session, org, phone=PHONE)

    resp = client.patch(_url(org, guest), json={"displayname": "X"}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["phone"] == PHONE
    assert resp.json()["displayname"] == "X"


def test_patch_phone_writes_event_without_full_number(
    client: TestClient, org_staff_headers: dict, session: Session, org: Organization, staff_user: User
):
    """WHY: The audit log is read by every staff member; it must not hold the full number."""
    guest = _manual(session, org)

    client.patch(_url(org, guest), json={"phone": PHONE}, headers=org_staff_headers)

    [event] = _phone_events(session, guest)
    assert event.org_id == org.id
    assert event.actor_id == staff_user.id
    assert event.reason is not None
    assert "44445555" not in event.reason
    assert "5555" in event.reason


def test_patch_same_phone_writes_no_event(
    client: TestClient, org_staff_headers: dict, session: Session, org: Organization
):
    """WHY: Only a real change is audited, even if the number comes in another format."""
    guest = _manual(session, org, phone=PHONE)

    resp = client.patch(_url(org, guest), json={"phone": "011 15 4444-5555"}, headers=org_staff_headers)

    assert resp.status_code == status.HTTP_200_OK
    assert _phone_events(session, guest) == []


def test_patch_phone_concurrent_conflict_returns_409(
    client: TestClient,
    org_staff_headers: dict,
    session: Session,
    org: Organization,
    monkeypatch: pytest.MonkeyPatch,
):
    """
    Verify a unique violation at commit becomes the same 409 phone_taken.

    WHY: A guest created with that number after the pre-check (by a path
    outside the org lock) must not turn into a 500.
    """
    guest = _manual(session, org)
    owner_id: list[str] = []

    def failing_commit():
        # The concurrent request: another guest of the org gets the number
        # right before this commit. Raw SQL, so the pending update is not flushed.
        owner = session.connection().execute(
            text(
                "INSERT INTO guests (id, org_id, displayname, phone) "
                "VALUES (gen_random_uuid(), :org_id, 'Racer', :phone) RETURNING id"
            ),
            {"org_id": org.id, "phone": PHONE},
        )
        owner_id.append(str(owner.scalar_one()))
        raise _integrity_error("uq_guests_org_phone")

    monkeypatch.setattr(session, "commit", failing_commit)
    monkeypatch.setattr(session, "rollback", lambda: None)

    resp = client.patch(_url(org, guest), json={"phone": PHONE}, headers=org_staff_headers)

    assert resp.status_code == status.HTTP_409_CONFLICT
    assert resp.json()["detail"] == {"code": "phone_taken", "guest_id": owner_id[0]}


def test_patch_phone_other_integrity_error_is_reraised(
    client: TestClient,
    org_staff_headers: dict,
    session: Session,
    org: Organization,
    monkeypatch: pytest.MonkeyPatch,
):
    """WHY: Only the phone constraint is a conflict to report; anything else is a bug."""
    guest = _manual(session, org)

    def failing_commit():
        raise _integrity_error("some_other_constraint")

    monkeypatch.setattr(session, "commit", failing_commit)
    monkeypatch.setattr(session, "rollback", lambda: None)

    with pytest.raises(IntegrityError):
        client.patch(_url(org, guest), json={"phone": PHONE}, headers=org_staff_headers)


def test_patch_phone_unique_error_without_owner_is_reraised(
    client: TestClient,
    org_staff_headers: dict,
    session: Session,
    org: Organization,
    monkeypatch: pytest.MonkeyPatch,
):
    """WHY: A phone conflict nobody holds cannot be reported as phone_taken; it is a bug to surface."""
    guest = _manual(session, org)

    def failing_commit():
        raise _integrity_error("uq_guests_org_phone")

    monkeypatch.setattr(session, "commit", failing_commit)
    monkeypatch.setattr(session, "rollback", lambda: None)

    with pytest.raises(IntegrityError):
        client.patch(_url(org, guest), json={"phone": PHONE}, headers=org_staff_headers)


def test_patch_phone_waits_for_org_lock(
    client: TestClient, org_staff_headers: dict, session: Session, org: Organization
):
    """
    Verify a phone change waits for the org lock, and other edits do not.

    WHY: An approval creates guests with a phone under the same lock; without
    it the two could race into a 500 on uq_guests_org_phone.
    """
    guest = _manual(session, org)
    conn = test_engine.connect()
    try:
        conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": org_lock_key(org.id)})
        session.execute(text("SET LOCAL lock_timeout = '200ms'"))

        with pytest.raises(OperationalError), session.begin_nested():
            client.patch(_url(org, guest), json={"phone": "011 15 4444-5555"}, headers=org_staff_headers)

        resp = client.patch(_url(org, guest), json={"displayname": "X"}, headers=org_staff_headers)
        assert resp.status_code == status.HTTP_200_OK
    finally:
        conn.rollback()
        conn.close()


def test_guest_responses_include_phone(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization, meetup: Meetup
):
    """WHY: Staff need the number to write to the guest on WhatsApp."""
    guest = _manual(session, org, phone=PHONE)
    make_rsvp(session, meetup=meetup, guest=guest)

    single = client.get(_url(org, guest), headers=org_admin_headers)
    listed = client.get(f"/organizations/{org.id}/meetups/{meetup.id}/guests", headers=org_admin_headers)

    assert single.json()["phone"] == PHONE
    assert listed.json()["guests"][0]["guest"]["phone"] == PHONE
