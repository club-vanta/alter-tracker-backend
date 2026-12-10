"""
Tests for guest isolation between organizations.

A guest belongs to one organization. A guest of another organization
answers 404 with the same text as a guest that does not exist, never
403, and no response mentions data of another organization.
"""

import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.domain_types import MazmoUserId
from app.models.models import EventLog, EventType, Guest, MazmoProfile, Organization, OrgRole, PossibleRoles, User
from app.services.mazmo import MazmoUserWithId
from tests.conftest import (
    get_auth_headers,
    make_ban,
    make_guest,
    make_meetup,
    make_org,
    make_org_member,
    make_user,
)

ACCOUNT_ID = 7001
A_DISPLAYNAME = "Alpha Only In A"
A_BAN_REASON = "Reason that only org A may see"


@dataclass
class TwoOrgs:
    org_a: Organization
    org_b: Organization
    ga: Guest
    staff_b_headers: dict[str, str]


@pytest.fixture()
def two_orgs(client: TestClient, session: Session) -> TwoOrgs:
    """Org A with guest `ga` (Mazmo account 7001) and org B with `staff_b`, a member of B only."""
    org_a = make_org(session, name="Org A", slug="org-a")
    org_b = make_org(session, name="Org B", slug="org-b")
    ga = make_guest(
        session,
        org=org_a,
        mazmo_user_id=MazmoUserId(ACCOUNT_ID),
        mazmo_handle="alpha_handle",
        displayname=A_DISPLAYNAME,
    )
    staff_b = make_user(session, username="staff_b", role=PossibleRoles.USER)
    make_org_member(session, org=org_b, user=staff_b)
    headers = get_auth_headers(client, "staff_b", "a-very-secure-passphrase")
    return TwoOrgs(org_a=org_a, org_b=org_b, ga=ga, staff_b_headers=headers)


@pytest.fixture()
def mazmo_account_7001(mock_mazmo_for_guests: Any) -> Any:
    """Mazmo lookups return account 7001."""
    mock_mazmo_for_guests.fetch_user_by_username.return_value = MazmoUserWithId(
        mazmo_user_id=MazmoUserId(ACCOUNT_ID),
        username="alpha_handle",
        displayname="Alpha On Mazmo",
        avatar=None,
        age=33,
        gender=None,
        pronoun=None,
        suspended=False,
        banned=False,
        deleted=False,
    )
    return mock_mazmo_for_guests


def _ban_admin(session: Session) -> User:
    return make_user(session, username="ban_admin", role=PossibleRoles.SITE_ADMIN)


# -- Routes that take a guest_id --------------------------------------------------


GUEST_ID_ROUTES = [
    ("get", "", None),
    ("patch", "", {"displayname": "Renamed From B"}),
    ("patch", "/link-mazmo", {"username": "alpha_handle"}),
    ("patch", "/unlink-mazmo", None),
    ("get", "/displayname-history", None),
]


@pytest.mark.parametrize(("method", "suffix", "body"), GUEST_ID_ROUTES)
def test_guest_of_other_org_returns_404_like_nonexistent_guest(
    client: TestClient,
    two_orgs: TwoOrgs,
    mazmo_account_7001: Any,
    method: str,
    suffix: str,
    body: dict[str, Any] | None,
):
    """
    Verify every route that takes a guest_id answers 404 for a guest of
    another org, with the same text as for a guest that does not exist.

    WHY: a 403, or a different text, would confirm that the guest exists
    in some other organization.
    """
    # Arrange
    base = f"/organizations/{two_orgs.org_b.id}/guests"
    missing_id = uuid.uuid4()
    kwargs: dict[str, Any] = {"headers": two_orgs.staff_b_headers}
    if body is not None:
        kwargs["json"] = body

    # Act
    resp = client.request(method.upper(), f"{base}/{two_orgs.ga.id}{suffix}", **kwargs)
    missing = client.request(method.upper(), f"{base}/{missing_id}{suffix}", **kwargs)

    # Assert
    assert resp.status_code == status.HTTP_404_NOT_FOUND
    assert missing.status_code == status.HTTP_404_NOT_FOUND
    assert A_DISPLAYNAME not in resp.text
    assert str(two_orgs.org_a.id) not in resp.text
    assert resp.json()["detail"].replace(str(two_orgs.ga.id), "<id>") == missing.json()["detail"].replace(
        str(missing_id), "<id>"
    )
    mazmo_account_7001.fetch_user_by_username.assert_not_called()


