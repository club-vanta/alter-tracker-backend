"""
Merging two guests of one org: POST /organizations/{org_id}/guests/{keep_id}/merge.

Everything of `absorb` moves to `keep` and `absorb` is deleted, in one
commit under the org lock. Check-in data never changes on the way (the
trg_set_arrival_order trigger only fires when has_arrived flips).
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import text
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
    OrganizationBan,
    RegistrationRequest,
    RsvpSource,
    User,
)
from app.services.org_lock import org_lock_key
from tests.conftest import (
    make_api_token,
    make_ban,
    make_guest,
    make_meetup,
    make_org,
    make_registration_request,
    make_rsvp,
    test_engine,
)

T = datetime(2026, 3, 20, 23, 0, tzinfo=UTC)
PHONE = "+5491144445555"


def _manual(session: Session, org: Organization, name: str, **kwargs) -> Guest:
    return make_guest(session, org=org, mazmo_user_id=None, mazmo_handle=None, displayname=name, **kwargs)


def _merge(client: TestClient, headers: dict, org_id, keep: Guest, absorb: Guest):
    return client.post(
        f"/organizations/{org_id}/guests/{keep.id}/merge", json={"absorb_id": str(absorb.id)}, headers=headers
    )


def _rsvps_of(session: Session, guest: Guest) -> list[MeetupRsvp]:
    session.expire_all()
    return list(session.exec(select(MeetupRsvp).where(MeetupRsvp.guest_id == guest.id)).all())


def test_merge_moves_mazmo_identity_from_absorb(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization
):
    """WHY: The web guest (keep) must end up with the Mazmo account the sync gave to the duplicate."""
    keep = _manual(session, org, "Web", phone=PHONE)
    absorb = make_guest(session, org=org, mazmo_user_id=111, mazmo_handle="alice", displayname="Alice")

    resp = _merge(client, org_admin_headers, org.id, keep, absorb)

    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["id"] == str(keep.id)
    session.expire_all()
    assert keep.mazmo_user_id == 111
    assert keep.mazmo_handle == "alice"
    assert keep.phone == PHONE
    assert session.get(Guest, absorb.id) is None


def test_merge_conflicting_mazmo_returns_409(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization
):
    """WHY: Two different Mazmo accounts are two people; the merge never picks one for staff."""
    keep = make_guest(session, org=org, mazmo_user_id=111, mazmo_handle="alice")
    absorb = make_guest(session, org=org, mazmo_user_id=222, mazmo_handle="bob")

    resp = _merge(client, org_admin_headers, org.id, keep, absorb)

    assert resp.status_code == status.HTTP_409_CONFLICT
    assert resp.json()["detail"] == {"code": "merge_conflict", "field": "mazmo_user_id"}
    session.expire_all()
    assert session.get(Guest, absorb.id) is not None
    assert keep.mazmo_user_id == 111
    assert absorb.mazmo_user_id == 222


def test_merge_conflicting_phone_returns_409(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization
):
    """WHY: Two different phones are two people, or a typo staff must resolve first."""
    keep = _manual(session, org, "Keep", phone=PHONE)
    absorb = _manual(session, org, "Absorb", phone="+5491155556666")

    resp = _merge(client, org_admin_headers, org.id, keep, absorb)

    assert resp.status_code == status.HTTP_409_CONFLICT
    assert resp.json()["detail"] == {"code": "merge_conflict", "field": "phone"}
    session.expire_all()
    assert session.get(Guest, absorb.id) is not None


def test_merge_takes_phone_instagram_and_telegram_only_when_keep_has_none(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization
):
    """WHY: keep's own data wins; absorb only fills the gaps."""
    keep = _manual(session, org, "Keep")
    absorb = _manual(session, org, "Absorb", phone=PHONE, instagram_username="absorb.ig", telegram_username="absorb_tg")
    keep_2 = _manual(session, org, "Keep 2", instagram_username="keep.ig", telegram_username="keep_tg")
    absorb_2 = _manual(session, org, "Absorb 2", instagram_username="other.ig", telegram_username="other_tg")

    assert _merge(client, org_admin_headers, org.id, keep, absorb).status_code == status.HTTP_200_OK
    assert _merge(client, org_admin_headers, org.id, keep_2, absorb_2).status_code == status.HTTP_200_OK

    session.expire_all()
    assert keep.displayname == "Keep"
    assert keep.phone == PHONE
    assert keep.instagram_username == "absorb.ig"
    assert keep.telegram_username == "absorb_tg"
    assert keep_2.instagram_username == "keep.ig"
    assert keep_2.telegram_username == "keep_tg"


