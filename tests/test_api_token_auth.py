"""
API tokens of an org: secret format, token authentication and GET /api-tokens/verify.

A token authenticates integrations (the website's Worker), never a user: JWT
routes reject it, and a token only does what its permissions allow.
"""

import hashlib
import re
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException, Request, status
from fastapi.testclient import TestClient
from sqlmodel import Session
from structlog.testing import capture_logs

from app.core.deps import require_token_permission
from app.models.models import ApiTokenPermission, Organization, OrgApiToken, User
from app.services.api_tokens import TokenPrincipal, generate_secret, hash_secret, is_well_formed
from tests.conftest import make_api_token
from tests.test_route_permissions import CALLS, TOKEN_ROUTES, Actor, World, _describe

REGISTRATIONS = "/integrations/registrations"


def _verify(client: TestClient, secret: str | None):
    headers = {"Authorization": f"Bearer {secret}"} if secret is not None else {}
    return client.get("/api-tokens/verify", headers=headers)


def _flip_char(char: str) -> str:
    return "B" if char == "A" else "A"


def test_generated_secret_format():
    """WHY: The vnt_ prefix and checksum let secret scanners spot a leaked token."""
    secret = generate_secret()

    assert re.fullmatch(r"vnt_[0-9A-Za-z]{46}", secret)
    assert is_well_formed(secret)
    tampered = secret[:10] + _flip_char(secret[10]) + secret[11:]
    assert is_well_formed(tampered) is False
    assert is_well_formed(secret[:10] + "-" + secret[11:]) is False


def test_hash_secret_is_sha256_hex():
    """WHY: Only the hash is stored; a long random secret needs no slow hash."""
    secret = generate_secret()

    assert hash_secret(secret) == hashlib.sha256(secret.encode()).hexdigest()


def test_verify_with_active_token_returns_200(
    client: TestClient, session: Session, org: Organization, admin_user: User
):
    """WHY: The Worker checks its configuration with this route."""
    _, secret = make_api_token(session, org=org, created_by=admin_user)

    resp = _verify(client, secret)

    assert resp.status_code == status.HTTP_200_OK
    assert resp.json() == {"status": "active"}


@pytest.mark.parametrize("case", ["missing", "malformed", "unknown", "disabled", "deleted", "expired", "not_yet"])
def test_verify_rejects_bad_tokens_with_401(
    client: TestClient, session: Session, org: Organization, admin_user: User, case: str
):
    """WHY: Only an active token of a known org, inside its validity window, authenticates (verify too, spec 9.2)."""
    secret: str | None
    if case == "missing":
        secret = None
    elif case == "malformed":
        secret = "abc"
    elif case == "unknown":
        secret = generate_secret()
    elif case == "expired":
        _, secret = make_api_token(
            session, org=org, created_by=admin_user, expires_at=datetime.now(UTC) - timedelta(minutes=1)
        )
    elif case == "not_yet":
        _, secret = make_api_token(
            session, org=org, created_by=admin_user, not_before=datetime.now(UTC) + timedelta(minutes=1)
        )
    else:
        _, secret = make_api_token(session, org=org, created_by=admin_user, status=case)

    resp = _verify(client, secret)

    assert resp.status_code == status.HTTP_401_UNAUTHORIZED
    assert resp.headers["www-authenticate"] == "Bearer"


def _with_previous_secret(session: Session, token: OrgApiToken, prev_expires_at: datetime) -> str:
    previous = generate_secret()
    token.prev_secret_hash = hash_secret(previous)
    token.prev_expires_at = prev_expires_at
    session.add(token)
    session.flush()
    return previous


def test_verify_accepts_previous_secret_during_grace(
    client: TestClient, session: Session, org: Organization, admin_user: User
):
    """WHY: A roll with a grace period keeps the old secret working while the Worker is updated."""
    token, _ = make_api_token(session, org=org, created_by=admin_user)
    previous = _with_previous_secret(session, token, datetime.now(UTC) + timedelta(hours=1))

    assert _verify(client, previous).status_code == status.HTTP_200_OK


def test_verify_rejects_previous_secret_after_grace(
    client: TestClient, session: Session, org: Organization, admin_user: User
):
    """WHY: Once the grace period ends, the old secret is dead."""
    token, _ = make_api_token(session, org=org, created_by=admin_user)
    previous = _with_previous_secret(session, token, datetime.now(UTC) - timedelta(seconds=1))

    assert _verify(client, previous).status_code == status.HTTP_401_UNAUTHORIZED