def test_list_only_shows_own_org(client: TestClient, two_orgs: TwoOrgs, session: Session):
    """Verify the guest list of org B does not include guests of org A."""
    # Arrange
    gb = make_guest(session, org=two_orgs.org_b, mazmo_user_id=None, mazmo_handle=None, displayname="Beta Guest")

    # Act
    resp = client.get(f"/organizations/{two_orgs.org_b.id}/guests/", headers=two_orgs.staff_b_headers)

    # Assert
    assert resp.status_code == status.HTTP_200_OK
    assert [g["id"] for g in resp.json()["guests"]] == [str(gb.id)]
    assert A_DISPLAYNAME not in resp.text


def test_by_handle_only_finds_own_org(client: TestClient, two_orgs: TwoOrgs):
    """Verify a Mazmo handle registered only in org A is not found from org B."""
    resp = client.get(
        f"/organizations/{two_orgs.org_b.id}/guests/by-mazmo-handle/alpha_handle",
        headers=two_orgs.staff_b_headers,
    )

    assert resp.status_code == status.HTTP_404_NOT_FOUND
    assert A_DISPLAYNAME not in resp.text


def test_create_by_mazmo_in_b_when_a_has_account(
    client: TestClient, two_orgs: TwoOrgs, session: Session, mazmo_account_7001: Any
):
    """
    Verify org B can register the Mazmo account that org A already has,
    and a second registration in B conflicts with B's guest only.

    WHY: each org keeps its own guest for the same person.
    """
    # Act
    first = client.post(
        f"/organizations/{two_orgs.org_b.id}/guests/mazmo",
        json={"username": "alpha_handle"},
        headers=two_orgs.staff_b_headers,
    )
    second = client.post(
        f"/organizations/{two_orgs.org_b.id}/guests/mazmo",
        json={"username": "alpha_handle"},
        headers=two_orgs.staff_b_headers,
    )

    # Assert
    assert first.status_code == status.HTTP_201_CREATED
    gb = session.get(Guest, uuid.UUID(first.json()["id"]))
    assert gb is not None
    assert gb.org_id == two_orgs.org_b.id
    assert gb.mazmo_user_id == ACCOUNT_ID

    assert second.status_code == status.HTTP_409_CONFLICT
    detail = second.json()["detail"]
    assert str(gb.id) in detail
    assert "Alpha On Mazmo" in detail
    assert str(two_orgs.ga.id) not in detail
    assert A_DISPLAYNAME not in detail


def test_link_conflict_only_checks_own_org(
    client: TestClient, two_orgs: TwoOrgs, session: Session, mazmo_account_7001: Any
):
    """Verify a manual guest of org B links to account 7001 even though org A has it."""
    # Arrange
    gb = make_guest(session, org=two_orgs.org_b, mazmo_user_id=None, mazmo_handle=None, displayname="Beta Manual")

    # Act
    resp = client.patch(
        f"/organizations/{two_orgs.org_b.id}/guests/{gb.id}/link-mazmo",
        json={"username": "alpha_handle"},
        headers=two_orgs.staff_b_headers,
    )

    # Assert
    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["mazmo_user_id"] == ACCOUNT_ID


