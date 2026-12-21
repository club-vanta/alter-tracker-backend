"""Tests of the /push routes: config, subscribe and unsubscribe."""

import base64
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlmodel import Session, col, select

from app.main import app
from app.models.models import Organization, OrgRole, PossibleRoles, PushSubscription, User
from app.services.push import (
    MAX_SUBSCRIPTIONS_PER_USER,
    VapidConfig,
    endpoint_host,
    get_vapid_config,
    is_supported_push_endpoint,
    load_vapid_config,
)
from tests.conftest import (
    get_auth_headers,
    make_org_member,
    make_push_keys,
    make_push_subscription,
    make_user,
    make_vapid_pair,
)
from tests.test_push_config import _settings

FCM = "https://fcm.googleapis.com/fcm/send/abc123"


@pytest.fixture()
def vapid_config() -> Iterator[VapidConfig]:
    public, private = make_vapid_pair()
    config = load_vapid_config(_settings(public, private))
    assert config is not None
    app.dependency_overrides[get_vapid_config] = lambda: config
    yield config
    app.dependency_overrides.pop(get_vapid_config, None)


@pytest.fixture()
def no_vapid() -> Iterator[None]:
    app.dependency_overrides[get_vapid_config] = lambda: None
    yield
    app.dependency_overrides.pop(get_vapid_config, None)


def _body(endpoint: str = FCM, lang: str = "es", keys: dict[str, str] | None = None) -> dict:
    return {"endpoint": endpoint, "keys": keys or make_push_keys(), "lang": lang}


def _rows(session: Session) -> list[PushSubscription]:
    session.expire_all()
    return list(session.exec(select(PushSubscription).order_by(col(PushSubscription.endpoint))).all())


# -- GET /push/config -------------------------------------------------------------


def test_get_push_config_returns_401_without_auth(client: TestClient):
    """WHY: push config is for logged in users only."""
    assert client.get("/push/config").status_code == status.HTTP_401_UNAUTHORIZED


def test_get_push_config_returns_disabled_without_vapid(client: TestClient, org_admin_headers: dict, no_vapid: None):
    """
    Verify the exact body when the backend has no VAPID keys.

    WHY: Velvet hides the feature on enabled=false, and the contract has the three fields always.
    """
    resp = client.get("/push/config", headers=org_admin_headers)

    assert resp.status_code == status.HTTP_200_OK
    assert resp.json() == {"enabled": False, "public_key": None, "eligible": True}


def test_get_push_config_returns_public_key_for_org_admin(
    client: TestClient, org_admin_headers: dict, vapid_config: VapidConfig
):
    """WHY: Velvet subscribes with this key, and it must be the one that signs."""
    resp = client.get("/push/config", headers=org_admin_headers)

    assert resp.json() == {"enabled": True, "public_key": vapid_config.public_key, "eligible": True}


def test_get_push_config_is_not_eligible_for_staff(
    client: TestClient, org_staff_headers: dict, vapid_config: VapidConfig
):
    """WHY: STAFF cannot see contact data, so they get no notices about requests."""
    resp = client.get("/push/config", headers=org_staff_headers)

    assert resp.json()["eligible"] is False


def test_get_push_config_is_not_eligible_for_site_admin_without_membership(
    client: TestClient, site_admin_headers: dict, vapid_config: VapidConfig
):
    """WHY: a SITE_ADMIN who is not a member of any org would get no push, so it must not offer it."""
    resp = client.get("/push/config", headers=site_admin_headers)

    assert resp.json()["eligible"] is False


# -- PUT /push/subscriptions ------------------------------------------------------


def test_put_subscription_returns_401_without_auth(client: TestClient):
    """WHY: only logged in users subscribe."""
    assert client.put("/push/subscriptions", json=_body()).status_code == status.HTTP_401_UNAUTHORIZED


def test_put_subscription_returns_204_and_stores_the_row(
    client: TestClient, session: Session, org_admin_headers: dict, staff_user: User, vapid_config: VapidConfig
):
    """WHY: the dispatcher reads exactly these values to encrypt and send."""
    keys = make_push_keys()

    resp = client.put("/push/subscriptions", json=_body(keys=keys), headers=org_admin_headers)

    assert resp.status_code == status.HTTP_204_NO_CONTENT
    assert resp.content == b""
    [row] = _rows(session)
    assert (row.user_id, row.endpoint, row.p256dh, row.auth, row.lang) == (
        staff_user.id,
        FCM,
        keys["p256dh"],
        keys["auth"],
        "es",
    )


