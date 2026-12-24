"""
API tokens on the org routes of token scopes PR B: organizations, stats and events (spec 6.5, 15.1).

A token reaches only the routes of TOKEN_ROUTES (tests/test_route_permissions.py), each with
its permission; every USER_ONLY route answers it 401, a token of another org gets 403,
and it sees contact data only with contact:read.
"""

import functools
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import structlog
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlmodel import Session, select
from structlog.testing import capture_logs

from app.core import deps
from app.core.config import Settings, get_settings
from app.core.deps import OrgAccessDependency, OrgActor, get_now
from app.core.token_permissions import TOKEN_PERMISSIONS, ApiTokenPermission, effective_permissions
from app.main import app
from app.models.models import EventLog, EventType, Organization, OrganizationBan, OrgApiToken, User
from app.services import geocoding
from app.services.api_tokens import RateBucket
from tests.conftest import make_api_token, make_ban, make_guest, make_org, make_org_member, make_user
from tests.test_route_permissions import (
    CALLS,
    PHONE,
    TOKEN_ROUTES,
    Actor,
    Call,
    World,
    _access_dependencies,
    _describe,
    _org_route_objects,
)

TP = ApiTokenPermission
# Every key but registrations:create, which is exclusive (spec 4.2).
ALL_BUT_CREATE = tuple(p.value for p in TP if p is not TP.REGISTRATIONS_CREATE)
TYPED_REASON = "acosa, su tel es 11 5555-1234"
BANNED_PHONE = "+5491144448888"


def _with_requires(permission: ApiTokenPermission) -> tuple[str, ...]:
    """permission and everything its requires need, recursively: the smallest token that holds it."""
    keys: set[ApiTokenPermission] = set()
    pending = [permission]
    while pending:
        key = pending.pop()
        if key not in keys:
            keys.add(key)
            pending.extend(TOKEN_PERMISSIONS[key].requires)
    return tuple(sorted(k.value for k in keys))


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


def _bearer(world: World, *permissions: str, org: Organization | None = None) -> dict[str, str]:
    secret = make_api_token(
        world.session, org=org or world.org, created_by=world.admin_user, permissions=permissions, name="Integracion"
    )[1]
    return {"Authorization": f"Bearer {secret}"}


def _token_calls() -> list[Call]:
    """The first call of the walk for each token route, in walk order."""
    seen: set[tuple[str, str]] = set()
    calls: list[Call] = []
    for call in CALLS:
        key = (call.method, call.route)
        if key in TOKEN_ROUTES and key not in seen:
            seen.add(key)
            calls.append(call)
    return calls


@pytest.fixture
def spy() -> Iterator[list[OrgActor]]:
    """Record every OrgActor a route's access check returns: proof the request went through it."""
    actors: list[OrgActor] = []
    checks = {dep for route in _org_route_objects().values() for dep in _access_dependencies(route)}

    def wrap(original: Callable[..., OrgActor]) -> Callable[..., OrgActor]:
        @functools.wraps(original)
        def recorded(*args: Any, **kwargs: Any) -> OrgActor:
            actor = original(*args, **kwargs)
            actors.append(actor)
            return actor

        return recorded

    for dep in checks:
        app.dependency_overrides[dep.check] = wrap(dep.check)
    yield actors
    for dep in checks:
        app.dependency_overrides.pop(dep.check, None)


# -- Each permission opens its routes and nothing else --


@pytest.mark.parametrize("permission", [p for p in TOKEN_PERMISSIONS if p is not TP.REGISTRATIONS_CREATE])
def test_token_permission_opens_exactly_its_routes(world: World, spy: list[OrgActor], permission: ApiTokenPermission):
    """
    Verify that a token with one permission (and its requires) passes the routes of its effective
    permissions and gets 403 on every other token route.

    WHY: a token must never exceed its permissions (spec 8.1); the spy proves the pass went through the check.
    """
    stored = _with_requires(permission)
    effective = effective_permissions(stored)
    headers = _bearer(world, *stored)
    wrong: list[str] = []
    with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as photon:
        photon.return_value = MagicMock(is_error=False, json=MagicMock(return_value={"features": []}))
        for call in _token_calls():
            needed, _ = TOKEN_ROUTES[(call.method, call.route)]
            before = len(spy)
            response = world.call(call, Actor.ADMIN, headers)
            if needed in effective:
                if response.status_code in (401, 403) or len(spy) != before + 1 or spy[-1].token is None:
                    wrong.append(f"expected access: {_describe(response)}")
            elif response.status_code != status.HTTP_403_FORBIDDEN or "lacks the" not in response.json()["detail"]:
                wrong.append(f"expected 403: {_describe(response)}")

    assert wrong == []