def test_unlink_ignores_ban_in_other_org(client: TestClient, two_orgs: TwoOrgs, session: Session):
    """
    Verify a ban in org A does not block unlinking a guest of org B with
    the same Mazmo account, and nothing about A leaks.
    """
    # Arrange
    make_ban(session, org=two_orgs.org_a, guest=two_orgs.ga, banned_by=_ban_admin(session), reason=A_BAN_REASON)
    gb = make_guest(
        session,
        org=two_orgs.org_b,
        mazmo_user_id=MazmoUserId(ACCOUNT_ID),
        mazmo_handle="alpha_handle",
        displayname="Beta",
    )

    # Act
    resp = client.patch(
        f"/organizations/{two_orgs.org_b.id}/guests/{gb.id}/unlink-mazmo",
        headers=two_orgs.staff_b_headers,
    )

    # Assert
    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["mazmo_user_id"] is None
    assert A_BAN_REASON not in resp.text
    assert str(two_orgs.org_a.id) not in resp.text


def test_unlink_blocked_by_ban_in_own_org(client: TestClient, two_orgs: TwoOrgs, session: Session):
    """
    Verify a ban in the guest's own org blocks unlinking, and the message
    carries nothing of the ban that org A has on its own guest.
    """
    # Arrange
    admin = _ban_admin(session)
    make_ban(session, org=two_orgs.org_a, guest=two_orgs.ga, banned_by=admin, reason=A_BAN_REASON)
    gb = make_guest(
        session,
        org=two_orgs.org_b,
        mazmo_user_id=MazmoUserId(ACCOUNT_ID),
        mazmo_handle="alpha_handle",
        displayname="Beta",
    )
    make_ban(session, org=two_orgs.org_b, guest=gb, banned_by=admin, reason="Reason of org B")

    # Act
    resp = client.patch(
        f"/organizations/{two_orgs.org_b.id}/guests/{gb.id}/unlink-mazmo",
        headers=two_orgs.staff_b_headers,
    )

    # Assert
    assert resp.status_code == status.HTTP_409_CONFLICT
    detail = resp.json()["detail"]
    assert str(gb.id) in detail
    assert A_BAN_REASON not in detail
    assert str(two_orgs.org_a.id) not in detail


def test_unlink_keeps_mazmo_profile(client: TestClient, two_orgs: TwoOrgs, session: Session):
    """
    Verify unlinking keeps the Mazmo profile.

    WHY: the profile belongs to the account, and org A's guest still uses it.
    """
    # Arrange
    session.add(MazmoProfile(mazmo_user_id=MazmoUserId(ACCOUNT_ID), age=33))
    gb = make_guest(
        session,
        org=two_orgs.org_b,
        mazmo_user_id=MazmoUserId(ACCOUNT_ID),
        mazmo_handle="alpha_handle",
        displayname="Beta",
    )

    # Act
    resp = client.patch(
        f"/organizations/{two_orgs.org_b.id}/guests/{gb.id}/unlink-mazmo",
        headers=two_orgs.staff_b_headers,
    )

    # Assert
    assert resp.status_code == status.HTTP_200_OK
    session.expire_all()
    profile = session.get(MazmoProfile, ACCOUNT_ID)
    assert profile is not None
    assert profile.age == 33


ANONYMIZED_HASH = "02fb52d32422e1c93478344c2a65f648a503cba3588b396b06d0862fa52163d3"


@pytest.mark.parametrize("action", ["create", "link"])
def test_create_or_link_of_anonymized_account_keeps_shared_profile(
    client: TestClient, two_orgs: TwoOrgs, session: Session, mock_mazmo_for_guests: Any, action: str
):
    """
    Verify create and link in org B keep the profile fields of an account Mazmo anonymized.

    WHY: the profile is shared by account. Writing Mazmo's cleared
    avatar/age/gender/pronoun would wipe what org A shows at the door.
    """
    # Arrange
    session.add(
        MazmoProfile(
            mazmo_user_id=MazmoUserId(ACCOUNT_ID),
            avatar_url="https://a.jpg",
            age=33,
            gender="FEMALE",
            pronoun="FEMALE",
        )
    )
    session.flush()
    mock_mazmo_for_guests.fetch_user_by_username.return_value = MazmoUserWithId(
        mazmo_user_id=MazmoUserId(ACCOUNT_ID),
        username=ANONYMIZED_HASH,
        displayname=ANONYMIZED_HASH,
        avatar=None,
        age=None,
        gender=None,
        pronoun=None,
        suspended=False,
        banned=False,
        deleted=True,
    )

    # Act
    if action == "create":
        resp = client.post(
            f"/organizations/{two_orgs.org_b.id}/guests/mazmo",
            json={"username": "alpha_handle"},
            headers=two_orgs.staff_b_headers,
        )
        expected_status = status.HTTP_201_CREATED
    else:
        gb = make_guest(session, org=two_orgs.org_b, mazmo_user_id=None, mazmo_handle=None, displayname="Beta")
        resp = client.patch(
            f"/organizations/{two_orgs.org_b.id}/guests/{gb.id}/link-mazmo",
            json={"username": "alpha_handle"},
            headers=two_orgs.staff_b_headers,
        )
        expected_status = status.HTTP_200_OK

    # Assert
    assert resp.status_code == expected_status
    session.expire_all()
    profile = session.get(MazmoProfile, ACCOUNT_ID)
    assert profile is not None
    assert (profile.avatar_url, profile.age, profile.gender, profile.pronoun) == (
        "https://a.jpg",
        33,
        "FEMALE",
        "FEMALE",
    )
    assert profile.mazmo_deleted is True


