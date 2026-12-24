"""
Phone, Instagram and Telegram are visible only to who has guests:contact in the org
(the org's ADMINs and SITE_ADMINs always; STAFF and custom roles if granted).

Every response that carries a guest, a registration request or an event
reason is walked as STAFF (nothing of the contact data may appear) and as
ADMIN (it must appear, which catches a route without contact_scope).
"""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from httpx import Response
from sqlmodel import Session, select

from app.core.contact import redact_phone_in_reason
from app.core.permissions import OrgPermission
from app.models.models import (
    EventLog,
    EventType,
    Guest,
    Organization,
    OrganizationBan,
    OrgRole,
    OrgRoleRow,
    RegistrationRequest,
    User,
)
from app.services.org_roles import get_system_role
from tests.conftest import (
    get_auth_headers,
    make_api_token,
    make_ban,
    make_guest,
    make_meetup,
    make_org_member,
    make_registration_request,
    make_rsvp,
    make_user,
)

PASSWORD = "a-very-secure-passphrase"
PHONE = "+5491155551234"
OTHER_PHONE = "+5491155559876"
BANNED_PHONE = "+5491155554321"
MASKED = "+549******1234"
TELEGRAM_REASON = "Telegram changed from @viejo_tg to @cindy_tg"
CONTACT_KEYS = ("phone", "instagram_username", "telegram_username", "guest_telegram_username", "telegram_owner")


