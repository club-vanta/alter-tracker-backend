"""
Who may call each route of an organization.

The walk calls every route with {org_id} as a STAFF, an ADMIN, a member of
another org and a SITE_ADMIN who is not a member, and compares the status with
today's rule (roles spec, sections 2.2 and 10.1): 403 exactly where the rule
forbids the caller. It was written green against the code before per-org roles,
so it proves that moving the checks to permissions changed nobody's access.
"""

import json
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

import pytest
from fastapi import status
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from httpx import Response
from sqlmodel import Session

from app.core.deps import OrgAccessDependency
from app.core.permissions import OrgPermission
from app.core.security import create_access_token
from app.core.token_permissions import TOKEN_PERMISSIONS, ApiTokenPermission
from app.main import app
from app.models.models import EventLog, EventType, Guest, Organization, OrgRole, OrgRoleRow, PossibleRoles, User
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
)

PASSWORD = "a-very-secure-passphrase"
PHONE = "+5491155551234"


class Rule(StrEnum):
    """Who may call a route before per-org roles (roles spec 2.2)."""

    MEMBER = "member"
    ADMIN = "admin"
    SITE_ADMIN = "site_admin"


class Actor(StrEnum):
    STAFF = "staff"
    ADMIN = "admin"
    OUTSIDER = "outsider"
    SITE_ADMIN = "site_admin"


FORBIDDEN: dict[Actor, set[Rule]] = {
    Actor.STAFF: {Rule.ADMIN, Rule.SITE_ADMIN},
    Actor.ADMIN: {Rule.SITE_ADMIN},
    Actor.OUTSIDER: {Rule.MEMBER, Rule.ADMIN, Rule.SITE_ADMIN},
    Actor.SITE_ADMIN: set(),
}


@dataclass(frozen=True)
class Call:
    """One request of the walk. path and body are formatted with World.ids()."""

    method: str
    route: str  # the route path, as in app.routes
    path: str
    rule: Rule
    body: dict[str, Any] | None = None
    query: dict[str, str] = field(default_factory=dict)


G = "/organizations/{org_id}/guests"
M = "/organizations/{org_id}/meetups"
AT = M + "/{meetup_id}/guests/{guest_id}"
R = M + "/{meetup_id:uuid}/registration-requests"
T = "/organizations/{org_id}/api-tokens"
S = "/organizations/{org_id}/stats"
E = "/organizations/{org_id}/events"
RO = "/organizations/{org_id}/roles"