def test_site_admin_unknown_org_returns_404(client: TestClient, site_admin_headers: dict):
    """
    Verify a SITE_ADMIN creating a guest in an org that does not exist gets 404.

    WHY: SITE_ADMIN passes get_org_member for any org_id, so without the
    check the insert would fail on the foreign key with a 500.
    """
    resp = client.post(
        f"/organizations/{uuid.uuid4()}/guests/manual",
        json={"displayname": "Nobody"},
        headers=site_admin_headers,
    )

    assert resp.status_code == status.HTTP_404_NOT_FOUND


def test_non_member_returns_403(client: TestClient, two_orgs: TwoOrgs):
    """Verify a user who is not a member of the org cannot list its guests."""
    resp = client.get(f"/organizations/{two_orgs.org_a.id}/guests/", headers=two_orgs.staff_b_headers)

    assert resp.status_code == status.HTTP_403_FORBIDDEN


def test_guest_events_carry_org(client: TestClient, two_orgs: TwoOrgs, session: Session, mazmo_account_7001: Any):
    """Verify create, rename, link and unlink in org B write events with org_id = B."""
    # Arrange
    base = f"/organizations/{two_orgs.org_b.id}/guests"
    headers = two_orgs.staff_b_headers

    # Act
    created = client.post(f"{base}/manual", json={"displayname": "Beta New"}, headers=headers)
    guest_id = created.json()["id"]
    renamed = client.patch(f"{base}/{guest_id}", json={"displayname": "Beta Renamed"}, headers=headers)
    linked = client.patch(f"{base}/{guest_id}/link-mazmo", json={"username": "alpha_handle"}, headers=headers)
    unlinked = client.patch(f"{base}/{guest_id}/unlink-mazmo", headers=headers)

    # Assert
    assert [r.status_code for r in (created, renamed, linked, unlinked)] == [201, 200, 200, 200]
    events = session.exec(select(EventLog).where(EventLog.guest_id == uuid.UUID(guest_id))).all()
    assert sorted(e.event_type for e in events) == sorted(
        [
            EventType.GUEST_CREATED,
            EventType.GUEST_DISPLAYNAME_CHANGED,
            EventType.GUEST_MAZMO_LINKED,
            EventType.GUEST_DISPLAYNAME_CHANGED,
            EventType.GUEST_MAZMO_UNLINKED,
        ]
    )
    assert {e.org_id for e in events} == {two_orgs.org_b.id}


def test_profile_response_has_no_synced_at(client: TestClient, two_orgs: TwoOrgs, session: Session):
    """
    Verify the Mazmo profile in a guest response has no synced_at.

    WHY: the profile is shared between orgs, so synced_at would tell one
    org when another org synced a meetup with this person.
    """
    # Arrange
    session.add(MazmoProfile(mazmo_user_id=MazmoUserId(ACCOUNT_ID), age=33))
    gb = make_guest(
        session,
        org=two_orgs.org_b,
        mazmo_user_id=MazmoUserId(ACCOUNT_ID),
        mazmo_handle="alpha_handle",
        displayname="Beta",
    )

    # Act
    resp = client.get(f"/organizations/{two_orgs.org_b.id}/guests/{gb.id}", headers=two_orgs.staff_b_headers)

    # Assert
    assert resp.status_code == status.HTTP_200_OK
    profile = resp.json()["mazmo_profile"]
    assert profile is not None
    assert profile["age"] == 33
    assert "synced_at" not in profile


