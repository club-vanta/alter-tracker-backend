"""
Staff side of registration requests:
/organizations/{org_id}/meetups/{meetup_id}/registration-requests (list, approve, reject).

Approving runs under the org lock: it finds the guest by phone or creates
one, and gives them a WEB RSVP. A request is only reachable under its own
org and meetup.
"""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, select

from app.models.models import (
    EventLog,
    EventType,
    Guest,
    GuestDisplaynameHistory,
    GuestDisplaynameSource,
    Meetup,
    MeetupRsvp,
    Organization,
    OrgApiToken,
    OrgRole,
    RegistrationRequest,
    RegistrationStatus,
    RsvpSource,
    User,
)
from app.services.actors import ActorRef
from app.services.org_lock import org_lock_key
from app.services.registrations import AlreadyDecidedError, _decide  # pyright: ignore[reportPrivateUsage]
from tests.conftest import (
    get_auth_headers,
    make_api_token,
    make_ban,
    make_guest,
    make_meetup,
    make_org,
    make_org_member,
    make_registration_request,
    make_rsvp,
    make_user,
    test_engine,
)

PHONE = "+5491144445555"
T = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
def token(session: Session, org: Organization, admin_user: User) -> OrgApiToken:
    return make_api_token(session, org=org, created_by=admin_user)[0]


@pytest.fixture
def open_meetup(session: Session, org: Organization) -> Meetup:
    return make_meetup(
        session, org=org, name="Abierto", mazmo_meetup_url="https://mazmo.net/c/abierto-1", date=_in(days=3)
    )


def _in(**delta) -> datetime:
    return datetime.now(UTC) + timedelta(**delta)


def _base(org_id, meetup_id) -> str:
    return f"/organizations/{org_id}/meetups/{meetup_id}/registration-requests"


def _approve(client: TestClient, headers: dict, request: RegistrationRequest, *, org_id=None, meetup_id=None):
    return client.post(
        f"{_base(org_id or request.org_id, meetup_id or request.meetup_id)}/{request.id}/approve", headers=headers
    )


def _reject(client: TestClient, headers: dict, request: RegistrationRequest):
    return client.post(f"{_base(request.org_id, request.meetup_id)}/{request.id}/reject", headers=headers)


def _guests_with_phone(session: Session, org: Organization) -> list[Guest]:
    session.expire_all()
    return list(session.exec(select(Guest).where(Guest.org_id == org.id, Guest.phone == PHONE)).all())


def _manual(
    session: Session,
    org: Organization,
    phone: str | None = PHONE,
    *,
    displayname: str = "Conocido",
    telegram_username: str | None = None,
) -> Guest:
    return make_guest(
        session,
        org=org,
        mazmo_user_id=None,
        mazmo_handle=None,
        displayname=displayname,
        phone=phone,
        telegram_username=telegram_username,
    )


# -- List --


def test_list_returns_signals_for_new_number(
    client: TestClient, org_admin_headers: dict, session: Session, open_meetup: Meetup, token: OrgApiToken
):
    """WHY: A number nobody knows comes with empty signals."""
    request = make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE, alias="Lu")

    resp = client.get(_base(open_meetup.org_id, open_meetup.id), headers=org_admin_headers)

    assert resp.status_code == status.HTTP_200_OK
    [item] = resp.json()
    assert item["id"] == str(request.id)
    assert item["alias"] == "Lu"
    assert item["phone"] == PHONE
    assert item["status"] == "pending"
    assert item["signals"] == {
        "guest_id": None,
        "guest_banned": False,
        "already_rsvped": False,
        "previous_requests": 0,
        "previous_rejected": 0,
        "guest_telegram_username": None,
        "telegram_owner": None,
    }


def test_list_signals_known_banned_rsvped_number(
    client: TestClient,
    org_staff_headers: dict,
    session: Session,
    org: Organization,
    open_meetup: Meetup,
    token: OrgApiToken,
    admin_user: User,
):
    """WHY: Staff must see that the number is a known, banned guest already on the list."""
    guest = _manual(session, org)
    make_ban(session, org=org, guest=guest, banned_by=admin_user)
    rsvp = make_rsvp(session, meetup=open_meetup, guest=guest)
    make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE)
    url = _base(org.id, open_meetup.id)

    signals = client.get(url, headers=org_staff_headers).json()[0]["signals"]

    assert signals["guest_id"] == str(guest.id)
    assert signals["guest_banned"] is True
    assert signals["already_rsvped"] is True

    rsvp.cancelled_rsvp = True
    session.add(rsvp)
    session.flush()
    assert client.get(url, headers=org_staff_headers).json()[0]["signals"]["already_rsvped"] is False


