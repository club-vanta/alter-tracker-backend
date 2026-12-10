"""
Tests for the Mazmo profile: the MazmoProfile table (global, keyed by
mazmo_user_id), its exposure via GuestPublic.mazmo_profile, and how
link-mazmo/unlink-mazmo/sync populate it. unlink-mazmo keeps it.

Sync-specific tests live in tests/test_sync.py (integration, via
TestClient), matching where the rest of the sync test suite already
lives - the same convention tests/test_guest_displayname_history.py's
own docstring documents for that sibling feature.

Unit tests for MazmoUserEntry's new fields and
MazmoClient.fetch_user_by_username()'s unified parsing live in
tests/test_mazmo.py, alongside the rest of the Mazmo client test suite.
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlmodel import Session, select

from app.domain_types import MazmoUserId
from app.models.models import MazmoProfile, Meetup, Organization
from tests.conftest import make_ban, make_guest, make_org, make_org_member

CINDY_MAZMO_USER_ID = 39119  # the account mock_mazmo_for_guests returns

# -- MazmoProfile table ------------------------------------------------------------


def test_mazmo_profile_round_trips_through_the_database(session: Session):
    """
    Sanity check: a MazmoProfile row can be created, flushed, and read
    back with all fields intact, keyed by mazmo_user_id as its own PK.
    """
    now = datetime.now(UTC)
    profile = MazmoProfile(
        mazmo_user_id=MazmoUserId(999),
        avatar_url="https://cdn.mazmo.net/avatars/999/default.jpg",
        age=42,
        gender="nonbinary",
        pronoun="they/them",
        mazmo_suspended=True,
        mazmo_banned=False,
        synced_at=now,
    )
    session.add(profile)
    session.flush()

    fetched = session.get(MazmoProfile, 999)
    assert fetched is not None
    assert fetched.mazmo_user_id == 999
    assert fetched.avatar_url == "https://cdn.mazmo.net/avatars/999/default.jpg"
    assert fetched.age == 42
    assert fetched.gender == "nonbinary"
    assert fetched.pronoun == "they/them"
    assert fetched.mazmo_suspended is True
    assert fetched.mazmo_banned is False


# -- PATCH .../guests/{id}/link-mazmo populates MazmoProfile ----------------------


def test_link_mazmo_creates_mazmo_profile_from_lookup_response(
    client: TestClient, org_staff_headers: dict, session: Session, org: Organization, mock_mazmo_for_guests
):
    """
    Verify link-mazmo populates MazmoProfile from the lookup response
    already in memory, with no second call to Mazmo.
    """
    guest = make_guest(session, mazmo_user_id=None, mazmo_handle=None, displayname="Nombre Manual")

    resp = client.patch(
        f"/organizations/{org.id}/guests/{guest.id}/link-mazmo",
        json={"username": "cindydark"},
        headers=org_staff_headers,
    )

    assert resp.status_code == status.HTTP_200_OK
    profile = session.get(MazmoProfile, CINDY_MAZMO_USER_ID)
    assert profile is not None
    assert profile.avatar_url == "https://cdn.mazmo.net/avatars/39119/default.jpg"
    assert profile.age == 29
    assert profile.gender == "female"
    assert profile.pronoun == "she/her"
    assert profile.mazmo_suspended is False
    assert profile.mazmo_banned is False
    mock_mazmo_for_guests.fetch_user_by_username.assert_called_once()


def test_link_mazmo_updates_profile_that_another_org_created(
    client: TestClient, org_staff_headers: dict, session: Session, org: Organization, mock_mazmo_for_guests
):
    """
    Verify link-mazmo overwrites an existing MazmoProfile row instead of
    failing on the primary key.

    WHY: the profile is global by account, so another org's guest may
    have created it already.
    """
    other_org = make_org(session, name="Other Org", slug="other-org")
    make_guest(session, org=other_org, mazmo_user_id=CINDY_MAZMO_USER_ID, mazmo_handle="cindydark")
    session.add(MazmoProfile(mazmo_user_id=MazmoUserId(CINDY_MAZMO_USER_ID), age=20))
    guest = make_guest(session, mazmo_user_id=None, mazmo_handle=None, displayname="Nombre Manual")

    resp = client.patch(
        f"/organizations/{org.id}/guests/{guest.id}/link-mazmo",
        json={"username": "cindydark"},
        headers=org_staff_headers,
    )

    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["mazmo_profile"]["age"] == 29
    session.expire_all()
    profiles = session.exec(select(MazmoProfile).where(MazmoProfile.mazmo_user_id == CINDY_MAZMO_USER_ID)).all()
    assert [p.age for p in profiles] == [29]


# -- POST .../guests/mazmo creates MazmoProfile ------------------------------------


def test_create_guest_from_mazmo_creates_mazmo_profile(
    client: TestClient, org_staff_headers: dict, session: Session, org: Organization, mock_mazmo_for_guests
):
    """
    Verify creating a guest from a Mazmo username (POST .../guests/mazmo)
    also creates MazmoProfile in the same commit as the Guest and
    EventLog(GUEST_CREATED, ...) rows, using the same lookup response
    already in memory - no extra call to Mazmo.
    """
    resp = client.post(
        f"/organizations/{org.id}/guests/mazmo", json={"username": "cindydark"}, headers=org_staff_headers
    )

    assert resp.status_code == status.HTTP_201_CREATED
    assert resp.json()["mazmo_user_id"] == CINDY_MAZMO_USER_ID

    profile = session.get(MazmoProfile, CINDY_MAZMO_USER_ID)
    assert profile is not None
    assert profile.avatar_url == "https://cdn.mazmo.net/avatars/39119/default.jpg"
    assert profile.age == 29
    assert profile.gender == "female"
    assert profile.pronoun == "she/her"
    assert profile.mazmo_suspended is False
    assert profile.mazmo_banned is False
    mock_mazmo_for_guests.fetch_user_by_username.assert_called_once()


# -- PATCH .../guests/{id}/unlink-mazmo keeps MazmoProfile -------------------------


def test_unlink_mazmo_keeps_mazmo_profile(
    client: TestClient, org_staff_headers: dict, session: Session, org: Organization
):
    """
    Verify unlink-mazmo keeps the account's MazmoProfile row, and the
    unlinked guest no longer shows it.

    WHY: the profile belongs to the Mazmo account, and guests of other
    orgs may use it.
    """
    guest = make_guest(session, mazmo_user_id=555, mazmo_handle="tobeunlinked")
    session.add(MazmoProfile(mazmo_user_id=MazmoUserId(555), age=40))
    session.flush()

    resp = client.patch(f"/organizations/{org.id}/guests/{guest.id}/unlink-mazmo", headers=org_staff_headers)

    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["mazmo_profile"] is None
    session.expire_all()
    profile = session.get(MazmoProfile, 555)
    assert profile is not None
    assert profile.age == 40


def test_unlink_mazmo_on_guest_without_profile_row_succeeds(
    client: TestClient, org_staff_headers: dict, session: Session, org: Organization
):
    """
    Verify unlinking a guest that was linked but never synced (so its
    account has no MazmoProfile row yet) does not fail.
    """
    guest = make_guest(session, mazmo_user_id=556, mazmo_handle="neversynced")

    resp = client.patch(f"/organizations/{org.id}/guests/{guest.id}/unlink-mazmo", headers=org_staff_headers)

    assert resp.status_code == status.HTTP_200_OK
    assert session.get(MazmoProfile, 556) is None


# -- Exposure in GuestPublic ------------------------------------------------------


def test_guest_detail_response_includes_mazmo_profile_when_linked_and_synced(
    client: TestClient, org_staff_headers: dict, session: Session, org: Organization
):
    """Verify GET .../guests/{id} includes mazmo_profile when it has been synced."""
    guest = make_guest(session, mazmo_user_id=601, mazmo_handle="synced_guest")
    session.add(
        MazmoProfile(
            mazmo_user_id=MazmoUserId(601),
            avatar_url="https://cdn.mazmo.net/avatars/601/default.jpg",
            age=33,
            gender="male",
            pronoun="he/him",
            mazmo_suspended=False,
            mazmo_banned=False,
        )
    )
    session.flush()

    resp = client.get(f"/organizations/{org.id}/guests/{guest.id}", headers=org_staff_headers)

    assert resp.status_code == status.HTTP_200_OK
    profile = resp.json()["mazmo_profile"]
    assert profile is not None
    assert profile["avatar_url"] == "https://cdn.mazmo.net/avatars/601/default.jpg"
    assert profile["age"] == 33
    assert profile["gender"] == "male"
    assert profile["pronoun"] == "he/him"
    assert profile["mazmo_suspended"] is False
    assert profile["mazmo_banned"] is False


def test_guest_detail_response_mazmo_profile_null_when_not_linked_to_mazmo(
    client: TestClient, org_staff_headers: dict, session: Session, org: Organization
):
    """Verify mazmo_profile is null for a guest with no Mazmo account at all."""
    guest = make_guest(session, mazmo_user_id=None, mazmo_handle=None, displayname="Sin Mazmo")

    resp = client.get(f"/organizations/{org.id}/guests/{guest.id}", headers=org_staff_headers)

    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["mazmo_profile"] is None


def test_guest_detail_response_mazmo_profile_null_when_linked_but_not_yet_synced(
    client: TestClient, org_staff_headers: dict, session: Session, org: Organization
):
    """
    Verify mazmo_profile is null for a guest that IS linked
    (mazmo_user_id set) but has never gone through a sync or link-mazmo
    that would have created its MazmoProfile row.

    WHY: Distinct edge case from "not linked at all" - both produce the
    same null in the API, but for different reasons.
    """
    guest = make_guest(session, mazmo_user_id=602, mazmo_handle="linked_not_synced")

    resp = client.get(f"/organizations/{org.id}/guests/{guest.id}", headers=org_staff_headers)

    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["mazmo_profile"] is None


def test_guest_list_response_does_not_trigger_n_plus_1_for_mazmo_profile(
    client: TestClient, org_staff_headers: dict, session: Session, org: Organization
):
    """
    Verify GET .../guests/ loads mazmo_profile for every guest via a single
    extra query (selectinload), not one query per guest.
    """
    for i in range(700, 706):
        make_guest(session, mazmo_user_id=i, mazmo_handle=f"guest{i}")
        session.add(MazmoProfile(mazmo_user_id=MazmoUserId(i), age=i - 600))
    session.flush()

    # NOTE: deliberately not `from tests.conftest import test_engine` (as a
    # literal reading of the plan for this test might suggest) - this
    # project's tests/ has no __init__.py, so pytest's own conftest.py
    # discovery loads it as top-level module `conftest`, while an explicit
    # `tests.conftest` import (enabled by pytest.ini's `pythonpath = .`)
    # loads a second, distinct module object with its own `test_engine`
    # Engine instance and connection pool. Listening on that second engine
    # never sees traffic from the `session`/`client` fixtures, which are
    # bound to the first. session.get_bind() sidesteps the whole problem by
    # asking the session itself which Connection/Engine it is actually using.
    engine = session.get_bind().engine
    statements: list[str] = []

    def _listener(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", _listener)
    try:
        resp = client.get(f"/organizations/{org.id}/guests/", headers=org_staff_headers)
    finally:
        event.remove(engine, "before_cursor_execute", _listener)

    assert resp.status_code == status.HTTP_200_OK
    profile_statements = [s for s in statements if "mazmo_profiles" in s.lower()]
    assert len(profile_statements) == 1


# -- E2E lifecycle -----------------------------------------------------------------


def test_link_sync_unlink_mazmo_profile_lifecycle_end_to_end(
    client: TestClient,
    org_staff_headers: dict,
    admin_headers: dict,
    session: Session,
    org: Organization,
    meetup: Meetup,
    mock_mazmo_for_guests,
    mock_mazmo: AsyncMock,
):
    """
    Full lifecycle: manual guest -> link-mazmo populates profile -> GET
    reflects it -> sync updates it in place -> GET reflects the update
    -> unlink-mazmo keeps the row -> GET reflects null (the guest no
    longer has the account), other guest fields untouched.
    """
    # 1. Manual guest, no Mazmo link.
    guest = make_guest(session, mazmo_user_id=None, mazmo_handle=None, displayname="Manual Guest")

    # 2. link-mazmo against a full Mazmo profile.
    resp = client.patch(
        f"/organizations/{org.id}/guests/{guest.id}/link-mazmo",
        json={"username": "cindydark"},
        headers=org_staff_headers,
    )
    assert resp.status_code == status.HTTP_200_OK

    # 3. GET detail -> mazmo_profile populated from the lookup.
    resp = client.get(f"/organizations/{org.id}/guests/{guest.id}", headers=org_staff_headers)
    profile = resp.json()["mazmo_profile"]
    assert profile is not None
    assert profile["age"] == 29
    assert profile["mazmo_suspended"] is False

    # 4. A sync reports this same Mazmo user (id 39119) with a new age
    # and suspended=True.
    mock_mazmo.fetch_rsvps.return_value = {
        39119: SimpleNamespace(userId=39119, joinedAt=datetime(2026, 4, 1, tzinfo=UTC)),
    }
    mock_mazmo.fetch_users.return_value = {
        39119: SimpleNamespace(
            username="cindydark",
            displayname="Lissandra",
            avatar=SimpleNamespace(default="https://cdn.mazmo.net/avatars/39119/default.jpg"),
            age=31,
            gender="female",
            pronoun="she/her",
            suspended=True,
            banned=False,
            deleted=False,
        ),
    }
    resp = client.post(f"/organizations/{meetup.org_id}/meetups/{meetup.id}/sync", headers=admin_headers)
    assert resp.status_code == status.HTTP_200_OK

    all_profiles = session.exec(select(MazmoProfile).where(MazmoProfile.mazmo_user_id == CINDY_MAZMO_USER_ID)).all()
    assert len(all_profiles) == 1

    # 5. GET detail again -> updated values reflected, no duplicate row.
    resp = client.get(f"/organizations/{org.id}/guests/{guest.id}", headers=org_staff_headers)
    profile = resp.json()["mazmo_profile"]
    assert profile["age"] == 31
    assert profile["mazmo_suspended"] is True

    # 6. unlink-mazmo.
    resp = client.patch(f"/organizations/{org.id}/guests/{guest.id}/unlink-mazmo", headers=org_staff_headers)
    assert resp.status_code == status.HTTP_200_OK

    # 7. GET detail once more -> mazmo_profile is null, displayname (set
    # by the sync in step 4) is unaffected.
    resp = client.get(f"/organizations/{org.id}/guests/{guest.id}", headers=org_staff_headers)
    data = resp.json()
    assert data["mazmo_profile"] is None
    assert data["displayname"] == "Lissandra"
    session.expire_all()
    assert session.get(MazmoProfile, CINDY_MAZMO_USER_ID) is not None


# -- BannedGuestPublic.mazmo_profile ------------------------------------------------


def test_list_banned_guests_includes_mazmo_profile(
    client: TestClient, staff_headers: dict, session: Session, admin_user, staff_user, org: Organization
):
    """
    Verify that the org banned list exposes each guest's Mazmo profile snapshot.

    WHY: The frontend's banned tab shows avatars, same as every other guest list.
    """
    make_org_member(session, org=org, user=staff_user)
    synced = make_guest(session, mazmo_user_id=801, mazmo_handle="banned_synced")
    session.add(MazmoProfile(mazmo_user_id=MazmoUserId(801), avatar_url="https://cdn.mazmo.net/a/801.jpg", age=30))
    manual = make_guest(session, mazmo_user_id=None, mazmo_handle=None, displayname="Manual Banned")
    make_ban(session, org=org, guest=synced, banned_by=admin_user)
    make_ban(session, org=org, guest=manual, banned_by=admin_user)
    session.flush()

    resp = client.get(f"/organizations/{org.id}/guests/banned", headers=staff_headers)

    assert resp.status_code == status.HTTP_200_OK
    by_id = {g["id"]: g for g in resp.json()["guests"]}
    assert by_id[str(synced.id)]["mazmo_profile"]["avatar_url"] == "https://cdn.mazmo.net/a/801.jpg"
    assert by_id[str(synced.id)]["mazmo_profile"]["age"] == 30
    assert by_id[str(manual.id)]["mazmo_profile"] is None


def test_ban_guest_response_includes_mazmo_profile(
    client: TestClient, admin_headers: dict, session: Session, org: Organization
):
    """
    Verify that the ban endpoint's BannedGuestPublic response carries mazmo_profile.

    WHY: The frontend can render the newly banned row without refetching the list.
    """
    guest = make_guest(session, mazmo_user_id=802, mazmo_handle="to_ban")
    session.add(MazmoProfile(mazmo_user_id=MazmoUserId(802), avatar_url="https://cdn.mazmo.net/a/802.jpg"))
    session.flush()

    resp = client.patch(
        f"/organizations/{org.id}/guests/{guest.id}/ban",
        json={"reason": "Testing mazmo_profile on ban"},
        headers=admin_headers,
    )

    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["mazmo_profile"]["avatar_url"] == "https://cdn.mazmo.net/a/802.jpg"