class World:
    """One org with a STAFF, an ADMIN and guests that all have contact data."""

    def __init__(self, client: TestClient, session: Session, org: Organization) -> None:
        self.client = client
        self.session = session
        self.org = org
        self.staff_user = make_user(session, username="door")
        make_org_member(session, org=org, user=self.staff_user)
        self.admin_user = make_user(session, username="boss")
        make_org_member(session, org=org, user=self.admin_user, role=OrgRole.ADMIN)
        self.staff = get_auth_headers(client, "door", PASSWORD)
        self.admin = get_auth_headers(client, "boss", PASSWORD)

        self.guest = make_guest(
            session,
            org=org,
            mazmo_user_id=39119,
            mazmo_handle="cindydark",
            instagram_username="nube",
            phone=PHONE,
            telegram_username="cindy_tg",
        )
        self.walkin = make_guest(
            session,
            org=org,
            mazmo_user_id=None,
            mazmo_handle=None,
            displayname="Sin cuenta",
            instagram_username="nube2",
            phone=OTHER_PHONE,
            telegram_username="sincuenta_tg",
        )
        self.banned = make_guest(
            session,
            org=org,
            mazmo_user_id=7,
            mazmo_handle="vetado",
            instagram_username="nube3",
            phone=BANNED_PHONE,
            telegram_username="vetado_tg",
        )
        make_ban(session, org=org, guest=self.banned, banned_by=self.admin_user)

        soon = datetime.now(UTC) + timedelta(days=3)
        self.meetup = make_meetup(session, org=org, date=soon)
        make_rsvp(session, meetup=self.meetup, guest=self.guest)
        self.paid_meetup = make_meetup(
            session,
            org=org,
            name="Con entrada",
            mazmo_meetup_url="https://mazmo.net/c/con-entrada-1",
            date=soon,
            requires_payment=True,
        )
        make_rsvp(session, meetup=self.paid_meetup, guest=self.guest)

        token = make_api_token(session, org=org, created_by=self.admin_user)[0]
        # The phone's guest has its own handle and the request names the walk-in's: both signals are set.
        self.request: RegistrationRequest = make_registration_request(
            session, meetup=self.meetup, token=token, phone=PHONE, telegram_username="sincuenta_tg"
        )
        for actor in (self.staff_user, self.admin_user):
            self.add_phone_event(self.guest, actor, MASKED)
            session.add(
                EventLog(
                    event_type=EventType.GUEST_TELEGRAM_CHANGED,
                    org_id=org.id,
                    actor_id=actor.id,
                    guest_id=self.guest.id,
                    meetup_id=self.meetup.id,
                    reason=TELEGRAM_REASON,
                )
            )
        session.flush()

    def add_phone_event(self, guest: Guest, actor: User, masked: str) -> None:
        self.session.add(
            EventLog(
                event_type=EventType.GUEST_PHONE_CHANGED,
                org_id=self.org.id,
                actor_id=actor.id,
                guest_id=guest.id,
                meetup_id=self.meetup.id,
                reason=f"Phone set to {masked}",
            )
        )
        self.session.flush()

    def url(self, path: str) -> str:
        return f"/organizations/{self.org.id}{path}"

    def staff_walk(self, headers: dict[str, str]) -> list[Response]:
        """Every call a STAFF can make whose response carries contact data."""
        get, patch, post = self.client.get, self.client.patch, self.client.post
        guest = self.url(f"/guests/{self.guest.id}")
        meetup = self.url(f"/meetups/{self.meetup.id}")
        at_meetup = f"{meetup}/guests/{self.guest.id}"
        return [
            get(guest, headers=headers),
            get(self.url("/guests/"), headers=headers),
            get(self.url("/guests/by-mazmo-handle/cindydark"), headers=headers),
            patch(f"{guest}/unlink-mazmo", headers=headers),
            patch(f"{guest}/link-mazmo", json={"username": "cindydark"}, headers=headers),
            patch(guest, json={"displayname": "Otro nombre"}, headers=headers),
            get(f"{meetup}/guests", headers=headers),
            post(f"{at_meetup}/checkin", headers=headers),
            patch(f"{at_meetup}/undo-checkin", json={"reason": "me equivoque"}, headers=headers),
            post(f"{meetup}/guests/{self.walkin.id}/add-walkin", headers=headers),
            get(self.url("/guests/banned"), headers=headers),
            get(f"{meetup}/registration-requests", headers=headers),
            get(self.url(f"/events/guests/{self.guest.id}"), headers=headers),
            get(self.url(f"/events/meetups/{self.meetup.id}"), headers=headers),
        ]

    def admin_walk(self, headers: dict[str, str], actor: User) -> list[Response]:
        """The staff walk plus the admin-only calls that carry contact data."""
        patch = self.client.patch
        at_paid = self.url(f"/meetups/{self.paid_meetup.id}/guests/{self.guest.id}")
        banned_walkin = self.url(f"/guests/{self.walkin.id}")
        walked = [
            *self.staff_walk(headers),
            self.client.get(self.url(f"/events/staff/{actor.id}"), headers=headers),
            patch(f"{at_paid}/type", json={"guest_type": "INVITED"}, headers=headers),
            patch(f"{at_paid}/payment", headers=headers),
            patch(f"{at_paid}/payment/undo", json={"reason": "me equivoque"}, headers=headers),
            patch(f"{banned_walkin}/ban", json={"reason": "motivo de prueba"}, headers=headers),
            patch(f"{banned_walkin}/unban", headers=headers),
        ]
        # Made here, not in __init__: with no contact data it would blank the guest lists above.
        duplicate = make_guest(
            self.session, org=self.org, mazmo_user_id=None, mazmo_handle=None, displayname="Duplicado"
        )
        merge = self.client.post(
            self.url(f"/guests/{self.guest.id}/merge"), json={"absorb_id": str(duplicate.id)}, headers=headers
        )
        return [*walked, merge]


@pytest.fixture
def world(client: TestClient, session: Session, org: Organization, mock_mazmo_for_guests) -> World:
    return World(client, session, org)


def _values(body: Any, keys: tuple[str, ...]) -> list[Any]:
    """Every value stored under one of keys, at any depth."""
    if isinstance(body, dict):
        found = [value for key, value in body.items() if key in keys]
        return found + [item for value in body.values() for item in _values(value, keys)]
    if isinstance(body, list):
        return [item for value in body for item in _values(value, keys)]
    return []


def _phone_reasons(body: Any) -> list[str]:
    return [reason for reason in _values(body, ("reason",)) if reason and "Phone set to" in reason]


def _telegram_reasons(body: Any) -> list[str]:
    return [reason for reason in _values(body, ("reason",)) if reason and reason.startswith("Telegram ")]


def _describe(response: Response) -> str:
    return f"{response.request.method} {response.request.url.path} -> {response.status_code} {response.text[:300]}"


def test_staff_never_sees_contact(world: World):
    responses = [*world.staff_walk(world.staff)]
    responses.append(world.client.get(world.url(f"/events/staff/{world.staff_user.id}"), headers=world.staff))

    for response in responses:
        assert response.is_success, _describe(response)
        assert [v for v in _values(response.json(), CONTACT_KEYS) if v is not None] == [], _describe(response)
        for reason in _phone_reasons(response.json()):
            assert reason == "Phone set to [hidden]", _describe(response)
        for reason in _telegram_reasons(response.json()):
            assert reason == "Telegram changed from [hidden] to [hidden]", _describe(response)