def test_list_counts_previous_requests(
    client: TestClient,
    org_staff_headers: dict,
    session: Session,
    org: Organization,
    open_meetup: Meetup,
    token: OrgApiToken,
):
    """WHY: A number that asked before, and was rejected, is worth a second look."""
    for i, req_status in enumerate(("rejected", "expired")):
        past = make_meetup(
            session, org=org, mazmo_meetup_url=f"https://mazmo.net/c/past-{i}", date=T + timedelta(days=i)
        )
        make_registration_request(session, meetup=past, token=token, phone=PHONE, status=req_status, created_at=T)
    make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE)

    signals = client.get(_base(org.id, open_meetup.id), headers=org_staff_headers).json()[0]["signals"]

    assert signals["previous_requests"] == 2
    assert signals["previous_rejected"] == 1


def test_list_filters_by_status_and_orders_newest_first(
    client: TestClient, org_staff_headers: dict, session: Session, open_meetup: Meetup, token: OrgApiToken
):
    """WHY: The tab shows pending ones; the history shows all, newest first."""
    old = make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE, created_at=T)
    rejected = make_registration_request(
        session,
        meetup=open_meetup,
        token=token,
        phone="+5491155556666",
        status="rejected",
        created_at=T + timedelta(hours=1),
    )
    new = make_registration_request(
        session, meetup=open_meetup, token=token, phone="+5491166667777", created_at=T + timedelta(hours=2)
    )
    url = _base(open_meetup.org_id, open_meetup.id)

    every = client.get(url, headers=org_staff_headers).json()
    pending = client.get(f"{url}?status=pending", headers=org_staff_headers).json()

    assert [r["id"] for r in every] == [str(new.id), str(rejected.id), str(old.id)]
    assert [r["id"] for r in pending] == [str(new.id), str(old.id)]


def test_list_query_count_does_not_grow_with_requests(
    client: TestClient,
    org_staff_headers: dict,
    session: Session,
    org: Organization,
    open_meetup: Meetup,
    token: OrgApiToken,
):
    """WHY: Velvet polls the tab; signals per request made the list cost several queries per row."""
    url = _base(org.id, open_meetup.id)

    def count_selects() -> int:
        statements: list[str] = []

        def record(conn, cursor, statement, *args) -> None:
            if statement.lstrip().upper().startswith("SELECT"):
                statements.append(statement)

        conn = session.connection()
        event.listen(conn, "before_cursor_execute", record)
        try:
            assert client.get(url, headers=org_staff_headers).status_code == status.HTTP_200_OK
        finally:
            event.remove(conn, "before_cursor_execute", record)
        return len(statements)

    make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE)
    with_one = count_selects()
    for i in range(5):
        guest = _manual(session, org, phone=f"+54911555500{i:02d}", telegram_username=f"guest_{i}")
        make_rsvp(session, meetup=open_meetup, guest=guest)
        # Each request names another guest's handle, so every row has a telegram_owner to find.
        owner = _manual(session, org, phone=None, telegram_username=f"owner_{i}")
        assert owner.telegram_username is not None
        make_registration_request(
            session, meetup=open_meetup, token=token, phone=guest.phone or "", telegram_username=owner.telegram_username
        )
    with_six = count_selects()

    assert with_one > 0
    assert with_six == with_one


def test_list_returns_404_for_meetup_of_other_org(
    client: TestClient, org_staff_headers: dict, session: Session, org: Organization
):
    """WHY: Another org's meetup is invisible, the same as a missing one."""
    other = make_org(session, name="Other Org", slug="other-org-req")
    their_meetup = make_meetup(session, org=other, mazmo_meetup_url="https://mazmo.net/c/theirs-1")

    resp = client.get(_base(org.id, their_meetup.id), headers=org_staff_headers)

    assert resp.status_code == status.HTTP_404_NOT_FOUND


def test_routes_return_401_without_auth(client: TestClient, session: Session, open_meetup: Meetup, token: OrgApiToken):
    """WHY: Only staff of the org see or decide requests."""
    request = make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE)

    assert client.get(_base(open_meetup.org_id, open_meetup.id)).status_code == status.HTTP_401_UNAUTHORIZED
    assert _approve(client, {}, request).status_code == status.HTTP_401_UNAUTHORIZED
    assert _reject(client, {}, request).status_code == status.HTTP_401_UNAUTHORIZED


