"""
Restrictions of an API token on the routes that take one (token scopes spec 9 and 10).

The site token's route (POST /integrations/registrations) and GET /api-tokens/verify:
IP filter, validity window, quotas and their headers, and what the logs carry.
In tests request.client.host is "testclient", not an IP, so the IP tests use a
TestClient with a real client address, or set client_ip_header and send it.
"""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
import structlog
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlmodel import Session
from structlog.testing import capture_logs

from app.core.config import Settings, get_settings
from app.core.deps import get_now
from app.main import app
from app.models.models import Meetup, Organization, User
from app.services.api_tokens import generate_secret, hash_secret, rate_window_start
from tests.conftest import make_api_token, make_meetup

REGISTRATIONS = "/integrations/registrations"
VERIFY = "/api-tokens/verify"
CALLER = "203.0.113.7"
IP_DENIED = {
    "detail": "Cannot use this API token from this IP address. "
    "Ask an organization admin to update the token's IP filter."
}


def _client_at(ip: str) -> TestClient:
    """A client whose TCP peer is ip; the overrides of the client fixture still apply."""
    return TestClient(app, client=(ip, 50000))


@pytest.fixture
def at_caller(client: TestClient) -> TestClient:
    return _client_at(CALLER)


@pytest.fixture
def next_alter(session: Session, org: Organization) -> Meetup:
    return make_meetup(
        session,
        org=org,
        name="Proximo",
        mazmo_meetup_url="https://mazmo.net/c/proximo-1",
        date=datetime.now(UTC) + timedelta(days=3),
    )


def _settings(**changes: object) -> None:
    settings = get_settings().model_copy(update=changes)
    app.dependency_overrides[get_settings] = lambda: settings


def _at(moment: datetime) -> None:
    app.dependency_overrides[get_now] = lambda: moment


def _register(client: TestClient, secret: str, meetup: Meetup, phone: str = "011 15 4444-5555", **headers: str):
    body = {
        "meetup_id": str(meetup.id),
        "alias": "Lu",
        "phone": phone,
        "telegram_username": "lu_tg_1",
        "accepted_rules": True,
        "confirmed_adult": True,
    }
    return client.post(REGISTRATIONS, json=body, headers={"Authorization": f"Bearer {secret}", **headers})


def _verify(client: TestClient, secret: str, **headers: str):
    return client.get(VERIFY, headers={"Authorization": f"Bearer {secret}", **headers})


# -- IP filter -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ip_in", "ip_not_in", "expected"),
    [
        ((), (), status.HTTP_202_ACCEPTED),
        (("203.0.113.0/24",), (), status.HTTP_202_ACCEPTED),
        (("198.51.100.0/24",), (), status.HTTP_403_FORBIDDEN),
        (("203.0.113.0/24",), ("203.0.113.7/32",), status.HTTP_403_FORBIDDEN),
        ((), ("203.0.113.0/24",), status.HTTP_403_FORBIDDEN),
        ((), ("198.51.100.0/24",), status.HTTP_202_ACCEPTED),
        (("2001:db8::/32",), (), status.HTTP_403_FORBIDDEN),
    ],
)
def test_site_token_respects_its_ip_filter(
    at_caller: TestClient,
    session: Session,
    org: Organization,
    admin_user: User,
    next_alter: Meetup,
    ip_in: tuple[str, ...],
    ip_not_in: tuple[str, ...],
    expected: int,
):
    """
    Verify that the site route applies the token's IP filter: in empty allows any IP, not_in always wins.

    WHY: Spec 9.3: if only the new routes checked it, the site token would be usable from anywhere.
    """
    _, secret = make_api_token(session, org=org, created_by=admin_user, ip_in=ip_in, ip_not_in=ip_not_in)

    resp = _register(at_caller, secret, next_alter)

    assert resp.status_code == expected
    if expected == status.HTTP_403_FORBIDDEN:
        assert resp.json() == IP_DENIED