# -- Other routes that take a guest_id, and the event log -----------------------


@pytest.fixture()
def admin_b_headers(client: TestClient, session: Session, two_orgs: TwoOrgs) -> dict[str, str]:
    """Headers of an ADMIN member of org B only."""
    admin_b = make_user(session, username="admin_b", role=PossibleRoles.USER)
    make_org_member(session, org=two_orgs.org_b, user=admin_b, role=OrgRole.ADMIN)
    return get_auth_headers(client, "admin_b", "a-very-secure-passphrase")


def test_guest_meetups_of_other_org_returns_404(client: TestClient, two_orgs: TwoOrgs):
    """Verify listing the meetups of a guest of org A through org B answers 404 without leaking."""
    resp = client.get(
        f"/organizations/{two_orgs.org_b.id}/guests/{two_orgs.ga.id}/meetups", headers=two_orgs.staff_b_headers
    )

    assert resp.status_code == status.HTTP_404_NOT_FOUND
    assert A_DISPLAYNAME not in resp.text
    assert str(two_orgs.org_a.id) not in resp.text


@pytest.mark.parametrize("action", ["ban", "unban"])
def test_ban_routes_of_other_org_guest_return_404(
    client: TestClient, session: Session, two_orgs: TwoOrgs, admin_b_headers: dict[str, str], action: str
):
    """
    Verify ban and unban of a guest of org A through org B answer 404, even
    when org A has banned that guest, and nothing about the ban leaks.
    """
    # Arrange
    make_ban(session, org=two_orgs.org_a, guest=two_orgs.ga, banned_by=_ban_admin(session), reason=A_BAN_REASON)

    # Act
    resp = client.patch(
        f"/organizations/{two_orgs.org_b.id}/guests/{two_orgs.ga.id}/{action}",
        json={"reason": "Trying across orgs"} if action == "ban" else None,
        headers=admin_b_headers,
    )

    # Assert
    assert resp.status_code == status.HTTP_404_NOT_FOUND
    assert A_DISPLAYNAME not in resp.text
    assert A_BAN_REASON not in resp.text
    assert str(two_orgs.org_a.id) not in resp.text
    assert session.exec(select(EventLog).where(EventLog.org_id == two_orgs.org_b.id)).all() == []


def test_guest_events_of_other_org_returns_404(client: TestClient, two_orgs: TwoOrgs):
    """Verify the events of a guest of org A cannot be read through org B."""
    resp = client.get(
        f"/organizations/{two_orgs.org_b.id}/events/guests/{two_orgs.ga.id}", headers=two_orgs.staff_b_headers
    )

    assert resp.status_code == status.HTTP_404_NOT_FOUND
    assert A_DISPLAYNAME not in resp.text
    assert str(two_orgs.org_a.id) not in resp.text


def test_walkin_of_other_org_guest_returns_404(client: TestClient, session: Session, two_orgs: TwoOrgs):
    """Verify a guest of org A cannot be added as a walk-in to a meetup of org B."""
    # Arrange
    meetup_b = make_meetup(session, org=two_orgs.org_b)

    # Act
    resp = client.post(
        f"/organizations/{two_orgs.org_b.id}/meetups/{meetup_b.id}/guests/{two_orgs.ga.id}/add-walkin",
        headers=two_orgs.staff_b_headers,
    )

    # Assert
    assert resp.status_code == status.HTTP_404_NOT_FOUND
    assert A_DISPLAYNAME not in resp.text
    assert str(two_orgs.org_a.id) not in resp.text