def test_token_lacking_the_permission_gets_the_403_of_the_spec(world: World):
    """
    Verify the 403 text of a token without the route's permission: the route summary and the permission.

    WHY: an integrator reads it to know which permission to ask an admin for (spec 6.2).
    """
    response = world.client.get(f"/organizations/{world.org.id}/events/", headers=_bearer(world, "bans:read"))

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json() == {
        "detail": (
            "Cannot call 'List all events in this organization (org admin only)': this API token lacks the "
            "'events:read' permission. Ask an organization admin to edit the token in the organization's "
            "API tokens settings."
        )
    }


# -- USER_ONLY --


USER_ONLY_OUTSIDE_ORGS = [
    ("GET", "/auth/userinfo"),
    ("GET", "/users/"),
    ("GET", "/push/config"),
    ("PUT", "/push/subscriptions"),
    ("DELETE", "/push/subscriptions"),
    ("GET", "/staff/"),
    ("GET", "/staff/pending"),
    ("GET", "/organizations/"),
    ("POST", "/organizations/"),
]


def test_token_with_every_permission_gets_401_on_user_only_routes(world: World):
    """
    Verify that a token with every permission gets 401 on every USER_ONLY org route and on the user routes outside orgs.

    WHY: tokens never manage tokens, members, roles, push, the org or the site (spec 8.1, rules 1 and 2).
    """
    headers = _bearer(world, *ALL_BUT_CREATE)
    wrong = [
        _describe(response)
        for call in CALLS
        if (call.method, call.route) not in TOKEN_ROUTES
        and (response := world.call(call, Actor.ADMIN, headers)).status_code != status.HTTP_401_UNAUTHORIZED
    ]
    wrong += [
        _describe(response)
        for method, path in USER_ONLY_OUTSIDE_ORGS
        if (response := world.walker.request(method, path, headers=headers, json={})).status_code
        != status.HTTP_401_UNAUTHORIZED
    ]

    assert wrong == []


def test_token_of_another_org_gets_403_on_every_token_route(world: World):
    """
    Verify that a token of another org, with every permission, gets the other-org 403 on every token route.

    WHY: a token is tied to its org (spec 8.1, rule 7); the 403 must not say which org the token is of.
    """
    other = make_org(world.session, name="Otra", slug="otra")
    headers = _bearer(world, *ALL_BUT_CREATE, org=other)
    expected = (
        "Cannot use this API token here: it belongs to another organization. "
        f"Use a token created in organization {world.org.id}."
    )

    wrong = [
        _describe(response)
        for call in _token_calls()
        if (response := world.call(call, Actor.ADMIN, headers)).status_code != status.HTTP_403_FORBIDDEN
        or response.json() != {"detail": expected}
    ]

    assert wrong == []


# -- Contact --


def _contact_world(world: World) -> None:
    """A banned guest with every contact field, a ban reason with a typed phone and a phone event on the guest."""
    banned = world.banned
    banned.phone = BANNED_PHONE
    banned.instagram_username = "vetada"
    banned.telegram_username = "vetada_tg"
    world.session.add(banned)
    ban = world.session.exec(select(OrganizationBan).where(OrganizationBan.guest_id == world.banned.id)).one()
    ban.reason = TYPED_REASON
    world.session.add(ban)
    world.session.add(
        EventLog(
            event_type=EventType.BAN,
            org_id=world.org.id,
            actor_id=world.admin_user.id,
            guest_id=world.banned.id,
            reason=TYPED_REASON,
        )
    )
    world.session.add(
        EventLog(
            event_type=EventType.GUEST_PHONE_CHANGED,
            org_id=world.org.id,
            actor_id=world.admin_user.id,
            guest_id=world.guest.id,
            meetup_id=world.meetup.id,
            reason=f"Phone set to {PHONE}",
        )
    )
    world.session.flush()