def test_merge_same_guest_returns_422(client: TestClient, org_admin_headers: dict, session: Session, org: Organization):
    """WHY: Merging a guest into itself would delete it."""
    guest = _manual(session, org, "Solo")

    resp = _merge(client, org_admin_headers, org.id, guest, guest)

    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    session.expire_all()
    assert session.get(Guest, guest.id) is not None


def test_merge_guest_of_other_org_returns_404(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization
):
    """WHY: Guests never cross orgs; another org's guest is invisible, name included."""
    other_org = make_org(session, name="Other Org", slug="other-org-merge")
    mine = _manual(session, org, "Mine")
    theirs = _manual(session, other_org, "Secret Name")

    absorb_theirs = _merge(client, org_admin_headers, org.id, mine, theirs)
    keep_theirs = _merge(client, org_admin_headers, org.id, theirs, mine)

    for resp in (absorb_theirs, keep_theirs):
        assert resp.status_code == status.HTTP_404_NOT_FOUND
        assert "Secret Name" not in resp.text
    session.expire_all()
    assert session.get(Guest, theirs.id) is not None
    assert session.get(Guest, mine.id) is not None


def test_merge_moves_rsvps_history_and_events(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization, meetup: Meetup
):
    """WHY: Nothing of absorb may be lost or left pointing at no guest (event_log FK is SET NULL)."""
    keep = _manual(session, org, "Keep")
    absorb = _manual(session, org, "Absorb")
    make_rsvp(session, meetup=meetup, guest=absorb)
    session.add(
        GuestDisplaynameHistory(
            guest_id=absorb.id, displayname="Absorb", source=GuestDisplaynameSource.MANUAL_EDIT, recorded_at=T
        )
    )
    session.add(EventLog(event_type=EventType.CHECK_IN, org_id=org.id, guest_id=absorb.id, meetup_id=meetup.id))
    session.flush()

    resp = _merge(client, org_admin_headers, org.id, keep, absorb)

    assert resp.status_code == status.HTTP_200_OK
    [rsvp] = _rsvps_of(session, keep)
    assert rsvp.meetup_id == meetup.id
    history = session.exec(select(GuestDisplaynameHistory).where(GuestDisplaynameHistory.guest_id == keep.id)).all()
    assert [h.displayname for h in history] == ["Absorb"]
    check_ins = session.exec(
        select(EventLog).where(EventLog.guest_id == keep.id, EventLog.event_type == EventType.CHECK_IN)
    ).all()
    assert len(check_ins) == 1
    orphans = session.exec(select(EventLog).where(EventLog.org_id == org.id, EventLog.guest_id == None)).all()  # noqa: E711
    assert orphans == []


def test_merge_keep_without_checkin_absorb_with_checkin(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization, meetup: Meetup
):
    """
    Verify the checked-in row survives with its arrival data and absorbs keep's.

    WHY: The trigger rewrites arrival_time/order when has_arrived flips in an
    UPDATE; the person would show up as having just arrived.
    """
    keep = _manual(session, org, "Keep")
    absorb = make_guest(session, org=org, mazmo_user_id=111, mazmo_handle="alice")
    make_rsvp(session, meetup=meetup, guest=keep, source=RsvpSource.WEB)
    make_rsvp(
        session,
        meetup=meetup,
        guest=absorb,
        source=RsvpSource.MAZMO,
        has_arrived=True,
        arrival_time=T,
        arrival_order=3,
        has_paid=True,
        guest_type="INVITED",
    )

    assert _merge(client, org_admin_headers, org.id, keep, absorb).status_code == status.HTTP_200_OK

    [rsvp] = _rsvps_of(session, keep)
    assert rsvp.has_arrived is True
    assert rsvp.arrival_time == T
    assert rsvp.arrival_order == 3
    assert rsvp.has_paid is True
    assert rsvp.guest_type == "INVITED"
    assert rsvp.source == "MAZMO"
    assert rsvp.cancelled_rsvp is False
    assert _rsvps_of(session, absorb) == []