# Ordered so that a call never removes what a later call needs.
CALLS: list[Call] = [
    # -- Organization and members --
    Call("GET", "/organizations/{org_id}", "/organizations/{org}", Rule.MEMBER),
    Call("PATCH", "/organizations/{org_id}", "/organizations/{org}", Rule.SITE_ADMIN, {"name": "Test Org"}),
    Call("GET", "/organizations/{org_id}/members", "/organizations/{org}/members", Rule.ADMIN),
    Call(
        "POST",
        "/organizations/{org_id}/members/{user_id}",
        "/organizations/{org}/members/{newcomer}",
        Rule.ADMIN,
        {"role": "STAFF"},
    ),
    Call(
        "PATCH",
        "/organizations/{org_id}/members/{user_id}",
        "/organizations/{org}/members/{changed}",
        Rule.ADMIN,
        {"role": "ADMIN"},
    ),
    Call("GET", "/organizations/{org_id}/geocode", "/organizations/{org}/geocode", Rule.ADMIN),
    # -- Guests --
    Call("GET", G + "/", "/organizations/{org}/guests/", Rule.MEMBER),
    Call("GET", G + "/banned", "/organizations/{org}/guests/banned", Rule.MEMBER),
    Call("GET", G + "/{guest_id:uuid}", "/organizations/{org}/guests/{guest}", Rule.MEMBER),
    Call("GET", G + "/{guest_id:uuid}/meetups", "/organizations/{org}/guests/{guest}/meetups", Rule.MEMBER),
    Call(
        "GET",
        G + "/{guest_id:uuid}/displayname-history",
        "/organizations/{org}/guests/{guest}/displayname-history",
        Rule.MEMBER,
    ),
    Call(
        "GET",
        G + "/by-mazmo-handle/{mazmo_handle}",
        "/organizations/{org}/guests/by-mazmo-handle/cindydark",
        Rule.MEMBER,
    ),
    Call("POST", G + "/mazmo", "/organizations/{org}/guests/mazmo", Rule.MEMBER, {"username": "cindydark"}),
    Call("POST", G + "/manual", "/organizations/{org}/guests/manual", Rule.MEMBER, {"displayname": "Sin cuenta"}),
    Call("POST", G + "/refresh-mazmo", "/organizations/{org}/guests/refresh-mazmo", Rule.MEMBER),
    Call("PATCH", G + "/{guest_id:uuid}", "/organizations/{org}/guests/{guest}", Rule.MEMBER, {"displayname": "Otra"}),
    Call("PATCH", G + "/{guest_id:uuid}/unlink-mazmo", "/organizations/{org}/guests/{guest}/unlink-mazmo", Rule.MEMBER),
    Call(
        "PATCH",
        G + "/{guest_id:uuid}/link-mazmo",
        "/organizations/{org}/guests/{guest}/link-mazmo",
        Rule.MEMBER,
        {"username": "cindydark"},
    ),
    Call(
        "PATCH",
        G + "/{guest_id:uuid}/ban",
        "/organizations/{org}/guests/{other}/ban",
        Rule.ADMIN,
        {"reason": "motivo de prueba"},
    ),
    Call("PATCH", G + "/{guest_id:uuid}/unban", "/organizations/{org}/guests/{banned}/unban", Rule.ADMIN),
    # -- Meetups --
    Call("GET", M + "/", "/organizations/{org}/meetups/", Rule.MEMBER),
    Call("GET", M + "/{meetup_id}", "/organizations/{org}/meetups/{meetup}", Rule.MEMBER),
    Call("GET", M + "/{meetup_id}/guests", "/organizations/{org}/meetups/{meetup}/guests", Rule.MEMBER),
    Call("GET", M + "/{meetup_id}/stats", "/organizations/{org}/meetups/{meetup}/stats", Rule.MEMBER),
    Call("GET", M + "/{meetup_id}/weather", "/organizations/{org}/meetups/{meetup}/weather", Rule.MEMBER),
    Call(
        "POST",
        M + "/",
        "/organizations/{org}/meetups/",
        Rule.MEMBER,
        {"name": "Nuevo", "mazmo_meetup_url": "https://mazmo.net/test-community/nuevo-456"},
    ),
    Call("POST", M + "/{meetup_id}/sync", "/organizations/{org}/meetups/{meetup}/sync", Rule.MEMBER),
    Call("POST", AT + "/checkin", "/organizations/{org}/meetups/{meetup}/guests/{guest}/checkin", Rule.MEMBER),
    Call(
        "PATCH",
        AT + "/undo-checkin",
        "/organizations/{org}/meetups/{meetup}/guests/{guest}/undo-checkin",
        Rule.MEMBER,
        {"reason": "me equivoque"},
    ),
    Call("POST", AT + "/add-walkin", "/organizations/{org}/meetups/{meetup}/guests/{walkin}/add-walkin", Rule.MEMBER),
    Call(
        "PATCH",
        AT + "/type",
        "/organizations/{org}/meetups/{meetup}/guests/{guest}/type",
        Rule.ADMIN,
        {"guest_type": "INVITED"},
    ),
    Call(
        "PATCH",
        AT + "/type",
        "/organizations/{org}/meetups/{meetup}/guests/{guest}/type",
        Rule.ADMIN,
        {"guest_type": "NORMAL"},
    ),
    Call("PATCH", AT + "/payment", "/organizations/{org}/meetups/{paid}/guests/{guest}/payment", Rule.ADMIN),
    Call(
        "PATCH",
        AT + "/payment/undo",
        "/organizations/{org}/meetups/{paid}/guests/{guest}/payment/undo",
        Rule.ADMIN,
        {"reason": "me equivoque"},
    ),
    Call(
        "PATCH", M + "/{meetup_id}/disable-payment", "/organizations/{org}/meetups/{paid}/disable-payment", Rule.ADMIN
    ),
    Call("PATCH", M + "/{meetup_id}/enable-payment", "/organizations/{org}/meetups/{paid}/enable-payment", Rule.ADMIN),
    # An empty body stops at validation: a real location would fetch the weather.
    Call("PATCH", M + "/{meetup_id}/location", "/organizations/{org}/meetups/{meetup}/location", Rule.ADMIN, {}),
    # The meetup has no location: 409 before any call to Open-Meteo.
    Call(
        "POST", M + "/{meetup_id}/weather/refresh", "/organizations/{org}/meetups/{meetup}/weather/refresh", Rule.ADMIN
    ),
    Call("PATCH", M + "/{meetup_id}/finalize", "/organizations/{org}/meetups/{past}/finalize", Rule.ADMIN),
    Call("PATCH", M + "/{meetup_id}/unfinalize", "/organizations/{org}/meetups/{past}/unfinalize", Rule.ADMIN),
    # -- Registration requests --
    Call("GET", R, "/organizations/{org}/meetups/{meetup}/registration-requests", Rule.MEMBER),
    Call(
        "POST",
        R + "/{request_id:uuid}/contacted",
        "/organizations/{org}/meetups/{meetup}/registration-requests/{contacted}/contacted",
        Rule.ADMIN,
    ),
    Call(
        "POST",
        R + "/{request_id:uuid}/approve",
        "/organizations/{org}/meetups/{meetup}/registration-requests/{approved}/approve",
        Rule.ADMIN,
    ),
    Call(
        "POST",
        R + "/{request_id:uuid}/reject",
        "/organizations/{org}/meetups/{meetup}/registration-requests/{rejected}/reject",
        Rule.ADMIN,
    ),
    # -- Events --
    Call("GET", E + "/", "/organizations/{org}/events/", Rule.ADMIN),
    Call("GET", E + "/meetups/{meetup_id}", "/organizations/{org}/events/meetups/{meetup}", Rule.MEMBER),
    Call("GET", E + "/guests/{guest_id}", "/organizations/{org}/events/guests/{guest}", Rule.MEMBER),
    # The caller's own events: another member's are in test_staff_cannot_read_another_members_events.
    Call("GET", E + "/staff/{staff_id}", "/organizations/{org}/events/staff/{me}", Rule.MEMBER),
    # -- Stats --
    *(
        Call("GET", S + f"/{tab}", "/organizations/{org}/stats/" + tab, Rule.ADMIN)
        for tab in ("attendance", "arrivals", "no-shows", "demographics", "retention", "operations", "weather")
    ),
    Call(
        "GET",
        S + "/segment",
        "/organizations/{org}/stats/segment",
        Rule.ADMIN,
        query={"kind": "gender", "value": "female"},
    ),
    # -- API tokens --
    Call("GET", T, "/organizations/{org}/api-tokens", Rule.ADMIN),
    Call("GET", T + "/catalog", "/organizations/{org}/api-tokens/catalog", Rule.ADMIN),
    Call(
        "POST",
        T,
        "/organizations/{org}/api-tokens",
        Rule.ADMIN,
        {"name": "Sitio", "permissions": ["registrations:create"]},
    ),
    Call("PATCH", T + "/{token_id:uuid}", "/organizations/{org}/api-tokens/{token}", Rule.ADMIN, {"name": "Otro"}),
    Call(
        "POST",
        T + "/{token_id:uuid}/roll",
        "/organizations/{org}/api-tokens/{token}/roll",
        Rule.ADMIN,
        {"grace_seconds": 0},
    ),
    # -- Roles (new in roles PR 3: no status before per-org roles to compare with) --
    Call("GET", RO, "/organizations/{org}/roles", Rule.ADMIN),
    Call("POST", RO, "/organizations/{org}/roles", Rule.ADMIN, {"name": "Nueva", "permissions": ["door:checkin"]}),
    Call("PATCH", RO + "/{role_id:uuid}", "/organizations/{org}/roles/{edited_role}", Rule.ADMIN, {"name": "Otra"}),
    # -- Removals last --
    Call(
        "POST",
        G + "/{keep_id:uuid}/merge",
        "/organizations/{org}/guests/{guest}/merge",
        Rule.ADMIN,
        {"absorb_id": "{duplicate}"},
    ),
    Call("DELETE", T + "/{token_id:uuid}", "/organizations/{org}/api-tokens/{token}", Rule.ADMIN),
    Call("DELETE", "/organizations/{org_id}/members/{user_id}", "/organizations/{org}/members/{removed}", Rule.ADMIN),
    Call("DELETE", RO + "/{role_id:uuid}", "/organizations/{org}/roles/{spare_role}", Rule.ADMIN),
]


