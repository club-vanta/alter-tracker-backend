"""
Managing org API tokens: /organizations/{org_id}/api-tokens (org ADMIN only).

Create shows the secret once; roll keeps the old secret for a grace period;
PATCH disables or renames; DELETE is logical. Every action is audited, and
no API token can manage tokens.
"""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.models.models import EventLog, EventType, Organization, OrgApiToken, User
from app.services.api_tokens import hash_secret, is_well_formed
from tests.conftest import make_api_token, make_org

CREATE_BODY = {"name": "Sitio club-vanta.com", "permissions": ["registrations:create"]}


def _url(org_id, token_id=None, action: str = "") -> str:
    base = f"/organizations/{org_id}/api-tokens"
    if token_id is None:
        return base
    return f"{base}/{token_id}{action}"


def _create(client: TestClient, headers: dict, org: Organization, **overrides) -> dict:
    resp = client.post(_url(org.id), json={**CREATE_BODY, **overrides}, headers=headers)
    assert resp.status_code == status.HTTP_201_CREATED, resp.text
    return resp.json()


def _verify(client: TestClient, secret: str) -> int:
    return client.get("/api-tokens/verify", headers={"Authorization": f"Bearer {secret}"}).status_code


def _roll(client: TestClient, headers: dict, org: Organization, token_id: str, grace_seconds: int) -> dict:
    resp = client.post(_url(org.id, token_id, "/roll"), json={"grace_seconds": grace_seconds}, headers=headers)
    assert resp.status_code == status.HTTP_200_OK, resp.text
    return resp.json()


def test_create_returns_secret_once(client: TestClient, org_admin_headers: dict, session: Session, org: Organization):
    """WHY: The secret is shown once; only its hash is stored and lists never carry it."""
    created = _create(client, org_admin_headers, org)
    secret = created["secret"]

    assert is_well_formed(secret)
    listed = client.get(_url(org.id), headers=org_admin_headers).json()
    assert [t["id"] for t in listed] == [created["id"]]
    for key in ("secret", "secret_hash", "prev_secret_hash"):
        assert key not in listed[0]
    row = session.get(OrgApiToken, created["id"])
    assert row is not None
    assert secret not in {str(value) for value in row.model_dump().values()}
    assert row.secret_hash == hash_secret(secret)


