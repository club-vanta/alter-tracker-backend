"""
Creating registration requests: POST /integrations/registrations (API token only).

Every valid request answers 202 with no body, whatever happens to it, so the
public form reveals nothing. A request is only for the org's next open
alter; anything else is 409 registration_closed. Finalizing a meetup expires
its pending requests.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlmodel import Session, select

from app.models.models import (
    EventLog,
    EventType,
    Meetup,
    Organization,
    OrgApiToken,
    RegistrationRequest,
    RsvpSource,
    User,
)
from tests.conftest import (
    make_api_token,
    make_ban,
    make_guest,
    make_meetup,
    make_org,
    make_registration_request,
    make_rsvp,
)

PHONE = "+5491144445555"
URL = "/integrations/registrations"


@pytest.fixture
def token_and_secret(session: Session, org: Organization, admin_user: User) -> tuple[OrgApiToken, str]:
    return make_api_token(session, org=org, created_by=admin_user, name="Sitio")


@pytest.fixture
def token_headers(token_and_secret: tuple[OrgApiToken, str]) -> dict:
    return {"Authorization": f"Bearer {token_and_secret[1]}"}


@pytest.fixture
def next_alter(session: Session, org: Organization) -> Meetup:
    return make_meetup(
        session, org=org, name="Proximo", mazmo_meetup_url="https://mazmo.net/c/proximo-1", date=_in(days=3)
    )


def _in(**delta) -> datetime:
    return datetime.now(UTC) + timedelta(**delta)


def _body(meetup_id: uuid.UUID, **overrides) -> dict:
    return {
        "meetup_id": str(meetup_id),
        "alias": "  Lu  ",
        "phone": "011 15 4444-5555",
        "telegram_username": "@Lu_Tg",
        "referred_by": "Caro",
        "accepted_rules": True,
        "confirmed_adult": True,
        **overrides,
    }


def _requests(session: Session) -> list[RegistrationRequest]:
    session.expire_all()
    return list(session.exec(select(RegistrationRequest)).all())


def test_create_returns_202_without_body(client: TestClient, token_headers: dict, next_alter: Meetup):
    """WHY: The answer to a valid request is always the same, empty 202."""
    resp = client.post(URL, json=_body(next_alter.id), headers=token_headers)

    assert resp.status_code == status.HTTP_202_ACCEPTED
    assert resp.content == b""


def test_create_stores_normalized_request(
    client: TestClient,
    token_headers: dict,
    token_and_secret: tuple[OrgApiToken, str],
    session: Session,
    org: Organization,
    next_alter: Meetup,
):
    """WHY: Staff see the request with a phone that matches guests stored in E.164."""
    client.post(URL, json=_body(next_alter.id), headers=token_headers)

    [request] = _requests(session)
    assert request.phone == PHONE
    assert request.alias == "Lu"
    assert request.telegram_username == "lu_tg"
    assert request.referred_by == "Caro"
    assert request.status == "pending"
    assert request.org_id == org.id
    assert request.meetup_id == next_alter.id
    assert request.created_via_token_id == token_and_secret[0].id
    assert request.accepted_rules_at == request.created_at
    assert request.confirmed_adult_at == request.created_at


def test_create_duplicate_phone_other_format_keeps_one_row(
    client: TestClient, token_headers: dict, session: Session, next_alter: Meetup
):
    """WHY: A double submit or the same number written another way is one request, with the same answer."""
    first = client.post(URL, json=_body(next_alter.id), headers=token_headers)
    second = client.post(URL, json=_body(next_alter.id, phone="+54 9 11 4444-5555"), headers=token_headers)

    assert first.status_code == second.status_code == status.HTTP_202_ACCEPTED
    assert len(_requests(session)) == 1
    events = session.exec(select(EventLog).where(EventLog.event_type == EventType.REGISTRATION_REQUESTED)).all()
    assert len(events) == 1


def test_create_for_banned_number_is_stored_and_answers_202(
    client: TestClient,
    token_headers: dict,
    session: Session,
    org: Organization,
    next_alter: Meetup,
    admin_user: User,
):
    """WHY: The form must not reveal a ban; staff see it as a signal instead."""
    guest = make_guest(session, org=org, mazmo_user_id=None, mazmo_handle=None, phone=PHONE)
    make_ban(session, org=org, guest=guest, banned_by=admin_user)

    resp = client.post(URL, json=_body(next_alter.id), headers=token_headers)

    assert resp.status_code == status.HTTP_202_ACCEPTED
    assert len(_requests(session)) == 1


def test_create_for_already_rsvped_number_is_stored_and_answers_202(
    client: TestClient, token_headers: dict, session: Session, org: Organization, next_alter: Meetup
):
    """WHY: The form must not reveal who is already going."""
    guest = make_guest(session, org=org, mazmo_user_id=None, mazmo_handle=None, phone=PHONE)
    make_rsvp(session, meetup=next_alter, guest=guest, source=RsvpSource.WEB)

    resp = client.post(URL, json=_body(next_alter.id), headers=token_headers)

    assert resp.status_code == status.HTTP_202_ACCEPTED
    assert len(_requests(session)) == 1


@pytest.mark.parametrize("case", ["later", "finalized", "started", "missing", "other_org"])
def test_create_closed_returns_409(
    client: TestClient, token_headers: dict, session: Session, next_alter: Meetup, org: Organization, case: str
):
    """WHY: Only the next open alter takes requests; anything else is closed, with no detail about why."""
    if case == "later":
        target = make_meetup(session, org=org, mazmo_meetup_url="https://mazmo.net/c/later-2", date=_in(days=10)).id
    elif case == "finalized":
        target = make_meetup(
            session, org=org, mazmo_meetup_url="https://mazmo.net/c/done-3", date=_in(days=1), is_finalized=True
        ).id
    elif case == "started":
        target = make_meetup(session, org=org, mazmo_meetup_url="https://mazmo.net/c/now-4", date=_in(hours=-1)).id
    elif case == "missing":
        target = uuid.uuid4()
    else:
        other = make_org(session, name="Other Org", slug="other-org-reg")
        target = make_meetup(session, org=other, mazmo_meetup_url="https://mazmo.net/c/other-5", date=_in(days=2)).id

    resp = client.post(URL, json=_body(target), headers=token_headers)

    assert resp.status_code == status.HTTP_409_CONFLICT
    assert resp.json() == {"detail": "registration_closed"}
    assert _requests(session) == []


def test_create_invalid_phone_returns_422(
    client: TestClient, token_headers: dict, session: Session, next_alter: Meetup
):
    """WHY: The site sends the person back to fix the number."""
    resp = client.post(URL, json=_body(next_alter.id, phone="15 4444-5555"), headers=token_headers)

    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert resp.json() == {"detail": "invalid_phone"}
    assert _requests(session) == []


@pytest.mark.parametrize("telegram", ["juan", "juan perez", "juan-perez", "@", "t.me/"])
def test_create_invalid_telegram_returns_422(
    client: TestClient, token_headers: dict, session: Session, next_alter: Meetup, telegram: str
):
    """WHY: The site sends the person back to fix the handle; one that breaks Telegram's rules reaches nobody."""
    resp = client.post(URL, json=_body(next_alter.id, telegram_username=telegram), headers=token_headers)

    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert resp.json() == {"detail": "invalid_telegram"}
    assert _requests(session) == []