# The exact status of each call of CALLS, in order, for (STAFF, ADMIN, OUTSIDER, SITE_ADMIN),
# recorded on the code before per-org roles (the roles routes, new in roles PR 3, as first written).
# Not only 403: a 422 or 500 after the refactor fails too.
EXPECTED_STATUSES: list[tuple[int, int, int, int]] = [
    (200, 200, 403, 200),  # GET /organizations/{org}
    (403, 403, 403, 200),  # PATCH /organizations/{org}
    (403, 200, 403, 200),  # GET /members
    (403, 201, 403, 201),  # POST /members/{newcomer}
    (403, 200, 403, 200),  # PATCH /members/{changed}
    (403, 422, 403, 422),  # GET /geocode
    (200, 200, 403, 200),  # GET /guests/
    (200, 200, 403, 200),  # GET /guests/banned
    (200, 200, 403, 200),  # GET /guests/{guest}
    (200, 200, 403, 200),  # GET /guests/{guest}/meetups
    (200, 200, 403, 200),  # GET /guests/{guest}/displayname-history
    (200, 200, 403, 200),  # GET /guests/by-mazmo-handle/cindydark
    (409, 409, 403, 409),  # POST /guests/mazmo
    (201, 201, 403, 201),  # POST /guests/manual
    (200, 200, 403, 200),  # POST /guests/refresh-mazmo
    (200, 200, 403, 200),  # PATCH /guests/{guest}
    (200, 200, 403, 200),  # PATCH /guests/{guest}/unlink-mazmo
    (200, 200, 403, 200),  # PATCH /guests/{guest}/link-mazmo
    (403, 200, 403, 200),  # PATCH /guests/{other}/ban
    (403, 200, 403, 200),  # PATCH /guests/{banned}/unban
    (200, 200, 403, 200),  # GET /meetups/
    (200, 200, 403, 200),  # GET /meetups/{meetup}
    (200, 200, 403, 200),  # GET /meetups/{meetup}/guests
    (200, 200, 403, 200),  # GET /meetups/{meetup}/stats
    (200, 200, 403, 200),  # GET /meetups/{meetup}/weather
    (201, 201, 403, 201),  # POST /meetups/
    (200, 200, 403, 200),  # POST /meetups/{meetup}/sync
    (200, 200, 403, 200),  # POST /meetups/{meetup}/guests/{guest}/checkin
    (200, 200, 403, 200),  # PATCH /meetups/{meetup}/guests/{guest}/undo-checkin
    (201, 201, 403, 201),  # POST /meetups/{meetup}/guests/{walkin}/add-walkin
    (403, 200, 403, 200),  # PATCH /meetups/{meetup}/guests/{guest}/type INVITED
    (403, 200, 403, 200),  # PATCH /meetups/{meetup}/guests/{guest}/type NORMAL
    (403, 200, 403, 200),  # PATCH /meetups/{paid}/guests/{guest}/payment
    (403, 200, 403, 200),  # PATCH /meetups/{paid}/guests/{guest}/payment/undo
    (403, 200, 403, 200),  # PATCH /meetups/{paid}/disable-payment
    (403, 200, 403, 200),  # PATCH /meetups/{paid}/enable-payment
    (403, 422, 403, 422),  # PATCH /meetups/{meetup}/location
    (403, 409, 403, 409),  # POST /meetups/{meetup}/weather/refresh
    (403, 200, 403, 200),  # PATCH /meetups/{past}/finalize
    (403, 200, 403, 200),  # PATCH /meetups/{past}/unfinalize
    (200, 200, 403, 200),  # GET /meetups/{meetup}/registration-requests
    (403, 409, 403, 409),  # POST /meetups/{meetup}/registration-requests/{contacted}/contacted
    (403, 200, 403, 200),  # POST /meetups/{meetup}/registration-requests/{approved}/approve
    (403, 200, 403, 200),  # POST /meetups/{meetup}/registration-requests/{rejected}/reject
    (403, 200, 403, 200),  # GET /events/
    (200, 200, 403, 200),  # GET /events/meetups/{meetup}
    (200, 200, 403, 200),  # GET /events/guests/{guest}
    (200, 200, 403, 200),  # GET /events/staff/{me}
    (403, 200, 403, 200),  # GET /stats/attendance
    (403, 200, 403, 200),  # GET /stats/arrivals
    (403, 200, 403, 200),  # GET /stats/no-shows
    (403, 200, 403, 200),  # GET /stats/demographics
    (403, 200, 403, 200),  # GET /stats/retention
    (403, 200, 403, 200),  # GET /stats/operations
    (403, 200, 403, 200),  # GET /stats/weather
    (403, 422, 403, 422),  # GET /stats/segment
    (403, 200, 403, 200),  # GET /api-tokens
    (403, 200, 403, 200),  # GET /api-tokens/catalog
    (403, 201, 403, 201),  # POST /api-tokens
    (403, 200, 403, 200),  # PATCH /api-tokens/{token}
    (403, 200, 403, 200),  # POST /api-tokens/{token}/roll
    (403, 200, 403, 200),  # GET /roles
    (403, 201, 403, 201),  # POST /roles
    (403, 200, 403, 200),  # PATCH /roles/{edited_role}
    (403, 200, 403, 200),  # POST /guests/{guest}/merge
    (403, 204, 403, 204),  # DELETE /api-tokens/{token}
    (403, 204, 403, 204),  # DELETE /members/{removed}
    (403, 204, 403, 204),  # DELETE /roles/{spare_role}
]