def test_put_subscription_ignores_extra_fields(client: TestClient, org_admin_headers: dict, vapid_config: VapidConfig):
    """WHY: PushSubscription.toJSON() also sends expirationTime."""
    body = {**_body(), "expirationTime": None}

    assert client.put("/push/subscriptions", json=body, headers=org_admin_headers).status_code == 204


def test_put_subscription_twice_keeps_one_row_with_new_keys_and_lang(
    client: TestClient, session: Session, org_admin_headers: dict, vapid_config: VapidConfig
):
    """WHY: a browser that resubscribes with the same endpoint must not duplicate."""
    client.put("/push/subscriptions", json=_body(lang="es"), headers=org_admin_headers)
    new_keys = make_push_keys()

    resp = client.put("/push/subscriptions", json=_body(lang="en", keys=new_keys), headers=org_admin_headers)

    assert resp.status_code == status.HTTP_204_NO_CONTENT
    [row] = _rows(session)
    assert (row.p256dh, row.auth, row.lang) == (new_keys["p256dh"], new_keys["auth"], "en")


def test_put_subscription_returns_409_when_the_endpoint_is_another_users(
    client: TestClient,
    session: Session,
    org: Organization,
    org_admin_headers: dict,
    vapid_config: VapidConfig,
):
    """
    Verify that an endpoint registered by another user is not taken over.

    WHY: whoever learns an endpoint could otherwise redirect the pushes of someone else's device to themselves.
    """
    first = session.exec(select(User).where(User.username == "staff")).one()
    second = make_user(session, username="second_admin")
    make_org_member(session, org=org, user=second, role=OrgRole.ADMIN)
    original = make_push_subscription(session, user=first, endpoint=FCM)
    headers = get_auth_headers(client, "second_admin", "a-very-secure-passphrase")

    resp = client.put("/push/subscriptions", json=_body(), headers=headers)

    assert resp.status_code == status.HTTP_409_CONFLICT
    assert resp.json() == {"detail": "push_endpoint_taken"}
    [row] = _rows(session)
    assert (row.user_id, row.p256dh, row.auth) == (first.id, original.p256dh, original.auth)


def test_put_subscription_returns_403_for_staff(client: TestClient, org_staff_headers: dict, vapid_config: VapidConfig):
    """WHY: only admins get the notices."""
    resp = client.put("/push/subscriptions", json=_body(), headers=org_staff_headers)

    assert resp.status_code == status.HTTP_403_FORBIDDEN
    assert resp.json() == {"detail": "push_not_eligible"}


def test_put_subscription_returns_409_when_push_is_disabled(
    client: TestClient, org_admin_headers: dict, no_vapid: None
):
    """WHY: there is no key to subscribe with, and Velvet shows push as unavailable."""
    resp = client.put("/push/subscriptions", json=_body(), headers=org_admin_headers)

    assert resp.status_code == status.HTTP_409_CONFLICT
    assert resp.json() == {"detail": "push_disabled"}


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://fcm.googleapis.com/x",
        "https://fcm.googleapis.com:8443/x",
        "https://user@fcm.googleapis.com/x",
        "https://evil.com/x",
        "https://fcm.googleapis.com.evil.com/x",
        "https://evilfcm.googleapis.com/x",
        "https://127.0.0.1/x",
        "https://localhost/x",
        "https://fcm.googleapis.com:abc/x",
    ],
)
def test_put_subscription_rejects_unsupported_endpoints(
    client: TestClient, session: Session, org_admin_headers: dict, vapid_config: VapidConfig, endpoint: str
):
    """
    Verify that an endpoint outside the known push services is refused.

    WHY: the server POSTs to this URL, so anything else is a way to make it call arbitrary hosts (SSRF).
    """
    resp = client.put("/push/subscriptions", json=_body(endpoint=endpoint), headers=org_admin_headers)

    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert resp.json() == {"detail": "unsupported_push_service"}
    assert _rows(session) == []


@pytest.mark.parametrize(
    "endpoint",
    [
        FCM,
        "https://updates.push.services.mozilla.com/wpush/v2/abc",
        "https://wns2-par02p.notify.windows.com/w/?token=abc",
        "https://web.push.apple.com/QGabc",
    ],
)
def test_put_subscription_accepts_known_push_services(
    client: TestClient, org_admin_headers: dict, vapid_config: VapidConfig, endpoint: str
):
    """WHY: these are the services behind Chrome, Firefox, Edge and Safari."""
    resp = client.put("/push/subscriptions", json=_body(endpoint=endpoint), headers=org_admin_headers)

    assert resp.status_code == status.HTTP_204_NO_CONTENT