def _contact_reads(world: World, headers: dict[str, str]) -> str:
    """Every token route that carries contact data or a free-text reason, as one text."""
    org = f"/organizations/{world.org.id}"
    responses = [
        world.client.get(f"{org}/guests/banned", headers=headers),
        world.client.get(f"{org}/events/", headers=headers),
        world.client.get(f"{org}/events/guests/{world.banned.id}", headers=headers),
        world.client.get(f"{org}/events/meetups/{world.meetup.id}", headers=headers),
        world.client.get(f"{org}/stats/operations", headers=headers),
        world.client.patch(f"{org}/guests/{world.banned.id}/ban", json={"reason": "otra vez"}, headers=headers),
        # Last: it lifts the ban, and its GuestPublic carries phone, Instagram and Telegram.
        world.client.patch(f"{org}/guests/{world.banned.id}/unban", headers=headers),
    ]
    for response in responses:
        assert response.status_code in (status.HTTP_200_OK, status.HTTP_409_CONFLICT), _describe(response)
    return " ".join(response.text for response in responses)


def test_token_without_contact_read_sees_no_contact(world: World):
    """
    Verify that a token with every permission but contact:* reads no phone, Instagram nor typed phone.

    WHY: contact denies by default (spec 8.2); bans:read, events:read and stats:read carry free-text reasons.
    """
    _contact_world(world)
    keys = [
        k for k in ALL_BUT_CREATE if not k.startswith("contact:") and k not in ("merges:edit", "registrations:edit")
    ]

    text = _contact_reads(world, _bearer(world, *keys))

    assert "5555" not in text
    assert "44448888" not in text
    assert "vetada" not in text
    assert '"phone":null' in text
    assert '"instagram_username":null' in text
    assert '"telegram_username":null' in text
    assert "acosa, su tel es [hidden]" in text


def test_token_with_contact_read_sees_contact(world: World):
    """
    Verify that a token with contact:read reads the typed phone, the phone event and the Instagram.

    WHY: the check above would pass with a route that never shows contact; this proves contact_scope runs.
    """
    _contact_world(world)

    text = _contact_reads(world, _bearer(world, "contact:read", "bans:edit", "events:read", "stats:read"))

    assert TYPED_REASON in text
    assert f"Phone set to {PHONE}" in text
    assert '"instagram_username":"vetada"' in text
    assert '"telegram_username":"vetada_tg"' in text
    assert f'"phone":"{BANNED_PHONE}"' in text


# -- Writes by a token --


def test_ban_and_unban_by_token_record_the_token(world: World):
    """
    Verify that a token's ban writes banned_by_token_id and an EventLog with actor_token_id, never a user,
    and that the ban list, the response and the unban name the token.

    WHY: the audit trail must say which integration acted (spec 5.3, 11).
    """
    headers = _bearer(world, "bans:edit")
    token = world.session.exec(select(OrgApiToken).where(OrgApiToken.name == "Integracion")).one()
    org = f"/organizations/{world.org.id}"

    banned = world.client.patch(
        f"{org}/guests/{world.other.id}/ban", json={"reason": "spam en la puerta"}, headers=headers
    )
    listed = world.client.get(f"{org}/guests/banned", headers=headers)
    unbanned = world.client.patch(f"{org}/guests/{world.other.id}/unban", headers=headers)

    assert banned.status_code == status.HTTP_200_OK, _describe(banned)
    assert (banned.json()["banned_by_id"], banned.json()["banned_by"]) == (None, None)
    assert banned.json()["banned_by_token"] == {"id": str(token.id), "name": "Integracion"}
    row = next(g for g in listed.json()["guests"] if g["id"] == str(world.other.id))
    assert row["banned_by_token"] == {"id": str(token.id), "name": "Integracion"}
    assert unbanned.status_code == status.HTTP_200_OK, _describe(unbanned)
    events = world.session.exec(
        select(EventLog).where(EventLog.guest_id == world.other.id).order_by(EventLog.id)  # type: ignore[arg-type]
    ).all()
    assert [(e.event_type, e.actor_id, e.actor_token_id) for e in events] == [
        (EventType.BAN, None, token.id),
        (EventType.UNBAN, None, token.id),
    ]