class World:
    """One org with every kind of row the walk touches, and the four callers."""

    def __init__(self, client: TestClient, session: Session, org: Organization, site_admin: User) -> None:
        self.client = client
        # Same app and overrides; a 500 is a status to compare, not an exception that stops the walk.
        self.walker = TestClient(app, raise_server_exceptions=False)
        self.session = session
        self.org = org
        self.staff_user = make_user(session, username="door")
        make_org_member(session, org=org, user=self.staff_user)
        self.admin_user = make_user(session, username="boss")
        make_org_member(session, org=org, user=self.admin_user, role=OrgRole.ADMIN)
        self.outsider_user = make_user(session, username="elsewhere")
        other_org = make_org(session, name="Other Org", slug="other-org")
        make_org_member(session, org=other_org, user=self.outsider_user, role=OrgRole.ADMIN)
        self.site_admin_user = site_admin
        self.users = {
            Actor.STAFF: self.staff_user,
            Actor.ADMIN: self.admin_user,
            Actor.OUTSIDER: self.outsider_user,
            Actor.SITE_ADMIN: site_admin,
        }

        self.newcomer = make_user(session, username="newcomer")
        self.changed = make_user(session, username="changed")
        make_org_member(session, org=org, user=self.changed)
        self.removed = make_user(session, username="removed")
        make_org_member(session, org=org, user=self.removed)

        self.guest = make_guest(
            session, org=org, mazmo_user_id=39119, mazmo_handle="cindydark", phone=PHONE, instagram_username="nube"
        )
        self.other = make_guest(session, org=org, mazmo_user_id=None, mazmo_handle=None, displayname="Otro")
        self.walkin = make_guest(session, org=org, mazmo_user_id=None, mazmo_handle=None, displayname="Walk-in")
        self.duplicate = make_guest(session, org=org, mazmo_user_id=None, mazmo_handle=None, displayname="Duplicado")
        self.banned = make_guest(session, org=org, mazmo_user_id=7, mazmo_handle="vetado")
        make_ban(session, org=org, guest=self.banned, banned_by=self.admin_user, reason="motivo de prueba")

        soon = datetime.now(UTC) + timedelta(days=3)
        self.meetup = make_meetup(session, org=org, date=soon)
        make_rsvp(session, meetup=self.meetup, guest=self.guest)
        self.paid = make_meetup(
            session,
            org=org,
            name="Con entrada",
            mazmo_meetup_url="https://mazmo.net/test-community/con-entrada-321",
            # An hour later: lists ordered by date must not depend on ties in the snapshot.
            date=soon + timedelta(hours=1),
            requires_payment=True,
        )
        make_rsvp(session, meetup=self.paid, guest=self.guest)
        self.past = make_meetup(
            session,
            org=org,
            name="Pasado",
            mazmo_meetup_url="https://mazmo.net/test-community/pasado-789",
            date=datetime.now(UTC) - timedelta(days=3),
        )

        token = make_api_token(session, org=org, created_by=self.admin_user)[0]
        self.token = token
        self.requests = {
            name: make_registration_request(session, meetup=self.meetup, token=token, phone=f"+54911555500{i:02d}")
            for i, name in enumerate(("approved", "rejected", "contacted"))
        }
        self.edited_role = OrgRoleRow(org_id=org.id, name="Editable", permissions=["door:checkin"])
        self.spare_role = OrgRoleRow(org_id=org.id, name="Sobrante")
        session.add_all([self.edited_role, self.spare_role])
        session.flush()

    def ids(self, actor: Actor) -> dict[str, str]:
        return {
            "org": str(self.org.id),
            "guest": str(self.guest.id),
            "other": str(self.other.id),
            "walkin": str(self.walkin.id),
            "duplicate": str(self.duplicate.id),
            "banned": str(self.banned.id),
            "meetup": str(self.meetup.id),
            "past": str(self.past.id),
            "paid": str(self.paid.id),
            "token": str(self.token.id),
            "newcomer": str(self.newcomer.id),
            "changed": str(self.changed.id),
            "removed": str(self.removed.id),
            "edited_role": str(self.edited_role.id),
            "spare_role": str(self.spare_role.id),
            "me": str(self.users[actor].id),
            **{name: str(request.id) for name, request in self.requests.items()},
        }

    def names(self, actor: Actor) -> dict[str, str]:
        """Each id the walk knows, mapped to a stable name for the snapshot."""
        users = {f"user:{a.value}": str(user.id) for a, user in self.users.items()}
        return {value: f"<{name}>" for name, value in {**self.ids(actor), **users}.items() if name != "me"}

    def snapshot_entry(self, call: Call, response: Response, actor: Actor) -> dict[str, Any]:
        body = response.json() if response.content else None
        return {
            "call": f"{call.method} {call.path}",
            "status": response.status_code,
            "body": _normalize(body, self.names(actor)),
        }

    def headers(self, actor: Actor) -> dict[str, str]:
        return get_auth_headers(self.client, self.users[actor].username, PASSWORD)

    def call(self, call: Call, actor: Actor, headers: dict[str, str]) -> Response:
        ids = self.ids(actor)
        body = None if call.body is None else {k: _fill(v, ids) for k, v in call.body.items()}
        return self.walker.request(
            call.method, call.path.format(**ids), json=body, params=call.query or None, headers=headers
        )


