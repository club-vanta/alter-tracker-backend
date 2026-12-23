"""
Managing tokens with the new catalog (token scopes spec 8, 11 and 13): restrictions on create
and PATCH, the rules on the resulting token, the creator cap, the limit, events and the catalog.
"""

import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import pytest
from fastapi import Depends, status
from fastapi.testclient import TestClient
from sqlmodel import Session, col, select

from app.core.deps import OrgAccess, get_approved_user, get_org_access, resolve_org_access
from app.core.permissions import OrgPermission
from app.core.token_permissions import MAX_TOKENS_PER_ORG, TOKEN_PERMISSIONS, ApiTokenPermission
from app.main import app
from app.models.models import EventLog, EventType, Organization, OrgApiToken, User
from app.services.api_token_admin import (
    CreatorCapError,
    InvalidTokenError,
    TokenChanges,
    TokenSettings,
    _names,  # pyright: ignore[reportPrivateUsage]
    create_token,
    roll_token,
    update_token,
)
from tests.conftest import make_api_token

P = ApiTokenPermission
ALL_ORG = frozenset(OrgPermission)


def _url(org: Organization, token_id: str | None = None, action: str = "") -> str:
    base = f"/organizations/{org.id}/api-tokens"
    return base if token_id is None else f"{base}/{token_id}{action}"


def _soon(days: int = 30) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).isoformat()


def _events(session: Session, org: Organization) -> list[EventLog]:
    session.expire_all()
    return list(session.exec(select(EventLog).where(EventLog.org_id == org.id).order_by(col(EventLog.id))).all())


# -- Create ------------------------------------------------------------------------


def test_create_with_restrictions_returns_them_normalized(
    client: TestClient, org_admin_headers: dict, org: Organization
):
    """
    Verify the exact body of create, list and roll for a token with a window and an IP filter.

    WHY: Velvet builds its types from this shape; ip_filter has to come out with the alias "in".
    """
    not_before = datetime(2027, 1, 1, tzinfo=UTC)
    expires_at = datetime(2027, 3, 1, tzinfo=UTC)
    body = {
        "name": "Puerta Alter",
        "permissions": ["rsvps:edit", "meetups:read", "rsvps:read"],
        "not_before": not_before.isoformat(),
        "expires_at": expires_at.isoformat(),
        "ip_filter": {"in": ["203.0.113.7", "2001:db8::/32"], "not_in": []},
    }

    created = client.post(_url(org), json=body, headers=org_admin_headers)
    assert created.status_code == status.HTTP_201_CREATED, created.text
    token = created.json()
    listed = client.get(_url(org), headers=org_admin_headers).json()
    rolled = client.post(_url(org, token["id"], "/roll"), json={"grace_seconds": 0}, headers=org_admin_headers)

    expected: dict[str, Any] = {
        "name": "Puerta Alter",
        "permissions": ["meetups:read", "rsvps:edit"],
        "status": "active",
        "not_before": "2027-01-01T00:00:00Z",
        "expires_at": "2027-03-01T00:00:00Z",
        "ip_filter": {"in": ["203.0.113.7/32", "2001:db8::/32"], "not_in": []},
        "last_used_at": None,
        "prev_expires_at": None,
    }
    for answer in (token, listed[0], rolled.json()):
        assert {key: answer[key] for key in expected} == expected
        assert set(answer) >= {"id", "created_at", "created_by_id"}
    assert "secret" in token
    assert "secret" not in listed[0]