# -- Approve --


def test_approve_creates_guest_and_web_rsvp(
    client: TestClient,
    org_admin_headers: dict,
    session: Session,
    org: Organization,
    open_meetup: Meetup,
    token: OrgApiToken,
    staff_user: User,
):
    """WHY: Approving puts the person on the list, as a guest staff can find by phone."""
    request = make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE, alias="Lu", created_at=T)
    request_id = request.id

    resp = _approve(client, org_admin_headers, request)

    assert resp.status_code == status.HTTP_200_OK
    body = resp.json()
    assert body["status"] == "approved"
    assert body["signals"]["already_rsvped"] is True
    [guest] = _guests_with_phone(session, org)
    assert guest.displayname == "Lu"
    assert body["guest_id"] == str(guest.id)
    [history] = session.exec(select(GuestDisplaynameHistory).where(GuestDisplaynameHistory.guest_id == guest.id)).all()
    assert history.source == GuestDisplaynameSource.MANUAL_EDIT
    assert history.actor_id == staff_user.id
    created = session.exec(
        select(EventLog).where(EventLog.guest_id == guest.id, EventLog.event_type == EventType.GUEST_CREATED)
    ).one()
    assert created.actor_id == staff_user.id
    rsvp = session.get(MeetupRsvp, (open_meetup.id, guest.id))
    assert rsvp is not None
    assert rsvp.source == "WEB"
    assert rsvp.rsvp_time == T
    assert rsvp.cancelled_rsvp is False
    stored = session.get(RegistrationRequest, request_id)
    assert stored is not None
    assert stored.status == "approved"
    assert stored.guest_id == guest.id
    assert stored.decided_by_id == staff_user.id
    assert stored.decided_at is not None
    approved = session.exec(select(EventLog).where(EventLog.event_type == EventType.REGISTRATION_APPROVED)).one()
    assert approved.reason is not None
    assert PHONE not in approved.reason
    assert approved.meetup_id == open_meetup.id


def test_approve_reuses_guest_with_that_phone(
    client: TestClient,
    org_admin_headers: dict,
    session: Session,
    org: Organization,
    open_meetup: Meetup,
    token: OrgApiToken,
):
    """WHY: The same person must never become two guests of the org."""
    guest = _manual(session, org)
    request = make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE)

    assert _approve(client, org_admin_headers, request).status_code == status.HTTP_200_OK

    assert [g.id for g in _guests_with_phone(session, org)] == [guest.id]
    assert session.get(MeetupRsvp, (open_meetup.id, guest.id)) is not None


def test_approve_reactivates_cancelled_rsvp_as_web(
    client: TestClient,
    org_admin_headers: dict,
    session: Session,
    org: Organization,
    open_meetup: Meetup,
    token: OrgApiToken,
):
    """WHY: Someone who cancelled on Mazmo and asked on the web is going; the sync must not cancel them again."""
    guest = _manual(session, org)
    make_rsvp(session, meetup=open_meetup, guest=guest, source=RsvpSource.MAZMO, cancelled_rsvp=True, has_paid=True)
    request = make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE)

    assert _approve(client, org_admin_headers, request).status_code == status.HTTP_200_OK

    session.expire_all()
    rsvp = session.get(MeetupRsvp, (open_meetup.id, guest.id))
    assert rsvp is not None
    assert rsvp.source == "WEB"
    assert rsvp.cancelled_rsvp is False
    assert rsvp.has_paid is True
    assert rsvp.has_arrived is False


def test_approve_leaves_active_rsvp_untouched(
    client: TestClient,
    org_admin_headers: dict,
    session: Session,
    org: Organization,
    open_meetup: Meetup,
    token: OrgApiToken,
):
    """WHY: Someone already on the list stays as they are; the request is just settled."""
    guest = _manual(session, org)
    make_rsvp(session, meetup=open_meetup, guest=guest, source=RsvpSource.MAZMO, rsvp_time=T)
    request = make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE)

    resp = _approve(client, org_admin_headers, request)

    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["status"] == "approved"
    session.expire_all()
    rsvp = session.get(MeetupRsvp, (open_meetup.id, guest.id))
    assert rsvp is not None
    assert rsvp.source == "MAZMO"
    assert rsvp.rsvp_time == T