def test_create_without_telegram_returns_422(
    client: TestClient, token_headers: dict, session: Session, next_alter: Meetup
):
    """WHY: The Telegram handle is required, like the phone."""
    body = _body(next_alter.id)
    del body["telegram_username"]

    resp = client.post(URL, json=body, headers=token_headers)

    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert _requests(session) == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"accepted_rules": False},
        {"confirmed_adult": False},
        {"alias": "a" * 65},
        {"alias": "   "},
        {"referred_by": "r" * 201},
    ],
)
def test_create_rejects_missing_consent(
    client: TestClient, token_headers: dict, session: Session, next_alter: Meetup, overrides: dict
):
    """WHY: No request without accepting the rules and confirming age, and with sane field sizes."""
    resp = client.post(URL, json=_body(next_alter.id, **overrides), headers=token_headers)

    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert _requests(session) == []


def test_create_auth(
    client: TestClient,
    session: Session,
    org: Organization,
    admin_user: User,
    org_staff_headers: dict,
    next_alter: Meetup,
):
    """WHY: Only a token with registrations:create creates requests; a user JWT is not a token."""
    _, no_perm = make_api_token(session, org=org, created_by=admin_user, permissions=())

    anonymous = client.post(URL, json=_body(next_alter.id))
    without_permission = client.post(URL, json=_body(next_alter.id), headers={"Authorization": f"Bearer {no_perm}"})
    with_jwt = client.post(URL, json=_body(next_alter.id), headers=org_staff_headers)

    assert anonymous.status_code == status.HTTP_401_UNAUTHORIZED
    assert without_permission.status_code == status.HTTP_403_FORBIDDEN
    assert with_jwt.status_code == status.HTTP_401_UNAUTHORIZED