@pytest.mark.parametrize(
    ("caller", "ip_in", "expected"),
    [
        ("2001:db8::5", "2001:db8::/32", status.HTTP_202_ACCEPTED),
        ("2001:db9::5", "2001:db8::/32", status.HTTP_403_FORBIDDEN),
        ("::ffff:203.0.113.7", "203.0.113.0/24", status.HTTP_202_ACCEPTED),
    ],
)
def test_ip_filter_handles_ipv6_and_ipv4_mapped_callers(
    client: TestClient,
    session: Session,
    org: Organization,
    admin_user: User,
    next_alter: Meetup,
    caller: str,
    ip_in: str,
    expected: int,
):
    """WHY: An IPv4 caller seen as ::ffff:a.b.c.d must still match its IPv4 range (spec 9.1)."""
    _, secret = make_api_token(session, org=org, created_by=admin_user, ip_in=(ip_in,))

    assert _register(_client_at(caller), secret, next_alter).status_code == expected


def test_client_ip_header_is_read_instead_of_the_peer(
    client: TestClient, session: Session, org: Organization, admin_user: User, next_alter: Meetup
):
    """
    Verify that with client_ip_header set the filter reads that header, not request.client.host.

    WHY: Behind the Cloudflare Tunnel the peer is always cloudflared; the client is in CF-Connecting-IP.
    """
    _settings(client_ip_header="CF-Connecting-IP")
    _, secret = make_api_token(session, org=org, created_by=admin_user, ip_in=("203.0.113.0/24",))

    allowed = _register(_client_at("198.51.100.1"), secret, next_alter, **{"CF-Connecting-IP": CALLER})
    denied = _register(_client_at(CALLER), secret, next_alter, **{"CF-Connecting-IP": "198.51.100.1"})

    assert allowed.status_code == status.HTTP_202_ACCEPTED
    assert denied.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.parametrize("filtered", [True, False])
def test_missing_client_ip_header_fails_closed_only_with_a_filter(
    at_caller: TestClient,
    session: Session,
    org: Organization,
    admin_user: User,
    next_alter: Meetup,
    filtered: bool,
):
    """WHY: Without the header there is no client IP: a filtered token must not pass, an unfiltered one must."""
    _settings(client_ip_header="CF-Connecting-IP")
    ip_in = ("203.0.113.0/24",) if filtered else ()
    _, secret = make_api_token(session, org=org, created_by=admin_user, ip_in=ip_in)

    resp = _register(at_caller, secret, next_alter)

    assert resp.status_code == (status.HTTP_403_FORBIDDEN if filtered else status.HTTP_202_ACCEPTED)


@pytest.mark.parametrize("filtered", [True, False])
def test_production_without_client_ip_header_fails_closed_only_with_a_filter(
    at_caller: TestClient,
    session: Session,
    org: Organization,
    admin_user: User,
    next_alter: Meetup,
    filtered: bool,
):
    """
    Verify that with json_logs and no client_ip_header, a filtered token is rejected even from an allowed peer.

    WHY: In production the peer is always cloudflared, so a not_in filter would silently block nothing.
    """
    _settings(json_logs=True, client_ip_header=None)
    ip_in = ("203.0.113.0/24",) if filtered else ()
    _, secret = make_api_token(session, org=org, created_by=admin_user, ip_in=ip_in)

    resp = _register(at_caller, secret, next_alter)

    assert resp.status_code == (status.HTTP_403_FORBIDDEN if filtered else status.HTTP_202_ACCEPTED)


def test_verify_ignores_the_ip_filter(client: TestClient, session: Session, org: Organization, admin_user: User):
    """WHY: Like Cloudflare, an integration can check its configuration from anywhere (spec 9.1)."""
    _, secret = make_api_token(session, org=org, created_by=admin_user, ip_in=("198.51.100.0/24",))

    assert _verify(_client_at(CALLER), secret).status_code == status.HTTP_200_OK