def test_approve_banned_guest_returns_409(
    client: TestClient,
    org_admin_headers: dict,
    session: Session,
    org: Organization,
    open_meetup: Meetup,
    token: OrgApiToken,
    admin_user: User,
):
    """WHY: A banned guest is never let in by an approval; staff lift the ban first."""
    guest = _manual(session, org)
    make_ban(session, org=org, guest=guest, banned_by=admin_user)
    request = make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE)
    request_id = request.id

    resp = _approve(client, org_admin_headers, request)

    assert resp.status_code == status.HTTP_409_CONFLICT
    assert resp.json() == {"detail": "guest_banned"}
    session.expire_all()
    stored = session.get(RegistrationRequest, request_id)
    assert stored is not None
    assert stored.status == "pending"
    assert session.get(MeetupRsvp, (open_meetup.id, guest.id)) is None


def test_approve_on_finalized_meetup_returns_409(
    client: TestClient, org_admin_headers: dict, session: Session, open_meetup: Meetup, token: OrgApiToken
):
    """WHY: After the night, nobody is added to its list."""
    request = make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE)
    open_meetup.is_finalized = True
    session.add(open_meetup)
    session.flush()

    resp = _approve(client, org_admin_headers, request)

    assert resp.status_code == status.HTTP_409_CONFLICT
    assert resp.json() == {"detail": "meetup_finalized"}


def test_decide_twice_returns_409(
    client: TestClient, org_admin_headers: dict, session: Session, open_meetup: Meetup, token: OrgApiToken
):
    """WHY: Two staff deciding the same request: the second one learns it was already decided."""
    request = make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE)

    assert _approve(client, org_admin_headers, request).status_code == status.HTTP_200_OK
    again = _approve(client, org_admin_headers, request)
    reject = _reject(client, org_admin_headers, request)

    assert again.status_code == reject.status_code == status.HTTP_409_CONFLICT
    assert again.json() == reject.json() == {"detail": "already_decided"}


def test_approve_with_wrong_meetup_or_org_returns_404(
    client: TestClient,
    org_admin_headers: dict,
    session: Session,
    org: Organization,
    open_meetup: Meetup,
    token: OrgApiToken,
):
    """WHY: A request is reached only through its own org and meetup; otherwise a guest could land in the wrong org."""
    other_meetup = make_meetup(session, org=org, mazmo_meetup_url="https://mazmo.net/c/otro-2", date=_in(days=9))
    request = make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE)
    other_org = make_org(session, name="Other Org", slug="other-org-approve")
    outsider = make_user(session, username="outsider")
    make_org_member(session, org=other_org, user=outsider, role=OrgRole.ADMIN)
    their_meetup = make_meetup(session, org=other_org, mazmo_meetup_url="https://mazmo.net/c/theirs-3")
    outsider_headers = get_auth_headers(client, "outsider", "a-very-secure-passphrase")

    wrong_meetup = _approve(client, org_admin_headers, request, meetup_id=other_meetup.id)
    wrong_org = _approve(client, outsider_headers, request, org_id=other_org.id, meetup_id=their_meetup.id)

    assert wrong_meetup.status_code == wrong_org.status_code == status.HTTP_404_NOT_FOUND
    assert session.exec(select(Guest).where(Guest.phone == PHONE)).all() == []


def test_reject_only_changes_status(
    client: TestClient,
    org_admin_headers: dict,
    session: Session,
    org: Organization,
    open_meetup: Meetup,
    token: OrgApiToken,
    staff_user: User,
):
    """WHY: Rejecting adds nobody and tells nobody; it is only recorded."""
    request = make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE)
    request_id = request.id

    resp = _reject(client, org_admin_headers, request)

    assert resp.status_code == status.HTTP_200_OK
    session.expire_all()
    stored = session.get(RegistrationRequest, request_id)
    assert stored is not None
    assert stored.status == "rejected"
    assert stored.decided_by_id == staff_user.id
    assert stored.decided_at is not None
    assert session.exec(select(EventLog).where(EventLog.event_type == EventType.REGISTRATION_REJECTED)).one()
    assert _guests_with_phone(session, org) == []
    assert session.exec(select(MeetupRsvp).where(MeetupRsvp.meetup_id == open_meetup.id)).all() == []