def test_merge_shared_meetup_without_checkins_keeps_keep_row(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization, meetup: Meetup
):
    """WHY: A cancelled MAZMO row must not beat an active WEB one, or the sync would cancel the approved RSVP."""
    keep = make_guest(session, org=org, mazmo_user_id=111, mazmo_handle="alice")
    absorb = _manual(session, org, "Absorb")
    make_rsvp(session, meetup=meetup, guest=keep, source=RsvpSource.MAZMO, cancelled_rsvp=True, rsvp_time=T)
    make_rsvp(session, meetup=meetup, guest=absorb, source=RsvpSource.WEB, rsvp_time=T + timedelta(days=1))

    assert _merge(client, org_admin_headers, org.id, keep, absorb).status_code == status.HTTP_200_OK

    [rsvp] = _rsvps_of(session, keep)
    assert rsvp.rsvp_time == T
    assert rsvp.cancelled_rsvp is False
    assert rsvp.source == "WEB"


def test_merge_shared_meetup_both_active_prefers_mazmo(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization, meetup: Meetup
):
    """WHY: An active MAZMO RSVP puts Mazmo in charge of cancellations again."""
    keep = make_guest(session, org=org, mazmo_user_id=111, mazmo_handle="alice")
    absorb = _manual(session, org, "Absorb")
    make_rsvp(session, meetup=meetup, guest=keep, source=RsvpSource.MAZMO)
    make_rsvp(session, meetup=meetup, guest=absorb, source=RsvpSource.WEB)

    assert _merge(client, org_admin_headers, org.id, keep, absorb).status_code == status.HTTP_200_OK

    [rsvp] = _rsvps_of(session, keep)
    assert rsvp.cancelled_rsvp is False
    assert rsvp.source == "MAZMO"


def test_merge_both_checked_in_keeps_earliest_arrival(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization, meetup: Meetup
):
    """WHY: The person arrived once, at the earliest recorded time."""
    keep = _manual(session, org, "Keep")
    absorb = _manual(session, org, "Absorb")
    make_rsvp(
        session, meetup=meetup, guest=keep, has_arrived=True, arrival_time=T + timedelta(hours=1), arrival_order=7
    )
    make_rsvp(session, meetup=meetup, guest=absorb, has_arrived=True, arrival_time=T, arrival_order=2)

    assert _merge(client, org_admin_headers, org.id, keep, absorb).status_code == status.HTTP_200_OK

    [rsvp] = _rsvps_of(session, keep)
    assert rsvp.arrival_time == T
    assert rsvp.arrival_order == 2


def test_merge_moves_ban_to_keep(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization, admin_user: User
):
    """WHY: A ban must follow the person; otherwise the merge would unban them."""
    keep = _manual(session, org, "Keep")
    absorb = _manual(session, org, "Absorb")
    ban = make_ban(session, org=org, guest=absorb, banned_by=admin_user, reason="Rompio reglas")
    banned_at = ban.banned_at

    assert _merge(client, org_admin_headers, org.id, keep, absorb).status_code == status.HTTP_200_OK

    session.expire_all()
    [moved] = session.exec(select(OrganizationBan).where(OrganizationBan.org_id == org.id)).all()
    assert moved.guest_id == keep.id
    assert moved.reason == "Rompio reglas"
    assert moved.banned_at == banned_at


def test_merge_both_banned_keeps_oldest_and_appends_reason(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization, admin_user: User
):
    """WHY: One ban per guest and org; the oldest date stays and no reason is lost (up to the 500 limit)."""
    keep = _manual(session, org, "Keep")
    absorb = _manual(session, org, "Absorb")
    keep_ban = make_ban(session, org=org, guest=keep, banned_by=admin_user, reason="A" * 300)
    absorb_ban = make_ban(session, org=org, guest=absorb, banned_by=admin_user, reason="B" * 300)
    keep_ban.banned_at = T
    absorb_ban.banned_at = T - timedelta(days=1)
    session.flush()

    assert _merge(client, org_admin_headers, org.id, keep, absorb).status_code == status.HTTP_200_OK

    session.expire_all()
    [ban] = session.exec(select(OrganizationBan).where(OrganizationBan.org_id == org.id)).all()
    assert ban.guest_id == keep.id
    assert ban.banned_at == T - timedelta(days=1)
    assert ban.reason.startswith("B" * 300)
    assert "A" in ban.reason
    assert len(ban.reason) == 500