@pytest.mark.parametrize("role", ["admin", "site_admin"])
def test_admin_sees_contact(world: World, role: str, site_admin_user: User):
    if role == "admin":
        headers, actor = world.admin, world.admin_user
    else:
        headers, actor = get_auth_headers(world.client, "site_admin", PASSWORD), site_admin_user
        world.add_phone_event(world.guest, site_admin_user, MASKED)

    for response in world.admin_walk(headers, actor):
        assert response.is_success, _describe(response)
        assert None not in _values(response.json(), CONTACT_KEYS), _describe(response)
        for reason in _phone_reasons(response.json()):
            assert reason == f"Phone set to {MASKED}", _describe(response)
        for reason in _telegram_reasons(response.json()):
            assert reason == TELEGRAM_REASON, _describe(response)


def test_staff_and_admin_walks_carry_telegram_reasons(world: World):
    # The two checks above pass vacuously if no response carries the event.
    url = world.url(f"/events/meetups/{world.meetup.id}")

    assert _telegram_reasons(world.client.get(url, headers=world.admin).json()) == [TELEGRAM_REASON] * 2
    assert (
        _telegram_reasons(world.client.get(url, headers=world.staff).json())
        == ["Telegram changed from [hidden] to [hidden]"] * 2
    )


def test_short_phone_is_redacted_in_reason(world: World):
    # mask_phone puts no "*" in a number of 8 characters or fewer.
    world.add_phone_event(world.walkin, world.staff_user, "+6831234")

    response = world.client.get(world.url(f"/events/meetups/{world.meetup.id}"), headers=world.staff)

    assert _phone_reasons(response.json()) == ["Phone set to [hidden]"] * 3


def test_visibility_does_not_leak_between_requests(world: World):
    url = world.url(f"/guests/{world.guest.id}")

    assert world.client.get(url, headers=world.admin).json()["phone"] == PHONE
    staff_view = world.client.get(url, headers=world.staff).json()

    assert staff_view["phone"] is None
    assert staff_view["instagram_username"] is None
    assert staff_view["telegram_username"] is None


def test_redaction_never_writes_the_db(world: World):
    response = world.client.get(world.url(f"/guests/{world.guest.id}"), headers=world.staff)
    assert response.status_code == status.HTTP_200_OK

    world.session.commit()
    world.session.expire_all()

    guest = world.session.get(Guest, world.guest.id)
    assert guest is not None
    assert (guest.phone, guest.instagram_username, guest.telegram_username) == (PHONE, "nube", "cindy_tg")


# -- Writing contact data --


def _create(world: World, headers: dict[str, str], instagram: str | None) -> Response:
    return world.client.post(
        world.url("/guests/manual"), json={"displayname": "Nueva", "instagram_username": instagram}, headers=headers
    )


def test_staff_creates_a_guest_with_null_instagram(world: World):
    # What the Velvet in production sends when the field is left empty.
    response = _create(world, world.staff, None)

    assert response.status_code == status.HTTP_201_CREATED


@pytest.mark.parametrize("instagram", ["nube", "@"])
def test_staff_cannot_create_a_manual_guest_with_instagram(world: World, instagram: str):
    response = _create(world, world.staff, instagram)

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json() == {"detail": "contact_admin_only"}