def test_two_approvals_same_phone_create_one_guest(
    client: TestClient,
    org_admin_headers: dict,
    session: Session,
    org: Organization,
    open_meetup: Meetup,
    token: OrgApiToken,
):
    """WHY: Two requests of the same number (two alters) are one person: one guest, two WEB RSVPs."""
    second_meetup = make_meetup(session, org=org, mazmo_meetup_url="https://mazmo.net/c/segundo-4", date=_in(days=10))
    first = make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE)
    second = make_registration_request(session, meetup=second_meetup, token=token, phone=PHONE)

    assert _approve(client, org_admin_headers, first).status_code == status.HTTP_200_OK
    assert _approve(client, org_admin_headers, second).status_code == status.HTTP_200_OK

    [guest] = _guests_with_phone(session, org)
    rsvps = session.exec(select(MeetupRsvp).where(MeetupRsvp.guest_id == guest.id)).all()
    assert sorted(r.source for r in rsvps) == ["WEB", "WEB"]


def test_approve_waits_for_org_lock(
    client: TestClient,
    org_admin_headers: dict,
    session: Session,
    org: Organization,
    open_meetup: Meetup,
    token: OrgApiToken,
):
    """WHY: An approval racing a merge, a sync or another approval of the org could duplicate a guest."""
    request = make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE)
    request_id = request.id
    conn = test_engine.connect()
    try:
        conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": org_lock_key(org.id)})
        session.execute(text("SET LOCAL lock_timeout = '200ms'"))

        with pytest.raises(OperationalError), session.begin_nested():
            _approve(client, org_admin_headers, request)
    finally:
        conn.rollback()
        conn.close()

    session.expire_all()
    stored = session.get(RegistrationRequest, request_id)
    assert stored is not None
    assert stored.status == "pending"
    assert _guests_with_phone(session, org) == []


def test_list_of_meetup_without_requests_is_empty(client: TestClient, org_staff_headers: dict, open_meetup: Meetup):
    """WHY: A meetup nobody asked for answers an empty list, not an error."""
    resp = client.get(_base(open_meetup.org_id, open_meetup.id), headers=org_staff_headers)

    assert resp.status_code == status.HTTP_200_OK
    assert resp.json() == []


def test_decide_guard_refuses_request_decided_after_it_was_read(
    session: Session, open_meetup: Meetup, token: OrgApiToken, staff_user: User
):
    """WHY: A request read as pending and decided by someone else before the write must not be decided twice."""
    request = make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE, status="rejected")
    assert staff_user.id is not None

    with pytest.raises(AlreadyDecidedError):
        _decide(
            session,
            request.id,
            RegistrationStatus.APPROVED,
            ActorRef(user_id=staff_user.id, token_id=None),
            datetime.now(UTC),
        )


# -- Only admins decide --


@pytest.mark.parametrize("action", ["approve", "reject", "contacted"])
def test_staff_cannot_decide_or_mark_a_request(
    client: TestClient,
    org_staff_headers: dict,
    session: Session,
    open_meetup: Meetup,
    token: OrgApiToken,
    action: str,
):
    request = make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE, status="approved")

    resp = client.post(f"{_base(request.org_id, request.meetup_id)}/{request.id}/{action}", headers=org_staff_headers)

    assert resp.status_code == status.HTTP_403_FORBIDDEN


def test_approve_says_who_decided(
    client: TestClient, org_admin_headers: dict, session: Session, open_meetup: Meetup, token: OrgApiToken
):
    request = make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE)

    body = _approve(client, org_admin_headers, request).json()

    assert body["decided_by"] == {"id": body["decided_by_id"], "username": "staff"}
    assert (body["contacted_at"], body["contacted_by"]) == (None, None)


# -- Contacted --


def _contacted(client: TestClient, headers: dict, request: RegistrationRequest, *, org_id=None):
    return client.post(f"{_base(org_id or request.org_id, request.meetup_id)}/{request.id}/contacted", headers=headers)


def _contact_events(session: Session) -> list[EventLog]:
    return list(session.exec(select(EventLog).where(EventLog.event_type == EventType.REGISTRATION_CONTACTED)).all())


def test_contacted_keeps_the_first_contact(
    client: TestClient, org_admin_headers: dict, session: Session, open_meetup: Meetup, token: OrgApiToken
):
    request = make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE, status="approved")

    first = _contacted(client, org_admin_headers, request)
    second = _contacted(client, org_admin_headers, request)

    assert (first.status_code, second.status_code) == (status.HTTP_200_OK, status.HTTP_200_OK)
    assert first.json()["contacted_by"]["username"] == "staff"
    assert first.json()["contacted_at"] is not None
    assert second.json()["contacted_at"] == first.json()["contacted_at"]
    (event_row,) = _contact_events(session)
    assert PHONE not in (event_row.reason or "")