@pytest.mark.parametrize(
    "keys",
    [
        {"p256dh": "not base64url!", "auth": "tBHItJI5svbpez7KI4CCXg"},
        {"p256dh": make_push_keys()["p256dh"], "auth": "AAAAAAAAAAAAAAAAAAAA"},
        {"p256dh": "A", "auth": "tBHItJI5svbpez7KI4CCXg"},
        {"p256dh": "AAAA", "auth": "tBHItJI5svbpez7KI4CCXg"},
    ],
    ids=["p256dh_not_base64url", "auth_of_15_bytes", "p256dh_bad_padding", "p256dh_too_short"],
)
def test_put_subscription_returns_422_for_bad_keys(
    client: TestClient, org_admin_headers: dict, vapid_config: VapidConfig, keys: dict[str, str]
):
    """WHY: a bad key would fail on every send and the row would never be deleted."""
    resp = client.put("/push/subscriptions", json=_body(keys=keys), headers=org_admin_headers)

    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


def test_put_subscription_returns_422_for_a_p256dh_that_is_not_a_p256_point(
    client: TestClient, org_admin_headers: dict, vapid_config: VapidConfig
):
    """WHY: 65 bytes starting with 0x04 can still be off the curve, and cryptography fails on it at send time."""
    fake = base64.urlsafe_b64encode(b"\x04" + b"\x01" * 64).rstrip(b"=").decode()
    keys = {"p256dh": fake, "auth": make_push_keys()["auth"]}

    resp = client.put("/push/subscriptions", json=_body(keys=keys), headers=org_admin_headers)

    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


def test_save_subscription_keeps_at_most_ten_per_user(
    client: TestClient, session: Session, org_admin_headers: dict, staff_user: User, vapid_config: VapidConfig
):
    """WHY: a browser that rotates endpoints must not pile up rows, and the oldest one is the one to drop."""
    start = datetime(2026, 12, 1, tzinfo=UTC)
    for i in range(MAX_SUBSCRIPTIONS_PER_USER):
        make_push_subscription(
            session,
            user=staff_user,
            endpoint=f"https://fcm.googleapis.com/fcm/send/old{i}",
            updated_at=start + timedelta(minutes=i),
        )

    resp = client.put("/push/subscriptions", json=_body(), headers=org_admin_headers)

    assert resp.status_code == status.HTTP_204_NO_CONTENT
    endpoints = {row.endpoint for row in _rows(session)}
    assert len(endpoints) == MAX_SUBSCRIPTIONS_PER_USER
    assert "https://fcm.googleapis.com/fcm/send/old0" not in endpoints
    assert FCM in endpoints


# -- DELETE /push/subscriptions ---------------------------------------------------


def test_delete_subscription_returns_401_without_auth(client: TestClient):
    """WHY: only logged in users unsubscribe."""
    resp = client.request("DELETE", "/push/subscriptions", json={"endpoint": FCM})

    assert resp.status_code == status.HTTP_401_UNAUTHORIZED


def test_delete_subscription_removes_own_row(
    client: TestClient, session: Session, org_admin_headers: dict, staff_user: User
):
    """WHY: logging out of a device must stop its pushes."""
    make_push_subscription(session, user=staff_user, endpoint=FCM)

    resp = client.request("DELETE", "/push/subscriptions", json={"endpoint": FCM}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_204_NO_CONTENT
    assert _rows(session) == []


def test_delete_subscription_leaves_another_users_row(client: TestClient, session: Session, org_admin_headers: dict):
    """WHY: nobody can unsubscribe another user's device, and the answer does not tell whether it exists."""
    other = make_user(session, username="other", role=PossibleRoles.USER)
    make_push_subscription(session, user=other, endpoint=FCM)

    resp = client.request("DELETE", "/push/subscriptions", json={"endpoint": FCM}, headers=org_admin_headers)

    assert resp.status_code == status.HTTP_204_NO_CONTENT
    assert [row.endpoint for row in _rows(session)] == [FCM]


def test_endpoint_helpers_treat_an_unparseable_url_as_unsupported():
    """WHY: urlsplit raises ValueError on some inputs, and a bad endpoint must be a 422 and a log, not a 500."""
    assert is_supported_push_endpoint("https://[bad/") is False
    assert endpoint_host("https://[bad/") == "unknown"
    assert endpoint_host("https://fcm.googleapis.com/fcm/send/secret") == "fcm.googleapis.com"


def test_get_push_config_is_disabled_without_overrides_in_the_test_environment(
    client: TestClient, org_admin_headers: dict
):
    """WHY: the real get_vapid_config (cached, from the env) must work as a dependency, and tests have no keys."""
    resp = client.get("/push/config", headers=org_admin_headers)

    assert resp.json() == {"enabled": False, "public_key": None, "eligible": True}
