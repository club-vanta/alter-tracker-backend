"""
API tokens on the meetups and registration requests routers (token scopes PR C, spec 5.3, 6.4, 11, 15.1).

The route table, the per-permission walk, the other-org 403 and the USER_ONLY 401 live in
tests/test_route_permissions.py and tests/test_token_org_routes.py and cover these routes too.
Here: what a token writes (each actor pair names the token and never a user), what it reads
(contact only with contact:read), and the external quota of the sync.
"""

import uuid

import pytest
import structlog
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlmodel import Session, col, select
from structlog.testing import capture_logs

from app.core.config import Settings, get_settings
from app.main import app
from app.models.models import (
    EventLog,
    EventType,
    Guest,
    GuestDisplaynameHistory,
    Meetup,
    MeetupRsvp,
    Organization,
    OrgApiToken,
    RegistrationRequest,
    User,
)
from tests.conftest import make_meetup, make_org
from tests.test_route_permissions import PHONE, Actor, World, _describe
from tests.test_token_org_routes import ALL_BUT_CREATE, _bearer

TOKEN_NAME = "Integracion"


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


def _token_public(world: World) -> dict[str, str]:
    return {"id": str(_token(world).id), "name": TOKEN_NAME}


def _rsvp(world: World, meetup: Meetup, guest: Guest) -> MeetupRsvp:
    world.session.expire_all()
    rsvp = world.session.get(MeetupRsvp, (meetup.id, guest.id))
    assert rsvp is not None
    return rsvp


def _events(world: World, event_type: EventType) -> list[tuple[int | None, uuid.UUID | None]]:
    rows = world.session.exec(
        select(EventLog).where(EventLog.org_id == world.org.id, EventLog.event_type == event_type.value)
    ).all()
    return [(e.actor_id, e.actor_token_id) for e in rows]


def _checkin(world: World, headers: dict[str, str]):
    return world.client.post(
        f"{_org(world)}/meetups/{world.meetup.id}/guests/{world.guest.id}/checkin", headers=headers
    )


def _undo_checkin(world: World, headers: dict[str, str]):
    return world.client.patch(
        f"{_org(world)}/meetups/{world.meetup.id}/guests/{world.guest.id}/undo-checkin",
        json={"reason": "check-in por error"},
        headers=headers,
    )


# -- Check-in and payment --


def test_checkin_by_token_records_the_token_and_no_user(world: World):
    """
    Verify that a token's check-in fills checked_in_by_token_id, leaves checked_in_by_id null,
    names the token in the response and writes its CHECK_IN with actor_token_id.

    WHY: the audit trail must say which integration let the guest in (spec 5.3, 11).
    """
    # Act
    response = _checkin(world, _bearer(world, "rsvps:edit"))

    # Assert
    assert response.status_code == status.HTTP_200_OK, _describe(response)
    assert response.json()["checked_in_by"] is None
    assert response.json()["checked_in_by_token"] == _token_public(world)
    rsvp = _rsvp(world, world.meetup, world.guest)
    assert (rsvp.checked_in_by_id, rsvp.checked_in_by_token_id) == (None, _token(world).id)
    assert _events(world, EventType.CHECK_IN) == [(None, _token(world).id)]


def test_undo_checkin_by_token_clears_both_actors(world: World):
    """
    Verify that undoing a token's check-in clears checked_in_by_token_id and logs the undo with the token.

    WHY: a stale token column next to a later user check-in would break the CHECK of 0039 (spec 17).
    """
    # Arrange
    headers = _bearer(world, "rsvps:edit")
    assert _checkin(world, headers).status_code == status.HTTP_200_OK

    # Act
    response = _undo_checkin(world, headers)

    # Assert
    assert response.status_code == status.HTTP_200_OK, _describe(response)
    rsvp = _rsvp(world, world.meetup, world.guest)
    assert (rsvp.has_arrived, rsvp.checked_in_by_id, rsvp.checked_in_by_token_id) == (False, None, None)
    assert _events(world, EventType.UNDO_CHECK_IN) == [(None, _token(world).id)]


def test_user_undo_and_check_in_after_a_token_check_in_name_only_the_user(world: World):
    """
    Verify that a user undoing a token's check-in and checking the guest in again leaves only the user.

    WHY: each write sets both columns of the pair, so no row ever names a user and a token.
    """
    # Arrange
    assert _checkin(world, _bearer(world, "rsvps:edit")).status_code == status.HTTP_200_OK
    user = world.headers(Actor.STAFF)

    # Act
    undone = _undo_checkin(world, user)
    again = _checkin(world, user)

    # Assert
    assert undone.status_code == again.status_code == status.HTTP_200_OK
    assert again.json()["checked_in_by"] == {"id": world.staff_user.id, "username": "door"}
    assert again.json()["checked_in_by_token"] is None
    rsvp = _rsvp(world, world.meetup, world.guest)
    assert (rsvp.checked_in_by_id, rsvp.checked_in_by_token_id) == (world.staff_user.id, None)