def test_contacted_list_shows_who_wrote(
    client: TestClient, org_admin_headers: dict, session: Session, open_meetup: Meetup, token: OrgApiToken
):
    request = make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE, status="approved")
    _contacted(client, org_admin_headers, request)

    (row,) = client.get(_base(open_meetup.org_id, open_meetup.id), headers=org_admin_headers).json()

    assert row["contacted_by"]["username"] == "staff"


def test_contacted_pending_request_returns_409(
    client: TestClient, org_admin_headers: dict, session: Session, open_meetup: Meetup, token: OrgApiToken
):
    request = make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE)

    resp = _contacted(client, org_admin_headers, request)

    assert (resp.status_code, resp.json()) == (status.HTTP_409_CONFLICT, {"detail": "not_approved"})
    assert _contact_events(session) == []


def test_contacted_on_finalized_meetup_returns_409(
    client: TestClient, org_admin_headers: dict, session: Session, open_meetup: Meetup, token: OrgApiToken
):
    request = make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE, status="approved")
    open_meetup.is_finalized = True
    session.add(open_meetup)
    session.flush()

    resp = _contacted(client, org_admin_headers, request)

    assert (resp.status_code, resp.json()) == (status.HTTP_409_CONFLICT, {"detail": "meetup_finalized"})


def test_contacted_under_other_org_returns_404(
    client: TestClient,
    org_admin_headers: dict,
    session: Session,
    open_meetup: Meetup,
    token: OrgApiToken,
    staff_user: User,
):
    request = make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE, status="approved")
    other = make_org(session, name="Otra", slug="otra")
    make_org_member(session, org=other, user=staff_user, role=OrgRole.ADMIN)

    resp = _contacted(client, org_admin_headers, request, org_id=other.id)

    assert resp.status_code == status.HTTP_404_NOT_FOUND


def test_contacted_without_auth_returns_401(client: TestClient, session: Session, open_meetup: Meetup):
    resp = client.post(f"{_base(open_meetup.org_id, open_meetup.id)}/{open_meetup.id}/contacted")

    assert resp.status_code == status.HTTP_401_UNAUTHORIZED


def test_contacted_waits_for_org_lock(
    client: TestClient,
    org_admin_headers: dict,
    session: Session,
    org: Organization,
    open_meetup: Meetup,
    token: OrgApiToken,
):
    """WHY: A merge racing the contact could delete the guest the event is about to name."""
    request = make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE, status="approved")
    request_id = request.id
    conn = test_engine.connect()
    try:
        conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": org_lock_key(org.id)})
        session.execute(text("SET LOCAL lock_timeout = '200ms'"))

        with pytest.raises(OperationalError), session.begin_nested():
            _contacted(client, org_admin_headers, request)
    finally:
        conn.rollback()
        conn.close()

    session.expire_all()
    stored = session.get(RegistrationRequest, request_id)
    assert stored is not None
    assert stored.contacted_at is None


# -- Telegram --


def test_list_signals_another_guest_with_the_request_telegram(
    client: TestClient,
    org_admin_headers: dict,
    session: Session,
    org: Organization,
    open_meetup: Meetup,
    token: OrgApiToken,
):
    """WHY: The phone is the only key; a handle another guest has is for the admin to weigh before approving."""
    known = _manual(session, org, telegram_username="lu_viejo")
    owner = _manual(session, org, phone=None, displayname="Otra Persona", telegram_username="lu_tg")
    make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE, telegram_username="lu_tg")

    [item] = client.get(_base(org.id, open_meetup.id), headers=org_admin_headers).json()

    assert item["telegram_username"] == "lu_tg"
    assert item["signals"]["guest_id"] == str(known.id)
    assert item["signals"]["guest_telegram_username"] == "lu_viejo"
    assert item["signals"]["telegram_owner"] == {"id": str(owner.id), "displayname": "Otra Persona"}