def test_create_writes_event_with_token_as_actor(
    client: TestClient,
    token_headers: dict,
    token_and_secret: tuple[OrgApiToken, str],
    session: Session,
    org: Organization,
    next_alter: Meetup,
):
    """WHY: The audit trail shows the site's token created the request, never with the phone."""
    client.post(URL, json=_body(next_alter.id), headers=token_headers)

    [event_row] = session.exec(select(EventLog).where(EventLog.event_type == EventType.REGISTRATION_REQUESTED)).all()
    assert event_row.actor_token_id == token_and_secret[0].id
    assert event_row.actor_id is None
    assert event_row.meetup_id == next_alter.id
    assert event_row.org_id == org.id
    assert event_row.reason is not None
    assert PHONE not in event_row.reason
    assert "44445555" not in event_row.reason


def _capture_sql(session: Session) -> list[str]:
    statements: list[str] = []

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(session.connection(), "before_cursor_execute", before_cursor_execute)
    return statements


def test_create_reads_meetup_for_share(client: TestClient, token_headers: dict, session: Session, next_alter: Meetup):
    """WHY: Finalize waits for an in-flight request, so no pending request lands on a finalized meetup."""
    statements = _capture_sql(session)

    client.post(URL, json=_body(next_alter.id), headers=token_headers)

    assert any("FROM meetups" in sql and "FOR SHARE" in sql for sql in statements)


def test_finalize_locks_meetup_for_update(
    client: TestClient, admin_headers: dict, session: Session, org: Organization, next_alter: Meetup
):
    """WHY: The other half of the lock: finalize blocks new requests until it commits."""
    statements = _capture_sql(session)

    client.patch(f"/organizations/{org.id}/meetups/{next_alter.id}/finalize", headers=admin_headers)

    assert any("FROM meetups" in sql and "FOR UPDATE" in sql for sql in statements)


def test_finalize_expires_pending_requests(
    client: TestClient,
    admin_headers: dict,
    session: Session,
    org: Organization,
    next_alter: Meetup,
    token_and_secret: tuple[OrgApiToken, str],
):
    """WHY: After the night, a pending request can no longer be approved; it expires."""
    token = token_and_secret[0]
    pending = make_registration_request(session, meetup=next_alter, token=token, phone=PHONE)
    approved = make_registration_request(
        session, meetup=next_alter, token=token, phone="+5491155556666", status="approved"
    )

    resp = client.patch(f"/organizations/{org.id}/meetups/{next_alter.id}/finalize", headers=admin_headers)

    assert resp.status_code == status.HTTP_200_OK
    session.expire_all()
    assert pending.status == "expired"
    assert pending.decided_at is not None
    assert approved.status == "approved"
    assert approved.decided_at is None


def test_unfinalize_does_not_revive_expired_requests(
    client: TestClient,
    admin_headers: dict,
    session: Session,
    org: Organization,
    next_alter: Meetup,
    token_and_secret: tuple[OrgApiToken, str],
):
    """WHY: Nobody wrote to that person; reopening the meetup must not resurface a stale request."""
    pending = make_registration_request(session, meetup=next_alter, token=token_and_secret[0], phone=PHONE)
    base = f"/organizations/{org.id}/meetups/{next_alter.id}"

    client.patch(f"{base}/finalize", headers=admin_headers)
    resp = client.patch(f"{base}/unfinalize", headers=admin_headers)

    assert resp.status_code == status.HTTP_200_OK
    session.expire_all()
    assert pending.status == "expired"


def test_create_blank_referred_by_is_stored_as_none(
    client: TestClient, token_headers: dict, session: Session, next_alter: Meetup
):
    """WHY: An empty "who invited you" box means nobody, not a referrer called "   "."""
    client.post(URL, json=_body(next_alter.id, referred_by="   "), headers=token_headers)

    [request] = _requests(session)
    assert request.referred_by is None