def _fill(value: Any, ids: dict[str, str]) -> Any:
    return value.format(**ids) if isinstance(value, str) else value


def _describe(response: Response) -> str:
    return f"{response.request.method} {response.request.url.path} -> {response.status_code} {response.text[:200]}"


# -- Body snapshot --
#
# Recorded on the code before API tokens reached org routes (token scopes PR B), with
# UPDATE_ROUTE_WALK_SNAPSHOT=1. Never re-record it to make a refactor pass: a difference
# is a change of what a user reads.

SNAPSHOT_PATH = Path(__file__).parent / "snapshots" / "route_walk.json"
# Keys that only describe an API token actor (token scopes spec 15.1): when the snapshot
# lacks one, it is new and not compared. A key the snapshot has is always compared.
NEW_TOKEN_KEYS = frozenset(
    {
        "checked_in_by_token",
        "paid_by_token",
        "banned_by_token",
        "decided_by_token",
        "contacted_by_token",
        "actor_token",
        "token_id",
        "token_name",
        "actor_token_id",
        "actor_token_name",
    }
)
# Kept as they are: stable across runs.
_EXACT_INT_KEYS = frozenset({"mazmo_user_id"})
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_DATETIME = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?")
_SECRET = re.compile(r"vnt_[0-9A-Za-z]{46}")
# A user named in a reason or a detail: "User 'changed' (id=13)". Only user ids appear so.
_USER_ID_IN_TEXT = re.compile(r"\bid=(\d+)\b")


def _normalize(value: Any, names: dict[str, str]) -> Any:
    """The body with what changes between runs (ids, times, secrets) replaced by stable names."""
    if isinstance(value, dict):
        user_like = "username" in value
        return {
            key: _normalize_int(key, item, names, user_like) if isinstance(item, int) else _normalize(item, names)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_normalize(item, names) for item in value]
    if isinstance(value, str):
        text = _SECRET.sub("<secret>", value)
        text = _UUID.sub(lambda m: names.get(m.group(0), "<uuid>"), text)
        text = _USER_ID_IN_TEXT.sub(lambda m: "id=" + names.get(m.group(1), "<int>"), text)
        return _DATETIME.sub("<datetime>", text)
    return value


def _normalize_int(key: str, value: int, names: dict[str, str], user_like: bool) -> Any:
    """An autoincrement id: a user's (an *_id, or the id of an object with a username) by name, others as <int>."""
    if isinstance(value, bool) or key in _EXACT_INT_KEYS or not (key == "id" or key.endswith("_id")):
        return value
    if key == "id" and not user_like:
        return "<int>"
    return names.get(str(value), "<int>")


def _compare_with_snapshot(actor: Actor, seen: list[dict[str, Any]]) -> None:
    recorded: dict[str, Any] = json.loads(SNAPSHOT_PATH.read_text()) if SNAPSHOT_PATH.exists() else {}
    if os.environ.get("UPDATE_ROUTE_WALK_SNAPSHOT") == "1":
        recorded[actor.value] = seen
        SNAPSHOT_PATH.parent.mkdir(exist_ok=True)
        SNAPSHOT_PATH.write_text(json.dumps(recorded, indent=1, sort_keys=True, ensure_ascii=True) + "\n")
        return
    expected = _events_in_canonical_order(recorded[actor.value])
    differences = [
        f"{now['call']}: recorded {json.dumps(then)[:300]}, now {json.dumps(now)[:300]}"
        for then, now in zip(expected, _events_in_canonical_order(seen), strict=True)
        if then != _without_new_token_keys(then, now)
    ]
    assert differences == []


def _events_in_canonical_order(value: Any) -> Any:
    """
    value with every "events" list sorted by its JSON.

    The events routes order by timestamp only, and events written in one transaction share it:
    Postgres returns ties in any order. The timestamps are normalized away, so the order says nothing.
    """
    if isinstance(value, dict):
        items = {key: _events_in_canonical_order(item) for key, item in value.items()}
        if isinstance(items.get("events"), list):
            items["events"] = sorted(
                items["events"], key=lambda event: json.dumps(_drop_token_keys(event), sort_keys=True)
            )
        return items
    if isinstance(value, list):
        return [_events_in_canonical_order(item) for item in value]
    return value


def _drop_token_keys(value: Any) -> Any:
    """value without any NEW_TOKEN_KEYS, at any depth: a sort key the snapshot and today's bodies share."""
    if isinstance(value, dict):
        return {key: _drop_token_keys(item) for key, item in value.items() if key not in NEW_TOKEN_KEYS}
    if isinstance(value, list):
        return [_drop_token_keys(item) for item in value]
    return value


def _without_new_token_keys(then: Any, now: Any) -> Any:
    """now without the NEW_TOKEN_KEYS that then (the snapshot) does not have, at any depth."""
    if isinstance(then, dict) and isinstance(now, dict):
        return {
            key: _without_new_token_keys(then.get(key), item)
            for key, item in now.items()
            if key in then or key not in NEW_TOKEN_KEYS
        }
    if isinstance(then, list) and isinstance(now, list):
        return [_without_new_token_keys(a, b) for a, b in zip(then, now, strict=False)] + now[len(then) :]
    return now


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


def _org_routes() -> set[tuple[str, str]]:
    return {
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute) and "{org_id" in route.path
        for method in route.methods
    }