def test_list_does_not_signal_the_phone_guest_as_telegram_owner(
    client: TestClient,
    org_admin_headers: dict,
    session: Session,
    org: Organization,
    open_meetup: Meetup,
    token: OrgApiToken,
):
    """WHY: The guest the phone finds already having the handle is the same person, not a conflict."""
    _manual(session, org, telegram_username="lu_tg")
    make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE, telegram_username="lu_tg")

    [item] = client.get(_base(org.id, open_meetup.id), headers=org_admin_headers).json()

    assert item["signals"]["guest_telegram_username"] == "lu_tg"
    assert item["signals"]["telegram_owner"] is None


def test_list_ignores_a_guest_of_another_org_with_the_handle(
    client: TestClient,
    org_admin_headers: dict,
    session: Session,
    org: Organization,
    open_meetup: Meetup,
    token: OrgApiToken,
):
    """WHY: Guests belong to one org; another org's guest says nothing about this request."""
    other = make_org(session, name="Other Org", slug="other-org-tg")
    _manual(session, other, phone=None, telegram_username="lu_tg")
    make_registration_request(session, meetup=open_meetup, token=token, phone=PHONE, telegram_username="lu_tg")

    [item] = client.get(_base(org.id, open_meetup.id), headers=org_admin_headers).json()

    assert item["signals"]["telegram_owner"] is None


def _telegram_events(session: Session, guest_id) -> list[EventLog]:
    return list(
        session.exec(
            select(EventLog).where(
                EventLog.guest_id == guest_id, EventLog.event_type == EventType.GUEST_TELEGRAM_CHANGED
            )
        ).all()
    )


def test_approve_new_guest_gets_the_telegram(
    client: TestClient,
    org_admin_headers: dict,
    session: Session,
    org: Organization,
    open_meetup: Meetup,
    token: OrgApiToken,
):
    """WHY: The handle goes to the guest's profile, where admins write to them from."""
    request = make_registration_request(
        session, meetup=open_meetup, token=token, phone=PHONE, telegram_username="lu_tg"
    )

    assert _approve(client, org_admin_headers, request).status_code == status.HTTP_200_OK

    [guest] = _guests_with_phone(session, org)
    assert guest.telegram_username == "lu_tg"
    assert _telegram_events(session, guest.id) == []


def test_approve_saves_the_telegram_of_a_guest_without_one(
    client: TestClient,
    org_admin_headers: dict,
    session: Session,
    org: Organization,
    open_meetup: Meetup,
    token: OrgApiToken,
    staff_user: User,
):
    """WHY: A known guest without a handle gets it without asking, and the audit log says so."""
    guest = _manual(session, org)
    request = make_registration_request(
        session, meetup=open_meetup, token=token, phone=PHONE, telegram_username="lu_tg"
    )

    assert _approve(client, org_admin_headers, request).status_code == status.HTTP_200_OK

    session.expire_all()
    assert session.get(Guest, guest.id).telegram_username == "lu_tg"  # pyright: ignore[reportOptionalMemberAccess]
    [changed] = _telegram_events(session, guest.id)
    assert changed.reason == "Telegram set to @lu_tg"
    assert changed.actor_id == staff_user.id
    assert changed.org_id == org.id


def test_approve_replaces_another_telegram_and_logs_the_previous_one(
    client: TestClient,
    org_admin_headers: dict,
    session: Session,
    org: Organization,
    open_meetup: Meetup,
    token: OrgApiToken,
):
    """WHY: The admin confirmed the replacement in Velvet; the old handle must stay recoverable."""
    guest = _manual(session, org, telegram_username="lu_viejo")
    request = make_registration_request(
        session, meetup=open_meetup, token=token, phone=PHONE, telegram_username="lu_tg"
    )

    assert _approve(client, org_admin_headers, request).status_code == status.HTTP_200_OK

    session.expire_all()
    assert session.get(Guest, guest.id).telegram_username == "lu_tg"  # pyright: ignore[reportOptionalMemberAccess]
    [changed] = _telegram_events(session, guest.id)
    assert changed.reason == "Telegram changed from @lu_viejo to @lu_tg"


def test_approve_with_the_same_telegram_logs_nothing(
    client: TestClient,
    org_admin_headers: dict,
    session: Session,
    org: Organization,
    open_meetup: Meetup,
    token: OrgApiToken,
):
    """WHY: Only a real change is audited."""
    guest = _manual(session, org, telegram_username="lu_tg")
    request = make_registration_request(
        session, meetup=open_meetup, token=token, phone=PHONE, telegram_username="lu_tg"
    )

    assert _approve(client, org_admin_headers, request).status_code == status.HTTP_200_OK

    assert _telegram_events(session, guest.id) == []