def test_user_ban_names_no_token(world: World):
    """
    Verify that a user's ban leaves banned_by_token null.

    WHY: the CHECK of 0038 allows one actor; a user's write must not fill the token column.
    """
    response = world.client.patch(
        f"/organizations/{world.org.id}/guests/{world.other.id}/ban",
        json={"reason": "spam en la puerta"},
        headers=world.headers(Actor.ADMIN),
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["banned_by_id"] == world.admin_user.id
    assert response.json()["banned_by_token"] is None


def test_stats_ban_list_names_the_token(world: World):
    """
    Verify that a ban logged by a token appears in the operations stats with the token's id and name.

    WHY: without the token, the row would read as a ban without an actor.
    """
    token = make_api_token(world.session, org=world.org, created_by=world.admin_user, name="Puerta")[0]
    world.session.add(
        EventLog(event_type=EventType.BAN, org_id=world.org.id, actor_token_id=token.id, guest_id=world.other.id)
    )
    world.session.flush()

    response = world.client.get(f"/organizations/{world.org.id}/stats/operations", headers=world.headers(Actor.ADMIN))

    rows = [r for r in response.json()["ban_list"] if r["guest_id"] == str(world.other.id)]
    assert [(r["actor_username"], r["actor_token_id"], r["actor_token_name"]) for r in rows] == [
        (None, str(token.id), "Puerta")
    ]


# -- events --


def _event(world: World, event_type: EventType, actor: User | None = None) -> None:
    world.session.add(
        EventLog(
            event_type=event_type,
            org_id=world.org.id,
            actor_id=(actor or world.admin_user).id,
            guest_id=world.guest.id,
            meetup_id=world.meetup.id,
        )
    )
    world.session.flush()


@pytest.mark.parametrize(
    "path",
    ["/events/", "/events/guests/{guest}", "/events/meetups/{meetup}", "/events/staff/{admin}"],
)
def test_token_never_sees_token_member_or_role_events(world: World, path: str):
    """
    Verify that events:read hides API_TOKEN_*, ORG_MEMBER_* and ORG_ROLE_* on the four routes, even when asked by type.

    WHY: those reasons describe how tokens and members are set up, behind members:read (spec 11).
    """
    for event_type in (EventType.API_TOKEN_CREATED, EventType.ORG_MEMBER_ADDED, EventType.ORG_ROLE_CREATED):
        _event(world, event_type)
    _event(world, EventType.CHECK_IN)
    url = f"/organizations/{world.org.id}" + path.format(
        guest=world.guest.id, meetup=world.meetup.id, admin=world.admin_user.id
    )
    headers = _bearer(world, "events:read")

    everything = world.client.get(url, headers=headers)
    asked = world.client.get(url, params={"type": "API_TOKEN_CREATED,ORG_MEMBER_ADDED"}, headers=headers)

    assert {e["event_type"] for e in everything.json()["events"]} == {"CHECK_IN"}
    assert asked.json()["events"] == []


def test_hidden_types_follow_the_prefixes():
    """
    Verify that every EventType of the hidden families is hidden from tokens, and nothing else.

    WHY: a new API_TOKEN_* or ORG_MEMBER_* type must stay hidden without editing a list.
    """
    from app.routers.events import TOKEN_HIDDEN_EVENT_TYPES

    assert {e.value for e in EventType if e.value.split("_")[0] in ("API", "ORG")} == TOKEN_HIDDEN_EVENT_TYPES
    assert "BAN" not in TOKEN_HIDDEN_EVENT_TYPES


def test_token_sees_every_type_of_a_guests_events(world: World):
    """
    Verify that a token with events:read sees a guest's CHECK_IN, not only bans like STAFF.

    WHY: events:read gives the whole audit trail but the hidden families (spec 3.2).
    """
    _event(world, EventType.CHECK_IN)
    _event(world, EventType.BAN)

    response = world.client.get(
        f"/organizations/{world.org.id}/events/guests/{world.guest.id}", headers=_bearer(world, "events:read")
    )

    assert {e["event_type"] for e in response.json()["events"]} == {"CHECK_IN", "BAN"}


def test_token_reads_any_members_events_and_404_for_a_non_member(world: World):
    """
    Verify that a token reads any member's events, and gets 404 for an outsider and for a missing user.

    WHY: a token must not probe users of other orgs by id (spec 3.2).
    """
    _event(world, EventType.CHECK_IN, world.staff_user)
    headers = _bearer(world, "events:read")
    base = f"/organizations/{world.org.id}/events/staff"

    member = world.client.get(f"{base}/{world.staff_user.id}", headers=headers)
    outsider = world.client.get(f"{base}/{world.outsider_user.id}", headers=headers)
    missing = world.client.get(f"{base}/999999999", headers=headers)

    assert member.status_code == status.HTTP_200_OK
    assert [e["event_type"] for e in member.json()["events"]] == ["CHECK_IN"]
    assert outsider.status_code == missing.status_code == status.HTTP_404_NOT_FOUND
    assert outsider.json()["detail"] == missing.json()["detail"].replace("999999999", str(world.outsider_user.id))


# -- external quota --


@pytest.fixture
def photon() -> Iterator[AsyncMock]:
    geocoding._last_call = None
    with patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as mocked:
        mocked.return_value = MagicMock(is_error=False, json=MagicMock(return_value={"features": []}))
        yield mocked
    geocoding._last_call = None


def _external_limit(limit: int) -> None:
    app.dependency_overrides[get_settings] = lambda: Settings(api_token_rate_external=limit)  # type: ignore[call-arg]


def test_geocode_counts_in_the_external_quota(world: World, photon: AsyncMock):
    """
    Verify that geocode carries the general and external quotas in Ratelimit, and that the external one
    gives 429 with Retry-After before any call to Photon once used up.

    WHY: Photon, Mazmo and the weather service are protected by a stricter quota for tokens (spec 10.1).
    """
    _external_limit(1)
    try:
        headers = _bearer(world, "meetups:edit")
        url = f"/organizations/{world.org.id}/geocode"

        first = world.client.get(url, params={"q": "Corrientes 1234"}, headers=headers)
        second = world.client.get(url, params={"q": "Corrientes 1234"}, headers=headers)
    finally:
        app.dependency_overrides.pop(get_settings, None)

    assert first.status_code == status.HTTP_200_OK, _describe(first)
    assert '"general";r=' in first.headers["Ratelimit"]
    assert '"external";r=0' in first.headers["Ratelimit"]
    assert second.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert "units of its 'external' quota" in second.json()["detail"]
    assert int(second.headers["Retry-After"]) >= 1
    assert '"general";' in second.headers["Ratelimit"]
    assert photon.await_count == 1


def test_geocode_commits_the_external_count_before_the_route_body(world: World, photon: AsyncMock):
    """
    Verify that the external count is committed before Photon is called, and a failed call still counts.

    WHY: a 502 from the external service is the case the quota has to limit; counted in the request's
    transaction, it would be rolled back (spec 10.2).
    """
    commits: list[str] = []
    real_commit = world.session.commit
    real_consume = deps.consume_rate

    def commit() -> None:
        commits.append("commit")
        real_commit()

    def consume(*args: Any, **kwargs: Any) -> Any:
        commits.append(f"consume {args[2]}")
        return real_consume(*args, **kwargs)

    async def failing_get(*_args: Any, **_kwargs: Any) -> None:
        commits.append("photon")
        raise httpx.ConnectError("down")

    photon.side_effect = failing_get
    _external_limit(1)
    try:
        with patch.object(world.session, "commit", commit), patch.object(deps, "consume_rate", consume):
            headers = _bearer(world, "meetups:edit")
            url = f"/organizations/{world.org.id}/geocode"
            failed = world.client.get(url, params={"q": "Corrientes 1234"}, headers=headers)
            limited = world.client.get(url, params={"q": "Corrientes 1234"}, headers=headers)
    finally:
        app.dependency_overrides.pop(get_settings, None)

    assert failed.status_code == status.HTTP_502_BAD_GATEWAY
    assert limited.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    photon_at = commits.index("photon")
    assert commits[photon_at - 2 : photon_at] == [f"consume {RateBucket.EXTERNAL}", "commit"]


def test_user_geocode_has_no_quota(world: World, photon: AsyncMock):
    """
    Verify that a user's geocode carries no Ratelimit header.

    WHY: users with a JWT have no new limit (spec 10.1).
    """
    response = world.client.get(
        f"/organizations/{world.org.id}/geocode", params={"q": "Corrientes 1234"}, headers=world.headers(Actor.ADMIN)
    )

    assert response.status_code == status.HTTP_200_OK
    assert "Ratelimit" not in response.headers


# -- Logs and one authentication per request --


def test_token_route_logs_carry_the_token_and_never_the_secret(world: World):
    """
    Verify that the route's own log carries actor_kind=token and the token id, and no event holds the secret.

    WHY: logs must say who acted without leaking the credential (spec 12).
    """
    secret_headers = _bearer(world, "bans:edit")
    secret = secret_headers["Authorization"].removeprefix("Bearer ")

    with capture_logs(processors=[structlog.contextvars.merge_contextvars]) as logs:
        response = world.client.patch(
            f"/organizations/{world.org.id}/guests/{world.other.id}/ban",
            json={"reason": "spam en la puerta"},
            headers=secret_headers,
        )

    assert response.status_code == status.HTTP_200_OK
    banned = [entry for entry in logs if entry["event"] == "Guest banned"]
    assert len(banned) == 1
    assert banned[0]["actor_kind"] == "token"
    assert banned[0]["token_name"] == "Integracion"
    assert "admin" not in banned[0]
    assert secret not in str(logs)


def test_token_request_authenticates_once(world: World):
    """
    Verify that a token request on a route with contact_scope and the access check looks the token up once
    and updates last_used_at at most once.

    WHY: contact_scope and require_org_access share the cached principal: one lookup, one use (spec 6.2).
    """
    headers = _bearer(world, "organization:read")
    statements: list[str] = []

    def record(_conn: object, _cursor: object, statement: str, *_rest: object) -> None:
        statements.append(statement)

    connection = world.session.connection()
    event.listen(connection, "before_cursor_execute", record)
    try:
        response = world.client.get(f"/organizations/{world.org.id}", headers=headers)
    finally:
        event.remove(connection, "before_cursor_execute", record)

    assert response.status_code == status.HTTP_200_OK
    lookups = [s for s in statements if "FROM api_tokens" in s and "secret_hash" in s]
    touches = [s for s in statements if s.startswith("UPDATE api_tokens") and "last_used_at" in s]
    assert len(lookups) == 1
    assert len(touches) == 1


def test_token_route_returns_401_before_not_before_and_200_after(world: World):
    """
    Verify that a token before its not_before is 401 on a token route.

    WHY: the window is checked by authenticate_token on the new path too (spec 9.2).
    """
    from datetime import UTC, datetime, timedelta

    secret = make_api_token(
        world.session,
        org=world.org,
        created_by=world.admin_user,
        permissions=("organization:read",),
        not_before=datetime.now(UTC) + timedelta(days=1),
    )[1]

    response = world.client.get(f"/organizations/{world.org.id}", headers={"Authorization": f"Bearer {secret}"})
    app.dependency_overrides[get_now] = lambda: datetime.now(UTC) + timedelta(days=2)
    try:
        later = world.client.get(f"/organizations/{world.org.id}", headers={"Authorization": f"Bearer {secret}"})
    finally:
        app.dependency_overrides.pop(get_now, None)

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert later.status_code == status.HTTP_200_OK


def test_stats_routes_share_one_access_check(world: World):
    """
    Verify that the stats routes share one access check object.

    WHY: a per-route object would make FastAPI run the check twice on routes whose stats_scope also asks for it.
    """
    deps = {
        dep for key, route in _org_route_objects().items() if "/stats/" in key[1] for dep in _access_dependencies(route)
    }

    assert len(deps) == 1
    assert isinstance(next(iter(deps)), OrgAccessDependency)


def test_ban_list_of_another_org_is_never_shown(world: World):
    """
    Verify that a token of org A lists only org A's bans.

    WHY: rows of other orgs must never reach a token, whatever its permissions.
    """
    other = make_org(world.session, name="Otra", slug="otra")
    stranger = make_guest(world.session, org=other, mazmo_user_id=None, mazmo_handle=None, displayname="Ajena")
    boss = make_user(world.session, username="otra_boss")
    make_org_member(world.session, org=other, user=boss)
    make_ban(world.session, org=other, guest=stranger, banned_by=boss)

    response = world.client.get(f"/organizations/{world.org.id}/guests/banned", headers=_bearer(world, "bans:read"))

    assert "Ajena" not in response.text


def test_require_org_access_returns_the_same_object_with_or_without_external_zero():
    """
    Verify that require_org_access(user, token) and require_org_access(user, token, external=0) are one object.

    WHY: two objects for one rule would run the check, and the external quota, twice in a request.
    """
    from app.core.deps import require_org_access
    from app.core.permissions import OrgPermission

    assert require_org_access(None, TP.EVENTS_READ) is require_org_access(None, TP.EVENTS_READ, external=0)
    assert require_org_access(OrgPermission.MEETUPS_MANAGE, TP.MEETUPS_EDIT, external=1) is not require_org_access(
        OrgPermission.MEETUPS_MANAGE, TP.MEETUPS_EDIT
    )


def test_api_token_scheme_is_only_on_token_routes_and_integrations():
    """
    Verify that in openapi.json the ApiToken scheme appears only on TOKEN_ROUTES and on the token-only routes.

    WHY: a new route without {org_id} that takes the request principal would escape the org route table.
    """
    token_paths = {(m, p.replace(":uuid", "")) for m, p in TOKEN_ROUTES}
    wrong = [
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        for method, operation in operations.items()
        if any("ApiToken" in entry for entry in operation.get("security", []))
        and (method.upper(), path) not in token_paths
        and not path.startswith(("/integrations/", "/api-tokens/verify"))
    ]

    assert wrong == []