def test_every_org_route_is_walked():
    """
    Verify that the walk calls every route with {org_id}.

    WHY: a route left out of the walk would change its access without failing anything.
    """
    assert {(call.method, call.route) for call in CALLS} == _org_routes()


@pytest.mark.parametrize("actor", list(Actor))
def test_walk_matches_todays_rules(world: World, actor: Actor):
    """
    Verify that every org route answers 403 exactly where today's rule forbids the caller,
    every status is the one recorded before per-org roles, and every body is the one
    recorded before API tokens reached org routes.

    WHY: moving the checks to per-org permissions, and then to a dependency that also takes
    API tokens, must not change anybody's access nor what they read (roles spec 10.1,
    token scopes spec 15.1).
    """
    headers = world.headers(actor)
    mismatches: list[str] = []
    seen: list[dict[str, Any]] = []
    for call, expected in zip(CALLS, EXPECTED_STATUSES, strict=True):
        response = world.call(call, actor, headers)
        seen.append(world.snapshot_entry(call, response, actor))
        forbidden = call.rule in FORBIDDEN[actor]
        if forbidden and response.status_code != status.HTTP_403_FORBIDDEN:
            mismatches.append(f"expected 403: {_describe(response)}")
        if not forbidden and response.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN):
            mismatches.append(f"expected access: {_describe(response)}")
        if response.status_code != expected[list(Actor).index(actor)]:
            mismatches.append(f"expected {expected[list(Actor).index(actor)]}: {_describe(response)}")

    assert mismatches == []
    _compare_with_snapshot(actor, seen)


# Who is rejected before any org check, and the exact answer (status, detail, WWW-Authenticate).
REJECTED_CALLERS: dict[str, tuple[int, str, str | None]] = {
    "no header": (status.HTTP_401_UNAUTHORIZED, "Not authenticated", "Bearer"),
    "invalid JWT": (status.HTTP_401_UNAUTHORIZED, "Could not validate credentials", "Bearer"),
    "empty bearer": (status.HTTP_401_UNAUTHORIZED, "Could not validate credentials", "Bearer"),
    "basic scheme": (status.HTTP_401_UNAUTHORIZED, "Not authenticated", "Bearer"),
    "pending": (status.HTTP_403_FORBIDDEN, "Your account is pending admin approval.", None),
    "disabled": (status.HTTP_403_FORBIDDEN, "Your account has been disabled.", None),
}


@pytest.mark.parametrize("caller", list(REJECTED_CALLERS))
def test_walk_rejects_callers_without_an_approved_session(world: World, caller: str):
    """
    Verify that every org route answers 401 without a valid JWT and 403 to a pending or disabled user,
    with the same detail and WWW-Authenticate header on every route.

    WHY: these answers come before any org check, and API token routes rely on them staying the same.
    """
    session = world.session
    if caller == "no header":
        headers: dict[str, str] = {}
    elif caller == "invalid JWT":
        headers = {"Authorization": "Bearer not-a-jwt"}
    elif caller == "empty bearer":
        headers = {"Authorization": "Bearer"}
    elif caller == "basic scheme":
        headers = {"Authorization": "Basic dXNlcjpwYXNz"}
    else:
        # A pending user cannot log in: the token is made as the login would make it.
        user = make_user(session, username=caller, is_approved=caller != "pending")
        user.is_disabled = caller == "disabled"
        make_org_member(session, org=world.org, user=user, role=OrgRole.ADMIN)
        jwt = create_access_token({"sub": user.username, "role": PossibleRoles.USER.value})
        headers = {"Authorization": f"Bearer {jwt}"}
    expected = REJECTED_CALLERS[caller]

    wrong = [
        _describe(response)
        for call in CALLS
        if (
            (response := world.call(call, Actor.ADMIN, headers)).status_code,
            response.json().get("detail"),
            response.headers.get("WWW-Authenticate"),
        )
        != expected
    ]

    assert wrong == []


# -- What changes with 200 --


def _event(world: World, event_type: EventType, actor: User, guest: Guest) -> None:
    world.session.add(
        EventLog(event_type=event_type, org_id=world.org.id, actor_id=actor.id, guest_id=guest.id, reason="x" * 5)
    )
    world.session.flush()


@pytest.mark.parametrize(
    ("actor", "expected"),
    [
        (Actor.STAFF, {"BAN", "UNBAN"}),
        (Actor.ADMIN, {"BAN", "UNBAN", "CHECK_IN"}),
        (Actor.SITE_ADMIN, {"BAN", "UNBAN", "CHECK_IN"}),
    ],
)
def test_guest_events_are_bans_only_for_staff(world: World, actor: Actor, expected: set[str]):
    """
    Verify that a guest's events are only BAN and UNBAN for STAFF and every type for an admin.

    WHY: the audit trail of a guest is admin-only; staff see bans to know why a guest is out.
    """
    for event_type in (EventType.CHECK_IN, EventType.BAN, EventType.UNBAN):
        _event(world, event_type, world.admin_user, world.other)

    response = world.client.get(
        f"/organizations/{world.org.id}/events/guests/{world.other.id}", headers=world.headers(actor)
    )

    assert response.status_code == status.HTTP_200_OK, _describe(response)
    assert {event["event_type"] for event in response.json()["events"]} == expected


@pytest.mark.parametrize(
    ("actor", "expected"),
    [
        (Actor.STAFF, status.HTTP_403_FORBIDDEN),
        (Actor.ADMIN, status.HTTP_200_OK),
        (Actor.SITE_ADMIN, status.HTTP_200_OK),
    ],
)
def test_staff_cannot_read_another_members_events(world: World, actor: Actor, expected: int):
    """
    Verify that another member's events are 403 for STAFF and 200 for an admin.

    WHY: STAFF only reads its own actions; the walk covers the own case for every caller.
    """
    _event(world, EventType.CHECK_IN, world.changed, world.guest)

    response = world.client.get(
        f"/organizations/{world.org.id}/events/staff/{world.changed.id}", headers=world.headers(actor)
    )

    assert response.status_code == expected, _describe(response)