def test_undo_checkin_reads_the_rsvp_for_update(world: World):
    """
    Verify that undo check-in reads the RSVP with FOR UPDATE, like check-in.

    WHY: the undo clears both actor columns from what it read; without the lock two undos both
    pass the has_arrived check and log two UNDO_CHECK_IN, and a stale read can leave a token column.
    """
    # Arrange
    headers = world.headers(Actor.STAFF)
    assert _checkin(world, headers).status_code == status.HTTP_200_OK
    statements: list[str] = []

    def record(_conn: object, _cursor: object, statement: str, *_rest: object) -> None:
        statements.append(statement)

    # Act
    connection = world.session.connection()
    event.listen(connection, "before_cursor_execute", record)
    try:
        response = _undo_checkin(world, headers)
    finally:
        event.remove(connection, "before_cursor_execute", record)

    # Assert
    assert response.status_code == status.HTTP_200_OK
    reads = [s for s in statements if s.lstrip().startswith("SELECT") and "FROM meetup_rsvps" in s]
    assert reads and "FOR UPDATE" in reads[0]


def test_payment_by_token_records_the_token_and_its_undo_clears_both(world: World):
    """
    Verify that a token's payment fills paid_by_token_id and names it, and its undo clears both actors.

    WHY: a cashier app must leave who charged in the audit trail (spec 5.3, 11).
    """
    # Arrange
    headers = _bearer(world, "payments:edit", "rsvps:read")
    at = f"{_org(world)}/meetups/{world.paid.id}/guests/{world.guest.id}"

    # Act
    paid = world.client.patch(f"{at}/payment", headers=headers)
    paid_rsvp = _rsvp(world, world.paid, world.guest)
    paid_actors = (paid_rsvp.paid_by_id, paid_rsvp.paid_by_token_id)
    undone = world.client.patch(f"{at}/payment/undo", json={"reason": "cobro por error"}, headers=headers)

    # Assert
    assert paid.status_code == status.HTTP_200_OK, _describe(paid)
    assert paid.json()["paid_by"] is None
    assert paid.json()["paid_by_token"] == _token_public(world)
    assert paid_actors == (None, _token(world).id)
    assert undone.status_code == status.HTTP_200_OK, _describe(undone)
    rsvp = _rsvp(world, world.paid, world.guest)
    assert (rsvp.has_paid, rsvp.paid_by_id, rsvp.paid_by_token_id) == (False, None, None)
    token_id = _token(world).id
    assert _events(world, EventType.PAYMENT_RECORDED) == [(None, token_id)]
    assert _events(world, EventType.PAYMENT_REVOKED) == [(None, token_id)]


def test_user_checkin_and_payment_name_no_token(world: World):
    """
    Verify that a user's check-in and payment leave the token fields null.

    WHY: the CHECKs of 0039 allow one actor; a user's write must not fill the token column.
    """
    admin = world.headers(Actor.ADMIN)

    checkin = _checkin(world, admin)
    paid = world.client.patch(f"{_org(world)}/meetups/{world.paid.id}/guests/{world.guest.id}/payment", headers=admin)

    assert checkin.json()["checked_in_by"] == {"id": world.admin_user.id, "username": "boss"}
    assert checkin.json()["checked_in_by_token"] is None
    assert paid.json()["paid_by"] == {"id": world.admin_user.id, "username": "boss"}
    assert paid.json()["paid_by_token"] is None


def test_checkin_logs_carry_the_token_and_not_a_staff_name(world: World):
    """
    Verify that the check-in log of a token has actor_kind=token and its name, and no staff key.

    WHY: OCI Logging queries filter by staff=; a token must be told apart there (spec 12).
    """
    with capture_logs(processors=[structlog.contextvars.merge_contextvars]) as logs:
        response = _checkin(world, _bearer(world, "rsvps:edit"))

    assert response.status_code == status.HTTP_200_OK
    [entry] = [e for e in logs if e["event"] == "Check-in recorded"]
    assert entry["actor_kind"] == "token"
    assert entry["token_name"] == TOKEN_NAME
    assert "staff" not in entry