def test_merge_writes_guests_merged_event(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization, staff_user: User
):
    """WHY: The audit entry must be enough to undo the merge by hand, without leaking the phone."""
    keep = _manual(session, org, "Keep")
    absorb = _manual(session, org, "Absorb", phone=PHONE)
    absorb_id = absorb.id

    assert _merge(client, org_admin_headers, org.id, keep, absorb).status_code == status.HTTP_200_OK

    [event] = session.exec(select(EventLog).where(EventLog.event_type == EventType.GUESTS_MERGED)).all()
    assert event.org_id == org.id
    assert event.actor_id == staff_user.id
    assert event.guest_id == keep.id
    assert event.reason is not None
    assert str(absorb_id) in event.reason
    assert len(event.reason) <= 500
    assert PHONE not in event.reason
    assert "44445555" not in event.reason


@pytest.mark.parametrize(
    ("keep_telegram", "absorb_telegram", "in_reason", "not_in_reason"),
    [
        (None, "absorb_tg", "From absorbed: telegram @absorb_tg.", "dropped"),
        ("keep_tg", "absorb_tg", "Telegram dropped: @absorb_tg.", "From absorbed: telegram"),
        ("same_tg", "same_tg", "From absorbed: nothing.", "same_tg"),
    ],
)
def test_merge_reason_keeps_the_absorbed_telegram(
    client: TestClient,
    org_admin_headers: dict,
    session: Session,
    org: Organization,
    keep_telegram: str | None,
    absorb_telegram: str,
    in_reason: str,
    not_in_reason: str,
):
    """WHY: A handle the merge takes or drops must stay in the audit log, to undo it by hand."""
    keep = _manual(session, org, "Keep", telegram_username=keep_telegram)
    absorb = _manual(session, org, "Absorb", telegram_username=absorb_telegram)

    assert _merge(client, org_admin_headers, org.id, keep, absorb).status_code == status.HTTP_200_OK

    [event] = session.exec(select(EventLog).where(EventLog.event_type == EventType.GUESTS_MERGED)).all()
    assert event.reason is not None
    assert in_reason in event.reason
    assert not_in_reason not in event.reason


def test_merge_returns_401_without_auth(client: TestClient, session: Session, org: Organization):
    """WHY: Only staff of the org may merge."""
    keep = _manual(session, org, "Keep")
    absorb = _manual(session, org, "Absorb")

    resp = _merge(client, {}, org.id, keep, absorb)

    assert resp.status_code == status.HTTP_401_UNAUTHORIZED


def test_merge_waits_for_org_lock(client: TestClient, org_admin_headers: dict, session: Session, org: Organization):
    """WHY: A merge in the middle of a sync of the same org could lose RSVPs or hit FK errors."""
    keep = _manual(session, org, "Keep")
    absorb = _manual(session, org, "Absorb")
    conn = test_engine.connect()
    try:
        conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": org_lock_key(org.id)})
        session.execute(text("SET LOCAL lock_timeout = '200ms'"))

        with pytest.raises(OperationalError), session.begin_nested():
            _merge(client, org_admin_headers, org.id, keep, absorb)
    finally:
        conn.rollback()
        conn.close()

    session.expire_all()
    assert session.get(Guest, absorb.id) is not None


def test_sync_after_merge_keeps_rsvp_on_keep(
    client: TestClient,
    org_admin_headers: dict,
    admin_headers: dict,
    session: Session,
    org: Organization,
    mock_mazmo: AsyncMock,
):
    """
    Verify a sync after the merge lands on keep: one guest, one MAZMO RSVP.

    WHY: The sync matches guests by (org_id, mazmo_user_id); after the merge
    that account is keep's, so the sync must not recreate the duplicate.
    """
    meetup = make_meetup(session, org=org)
    absorb = make_guest(session, org=org, mazmo_user_id=111, mazmo_handle="alice", displayname="Alice")
    keep = _manual(session, org, "Web", phone=PHONE)
    make_rsvp(session, meetup=meetup, guest=absorb, source=RsvpSource.MAZMO)
    make_rsvp(session, meetup=meetup, guest=keep, source=RsvpSource.WEB)

    assert _merge(client, org_admin_headers, org.id, keep, absorb).status_code == status.HTTP_200_OK
    resp = client.post(f"/organizations/{org.id}/meetups/{meetup.id}/sync", headers=admin_headers)
    assert resp.status_code == status.HTTP_200_OK

    session.expire_all()
    [guest] = session.exec(select(Guest).where(Guest.org_id == org.id, Guest.mazmo_user_id == 111)).all()
    assert guest.id == keep.id
    [rsvp] = session.exec(
        select(MeetupRsvp).where(MeetupRsvp.meetup_id == meetup.id, MeetupRsvp.guest_id == keep.id)
    ).all()
    assert rsvp.source == "MAZMO"
    assert rsvp.cancelled_rsvp is False