@pytest.mark.parametrize(
    ("actor", "expected"),
    [(Actor.STAFF, None), (Actor.ADMIN, PHONE), (Actor.SITE_ADMIN, PHONE)],
)
def test_contact_is_redacted_for_staff_only(world: World, actor: Actor, expected: str | None):
    """
    Verify that a guest's phone is null for STAFF and visible for an admin.

    WHY: contact data follows the same rule as before; test_contact_visibility walks every route.
    """
    response = world.client.get(f"/organizations/{world.org.id}/guests/{world.guest.id}", headers=world.headers(actor))

    assert response.status_code == status.HTTP_200_OK, _describe(response)
    assert response.json()["phone"] == expected


CONTACT_WRITES = [
    pytest.param("POST", "/guests/mazmo", {"username": "cindydark", "instagram_username": "nube"}, id="mazmo"),
    pytest.param("POST", "/guests/manual", {"displayname": "Nueva", "instagram_username": "nube"}, id="manual"),
    pytest.param("PATCH", "/guests/{guest}", {"phone": "+5491155550000"}, id="patch"),
]


@pytest.mark.parametrize(("method", "path", "body"), CONTACT_WRITES)
def test_staff_gets_contact_admin_only_when_writing_contact(world: World, method: str, path: str, body: dict):
    """
    Verify that STAFF gets 403 contact_admin_only when the body carries contact data.

    WHY: the same route without contact fields is open to STAFF (the walk), so the second check must stay.
    """
    url = f"/organizations/{world.org.id}" + path.format(**world.ids(Actor.STAFF))

    response = world.client.request(method, url, json=body, headers=world.headers(Actor.STAFF))

    assert response.status_code == status.HTTP_403_FORBIDDEN, _describe(response)
    assert response.json()["detail"] == "contact_admin_only"


@pytest.mark.parametrize(("method", "path", "body"), CONTACT_WRITES)
@pytest.mark.parametrize("actor", [Actor.ADMIN, Actor.SITE_ADMIN])
def test_admin_writes_contact(world: World, actor: Actor, method: str, path: str, body: dict):
    """
    Verify that an admin may send contact data on the same routes.

    WHY: the contact check must not block who may see contact.
    """
    url = f"/organizations/{world.org.id}" + path.format(**world.ids(actor))

    response = world.client.request(method, url, json=body, headers=world.headers(actor))

    assert response.status_code not in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN), _describe(response)


def test_walk_bodies_carry_no_contact_fields():
    """
    Verify that no walked body sends phone, Instagram or Telegram.

    WHY: with them, STAFF would get contact_admin_only and the walk would test the wrong rule.
    """
    contact = {"phone", "instagram_username", "telegram_username"}
    assert [call for call in CALLS if call.body and contact & set(call.body)] == []


def test_walked_paths_match_their_route(world: World):
    """
    Verify that every walked path matches the route it names.

    WHY: a typo in a path would answer 404 for everyone and still pass the 'not 403' side of the walk.
    """
    ids = world.ids(Actor.STAFF)
    routes = {route.path: route for route in app.routes if isinstance(route, APIRoute)}
    unmatched = [call for call in CALLS if not routes[call.route].path_regex.match(call.path.format(**ids))]
    assert unmatched == []


# -- API tokens (token scopes spec 6.5) --
#
# The token column of the route table: the permission a token needs and the route's weight in
# the external quota. Every other route with {org_id} is USER_ONLY. Written by hand, like the
# user column: a route that starts taking tokens has to be added here on purpose.