def test_create_event_names_permissions_window_and_filter_size_but_no_ip(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization
):
    """WHY: The reason is read by anyone with events:view_all: it says what a token can do, never the IPs (spec 11)."""
    body = {
        "name": "Puerta",
        "permissions": ["meetups:read", "rsvps:edit"],
        "not_before": "2027-01-01T00:00:00Z",
        "expires_at": "2027-03-01T00:00:00Z",
        "ip_filter": {"in": ["203.0.113.0/24", "198.51.100.7/32"], "not_in": []},
    }
    token_id = client.post(_url(org), json=body, headers=org_admin_headers).json()["id"]

    (event,) = _events(session, org)
    assert event.reason == (
        f"API token 'Puerta' (id={token_id}) created with meetups:read, rsvps:edit; "
        "not_before 2027-01-01T00:00Z; expires 2027-03-01T00:00Z; ip filter 2 in, 0 not_in"
    )


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        ({"ip_filter": {"in": ["10.0.0.5/24"], "not_in": []}}, "use 10.0.0.0/24"),
        ({"ip_filter": {"in": ["not-an-ip"], "not_in": []}}, "not an IP range"),
        ({"ip_filter": {"in": ["::ffff:203.0.113.0/120"], "not_in": []}}, "use 203.0.113.0/24"),
        ({"ip_filter": {"in": ["203.0.113.7/32", "203.0.113.7"], "not_in": []}}, "must not repeat"),
        ({"ip_filter": {"in": [f"10.0.0.{i}/32" for i in range(21)], "not_in": []}}, "at most 20"),
        ({"permissions": ["meetups:write"]}, "registrations:create"),
        ({"permissions": ["payments:edit"]}, "'payments:edit' requires 'rsvps:read'"),
        ({"permissions": ["registrations:edit", "contact:edit"]}, "'contact:edit' requires 'guests:edit'"),
        ({"permissions": ["registrations:create", "meetups:read"]}, "cannot be combined"),
        ({"permissions": ["contact:read"]}, "must expire within 365 days"),
        ({"permissions": ["contact:read"], "expires_at": _soon(400)}, "must expire within 365 days"),
        ({"not_before": "2027-03-01T00:00:00Z", "expires_at": "2027-03-01T00:00:00Z"}, "must be before"),
        ({"expires_at": "2027-03-01T00:00:00"}, "timezone"),
        ({"not_before": "2027-03-01T00:00:00"}, "timezone"),
    ],
)
def test_create_rejects_tokens_that_break_a_rule(
    client: TestClient, org_admin_headers: dict, org: Organization, body: dict, fragment: str
):
    """WHY: Each rule of spec 13.2 closes a gap: a wrong filter, a leak of contact, an oracle, a dead window."""
    resp = client.post(
        _url(org), json={"name": "T", "permissions": ["meetups:read"], **body}, headers=org_admin_headers
    )

    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert fragment in resp.text


def test_create_stores_edit_without_the_read_it_includes(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization
):
    """WHY: Only what was asked is stored, normalized (spec 4.3)."""
    resp = client.post(
        _url(org), json={"name": "T", "permissions": ["guests:read", "guests:edit"]}, headers=org_admin_headers
    )

    assert resp.json()["permissions"] == ["guests:edit"]
    row = session.get(OrgApiToken, resp.json()["id"])
    assert row is not None
    assert row.permissions == ["guests:edit"]


def test_create_answers_409_past_the_token_limit(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization, admin_user: User
):
    """WHY: Velvet's list does not paginate; deleted tokens do not count (spec 5.2)."""
    for i in range(MAX_TOKENS_PER_ORG - 1):
        make_api_token(session, org=org, created_by=admin_user, name=f"T{i}")
    make_api_token(session, org=org, created_by=admin_user, name="gone", status="deleted")

    last = client.post(_url(org), json={"name": "50", "permissions": ["meetups:read"]}, headers=org_admin_headers)
    over = client.post(_url(org), json={"name": "51", "permissions": ["meetups:read"]}, headers=org_admin_headers)

    assert last.status_code == status.HTTP_201_CREATED
    assert over.status_code == status.HTTP_409_CONFLICT
    assert "already has 50 tokens" in over.json()["detail"]