def test_every_event_a_token_writes_names_the_token_and_no_user(world: World):
    """
    Verify that the walk of every token route with a token of every permission writes events
    that name the token, and none that names a user.

    WHY: an EventLog(actor_id=staff.id) left in one route would credit a person with a token's action.
    """
    from tests.test_token_org_routes import _token_calls

    # Arrange
    headers = _bearer(world, *ALL_BUT_CREATE)
    before = max(world.session.exec(select(col(EventLog.id))).all(), default=0)

    # Act
    for call in _token_calls():
        world.call(call, Actor.ADMIN, headers)

    # Assert
    world.session.expire_all()
    written = world.session.exec(select(EventLog).where(col(EventLog.id) > before)).all()
    assert [e.event_type for e in written if e.actor_id is not None] == []
    by_token = {e.event_type for e in written if e.actor_token_id == _token(world).id}
    assert {EventType.CHECK_IN, EventType.PAYMENT_RECORDED, EventType.REGISTRATION_APPROVED} <= by_token
    assert {e.actor_token_id for e in written} <= {_token(world).id, None}


# -- Registration requests --


def test_registration_decisions_by_token_record_the_token(world: World):
    """
    Verify that approving, marking contacted and rejecting by token fill the token columns, name the
    token in the responses and the list, and that the guest approving creates has the token in its
    displayname history, a token of the guest's org.

    WHY: a review bot's decisions must be traceable (spec 5.3); the history FK is plain, so the
    org of its token rests on the route's access check (spec 5.3).
    """
    # Arrange
    headers = _bearer(world, "registrations:edit", "contact:edit", "guests:edit")
    base = f"{_org(world)}/meetups/{world.meetup.id}/registration-requests"
    approved, rejected = world.requests["approved"], world.requests["rejected"]
    token = _token(world)

    # Act
    approve = world.client.post(f"{base}/{approved.id}/approve", headers=headers)
    contacted = world.client.post(f"{base}/{approved.id}/contacted", headers=headers)
    reject = world.client.post(f"{base}/{rejected.id}/reject", headers=headers)
    listed = world.client.get(base, headers=world.headers(Actor.ADMIN))

    # Assert
    for response in (approve, contacted, reject):
        assert response.status_code == status.HTTP_200_OK, _describe(response)
    assert (approve.json()["decided_by_id"], approve.json()["decided_by"]) == (None, None)
    assert approve.json()["decided_by_token"] == _token_public(world)
    assert (contacted.json()["contacted_by"], contacted.json()["contacted_by_token"]) == (None, _token_public(world))
    assert reject.json()["decided_by_token"] == _token_public(world)
    rows = {row["id"]: row for row in listed.json()}
    assert rows[str(approved.id)]["decided_by_token"] == _token_public(world)
    assert rows[str(approved.id)]["contacted_by_token"] == _token_public(world)
    world.session.expire_all()
    stored = world.session.get(RegistrationRequest, approved.id)
    assert stored is not None and stored.guest_id is not None
    assert (stored.decided_by_id, stored.decided_by_token_id) == (None, token.id)
    assert (stored.contacted_by_id, stored.contacted_by_token_id) == (None, token.id)
    [history] = world.session.exec(
        select(GuestDisplaynameHistory).where(GuestDisplaynameHistory.guest_id == stored.guest_id)
    ).all()
    assert (history.actor_id, history.actor_token_id) == (None, token.id)
    guest = world.session.get(Guest, stored.guest_id)
    assert guest is not None and token.org_id == guest.org_id
    assert _events(world, EventType.GUEST_CREATED) == [(None, token.id)]
    assert _events(world, EventType.REGISTRATION_REJECTED) == [(None, token.id)]


def test_displayname_history_names_the_token(world: World):
    """
    Verify that the displayname history route shows the token of an entry a token wrote.

    WHY: without the loader the entry would read as a sync (actor null) in Velvet.
    """
    # Arrange
    headers = _bearer(world, "registrations:edit", "contact:edit", "guests:edit")
    approved = world.requests["approved"]
    url = f"{_org(world)}/meetups/{world.meetup.id}/registration-requests/{approved.id}/approve"
    guest_id = world.client.post(url, headers=headers).json()["guest_id"]

    # Act
    response = world.client.get(
        f"{_org(world)}/guests/{guest_id}/displayname-history", headers=world.headers(Actor.ADMIN)
    )

    # Assert
    assert response.status_code == status.HTTP_200_OK, _describe(response)
    [entry] = response.json()["history"]
    assert (entry["actor"], entry["actor_token"]) == (None, _token_public(world))


# -- Contact --


# registrations:edit requires contact:edit, whose :read it includes: a token that decides always sees contact.
DOOR = ("rsvps:edit", "payments:edit", "rsvps:read", "registrations:read")
REVIEW = ("registrations:edit", "contact:edit", "guests:edit")