# -- Validity window ---------------------------------------------------------------


def test_not_before_answers_401_until_it_passes(
    at_caller: TestClient, session: Session, org: Organization, admin_user: User, next_alter: Meetup
):
    """WHY: A token valid from a date must not work before it, on the site route nor on verify (spec 9.2)."""
    start = datetime.now(UTC) + timedelta(hours=1)
    _, secret = make_api_token(session, org=org, created_by=admin_user, not_before=start)

    assert _register(at_caller, secret, next_alter).status_code == status.HTTP_401_UNAUTHORIZED
    assert _verify(at_caller, secret).status_code == status.HTTP_401_UNAUTHORIZED

    _at(start)
    assert _register(at_caller, secret, next_alter).status_code == status.HTTP_202_ACCEPTED
    assert _verify(at_caller, secret).status_code == status.HTTP_200_OK


# -- Quotas ------------------------------------------------------------------------


def test_general_quota_answers_429_then_resets_in_the_next_window(
    at_caller: TestClient, session: Session, org: Organization, admin_user: User, next_alter: Meetup
):
    """
    Verify that the request over the general quota is 429 with the headers, and the next window is 200 again.

    WHY: The site token shares the general quota (decision 18.7): spam cuts the token, not the API.
    """
    _settings(api_token_rate_general=2)
    now = rate_window_start(datetime.now(UTC)) + timedelta(seconds=100)
    _at(now)
    _, secret = make_api_token(session, org=org, created_by=admin_user, name="Sitio")

    first = _register(at_caller, secret, next_alter)
    _register(at_caller, secret, next_alter)
    third = _register(at_caller, secret, next_alter)

    assert first.status_code == status.HTTP_202_ACCEPTED
    assert first.headers["Ratelimit"] == '"general";r=1;t=200'
    assert first.headers["Ratelimit-Policy"] == '"general";q=2;w=300'
    assert third.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert third.json() == {
        "detail": "Cannot process this request: API token 'Sitio' used more than 2 units of its 'general' "
        "quota in 5 minutes. Retry after 200 seconds."
    }
    assert third.headers["Retry-After"] == "200"
    assert third.headers["Ratelimit"] == '"general";r=0;t=200'

    _at(now + timedelta(minutes=5))
    assert _register(at_caller, secret, next_alter).status_code == status.HTTP_202_ACCEPTED


def test_ip_rejection_does_not_use_the_quota(
    at_caller: TestClient, session: Session, org: Organization, admin_user: User, next_alter: Meetup
):
    """WHY: A leaked secret used from a blocked IP must not use up the legitimate integration's quota (spec 9.3)."""
    _settings(api_token_rate_general=1)
    _, secret = make_api_token(session, org=org, created_by=admin_user, ip_in=("203.0.113.0/24",))
    blocked = _client_at("198.51.100.1")

    for _ in range(3):
        assert _register(blocked, secret, next_alter).status_code == status.HTTP_403_FORBIDDEN

    assert _register(at_caller, secret, next_alter).status_code == status.HTTP_202_ACCEPTED


def test_verify_has_its_own_quota(
    at_caller: TestClient, session: Session, org: Organization, admin_user: User, next_alter: Meetup
):
    """
    Verify that 31 verify calls from a blocked IP give 429 on the 31st, and the site route still answers 202.

    WHY: Verify ignores the IP filter, so it must not consume the general quota of the integration.
    """
    _settings(api_token_rate_general=1)
    _, secret = make_api_token(session, org=org, created_by=admin_user, ip_in=("203.0.113.0/24",))
    blocked = _client_at("198.51.100.1")

    statuses = [_verify(blocked, secret).status_code for _ in range(31)]

    assert statuses == [status.HTTP_200_OK] * 30 + [status.HTTP_429_TOO_MANY_REQUESTS]
    assert _register(at_caller, secret, next_alter).status_code == status.HTTP_202_ACCEPTED