@pytest.mark.parametrize("headers_fixture", ["org_admin_headers", "site_admin_headers"])
def test_admin_and_site_admin_can_grant_every_permission(
    client: TestClient, org: Organization, headers_fixture: str, request: pytest.FixtureRequest
):
    """WHY: In v1 only ADMIN and SITE_ADMIN manage tokens, and they hold every OrgPermission."""
    headers = request.getfixturevalue(headers_fixture)
    everything = [p.value for p in ApiTokenPermission if p != P.REGISTRATIONS_CREATE]

    resp = client.post(
        _url(org), json={"name": "Todo", "permissions": everything, "expires_at": _soon()}, headers=headers
    )

    assert resp.status_code == status.HTTP_201_CREATED, resp.text


# -- PATCH -------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["name", "status", "permissions", "ip_filter"])
def test_patch_rejects_explicit_null_for_not_null_fields(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization, admin_user: User, field: str
):
    """WHY: The columns are NOT NULL; today a null was ignored in silence, now it says so (spec 13.2)."""
    token, _ = make_api_token(session, org=org, created_by=admin_user)

    resp = client.patch(_url(org, str(token.id)), json={field: None}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


def test_patch_rejects_an_empty_permission_list(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization, admin_user: User
):
    """WHY: A token needs at least one permission, as on create."""
    token, _ = make_api_token(session, org=org, created_by=admin_user)

    resp = client.patch(_url(org, str(token.id)), json={"permissions": []}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


@pytest.mark.parametrize(
    ("stored", "patch", "fragment"),
    [
        ({"permissions": ("contact:read",), "expires": 30}, {"expires_at": None}, "must expire"),
        ({"permissions": ("meetups:read",), "expires": None}, {"permissions": ["contact:read"]}, "must expire"),
        ({"permissions": ("meetups:read",), "expires": 30}, {"not_before": _soon(60)}, "must be before"),
    ],
)
def test_patch_checks_the_resulting_token(
    client: TestClient,
    org_admin_headers: dict,
    session: Session,
    org: Organization,
    admin_user: User,
    stored: dict,
    patch: dict,
    fragment: str,
):
    """
    Verify that the cross-field rules run on the token as it would be stored, not on the partial body.

    WHY: Otherwise a contact token could drop its expiry, or gain contact:read without sending expires_at.
    """
    expires = datetime.now(UTC) + timedelta(days=stored["expires"]) if stored["expires"] else None
    token, _ = make_api_token(
        session, org=org, created_by=admin_user, permissions=stored["permissions"], expires_at=expires
    )

    resp = client.patch(_url(org, str(token.id)), json=patch, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert fragment in resp.json()["detail"]


def test_patch_can_disable_a_token_whose_row_breaks_a_rule(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization, admin_user: User
):
    """WHY: Stopping a compromised token must always work, whatever its row holds (spec 13.2)."""
    token, _ = make_api_token(session, org=org, created_by=admin_user, permissions=("payments:edit",))

    resp = client.patch(_url(org, str(token.id)), json={"status": "disabled"}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["status"] == "disabled"
    assert resp.json()["permissions"] == []


def test_patch_event_names_what_changed_without_ips(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization, admin_user: User
):
    """WHY: The audit trail says what was granted and revoked; the filter itself stays in the token (spec 11)."""
    token, _ = make_api_token(session, org=org, created_by=admin_user, permissions=("meetups:read", "bans:read"))

    resp = client.patch(
        _url(org, str(token.id)),
        json={"permissions": ["meetups:read", "rsvps:edit"], "ip_filter": {"in": ["203.0.113.0/24"], "not_in": []}},
        headers=org_admin_headers,
    )

    assert resp.status_code == status.HTTP_200_OK
    (event,) = _events(session, org)
    assert event.event_type == EventType.API_TOKEN_UPDATED
    assert event.reason == (
        f"API token 'Test token' (id={token.id}) updated: granted rsvps:edit; revoked bans:read; "
        "ip filter changed (ip filter 1 in, 0 not_in)"
    )


def test_patch_without_changes_writes_no_event(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization, admin_user: User
):
    """WHY: An event per no-op would bury the real changes."""
    token, _ = make_api_token(session, org=org, created_by=admin_user)

    resp = client.patch(
        _url(org, str(token.id)),
        json={"name": "Test token", "permissions": ["registrations:create"]},
        headers=org_admin_headers,
    )

    assert resp.status_code == status.HTTP_200_OK
    assert _events(session, org) == []


# -- Creator cap (service: in v1 every route caller holds every OrgPermission) -----------------


def _editor_without(*missing: OrgPermission) -> frozenset[OrgPermission]:
    return ALL_ORG - set(missing)


def test_create_needs_the_creator_needs_of_every_key(session: Session, org: Organization, admin_user: User):
    """WHY: A token never has more than whoever creates it (spec 8.1 rule 3)."""
    assert admin_user.id is not None

    with pytest.raises(CreatorCapError, match="Cannot grant 'events:read': you lack 'events:view_all'"):
        create_token(
            session,
            org_id=org.id,
            name="Auditoria",
            settings=TokenSettings([P.EVENTS_READ]),
            editor=_editor_without(OrgPermission.EVENTS_VIEW_ALL),
            actor_id=admin_user.id,
            now=datetime.now(UTC),
        )


def _patch(token: OrgApiToken, session: Session, editor: frozenset[OrgPermission], **fields: Any) -> list[str]:
    ip = fields.pop("ip_filter", None)
    changes = TokenChanges(
        sent=frozenset(fields) | ({"ip_filter"} if ip is not None else set()),
        ip_in=ip[0] if ip else None,
        ip_not_in=ip[1] if ip else None,
        **fields,
    )
    return update_token(session, token, changes, editor=editor, actor_id=0, now=datetime.now(UTC))


@pytest.fixture
def audit_token(session: Session, org: Organization, admin_user: User) -> OrgApiToken:
    """events:read, with a window and a filter, edited by someone without events:view_all."""
    token, _ = make_api_token(
        session,
        org=org,
        created_by=admin_user,
        permissions=("events:read", "meetups:read"),
        not_before=datetime.now(UTC) + timedelta(days=1),
        expires_at=datetime.now(UTC) + timedelta(days=30),
        ip_in=("203.0.113.0/24", "198.51.100.0/24"),
        ip_not_in=("203.0.113.9/32",),
    )
    return token


LACKS_EVENTS = _editor_without(OrgPermission.EVENTS_VIEW_ALL)


@pytest.mark.parametrize(
    "fields",
    [
        {"not_before": None},
        {"not_before": datetime.now(UTC)},
        {"expires_at": None},
        {"expires_at": datetime.now(UTC) + timedelta(days=60)},
        {"ip_filter": (["203.0.113.0/24", "198.51.100.0/24", "192.0.2.0/24"], ["203.0.113.9/32"])},
        {"ip_filter": (["203.0.113.0/24", "198.51.100.0/24"], [])},
        {"ip_filter": ([], ["203.0.113.9/32"])},
    ],
)
def test_loosening_a_token_checks_the_cap_on_every_key(
    session: Session, audit_token: OrgApiToken, fields: dict[str, Any]
):
    """
    Verify that removing or moving a restriction, or widening the filter, needs the cap on all the token's keys.

    WHY: Each puts back in use something the editor might not be able to give (spec 8.1 rule 6).
    """
    with pytest.raises(CreatorCapError, match="events:read"):
        _patch(audit_token, session, LACKS_EVENTS, **fields)


def test_reactivating_and_rolling_check_the_cap(session: Session, audit_token: OrgApiToken):
    """WHY: A reactivation or a new secret puts the whole token back in use (spec 8.1 rule 6)."""
    audit_token.status = "disabled"

    with pytest.raises(CreatorCapError):
        _patch(audit_token, session, LACKS_EVENTS, status="active")
    with pytest.raises(CreatorCapError):
        roll_token(session, audit_token, grace_seconds=0, editor=LACKS_EVENTS, actor_id=0, now=datetime.now(UTC))


@pytest.mark.parametrize(
    "fields",
    [
        {"permissions": [P.MEETUPS_READ]},
        {"name": "Otro"},
        {"status": "disabled"},
        {"ip_filter": (["203.0.113.0/24"], ["203.0.113.9/32", "203.0.113.10/32"])},
        {"expires_at": datetime.now(UTC) + timedelta(days=10)},
        {"not_before": datetime.now(UTC) + timedelta(days=2)},
    ],
)
def test_tightening_or_removing_needs_no_cap(session: Session, audit_token: OrgApiToken, fields: dict[str, Any]):
    """WHY: An editor without X who only removes Y, or narrows the token, must not get a 403 for X (spec 13.2)."""
    assert _patch(audit_token, session, LACKS_EVENTS, **fields)


def test_granting_needs_the_cap_only_for_added_keys(session: Session, audit_token: OrgApiToken):
    """WHY: The PATCH sends the whole list; only the new keys are given by this editor."""
    lacks_ban = _editor_without(OrgPermission.GUESTS_BAN)

    assert _patch(audit_token, session, lacks_ban, permissions=[P.EVENTS_READ, P.MEETUPS_READ, P.BANS_READ])
    with pytest.raises(CreatorCapError, match="bans:edit"):
        _patch(audit_token, session, lacks_ban, permissions=[P.EVENTS_READ, P.MEETUPS_READ, P.BANS_EDIT])


def test_rules_run_before_anything_changes(session: Session, audit_token: OrgApiToken):
    """WHY: A rejected PATCH must leave nothing pending in the session."""
    with pytest.raises(InvalidTokenError):
        _patch(audit_token, session, ALL_ORG, permissions=[P.PAYMENTS_EDIT])

    assert audit_token.permissions == ["events:read", "meetups:read"]


def test_long_permission_lists_are_cut_with_and_n_more():
    """WHY: The reason is cut at 500 characters; the list must say how much it left out (spec 11)."""
    keys = [f"resource{i:02d}:edit" for i in range(30)]

    text = _names(keys)

    assert len(text) <= 320
    assert text.endswith(" more")
    shown = text.split(" and ")[0].split(", ")
    assert text.endswith(f"and {30 - len(shown)} more")


# -- Catalog ---------------------------------------------------------------------------


def test_catalog_lists_every_key_with_its_rules(client: TestClient, org_admin_headers: dict, org: Organization):
    """WHY: Velvet's grid is built from it: order, implied reads, requires and grantable (spec 13.1)."""
    resp = client.get(_url(org, "catalog"), headers=org_admin_headers)

    assert resp.status_code == status.HTTP_200_OK
    body = resp.json()
    assert [entry["key"] for entry in body["permissions"]] == [p.value for p in TOKEN_PERMISSIONS]
    by_key = {entry["key"]: entry for entry in body["permissions"]}
    assert by_key["guests:edit"] == {
        "key": "guests:edit",
        "resource": "guests",
        "level": "edit",
        "implies": ["guests:read"],
        "requires": [],
        "grantable": True,
    }
    assert by_key["merges:edit"]["requires"] == ["guests:edit", "contact:edit"]
    assert by_key["payments:edit"]["implies"] == []
    assert all(entry["grantable"] for entry in body["permissions"])
    assert body["templates"][0] == {"key": "website_registrations", "permissions": ["registrations:create"]}
    assert len(body["templates"]) == 8
    assert body["limits"] == {"max_ip_entries": 20, "contact_max_days": 365}


def test_catalog_returns_401_without_auth(client: TestClient, org: Organization):
    """WHY: The catalog is part of token management: a user's session only."""
    assert client.get(_url(org, "catalog")).status_code == status.HTTP_401_UNAUTHORIZED


def test_catalog_returns_401_for_an_api_token(
    client: TestClient, session: Session, org: Organization, admin_user: User
):
    """WHY: No token manages tokens, nor learns how they are built (spec 8.1 rule 1)."""
    _, secret = make_api_token(session, org=org, created_by=admin_user)

    resp = client.get(_url(org, "catalog"), headers={"Authorization": f"Bearer {secret}"})

    assert resp.status_code == status.HTTP_401_UNAUTHORIZED


def test_catalog_returns_403_for_staff(client: TestClient, org_staff_headers: dict, org: Organization):
    """WHY: Only api_tokens:manage opens token management."""
    assert client.get(_url(org, "catalog"), headers=org_staff_headers).status_code == status.HTTP_403_FORBIDDEN


def test_granting_a_requirement_caps_the_key_it_brings_back_to_life(
    session: Session, org: Organization, admin_user: User
):
    """
    Verify that granting guests:edit and contact:edit to a row with a dead merges:edit checks merges:edit too.

    WHY: A key without its requires grants nothing until they are granted; then its editor must be able to give it.
    """
    token, _ = make_api_token(
        session,
        org=org,
        created_by=admin_user,
        permissions=("merges:edit",),
        expires_at=datetime.now(UTC) + timedelta(days=30),
    )
    lacks_merge = _editor_without(OrgPermission.GUESTS_MERGE)

    with pytest.raises(CreatorCapError, match="merges:edit"):
        _patch(token, session, lacks_merge, permissions=[P.GUESTS_EDIT, P.MERGES_EDIT, P.CONTACT_EDIT])


def test_patch_event_does_not_call_a_read_covered_by_an_edit_revoked(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization, admin_user: User
):
    """WHY: rsvps:read to rsvps:edit keeps reading RSVPs; the audit trail must not say it was taken away."""
    token, _ = make_api_token(session, org=org, created_by=admin_user, permissions=("rsvps:read",))

    client.patch(_url(org, str(token.id)), json={"permissions": ["rsvps:edit"]}, headers=org_admin_headers)

    (event,) = _events(session, org)
    assert event.reason == f"API token 'Test token' (id={token.id}) updated: granted rsvps:edit"


def test_create_rejects_an_ipv6_zone_index(client: TestClient, org_admin_headers: dict, org: Organization):
    """WHY: A zone index makes the same range look different and can overflow the column (a 500)."""
    resp = client.post(
        _url(org),
        json={"name": "T", "permissions": ["meetups:read"], "ip_filter": {"in": ["fe80::1%eth0/128"], "not_in": []}},
        headers=org_admin_headers,
    )

    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert "zone index" in resp.text


@pytest.fixture
def without_meetup_permissions(session: Session) -> Iterator[None]:
    """The caller's org access without meetups:import and meetups:manage, as a role that lacks them would give."""

    def access(org_id: uuid.UUID, current_user: Annotated[User, Depends(get_approved_user)]) -> OrgAccess:
        full = resolve_org_access(session, current_user, org_id)
        return replace(
            full, permissions=full.permissions - {OrgPermission.MEETUPS_IMPORT, OrgPermission.MEETUPS_MANAGE}
        )

    app.dependency_overrides[get_org_access] = access
    yield
    del app.dependency_overrides[get_org_access]


def test_create_returns_403_when_the_creator_lacks_what_the_token_grants(
    client: TestClient, org_admin_headers: dict, org: Organization, without_meetup_permissions: None
):
    """
    Verify that a token manager without meetups:manage gets 403 creating a meetups:edit token.

    WHY: Managing tokens must not be a way to get permissions the member does not have (spec 8.1).
    """
    resp = client.post(_url(org), json={"name": "T", "permissions": ["meetups:edit"]}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_403_FORBIDDEN
    assert "Cannot grant 'meetups:edit'" in resp.text


def test_roll_returns_403_when_the_editor_lacks_what_the_token_grants(
    client: TestClient,
    session: Session,
    org_admin_headers: dict,
    org: Organization,
    admin_user: User,
    without_meetup_permissions: None,
):
    """
    Verify that rolling a meetups:edit token as a member without meetups:manage returns 403.

    WHY: A new secret puts the whole token in the hands of the caller (spec 8.1 rule 6).
    """
    token, _ = make_api_token(session, org=org, created_by=admin_user, permissions=("meetups:edit",))
    resp = client.post(_url(org, str(token.id), "/roll"), json={"grace_seconds": 0}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_403_FORBIDDEN
    assert "Cannot grant 'meetups:edit'" in resp.text