def _door_and_review_walk(world: World, headers: dict[str, str], *, decide: bool) -> str:
    """Every read and write of these routers that carries a guest or a request (decisions if decide), as one text."""
    org = _org(world)
    at = f"{org}/meetups/{world.meetup.id}/guests/{world.guest.id}"
    at_paid = f"{org}/meetups/{world.paid.id}/guests/{world.guest.id}"
    requests = f"{org}/meetups/{world.meetup.id}/registration-requests"
    approved, rejected = world.requests["approved"], world.requests["rejected"]
    responses = [
        world.client.get(f"{org}/meetups/{world.meetup.id}/guests", headers=headers),
        world.client.post(f"{at}/checkin", headers=headers),
        world.client.patch(f"{at}/undo-checkin", json={"reason": "por error"}, headers=headers),
        world.client.post(f"{org}/meetups/{world.meetup.id}/guests/{world.walkin.id}/add-walkin", headers=headers),
        world.client.patch(f"{at_paid}/type", json={"guest_type": "INVITED"}, headers=headers),
        world.client.patch(f"{at_paid}/payment", headers=headers),
        world.client.patch(f"{at_paid}/payment/undo", json={"reason": "por error"}, headers=headers),
        world.client.get(requests, headers=headers),
    ]
    if decide:
        responses += [
            world.client.post(f"{requests}/{approved.id}/approve", headers=headers),
            world.client.post(f"{requests}/{approved.id}/contacted", headers=headers),
            world.client.post(f"{requests}/{rejected.id}/reject", headers=headers),
        ]
    for response in responses:
        assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED), _describe(response)
    return " ".join(response.text for response in responses)


def _contact_world(world: World) -> None:
    world.walkin.phone = "+5491177776666"
    world.walkin.telegram_username = "walkin_tg"
    world.session.add(world.walkin)
    world.session.flush()


def test_door_token_without_contact_sees_no_contact(world: World):
    """
    Verify that a token that checks in, charges and lists requests, without contact:*, reads no
    phone, Instagram nor Telegram in any of those responses.

    WHY: a door or cashier app gets the guest in every response; contact denies by default (spec 8.2).
    """
    _contact_world(world)

    text = _door_and_review_walk(world, _bearer(world, *DOOR), decide=False)

    assert "5555" not in text
    assert "7777" not in text
    assert "nube" not in text
    assert "walkin_tg" not in text
    assert "alias_tg" not in text
    assert '"phone":null' in text
    assert '"telegram_username":null' in text


def test_review_token_sees_contact_through_contact_edit(world: World):
    """
    Verify that the same walk, with the decisions, by a token with registrations:edit (which requires
    contact:edit, and so includes contact:read) shows the guest's and the request's phone and handles.

    WHY: the check above would pass with routes that never show contact; this proves contact_scope runs.
    """
    _contact_world(world)

    text = _door_and_review_walk(world, _bearer(world, *DOOR, *REVIEW), decide=True)

    assert f'"phone":"{PHONE}"' in text
    assert '"instagram_username":"nube"' in text
    assert '"telegram_username":"walkin_tg"' in text
    assert '"phone":"+5491155550000"' in text


# -- Meetups --


def test_sync_takes_five_units_of_the_external_quota(world: World):
    """
    Verify that a token's sync counts 5 in the external quota: with a limit of 9, the second is 429.

    WHY: a sync calls Mazmo for the RSVPs and every profile; it weighs more than one call (spec 10.1).
    """
    app.dependency_overrides[get_settings] = lambda: Settings(api_token_rate_external=9)  # type: ignore[call-arg]
    try:
        headers = _bearer(world, "sync:edit")
        url = f"{_org(world)}/meetups/{world.meetup.id}/sync"
        first = world.client.post(url, headers=headers)
        second = world.client.post(url, headers=headers)
    finally:
        app.dependency_overrides.pop(get_settings, None)

    assert first.status_code == status.HTTP_200_OK, _describe(first)
    assert '"external";r=4' in first.headers["Ratelimit"]
    assert second.status_code == status.HTTP_429_TOO_MANY_REQUESTS


def test_create_meetup_hides_a_meetup_of_another_org(world: World):
    """
    Verify that creating a meetup with the Mazmo URL of another org's meetup is 409 without its id, name or date.

    WHY: Mazmo URLs are unique across orgs; quoting the other meetup would expose orgs that are not public
    (CLAUDE.md), now also to third-party tokens with meetups:edit.
    """
    # Arrange
    other = make_org(world.session, name="Oculta", slug="oculta")
    hidden = make_meetup(
        world.session, org=other, name="Fiesta privada", mazmo_meetup_url="https://mazmo.net/x/privada-1"
    )

    # Act
    response = world.client.post(
        f"{_org(world)}/meetups/",
        json={"name": "Nuevo", "mazmo_meetup_url": "https://mazmo.net/x/privada-1"},
        headers=_bearer(world, "meetups:edit"),
    )

    # Assert
    assert response.status_code == status.HTTP_409_CONFLICT
    detail = response.json()["detail"]
    assert "Fiesta privada" not in detail
    assert str(hidden.id) not in detail
    assert "Cannot create meetup" in detail