# -- One authentication per request --------------------------------------------------


@pytest.fixture
def api_token_queries(session: Session) -> Iterator[list[str]]:
    """The statements on api_tokens of the test's connection (the app shares it)."""
    statements: list[str] = []

    def record(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
        if "api_tokens" in statement and "api_token_rate_windows" not in statement:
            statements.append(statement)

    connection = session.connection()
    event.listen(connection, "before_cursor_execute", record)
    yield statements
    event.remove(connection, "before_cursor_execute", record)


def test_one_lookup_and_at_most_one_last_used_update_per_request(
    at_caller: TestClient,
    session: Session,
    org: Organization,
    admin_user: User,
    next_alter: Meetup,
    api_token_queries: list[str],
):
    """WHY: Authentication is one place (spec 9.3): no second lookup or second write of last_used_at."""
    _, secret = make_api_token(session, org=org, created_by=admin_user)

    assert _register(at_caller, secret, next_alter).status_code == status.HTTP_202_ACCEPTED

    lookups = [s for s in api_token_queries if s.lstrip().startswith("SELECT") and "secret_hash" in s]
    updates = [s for s in api_token_queries if s.lstrip().startswith("UPDATE") and "last_used_at" in s]
    assert len(lookups) == 1
    assert len(updates) <= 1


def test_previous_secret_in_grace_takes_two_lookups(
    at_caller: TestClient,
    session: Session,
    org: Organization,
    admin_user: User,
    next_alter: Meetup,
    api_token_queries: list[str],
):
    """WHY: The lookup tries secret_hash first, then prev_secret_hash: the second query is expected, not a leak."""
    token, _ = make_api_token(session, org=org, created_by=admin_user)
    previous = generate_secret()
    token.prev_secret_hash = hash_secret(previous)
    token.prev_expires_at = datetime.now(UTC) + timedelta(hours=1)
    session.add(token)
    session.flush()
    api_token_queries.clear()

    assert _register(at_caller, previous, next_alter).status_code == status.HTTP_202_ACCEPTED

    lookups = [s for s in api_token_queries if s.lstrip().startswith("SELECT") and "secret_hash" in s]
    assert len(lookups) == 2


# -- Logs -------------------------------------------------------------------------------


def test_route_logs_carry_the_token_and_never_the_secret(
    at_caller: TestClient, session: Session, org: Organization, admin_user: User, next_alter: Meetup
):
    """
    Verify that a route's log has actor_kind="token" (bound by the dependency) and no event has the secret.

    WHY: Every log of a token request must say who called (spec 12) without leaking the credential.
    """
    _, secret = make_api_token(session, org=org, created_by=admin_user)

    with capture_logs(processors=[structlog.contextvars.merge_contextvars]) as logs:
        assert _register(at_caller, secret, next_alter).status_code == status.HTTP_202_ACCEPTED

    received = [entry for entry in logs if entry["event"] == "Registration request received"]
    assert received
    assert received[0]["actor_kind"] == "token"
    assert logs
    for entry in logs:
        assert secret not in repr(entry)
        assert "Bearer" not in repr(entry)
        assert hash_secret(secret) not in repr(entry)


def test_settings_default_reads_no_client_ip_header():
    """WHY: Dev and tests use the TCP peer; production sets CF-Connecting-IP in docker-compose.yml."""
    assert Settings.model_fields["client_ip_header"].default is None


@pytest.mark.parametrize(("raw", "expected"), [("", None), ("  ", None), ("CF-Connecting-IP", "CF-Connecting-IP")])
def test_settings_read_a_blank_client_ip_header_as_unset(raw: str, expected: str | None):
    """WHY: docker compose passes "" for an empty variable, which must mean the TCP peer, not a header named ""."""
    settings = Settings.model_validate({**get_settings().model_dump(), "client_ip_header": raw})

    assert settings.client_ip_header == expected