def test_staff_cannot_create_a_mazmo_guest_with_instagram(world: World):
    response = world.client.post(
        world.url("/guests/mazmo"), json={"username": "otro", "instagram_username": "nube"}, headers=world.staff
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json() == {"detail": "contact_admin_only"}


def test_admin_creates_a_guest_with_instagram(world: World):
    response = _create(world, world.admin, "nube")

    assert response.status_code == status.HTTP_201_CREATED
    assert response.json()["instagram_username"] == "nube"


@pytest.mark.parametrize(
    "body",
    [
        {"phone": None},
        {"phone": PHONE},
        {"instagram_username": None},
        {"telegram_username": None},
        {"telegram_username": "otro_tg"},
    ],
)
def test_staff_cannot_patch_contact(world: World, body: dict[str, str | None]):
    response = world.client.patch(world.url(f"/guests/{world.guest.id}"), json=body, headers=world.staff)

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json() == {"detail": "contact_admin_only"}
    world.session.refresh(world.guest)
    assert (world.guest.phone, world.guest.instagram_username, world.guest.telegram_username) == (
        PHONE,
        "nube",
        "cindy_tg",
    )


def test_admin_patches_contact(world: World):
    response = world.client.patch(
        world.url(f"/guests/{world.guest.id}"), json={"instagram_username": "otra"}, headers=world.admin
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["instagram_username"] == "otra"


def test_phone_typed_in_a_ban_reason_is_hidden_from_staff(world: World):
    ban = world.client.patch(
        world.url(f"/guests/{world.walkin.id}/ban"), json={"reason": f"acosa desde {PHONE}"}, headers=world.admin
    )

    banned = world.client.get(world.url("/guests/banned"), headers=world.staff).json()

    assert ban.json()["banned_reason"] == f"acosa desde {PHONE}"
    assert PHONE not in str(banned)
    assert "acosa desde [hidden]" in str(banned)


# -- Contact follows guests:contact, not the role name --


def _grant(world: World, role: OrgRoleRow, *permissions: OrgPermission) -> None:
    role.permissions = [*role.permissions, *permissions]
    world.session.add(role)
    world.session.flush()


def test_staff_with_guests_contact_sees_contact(world: World):
    """
    Verify that STAFF sees every contact field of the staff walk once its role has guests:contact.

    WHY: who sees contact is the guests:contact permission (roles spec 3.2), so an admin can open it to Staff.
    """
    _grant(world, get_system_role(world.session, world.org.id, OrgRole.STAFF), OrgPermission.GUESTS_CONTACT)

    for response in world.staff_walk(world.staff):
        assert response.is_success, _describe(response)
        assert None not in _values(response.json(), CONTACT_KEYS), _describe(response)
        for reason in _phone_reasons(response.json()):
            assert reason == f"Phone set to {MASKED}", _describe(response)


def test_custom_role_without_guests_contact_sees_no_contact_on_its_admin_routes(world: World):
    """
    Verify that a role with guests:ban and payments:manage, but not guests:contact, sees no contact on those routes.

    WHY: an admin-only route is no longer a contact route: only guests:contact shows contact data.
    """
    role = OrgRoleRow(org_id=world.org.id, name="Caja", permissions=["guests:ban", "payments:manage"])
    world.session.add(role)
    cashier = make_user(world.session, username="cashier")
    make_org_member(world.session, org=world.org, user=cashier, role=role)
    headers = get_auth_headers(world.client, "cashier", PASSWORD)
    at_paid = world.url(f"/meetups/{world.paid_meetup.id}/guests/{world.guest.id}")
    walkin = world.url(f"/guests/{world.walkin.id}")

    responses = [
        world.client.patch(f"{at_paid}/payment", headers=headers),
        world.client.patch(f"{at_paid}/payment/undo", json={"reason": "me equivoque"}, headers=headers),
        world.client.patch(f"{walkin}/ban", json={"reason": "motivo de prueba"}, headers=headers),
        world.client.patch(f"{walkin}/unban", headers=headers),
        world.client.get(world.url(f"/guests/{world.guest.id}"), headers=headers),
    ]

    for response in responses:
        assert response.is_success, _describe(response)
        assert [v for v in _values(response.json(), CONTACT_KEYS) if v is not None] == [], _describe(response)


# -- Phones typed in free text (token scopes spec 8.2) --


@pytest.mark.parametrize(
    ("typed", "hidden"),
    [
        ("+54 9 11 5555-1234", "[hidden]"),
        ("+54 911 5555 1234", "[hidden]"),
        ("11 5555-1234", "[hidden]"),
        ("(011) 4555.1234", "[hidden]"),
        # Not a key the code writes: only the number goes.
        ("tel=1155551234", "tel=[hidden]"),
        # Shaped like the start of an ISO date, but longer: not protected.
        ("1155-55-1234", "[hidden]"),
    ],
)
def test_typed_phone_is_hidden_from_who_may_not_see_contact(typed: str, hidden: str):
    """
    Verify that a phone typed with spaces, dashes, dots or parentheses is hidden from a reason.

    WHY: the code's pattern only finds "+digits"; a person types phones with separators, and STAFF and
    tokens without contact:read read ban, event and stats reasons.
    """
    assert redact_phone_in_reason(f"acosa desde {typed} de noche") == f"acosa desde {hidden} de noche"


@pytest.mark.parametrize(
    "reason",
    [
        "Registration request 6f218dce-5cda-4659-91af-5acf080142ed approved",
        "Merged guest (id=12345678) into mazmo_user_id=12345678",
        "Payment undone on 2026-12-23T20:12:49.156836+00:00 by mistake",
        "turno 2 - 3 - 4 - 5",
        "llego 20:15 con 3 amigos",
        "vuelve el 23/12/2026",
    ],
    ids=["uuid", "code-ids", "iso-datetime", "short-numbers", "time", "typed-date"],
)
def test_reason_without_a_phone_stays_as_written(reason: str):
    """
    Verify that ids, UUIDs, ISO dates and numbers with fewer than 8 digits are not hidden.

    WHY: the code writes these in many reasons; hiding them would break the audit trail for STAFF.
    """
    assert redact_phone_in_reason(reason) == reason


def test_typed_phone_is_hidden_next_to_a_protected_span():
    """
    Verify that a typed phone right after an ISO date or a UUID is still hidden, and the span kept.

    WHY: the protected spans are cut out before the wide pattern runs; the text around them must still be checked.
    """
    reason = "2026-12-23 11 5555-1234 6f218dce-5cda-4659-91af-5acf080142ed"

    assert redact_phone_in_reason(reason) == "2026-12-23 [hidden] 6f218dce-5cda-4659-91af-5acf080142ed"


TYPED_REASON = "acosa, su tel es 11 5555-1234"


def _ban_reason(world: World, reason: str) -> None:
    ban = world.session.exec(select(OrganizationBan).where(OrganizationBan.guest_id == world.banned.id)).one()
    ban.reason = reason
    world.session.add(ban)
    world.session.flush()


def test_staff_reads_no_typed_phone_in_the_ban_list(world: World):
    """
    Verify that a phone typed in a ban reason is hidden from STAFF in the ban list and visible to an admin.

    WHY: decision 18.16: the wide pattern applies to every reader without contact, STAFF included.
    """
    _ban_reason(world, TYPED_REASON)
    url = world.url("/guests/banned")

    staff_reasons = [g["banned_reason"] for g in world.client.get(url, headers=world.staff).json()["guests"]]
    admin_reasons = [g["banned_reason"] for g in world.client.get(url, headers=world.admin).json()["guests"]]

    assert staff_reasons == ["acosa, su tel es [hidden]"]
    assert admin_reasons == [TYPED_REASON]


def test_staff_reads_no_phone_in_the_unlink_409(world: World):
    """
    Verify that the 409 of unlinking a banned guest hides a phone of the ban reason from STAFF.

    WHY: unlinking is a member route and its 409 quotes the ban reason: STAFF read phones there (spec 8.2, 18.15).
    """
    _ban_reason(world, f"acosa desde {BANNED_PHONE} o 11 5555-1234")
    url = world.url(f"/guests/{world.banned.id}/unlink-mazmo")

    staff = world.client.patch(url, headers=world.staff)
    admin = world.client.patch(url, headers=world.admin)

    assert staff.status_code == admin.status_code == status.HTTP_409_CONFLICT
    assert "(reason: 'acosa desde [hidden] o [hidden]')" in staff.json()["detail"]
    assert f"(reason: 'acosa desde {BANNED_PHONE} o 11 5555-1234')" in admin.json()["detail"]


def test_ban_409_hides_the_phone_from_a_role_without_guests_contact(world: World):
    """
    Verify that banning an already banned guest quotes the reason without phones to a role with guests:ban only.

    WHY: guests:ban does not include guests:contact; the 409 must not show what the ban list hides.
    """
    _ban_reason(world, TYPED_REASON)
    role = OrgRoleRow(org_id=world.org.id, name="Seguridad", permissions=["guests:ban"])
    world.session.add(role)
    bouncer = make_user(world.session, username="bouncer")
    make_org_member(world.session, org=world.org, user=bouncer, role=role)
    url = world.url(f"/guests/{world.banned.id}/ban")

    response = world.client.patch(
        url, json={"reason": "otra vez"}, headers=get_auth_headers(world.client, "bouncer", PASSWORD)
    )

    assert response.status_code == status.HTTP_409_CONFLICT
    assert "for reason: 'acosa, su tel es [hidden]'" in response.json()["detail"]