def test_event_log_only_shows_own_org_events(
    client: TestClient, session: Session, two_orgs: TwoOrgs, admin_b_headers: dict[str, str]
):
    """
    Verify an event of a guest of org A does not appear in the log of org B,
    even when B has a guest with the same Mazmo account and a ban of its own.

    WHY: the log used to include global guest events of any guest related to
    the org, which would show another org's data.
    """
    # Arrange
    session.add(
        EventLog(
            event_type=EventType.GUEST_DISPLAYNAME_CHANGED,
            actor_id=None,
            guest_id=two_orgs.ga.id,
            org_id=two_orgs.org_a.id,
            reason=A_DISPLAYNAME,
        )
    )
    gb = make_guest(
        session,
        org=two_orgs.org_b,
        mazmo_user_id=MazmoUserId(ACCOUNT_ID),
        mazmo_handle="alpha_handle",
        displayname="Beta",
    )
    make_ban(session, org=two_orgs.org_b, guest=gb, banned_by=_ban_admin(session), reason="Reason of org B")
    session.add(EventLog(event_type=EventType.BAN, actor_id=None, guest_id=gb.id, org_id=two_orgs.org_b.id))
    session.flush()

    # Act
    resp = client.get(f"/organizations/{two_orgs.org_b.id}/events/", headers=admin_b_headers)

    # Assert
    assert resp.status_code == status.HTTP_200_OK
    body = resp.json()
    assert body["total"] == 1
    assert [e["event_type"] for e in body["events"]] == ["BAN"]
    assert A_DISPLAYNAME not in resp.text


def _walkin_with_commit_error(
    client: TestClient,
    session: Session,
    two_orgs: TwoOrgs,
    monkeypatch: pytest.MonkeyPatch,
    constraint_name: str,
):
    """POST a walk-in of a guest of org B whose commit raises an IntegrityError on `constraint_name`."""
    meetup_b = make_meetup(session, org=two_orgs.org_b)
    gb = make_guest(session, org=two_orgs.org_b, mazmo_user_id=None, mazmo_handle=None, displayname="Beta Walkin")
    real_commit = session.commit

    def failing_commit() -> None:
        orig = SimpleNamespace(diag=SimpleNamespace(constraint_name=constraint_name))
        raise IntegrityError("INSERT INTO meetup_rsvps", {}, orig)  # type: ignore[arg-type]

    monkeypatch.setattr(session, "commit", failing_commit)
    # The route rolls back, which would end the test transaction: keep that out of the way.
    monkeypatch.setattr(session, "rollback", lambda: None)
    try:
        return client.post(
            f"/organizations/{two_orgs.org_b.id}/meetups/{meetup_b.id}/guests/{gb.id}/add-walkin",
            headers=two_orgs.staff_b_headers,
        )
    finally:
        monkeypatch.setattr(session, "commit", real_commit)


def test_walkin_integrity_error_409_for_pkey(
    client: TestClient, session: Session, two_orgs: TwoOrgs, monkeypatch: pytest.MonkeyPatch
):
    """Verify a violation of meetup_rsvps_pkey at commit (concurrent walk-in) becomes a 409."""
    resp = _walkin_with_commit_error(client, session, two_orgs, monkeypatch, "meetup_rsvps_pkey")

    assert resp.status_code == status.HTTP_409_CONFLICT
    assert "concurrent request" in resp.json()["detail"]


def test_walkin_integrity_error_other_constraint_is_reraised(
    client: TestClient, session: Session, two_orgs: TwoOrgs, monkeypatch: pytest.MonkeyPatch
):
    """
    Verify an integrity error on fk_meetup_rsvps_guest_org is not reported
    as a duplicate walk-in: it is a bug, so it is re-raised (a 500 in
    production) and no 409 naming the guest is built.

    WHY: with a composite FK, a 409 "already has an RSVP" would hide a guest of
    another org reaching the insert.
    """
    with pytest.raises(IntegrityError) as exc_info:
        _walkin_with_commit_error(client, session, two_orgs, monkeypatch, "fk_meetup_rsvps_guest_org")

    assert "Beta Walkin" not in str(exc_info.value)