TP = ApiTokenPermission
TOKEN_ROUTES: dict[tuple[str, str], tuple[ApiTokenPermission, int]] = {
    ("GET", "/organizations/{org_id}"): (TP.ORGANIZATION_READ, 0),
    ("GET", "/organizations/{org_id}/members"): (TP.MEMBERS_READ, 0),
    ("GET", G + "/banned"): (TP.BANS_READ, 0),
    ("GET", G + "/{guest_id:uuid}/meetups"): (TP.GUESTS_READ, 0),
    ("PATCH", G + "/{guest_id:uuid}/ban"): (TP.BANS_EDIT, 0),
    ("PATCH", G + "/{guest_id:uuid}/unban"): (TP.BANS_EDIT, 0),
    ("GET", "/organizations/{org_id}/geocode"): (TP.MEETUPS_EDIT, 1),
    ("POST", G + "/mazmo"): (TP.GUESTS_EDIT, 1),
    ("POST", G + "/manual"): (TP.GUESTS_EDIT, 0),
    ("GET", G + "/"): (TP.GUESTS_READ, 0),
    ("POST", G + "/refresh-mazmo"): (TP.GUESTS_EDIT, 5),
    ("GET", G + "/{guest_id:uuid}"): (TP.GUESTS_READ, 0),
    ("GET", G + "/by-mazmo-handle/{mazmo_handle}"): (TP.GUESTS_READ, 0),
    ("PATCH", G + "/{guest_id:uuid}/link-mazmo"): (TP.GUESTS_EDIT, 1),
    ("PATCH", G + "/{guest_id:uuid}/unlink-mazmo"): (TP.GUESTS_EDIT, 0),
    ("PATCH", G + "/{guest_id:uuid}"): (TP.GUESTS_EDIT, 0),
    ("POST", G + "/{keep_id:uuid}/merge"): (TP.MERGES_EDIT, 0),
    ("GET", G + "/{guest_id:uuid}/displayname-history"): (TP.GUESTS_READ, 0),
    **{
        ("GET", S + f"/{tab}"): (TP.STATS_READ, 0)
        for tab in (
            "attendance",
            "arrivals",
            "no-shows",
            "demographics",
            "retention",
            "operations",
            "weather",
            "segment",
        )
    },
    ("POST", M + "/"): (TP.MEETUPS_EDIT, 1),
    ("GET", M + "/"): (TP.MEETUPS_READ, 0),
    ("GET", M + "/{meetup_id}"): (TP.MEETUPS_READ, 0),
    ("GET", M + "/{meetup_id}/stats"): (TP.MEETUPS_READ, 0),
    ("POST", M + "/{meetup_id}/sync"): (TP.SYNC_EDIT, 5),
    ("GET", M + "/{meetup_id}/guests"): (TP.RSVPS_READ, 0),
    ("POST", AT + "/add-walkin"): (TP.RSVPS_EDIT, 0),
    ("POST", AT + "/checkin"): (TP.RSVPS_EDIT, 0),
    ("PATCH", AT + "/undo-checkin"): (TP.RSVPS_EDIT, 0),
    ("PATCH", AT + "/type"): (TP.PAYMENTS_EDIT, 0),
    ("PATCH", AT + "/payment"): (TP.PAYMENTS_EDIT, 0),
    ("PATCH", AT + "/payment/undo"): (TP.PAYMENTS_EDIT, 0),
    ("PATCH", M + "/{meetup_id}/enable-payment"): (TP.MEETUPS_EDIT, 0),
    ("PATCH", M + "/{meetup_id}/disable-payment"): (TP.MEETUPS_EDIT, 0),
    ("PATCH", M + "/{meetup_id}/location"): (TP.MEETUPS_EDIT, 1),
    ("PATCH", M + "/{meetup_id}/finalize"): (TP.MEETUPS_EDIT, 0),
    ("PATCH", M + "/{meetup_id}/unfinalize"): (TP.MEETUPS_EDIT, 0),
    ("GET", M + "/{meetup_id}/weather"): (TP.WEATHER_READ, 0),
    ("POST", M + "/{meetup_id}/weather/refresh"): (TP.WEATHER_EDIT, 1),
    ("GET", R): (TP.REGISTRATIONS_READ, 0),
    ("POST", R + "/{request_id:uuid}/approve"): (TP.REGISTRATIONS_EDIT, 0),
    ("POST", R + "/{request_id:uuid}/reject"): (TP.REGISTRATIONS_EDIT, 0),
    ("POST", R + "/{request_id:uuid}/contacted"): (TP.REGISTRATIONS_EDIT, 0),
    ("GET", E + "/"): (TP.EVENTS_READ, 0),
    ("GET", E + "/meetups/{meetup_id}"): (TP.EVENTS_READ, 0),
    ("GET", E + "/guests/{guest_id}"): (TP.EVENTS_READ, 0),
    ("GET", E + "/staff/{staff_id}"): (TP.EVENTS_READ, 0),
}
USER_SECURITY = [{"OAuth2PasswordBearer": []}]
USER_OR_TOKEN_SECURITY = [{"OAuth2PasswordBearer": []}, {"ApiToken": []}]


def _access_dependencies(route: APIRoute) -> list[OrgAccessDependency]:
    def walk(dependant: Dependant) -> list[object]:
        return [call for sub in dependant.dependencies for call in (sub.call, *walk(sub))]

    return [call for call in walk(route.dependant) if isinstance(call, OrgAccessDependency)]


def _org_route_objects() -> dict[tuple[str, str], APIRoute]:
    return {
        (method, route.path): route
        for route in app.routes
        if isinstance(route, APIRoute) and "{org_id" in route.path
        for method in route.methods
    }


def test_token_routes_are_org_routes():
    """
    Verify that every route of the token table exists.

    WHY: a typo in the table would leave the real route out of every token test.
    """
    assert set(TOKEN_ROUTES) <= set(_org_route_objects())


@pytest.mark.parametrize("key", sorted(_org_routes()), ids=" ".join)
def test_route_takes_a_token_only_as_the_table_says(key: tuple[str, str]):
    """
    Verify that each org route asks a token for the permission and external weight of the table,
    and that its OpenAPI security lists the API token scheme only then.

    WHY: a USER_ONLY route must never accept a token (spec 8.1), and Velvet and integrators read openapi.json.
    """
    route = _org_route_objects()[key]
    found = {(dep.token_permission, dep.external) for dep in _access_dependencies(route)}
    method, path = key
    security = app.openapi()["paths"][path.replace(":uuid", "")][method.lower()]["security"]

    if key in TOKEN_ROUTES:
        assert found == {TOKEN_ROUTES[key]}
        assert security == USER_OR_TOKEN_SECURITY
    else:
        assert found == set()
        assert security == USER_SECURITY


@pytest.mark.parametrize("key", sorted(TOKEN_ROUTES), ids=" ".join)
def test_token_route_asks_users_for_what_its_token_creator_needs(key: tuple[str, str]):
    """
    Verify that the user permission of each token route is inside the creator_needs of its token permission.

    WHY: a token never does more than whoever may create it could do (spec 7.2).
    """
    (dependency,) = set(_access_dependencies(_org_route_objects()[key]))
    needs = TOKEN_PERMISSIONS[dependency.token_permission].creator_needs

    assert dependency.user_permission is None or dependency.user_permission in needs


def test_shared_keys_name_the_same_routes_for_users_and_tokens():
    """
    Verify that a key in both catalogs (guests:edit) asks the same permission of users and tokens on every route.

    WHY: a key shared by roles and tokens must mean the same (spec 4.3).
    """
    shared = {p.value for p in OrgPermission} & {p.value for p in ApiTokenPermission}
    wrong = [
        key
        for key, route in _org_route_objects().items()
        for dep in _access_dependencies(route)
        if dep.token_permission.value in shared and dep.user_permission != dep.token_permission.value
    ]

    assert wrong == []