def test_create_requires_org_admin(client: TestClient, org_staff_headers: dict, org: Organization):
    """WHY: Only an org ADMIN hands out credentials of the org."""
    as_staff = client.post(_url(org.id), json=CREATE_BODY, headers=org_staff_headers)
    anonymous = client.post(_url(org.id), json=CREATE_BODY)

    assert as_staff.status_code == status.HTTP_403_FORBIDDEN
    assert anonymous.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.parametrize(
    "overrides",
    [
        {"expires_at": (datetime.now(UTC) - timedelta(days=1)).isoformat()},
        {"permissions": []},
        {"permissions": ["guests:write"]},
        {"permissions": ["registrations:create", "registrations:create"]},
        {"name": ""},
        {"name": " padded "},
    ],
)
def test_create_rejects_bad_input(client: TestClient, org_admin_headers: dict, org: Organization, overrides: dict):
    """WHY: A token must have a name, known permissions and a future expiry, if any."""
    resp = client.post(_url(org.id), json={**CREATE_BODY, **overrides}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


def test_roll_with_grace_keeps_both_secrets(client: TestClient, org_admin_headers: dict, org: Organization):
    """WHY: The Worker keeps working while its secret is updated."""
    created = _create(client, org_admin_headers, org)

    rolled = _roll(client, org_admin_headers, org, created["id"], 3600)

    assert _verify(client, created["secret"]) == status.HTTP_200_OK
    assert _verify(client, rolled["secret"]) == status.HTTP_200_OK
    prev_expires_at = datetime.fromisoformat(rolled["prev_expires_at"])
    assert abs(prev_expires_at - (datetime.now(UTC) + timedelta(hours=1))) < timedelta(seconds=5)
    assert rolled["permissions"] == created["permissions"]


def test_roll_without_grace_kills_old_secret(client: TestClient, org_admin_headers: dict, org: Organization):
    """WHY: A leaked secret must be killable at once."""
    created = _create(client, org_admin_headers, org)

    rolled = _roll(client, org_admin_headers, org, created["id"], 0)

    assert _verify(client, created["secret"]) == status.HTTP_401_UNAUTHORIZED
    assert _verify(client, rolled["secret"]) == status.HTTP_200_OK
    assert rolled["prev_expires_at"] is None


def test_roll_twice_during_grace_drops_oldest(client: TestClient, org_admin_headers: dict, org: Organization):
    """WHY: Only one previous secret is kept; rolling again kills the oldest."""
    s1 = _create(client, org_admin_headers, org)
    s2 = _roll(client, org_admin_headers, org, s1["id"], 3600)
    s3 = _roll(client, org_admin_headers, org, s1["id"], 3600)

    assert _verify(client, s1["secret"]) == status.HTTP_401_UNAUTHORIZED
    assert _verify(client, s2["secret"]) == status.HTTP_200_OK
    assert _verify(client, s3["secret"]) == status.HTTP_200_OK


def test_patch_disable_and_enable(client: TestClient, org_admin_headers: dict, org: Organization):
    """WHY: An admin can pause a token without losing it."""
    created = _create(client, org_admin_headers, org)
    url = _url(org.id, created["id"])

    disabled = client.patch(url, json={"status": "disabled"}, headers=org_admin_headers)
    assert disabled.status_code == status.HTTP_200_OK
    assert disabled.json()["status"] == "disabled"
    assert _verify(client, created["secret"]) == status.HTTP_401_UNAUTHORIZED

    enabled = client.patch(url, json={"status": "active"}, headers=org_admin_headers)
    assert enabled.status_code == status.HTTP_200_OK
    assert _verify(client, created["secret"]) == status.HTTP_200_OK

    deleted = client.patch(url, json={"status": "deleted"}, headers=org_admin_headers)
    assert deleted.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


def test_delete_is_logical(client: TestClient, org_admin_headers: dict, session: Session, org: Organization):
    """WHY: Events keep pointing at the token row, but the token is gone for every purpose."""
    created = _create(client, org_admin_headers, org)
    url = _url(org.id, created["id"])

    resp = client.delete(url, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_204_NO_CONTENT
    assert client.get(_url(org.id), headers=org_admin_headers).json() == []
    assert _verify(client, created["secret"]) == status.HTTP_401_UNAUTHORIZED
    session.expire_all()
    row = session.get(OrgApiToken, created["id"])
    assert row is not None
    assert row.status == "deleted"
    assert client.patch(url, json={"name": "X"}, headers=org_admin_headers).status_code == status.HTTP_404_NOT_FOUND
    assert (
        client.post(
            _url(org.id, created["id"], "/roll"), json={"grace_seconds": 0}, headers=org_admin_headers
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert client.delete(url, headers=org_admin_headers).status_code == status.HTTP_404_NOT_FOUND


def test_token_of_other_org_returns_404(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization, admin_user: User
):
    """WHY: An admin of one org must not touch, or learn about, another org's tokens."""
    other_org = make_org(session, name="Other Org", slug="other-org-tokens")
    token, secret = make_api_token(session, org=other_org, created_by=admin_user, name="Secret Token Name")

    responses = [
        client.post(_url(org.id, token.id, "/roll"), json={"grace_seconds": 0}, headers=org_admin_headers),
        client.patch(_url(org.id, token.id), json={"status": "disabled"}, headers=org_admin_headers),
        client.delete(_url(org.id, token.id), headers=org_admin_headers),
    ]

    for resp in responses:
        assert resp.status_code == status.HTTP_404_NOT_FOUND
        assert "Secret Token Name" not in resp.text
    assert _verify(client, secret) == status.HTTP_200_OK


def test_api_token_cannot_manage_tokens(client: TestClient, session: Session, org: Organization, admin_user: User):
    """WHY: No permission lets a token create tokens; a leaked one cannot mint more."""
    _, secret = make_api_token(session, org=org, created_by=admin_user)

    resp = client.post(_url(org.id), json=CREATE_BODY, headers={"Authorization": f"Bearer {secret}"})

    assert resp.status_code == status.HTTP_401_UNAUTHORIZED


def test_token_actions_write_events(
    client: TestClient, org_admin_headers: dict, session: Session, org: Organization, staff_user: User
):
    """WHY: Who created, rolled, changed or deleted a credential must be on record, without the secret."""
    created = _create(client, org_admin_headers, org)
    rolled = _roll(client, org_admin_headers, org, created["id"], 60)
    client.patch(_url(org.id, created["id"]), json={"name": "Renamed"}, headers=org_admin_headers)
    client.delete(_url(org.id, created["id"]), headers=org_admin_headers)

    events = session.exec(select(EventLog).where(EventLog.org_id == org.id).order_by(EventLog.id)).all()  # type: ignore[arg-type]
    assert [e.event_type for e in events] == [
        EventType.API_TOKEN_CREATED,
        EventType.API_TOKEN_ROLLED,
        EventType.API_TOKEN_UPDATED,
        EventType.API_TOKEN_DELETED,
    ]
    for event in events:
        assert event.actor_id == staff_user.id
        assert event.reason is not None
        assert created["id"] in event.reason
        assert created["secret"] not in event.reason
        assert rolled["secret"] not in event.reason


def test_create_with_future_expiry_stores_it(client: TestClient, org_admin_headers: dict, org: Organization):
    """WHY: A token can be handed out for a limited time; the expiry must be kept as sent."""
    expires_at = datetime.now(UTC) + timedelta(days=30)

    resp = client.post(
        _url(org.id), json={**CREATE_BODY, "expires_at": expires_at.isoformat()}, headers=org_admin_headers
    )

    assert resp.status_code == status.HTTP_201_CREATED
    assert datetime.fromisoformat(resp.json()["expires_at"]) == expires_at