def test_registration_updates_last_used_at_at_most_once_per_minute(
    client: TestClient, session: Session, org: Organization, admin_user: User
):
    """WHY: Admins see when a token was last used, without a write on every request."""
    token, secret = make_api_token(session, org=org, created_by=admin_user)
    headers = {"Authorization": f"Bearer {secret}"}

    client.post(REGISTRATIONS, json={}, headers=headers)
    session.refresh(token)
    first = token.last_used_at
    assert first is not None

    client.post(REGISTRATIONS, json={}, headers=headers)
    session.refresh(token)
    assert token.last_used_at == first

    token.last_used_at = datetime.now(UTC) - timedelta(minutes=2)
    session.add(token)
    session.flush()
    client.post(REGISTRATIONS, json={}, headers=headers)
    session.refresh(token)
    assert token.last_used_at is not None
    assert token.last_used_at > datetime.now(UTC) - timedelta(minutes=1)


def test_verify_leaves_last_used_at_as_it_was(
    client: TestClient, session: Session, org: Organization, admin_user: User
):
    """
    Verify that GET /api-tokens/verify does not record a use.

    WHY: A leaked secret checked from a blocked IP must not hide its abuse behind a fresh last use (spec 9.3).
    """
    token, secret = make_api_token(session, org=org, created_by=admin_user)

    assert _verify(client, secret).status_code == status.HTTP_200_OK

    session.refresh(token)
    assert token.last_used_at is None


def test_require_token_permission_returns_403_without_it(org: Organization):
    """WHY: A token only does what its permissions allow."""
    dependency = require_token_permission(ApiTokenPermission.REGISTRATIONS_CREATE)
    principal = TokenPrincipal(token_id=org.id, org_id=org.id, name="No perms", permissions=frozenset())
    request = Request({"type": "http", "method": "POST", "path": REGISTRATIONS, "headers": [], "query_string": b""})

    with pytest.raises(HTTPException) as exc_info:
        dependency.check(request, principal)

    assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN
    assert exc_info.value.detail == (
        f"Cannot call '{REGISTRATIONS}': this API token lacks the 'registrations:create' permission. "
        "Ask an organization admin to edit the token in the organization's API tokens settings."
    )


def test_require_token_permission_is_one_object_per_permission():
    """WHY: A cached dependency keeps the request cache and openapi.json stable."""
    first = require_token_permission(ApiTokenPermission.REGISTRATIONS_CREATE)
    assert require_token_permission(ApiTokenPermission.REGISTRATIONS_CREATE) is first


def test_site_token_reads_no_guests_nor_meetups(
    client: TestClient, session: Session, org: Organization, admin_user: User
):
    """
    Verify that the site token (registrations:create only) gets 403 on the guests list and the
    meetups list (they take tokens with guests:read and meetups:read).

    WHY: A leaked site token must not read guests or meetups.
    """
    _, secret = make_api_token(session, org=org, created_by=admin_user)
    headers = {"Authorization": f"Bearer {secret}"}

    guests = client.get(f"/organizations/{org.id}/guests/", headers=headers)
    meetups = client.get(f"/organizations/{org.id}/meetups/", headers=headers)

    assert guests.status_code == status.HTTP_403_FORBIDDEN
    assert "lacks the 'guests:read' permission" in guests.json()["detail"]
    assert meetups.status_code == status.HTTP_403_FORBIDDEN
    assert "lacks the 'meetups:read' permission" in meetups.json()["detail"]


@pytest.fixture
def world(
    client: TestClient,
    session: Session,
    org: Organization,
    site_admin_user: User,
    mock_mazmo_for_guests,
    mock_mazmo_for_meetups,
) -> World:
    """The org of the route walk (tests/test_route_permissions.py)."""
    return World(client, session, org, site_admin_user)


def test_site_token_reaches_no_org_route(world: World):
    """
    Verify that the site token (registrations:create only) gets 401 on every USER_ONLY route with {org_id}
    and 403 on every route that takes tokens.

    WHY: a leaked site token must not reach any org route (token scopes spec 15.1).
    """
    secret = make_api_token(world.session, org=world.org, created_by=world.admin_user)[1]
    headers = {"Authorization": f"Bearer {secret}"}

    wrong = [
        _describe(response)
        for call in CALLS
        if (response := world.call(call, Actor.ADMIN, headers)).status_code
        != (status.HTTP_403_FORBIDDEN if (call.method, call.route) in TOKEN_ROUTES else status.HTTP_401_UNAUTHORIZED)
    ]

    assert wrong == []


def test_verify_warns_about_stored_permissions_without_effect(
    client: TestClient, session: Session, org: Organization, admin_user: User
):
    """
    Verify that a token with payments:edit but no rsvps:read logs a warning naming the dropped key.

    WHY: A key without its requires grants nothing; the log is how an admin learns the token is wrong.
    """
    _, secret = make_api_token(session, org=org, created_by=admin_user, permissions=("payments:edit",))

    with capture_logs() as logs:
        assert _verify(client, secret).status_code == status.HTTP_200_OK

    dropped = [entry for entry in logs if entry["event"] == "API token permissions without effect, ignored"]
    assert [entry["permissions"] for entry in dropped] == [["payments:edit"]]