def test_merge_moves_registration_requests_to_keep(
    client: TestClient,
    org_admin_headers: dict,
    session: Session,
    org: Organization,
    meetup: Meetup,
    admin_user: User,
):
    """WHY: An approved request names its guest; the merge must not break that FK or lose the link."""
    keep = _manual(session, org, "Keep")
    absorb = _manual(session, org, "Absorb", phone=PHONE)
    token, _ = make_api_token(session, org=org, created_by=admin_user)
    request = make_registration_request(session, meetup=meetup, token=token, phone=PHONE, status="approved")
    request.guest_id = absorb.id
    session.add(request)
    session.flush()

    assert _merge(client, org_admin_headers, org.id, keep, absorb).status_code == status.HTTP_200_OK

    session.expire_all()
    stored = session.get(RegistrationRequest, request.id)
    assert stored is not None
    assert stored.guest_id == keep.id


def test_merge_shared_meetup_keeps_payment_and_guest_type_of_deleted_row(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization, meetup: Meetup, staff_user: User
):
    """WHY: A payment or an INVITED category recorded on the absorbed row must not be lost by the merge."""
    keep = make_guest(session, org=org, mazmo_user_id=111, mazmo_handle="alice")
    absorb = _manual(session, org, "Absorb")
    make_rsvp(session, meetup=meetup, guest=keep, source=RsvpSource.MAZMO)
    make_rsvp(
        session,
        meetup=meetup,
        guest=absorb,
        source=RsvpSource.WEB,
        has_paid=True,
        paid_at=T,
        paid_by_id=staff_user.id,
        guest_type="INVITED",
    )

    assert _merge(client, org_admin_headers, org.id, keep, absorb).status_code == status.HTTP_200_OK

    [rsvp] = _rsvps_of(session, keep)
    assert rsvp.source == "MAZMO"
    assert rsvp.has_paid is True
    assert rsvp.paid_at == T
    assert rsvp.paid_by_id == staff_user.id
    assert rsvp.guest_type == "INVITED"


def test_merge_keeps_the_token_that_marked_the_payment_of_the_deleted_row(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization, meetup: Meetup, admin_user: User
):
    """
    Verify that a payment the absorbed row got from an API token keeps that token on the surviving row.

    WHY: from token scopes PR C a token marks payments; copying only paid_by_id would leave a paid
    row without any actor (spec 5.3).
    """
    # Arrange
    token = make_api_token(session, org=org, created_by=admin_user, permissions=("payments:edit", "rsvps:read"))[0]
    keep = make_guest(session, org=org, mazmo_user_id=111, mazmo_handle="alice")
    absorb = _manual(session, org, "Absorb")
    make_rsvp(session, meetup=meetup, guest=keep, source=RsvpSource.MAZMO)
    paid = make_rsvp(session, meetup=meetup, guest=absorb, source=RsvpSource.WEB, has_paid=True, paid_at=T)
    paid.paid_by_token_id = token.id
    session.add(paid)
    session.flush()

    # Act
    response = _merge(client, org_admin_headers, org.id, keep, absorb)

    # Assert
    assert response.status_code == status.HTTP_200_OK
    [rsvp] = _rsvps_of(session, keep)
    assert (rsvp.has_paid, rsvp.paid_at, rsvp.paid_by_id, rsvp.paid_by_token_id) == (True, T, None, token.id)


def test_merge_by_staff_returns_403(client: TestClient, org_staff_headers: dict, session: Session, org: Organization):
    keep = make_guest(session, org=org, mazmo_user_id=None, mazmo_handle=None, displayname="Una")
    absorb = make_guest(session, org=org, mazmo_user_id=None, mazmo_handle=None, displayname="Otra")

    resp = client.post(
        f"/organizations/{org.id}/guests/{keep.id}/merge", json={"absorb_id": str(absorb.id)}, headers=org_staff_headers
    )

    assert resp.status_code == status.HTTP_403_FORBIDDEN
