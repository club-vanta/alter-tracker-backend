"""
API tokens on the guests router (token scopes PR D, spec 3.2, 6.3, 8.2, 10.1, 11, 15.1).

The route table, the per-permission walk, the other-org 403 and the USER_ONLY 401 live in
tests/test_route_permissions.py and tests/test_token_org_routes.py and cover these routes too.
Here: what a token writes (every event and history row names the token and never a user),
contact (read with contact:read, written with contact:edit), merges, and the external quota
of the Mazmo routes.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import structlog
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlmodel import Session, col, select
from structlog.testing import capture_logs

from app.core.config import Settings, get_settings
from app.domain_types.types import MazmoUserId
from app.main import app
from app.models.models import (
    EventLog,
    EventType,
    Guest,
    GuestDisplaynameHistory,
    GuestDisplaynameSource,
    MeetupRsvp,
    Organization,
    OrganizationBan,
    OrgApiToken,
    User,
)
from app.services.api_tokens import generate_secret, hash_secret
from app.services.mazmo import MazmoAvatarEntry, MazmoUserWithId
from tests.conftest import make_rsvp
from tests.test_route_permissions import PHONE, Actor, World, _describe
from tests.test_token_org_routes import _bearer

TOKEN_NAME = "Integracion"
TYPED_REASON = "acosa, su tel es 11 5555-1234"
GUEST_EDIT = ("guests:edit",)
CONTACT_EDIT = ("guests:edit", "contact:edit")


@pytest.fixture
def world(
    client: TestClient,
    session: Session,
    org: Organization,
    site_admin_user: User,
    mock_mazmo_for_guests,
    mock_mazmo_for_meetups,
) -> World:
    return World(client, session, org, site_admin_user)


def _org(world: World) -> str:
    return f"/organizations/{world.org.id}"


def _token(world: World) -> OrgApiToken:
    return world.session.exec(select(OrgApiToken).where(OrgApiToken.name == TOKEN_NAME)).one()


def _mazmo_user(mazmo_user_id: int, username: str, displayname: str) -> MazmoUserWithId:
    return MazmoUserWithId(
        mazmo_user_id=MazmoUserId(mazmo_user_id),
        username=username,
        displayname=displayname,
        avatar=MazmoAvatarEntry(default=f"https://cdn.mazmo.net/avatars/{mazmo_user_id}/default.jpg"),
        age=30,
        gender="female",
        pronoun="she/her",
        suspended=False,
        banned=False,
        deleted=False,
    )


def _max_ids(world: World) -> tuple[int, int]:
    """The last EventLog and GuestDisplaynameHistory ids: what a test writes comes after them."""
    events = world.session.exec(select(col(EventLog.id))).all()
    history = world.session.exec(select(col(GuestDisplaynameHistory.id))).all()
    return max(events, default=0), max(history, default=0)


# -- Writes by a token --


def test_every_guest_write_by_token_names_the_token_and_no_user(world: World, mock_mazmo_for_guests: AsyncMock):
    """
    Verify that creating (by Mazmo and by hand), linking with a new displayname, unlinking, editing name,
    phone and Telegram, and merging by token write events and history rows that name the token and no user.

    WHY: an EventLog(actor_id=staff.id) or a history row left with a user would credit a person with a
    token's action (spec 11); each history row satisfies ck_guest_displayname_history_one_actor.
    """
    # Arrange
    headers = _bearer(world, *CONTACT_EDIT, "merges:edit")
    org = _org(world)
    before_event, before_history = _max_ids(world)

    # Act
    mock_mazmo_for_guests.fetch_user_by_username.return_value = _mazmo_user(81001, "nueva", "Nueva")
    responses = [world.client.post(f"{org}/guests/mazmo", json={"username": "nueva"}, headers=headers)]
    responses.append(world.client.post(f"{org}/guests/manual", json={"displayname": "Sin cuenta"}, headers=headers))
    mock_mazmo_for_guests.fetch_user_by_username.return_value = _mazmo_user(81002, "otra", "Otro en Mazmo")
    responses.append(
        world.client.patch(f"{org}/guests/{world.other.id}/link-mazmo", json={"username": "otra"}, headers=headers)
    )
    responses.append(world.client.patch(f"{org}/guests/{world.other.id}/unlink-mazmo", headers=headers))
    responses.append(
        world.client.patch(
            f"{org}/guests/{world.walkin.id}",
            json={"displayname": "Walk-in nuevo", "phone": "+5491166667777", "telegram_username": "walk_tg"},
            headers=headers,
        )
    )
    responses.append(
        world.client.post(
            f"{org}/guests/{world.walkin.id}/merge", json={"absorb_id": str(world.duplicate.id)}, headers=headers
        )
    )

    # Assert
    for response in responses:
        assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED), _describe(response)
    token_id = _token(world).id
    world.session.expire_all()
    events = world.session.exec(select(EventLog).where(col(EventLog.id) > before_event)).all()
    history = world.session.exec(
        select(GuestDisplaynameHistory).where(col(GuestDisplaynameHistory.id) > before_history)
    ).all()
    assert {(e.actor_id, e.actor_token_id) for e in events} == {(None, token_id)}
    assert {e.event_type for e in events} == {
        EventType.GUEST_CREATED,
        EventType.GUEST_MAZMO_LINKED,
        EventType.GUEST_DISPLAYNAME_CHANGED,
        EventType.GUEST_MAZMO_UNLINKED,
        EventType.GUEST_PHONE_CHANGED,
        EventType.GUEST_TELEGRAM_CHANGED,
        EventType.GUESTS_MERGED,
    }
    assert {(h.actor_id, h.actor_token_id) for h in history} == {(None, token_id)}
    assert sorted(h.source for h in history) == sorted(
        [
            GuestDisplaynameSource.MAZMO_LINK,
            GuestDisplaynameSource.MANUAL_EDIT,
            GuestDisplaynameSource.MAZMO_LINK,
            GuestDisplaynameSource.MANUAL_EDIT,
        ]
    )


def test_displayname_history_route_shows_the_token_of_a_token_edit(world: World):
    """
    Verify that a token's displayname edit appears in the history route with the token and no user.

    WHY: Velvet shows who renamed a guest; a token entry must not read as a sync.
    """
    # Arrange
    headers = _bearer(world, *GUEST_EDIT)
    url = f"{_org(world)}/guests/{world.walkin.id}"
    assert world.client.patch(url, json={"displayname": "Otro nombre"}, headers=headers).status_code == 200

    # Act
    response = world.client.get(f"{url}/displayname-history", headers=headers)

    # Assert
    assert response.status_code == status.HTTP_200_OK, _describe(response)
    newest = response.json()["history"][0]
    assert newest["displayname"] == "Otro nombre"
    assert newest["actor"] is None
    assert newest["actor_token"] == {"id": str(_token(world).id), "name": TOKEN_NAME}


def test_guest_write_logs_carry_the_token_and_not_a_staff_name(world: World):
    """
    Verify that the log of a token's guest edit has actor_kind=token and the token's name, and no staff key.

    WHY: OCI Logging queries filter by staff=; a token must be told apart there (spec 12).
    """
    with capture_logs(processors=[structlog.contextvars.merge_contextvars]) as logs:
        response = world.client.patch(
            f"{_org(world)}/guests/{world.walkin.id}", json={"displayname": "Log"}, headers=_bearer(world, *GUEST_EDIT)
        )

    assert response.status_code == status.HTTP_200_OK
    [entry] = [e for e in logs if e["event"] == "Guest updated"]
    assert entry["actor_kind"] == "token"
    assert entry["token_name"] == TOKEN_NAME
    assert "staff" not in entry


# -- Contact --

CONTACT_WRITES = [
    pytest.param("POST", "/guests/manual", {"displayname": "Nueva", "instagram_username": "ig_nueva"}, id="manual"),
    pytest.param("POST", "/guests/mazmo", {"username": "nueva", "instagram_username": "ig_nueva"}, id="mazmo"),
    pytest.param("PATCH", "/guests/{guest}", {"phone": "+5491166667777"}, id="phone"),
    pytest.param("PATCH", "/guests/{guest}", {"phone": None}, id="phone-null"),
    pytest.param("PATCH", "/guests/{guest}", {"instagram_username": "ig_nueva"}, id="instagram"),
    pytest.param("PATCH", "/guests/{guest}", {"telegram_username": "tg_nueva"}, id="telegram"),
    pytest.param("PATCH", "/guests/{guest}", {"instagram_username": None}, id="instagram-null"),
    pytest.param("PATCH", "/guests/{guest}", {"telegram_username": None}, id="telegram-null"),
]


@pytest.mark.parametrize(("method", "path", "body"), CONTACT_WRITES)
def test_token_without_contact_edit_cannot_write_contact(
    world: World, mock_mazmo_for_guests: AsyncMock, method: str, path: str, body: dict
):
    """
    Verify that a token with guests:edit and without contact:edit gets 403 contact_admin_only for sending
    phone, Instagram or Telegram (null included), and that nothing is written.

    WHY: only contact:edit writes contact data (spec 8.2); guests:edit alone is a door app's edit.
    """
    # Arrange
    mock_mazmo_for_guests.fetch_user_by_username.return_value = _mazmo_user(81001, "nueva", "Nueva")
    world.guest.telegram_username = "cindy_tg"
    world.session.add(world.guest)
    world.session.flush()
    before_event, _ = _max_ids(world)

    # Act
    response = world.client.request(
        method,
        _org(world) + path.format(guest=world.guest.id),
        json=body,
        headers=_bearer(world, *GUEST_EDIT, "contact:read"),
    )

    # Assert
    assert response.status_code == status.HTTP_403_FORBIDDEN, _describe(response)
    assert response.json() == {"detail": "contact_admin_only"}
    world.session.expire_all()
    assert world.session.exec(select(EventLog).where(col(EventLog.id) > before_event)).all() == []
    assert (
        world.session.exec(select(Guest).where(Guest.org_id == world.org.id, Guest.displayname == "Nueva")).all() == []
    )
    guest = world.session.get(Guest, world.guest.id)
    assert guest is not None
    assert (guest.phone, guest.instagram_username, guest.telegram_username) == (PHONE, "nube", "cindy_tg")


@pytest.mark.parametrize(("method", "path", "body"), CONTACT_WRITES)
def test_token_with_contact_edit_writes_contact(
    world: World, mock_mazmo_for_guests: AsyncMock, method: str, path: str, body: dict
):
    """
    Verify that the same calls with contact:edit succeed and return what was written.

    WHY: the check above would pass with a route that rejects every token; this proves contact:edit opens it.
    """
    mock_mazmo_for_guests.fetch_user_by_username.return_value = _mazmo_user(81001, "nueva", "Nueva")
    # Every contact field set, so each null case clears something real.
    world.guest.telegram_username = "cindy_tg"
    world.session.add(world.guest)
    world.session.flush()

    response = world.client.request(
        method, _org(world) + path.format(guest=world.guest.id), json=body, headers=_bearer(world, *CONTACT_EDIT)
    )

    assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED), _describe(response)
    for key, value in body.items():
        if key != "username":
            assert response.json()[key] == value


def _guest_reads(world: World, headers: dict[str, str]) -> str:
    """Every guests:read route, as one text."""
    org = _org(world)
    world.guest.telegram_username = "cindy_tg"
    world.session.add(world.guest)
    world.session.flush()
    responses = [
        world.client.get(f"{org}/guests/", headers=headers),
        world.client.get(f"{org}/guests/?q=cindy", headers=headers),
        world.client.get(f"{org}/guests/{world.guest.id}", headers=headers),
        world.client.get(f"{org}/guests/by-mazmo-handle/cindydark", headers=headers),
        world.client.get(f"{org}/guests/{world.guest.id}/displayname-history", headers=headers),
    ]
    for response in responses:
        assert response.status_code == status.HTTP_200_OK, _describe(response)
    return " ".join(response.text for response in responses)


def test_token_without_contact_read_reads_no_contact(world: World):
    """
    Verify that a token with guests:read and without contact:read reads no phone, Instagram nor Telegram.

    WHY: contact denies by default (spec 8.2): the read_only and door_app templates have guests:read.
    """
    text = _guest_reads(world, _bearer(world, "guests:read"))

    assert PHONE not in text
    assert "nube" not in text
    assert "cindy_tg" not in text
    assert '"phone":null' in text


def test_token_with_contact_read_reads_contact(world: World):
    """
    Verify that a token with contact:read reads the guest's phone, Instagram and Telegram.

    WHY: the check above would pass with routes that never show contact; this proves contact_scope runs.
    """
    text = _guest_reads(world, _bearer(world, "guests:read", "contact:read"))

    assert f'"phone":"{PHONE}"' in text
    assert '"instagram_username":"nube"' in text
    assert '"telegram_username":"cindy_tg"' in text


def _guest_writes(world: World, headers: dict[str, str]) -> str:
    """Every guests:edit write that returns the guest with contact data, as one text."""
    world.guest.telegram_username = "cindy_tg"
    world.session.add(world.guest)
    world.session.flush()
    url = f"{_org(world)}/guests/{world.guest.id}"
    responses = [
        world.client.patch(url, json={"displayname": "Cindy"}, headers=headers),
        world.client.patch(f"{url}/unlink-mazmo", headers=headers),
        world.client.patch(f"{url}/link-mazmo", json={"username": "cindydark"}, headers=headers),
    ]
    for response in responses:
        assert response.status_code == status.HTTP_200_OK, _describe(response)
    return " ".join(response.text for response in responses)


@pytest.mark.parametrize(("keys", "visible"), [(GUEST_EDIT, False), (CONTACT_EDIT, True)])
def test_guest_writes_return_contact_only_to_a_token_that_sees_it(world: World, keys: tuple[str, ...], visible: bool):
    """
    Verify that the guest a write returns carries phone, Instagram and Telegram only for a token with contact.

    WHY: a door app with guests:edit gets the guest back from every edit; contact denies by default (spec 8.2).
    """
    text = _guest_writes(world, _bearer(world, *keys))

    assert (f'"phone":"{PHONE}"' in text) is visible
    assert ('"instagram_username":"nube"' in text) is visible
    assert ('"telegram_username":"cindy_tg"' in text) is visible
    assert ('"phone":null' in text) is not visible


@pytest.mark.parametrize(("keys", "visible"), [(GUEST_EDIT, False), (CONTACT_EDIT, True)])
def test_unlink_409_hides_a_typed_phone_from_a_token_without_contact(
    world: World, keys: tuple[str, ...], visible: bool
):
    """
    Verify that the unlink 409 of a banned guest quotes the ban reason with a typed phone only to a
    token that sees contact.

    WHY: guests:edit reaches unlink, and the ban reason is free text (spec 8.2, decision 18.15).
    """
    # Arrange
    ban = world.session.exec(select(OrganizationBan).where(OrganizationBan.guest_id == world.banned.id)).one()
    ban.reason = TYPED_REASON
    world.session.add(ban)
    world.session.flush()

    # Act
    response = world.client.patch(f"{_org(world)}/guests/{world.banned.id}/unlink-mazmo", headers=_bearer(world, *keys))

    # Assert
    assert response.status_code == status.HTTP_409_CONFLICT
    assert (TYPED_REASON in response.json()["detail"]) is visible
    assert ("5555-1234" in response.json()["detail"]) is visible


# -- Merge --


def test_merge_by_token_keeps_the_actors_of_the_absorbed_rows(world: World):
    """
    Verify that a token's merge keeps the older ban with its token, copies a token's payment onto the
    combined RSVP, and writes GUESTS_MERGED with the token and no user.

    WHY: a merge moves other people's actions; it must not rewrite who did them (spec 5.3, 11).
    """
    # Arrange
    headers = _bearer(world, *CONTACT_EDIT, "merges:edit")
    token_id = _token(world).id
    keep, absorb = world.walkin, world.duplicate
    now = datetime.now(UTC)
    world.session.add(
        OrganizationBan(
            org_id=world.org.id,
            guest_id=absorb.id,
            banned_by_token_id=token_id,
            banned_at=now - timedelta(days=2),
            reason="por token",
        )
    )
    world.session.add(
        OrganizationBan(
            org_id=world.org.id, guest_id=keep.id, banned_by_id=world.admin_user.id, banned_at=now, reason="por persona"
        )
    )
    make_rsvp(world.session, meetup=world.meetup, guest=keep)
    paid = make_rsvp(world.session, meetup=world.meetup, guest=absorb, has_paid=True, paid_at=now)
    paid.paid_by_token_id = token_id
    world.session.add(paid)
    world.session.flush()

    # Act
    response = world.client.post(
        f"{_org(world)}/guests/{keep.id}/merge", json={"absorb_id": str(absorb.id)}, headers=headers
    )

    # Assert
    assert response.status_code == status.HTTP_200_OK, _describe(response)
    world.session.expire_all()
    [ban] = world.session.exec(select(OrganizationBan).where(OrganizationBan.guest_id == keep.id)).all()
    assert (ban.banned_by_id, ban.banned_by_token_id) == (None, token_id)
    assert ban.reason.startswith("por token | Merged ban: por persona")
    rsvp = world.session.get(MeetupRsvp, (world.meetup.id, keep.id))
    assert rsvp is not None
    assert (rsvp.has_paid, rsvp.paid_by_id, rsvp.paid_by_token_id) == (True, None, token_id)
    merged = world.session.exec(select(EventLog).where(EventLog.event_type == EventType.GUESTS_MERGED)).all()
    assert [(e.actor_id, e.actor_token_id) for e in merged] == [(None, token_id)]


def test_merge_by_token_takes_the_org_lock_before_reading_the_guests(world: World):
    """
    Verify that a token's merge takes the org advisory lock before it reads either guest.

    WHY: the merge must never interleave with a sync or an approval of the org (CLAUDE.md, lock_org).
    """
    headers = _bearer(world, *CONTACT_EDIT, "merges:edit")
    statements: list[str] = []

    def record(_conn: object, _cursor: object, statement: str, *_rest: object) -> None:
        statements.append(statement)

    connection = world.session.connection()
    event.listen(connection, "before_cursor_execute", record)
    try:
        response = world.client.post(
            f"{_org(world)}/guests/{world.walkin.id}/merge",
            json={"absorb_id": str(world.duplicate.id)},
            headers=headers,
        )
    finally:
        event.remove(connection, "before_cursor_execute", record)

    assert response.status_code == status.HTTP_200_OK, _describe(response)
    lock = next(i for i, s in enumerate(statements) if "pg_advisory_xact_lock" in s)
    reads = [i for i, s in enumerate(statements) if s.lstrip().startswith("SELECT") and "FROM guests" in s]
    assert reads and lock < reads[0]


@pytest.mark.parametrize(("keys", "visible"), [(("events:read",), False), (("events:read", "contact:read"), True)])
def test_merge_reason_hides_the_telegram_from_a_token_without_contact(
    world: World, keys: tuple[str, ...], visible: bool
):
    """
    Verify that the GUESTS_MERGED reason of a token's merge shows the absorbed Telegram only to a token
    that sees contact.

    WHY: a merge copies contact (spec 8.2); events:read without contact:read must not read it.
    """
    # Arrange
    world.duplicate.telegram_username = "dup_tg"
    world.walkin.telegram_username = "walk_tg"
    world.session.add_all([world.duplicate, world.walkin])
    world.session.flush()
    merge = world.client.post(
        f"{_org(world)}/guests/{world.walkin.id}/merge",
        json={"absorb_id": str(world.duplicate.id)},
        headers=_bearer(world, *CONTACT_EDIT, "merges:edit"),
    )
    assert merge.status_code == status.HTTP_200_OK, _describe(merge)

    # Act
    response = world.client.get(
        f"{_org(world)}/events/guests/{world.walkin.id}",
        headers=_bearer(world, *keys),
    )

    # Assert
    assert response.status_code == status.HTTP_200_OK, _describe(response)
    assert ("dup_tg" in response.text) is visible
    assert "GUESTS_MERGED" in response.text


# -- External quota --


@pytest.mark.parametrize(
    ("method", "path", "body", "weight"),
    [
        pytest.param("POST", "/guests/mazmo", {"username": "nueva"}, 1, id="mazmo"),
        pytest.param("PATCH", "/guests/{other}/link-mazmo", {"username": "nueva"}, 1, id="link-mazmo"),
        pytest.param("POST", "/guests/refresh-mazmo", None, 5, id="refresh-mazmo"),
    ],
)
def test_mazmo_routes_take_their_weight_of_the_external_quota(
    world: World, mock_mazmo_for_guests: AsyncMock, method: str, path: str, body: dict | None, weight: int
):
    """
    Verify that each guest route that calls Mazmo counts its weight in the token's external quota.

    WHY: the external quota protects Mazmo (spec 10.1); refresh-mazmo calls it for every guest and weighs 5.
    """
    mock_mazmo_for_guests.fetch_user_by_username.return_value = _mazmo_user(81001, "nueva", "Nueva")
    app.dependency_overrides[get_settings] = lambda: Settings(api_token_rate_external=9)  # type: ignore[call-arg]
    try:
        response = world.client.request(
            method,
            _org(world) + path.format(other=world.other.id),
            json=body,
            headers=_bearer(world, *GUEST_EDIT),
        )
    finally:
        app.dependency_overrides.pop(get_settings, None)

    assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED), _describe(response)
    assert f'"external";r={9 - weight}' in response.headers["Ratelimit"]


# -- One authentication per request --


@pytest.mark.parametrize(("in_grace", "lookups"), [(False, 1), (True, 2)])
def test_guest_read_authenticates_once(world: World, in_grace: bool, lookups: int):
    """
    Verify that GET guests/{id} looks the token up once (twice with the previous secret in grace) and
    updates last_used_at at most once.

    WHY: contact_scope and require_org_access share the cached principal: one authentication (spec 15.1).
    """
    # Arrange
    headers = _bearer(world, "guests:read")
    if in_grace:
        token = _token(world)
        previous = generate_secret()
        token.prev_secret_hash = hash_secret(previous)
        token.prev_expires_at = datetime.now(UTC) + timedelta(hours=1)
        world.session.add(token)
        world.session.flush()
        headers = {"Authorization": f"Bearer {previous}"}
    statements: list[str] = []

    def record(_conn: object, _cursor: object, statement: str, *_rest: object) -> None:
        statements.append(statement)

    connection = world.session.connection()
    event.listen(connection, "before_cursor_execute", record)
    try:
        response = world.client.get(f"{_org(world)}/guests/{world.guest.id}", headers=headers)
    finally:
        event.remove(connection, "before_cursor_execute", record)

    # Assert
    assert response.status_code == status.HTTP_200_OK, _describe(response)
    found = [s for s in statements if "FROM api_tokens" in s and "secret_hash" in s]
    touches = [s for s in statements if s.startswith("UPDATE api_tokens") and "last_used_at" in s]
    assert len(found) == lookups
    assert len(touches) <= 1


def test_user_guest_write_names_no_token(world: World):
    """
    Verify that a user's guest edit writes its history and event with the user and no token.

    WHY: the token column must only ever name a token's own action.
    """
    response = world.client.patch(
        f"{_org(world)}/guests/{world.walkin.id}",
        json={"displayname": "Por persona"},
        headers=world.headers(Actor.STAFF),
    )

    assert response.status_code == status.HTTP_200_OK
    world.session.expire_all()
    [history] = world.session.exec(
        select(GuestDisplaynameHistory).where(
            GuestDisplaynameHistory.guest_id == world.walkin.id, GuestDisplaynameHistory.displayname == "Por persona"
        )
    ).all()
    assert (history.actor_id, history.actor_token_id) == (world.staff_user.id, None)
    events = world.session.exec(
        select(EventLog).where(
            EventLog.guest_id == world.walkin.id, EventLog.event_type == EventType.GUEST_DISPLAYNAME_CHANGED
        )
    ).all()
    assert [(e.actor_id, e.actor_token_id) for e in events] == [(world.staff_user.id, None)]
