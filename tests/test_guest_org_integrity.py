"""
Database-level integrity of guests per organization.

These tests talk to the database directly (no API): the composite foreign
keys and unique constraints must stop any cross-org reference even if a bug
in a route or service tries to write one.
"""

import subprocess
import sys
import uuid
from datetime import UTC, datetime

import pytest
from psycopg.errors import Diagnostic
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, SQLModel

from app.domain_types import MazmoUserId
from app.models.models import (
    EventLog,
    EventType,
    Guest,
    MazmoProfile,
    MeetupRsvp,
    Organization,
    OrganizationBan,
    RegistrationRequest,
)
from tests.conftest import make_api_token, make_guest, make_meetup, make_org, make_user


def _violated_constraint(session: Session, row: SQLModel) -> str | None:
    """
    Insert row expecting an IntegrityError; return the constraint name.

    The flush runs in a savepoint, so the failure rolls back only the
    savepoint and the test's outer transaction stays usable.
    """
    with pytest.raises(IntegrityError) as exc_info, session.begin_nested():
        session.add(row)
        session.flush()
    diag: Diagnostic = exc_info.value.orig.diag  # type: ignore[union-attr]
    return diag.constraint_name


def _two_orgs(session: Session) -> tuple[Organization, Organization]:
    org_a = make_org(session, name="Org A", slug="org-a")
    org_b = make_org(session, name="Org B", slug="org-b")
    return org_a, org_b


def test_rsvp_cannot_point_to_guest_of_other_org(session: Session):
    """
    An RSVP of org A that names a guest of org B is rejected.

    WHY: A guest list is per org; an RSVP must never cross orgs.
    """
    org_a, org_b = _two_orgs(session)
    meetup = make_meetup(session, org=org_a)
    guest = make_guest(session, org=org_b)

    constraint = _violated_constraint(
        session, MeetupRsvp(meetup_id=meetup.id, guest_id=guest.id, org_id=org_a.id, rsvp_time=datetime.now(UTC))
    )

    assert constraint == "fk_meetup_rsvps_guest_org"


def test_rsvp_org_must_match_meetup_org(session: Session):
    """
    An RSVP whose org_id differs from its meetup's org is rejected.

    WHY: rsvp.org_id is denormalized from the meetup; it must not drift.
    """
    org_a, org_b = _two_orgs(session)
    meetup = make_meetup(session, org=org_a)
    guest = make_guest(session, org=org_b)

    constraint = _violated_constraint(
        session, MeetupRsvp(meetup_id=meetup.id, guest_id=guest.id, org_id=org_b.id, rsvp_time=datetime.now(UTC))
    )

    assert constraint == "fk_meetup_rsvps_meetup_org"


def test_ban_cannot_point_to_guest_of_other_org(session: Session):
    """
    A ban of org A on a guest of org B is rejected.

    WHY: Each org bans its own guests only.
    """
    org_a, org_b = _two_orgs(session)
    guest = make_guest(session, org=org_b)

    constraint = _violated_constraint(
        session, OrganizationBan(org_id=org_a.id, guest_id=guest.id, reason="Cross-org ban attempt")
    )

    assert constraint == "fk_organization_bans_guest_org"


def test_event_cannot_point_to_guest_of_other_org(session: Session):
    """
    An event of org A that names a guest of org B is rejected.

    WHY: The audit trail of one org must not mention another org's guests.
    """
    org_a, org_b = _two_orgs(session)
    guest = make_guest(session, org=org_b)

    constraint = _violated_constraint(
        session, EventLog(event_type=EventType.GUEST_CREATED, org_id=org_a.id, guest_id=guest.id)
    )

    assert constraint == "fk_event_log_guest_org"


def test_event_cannot_name_token_of_other_org(session: Session):
    """
    An event of org A whose actor is an API token of org B is rejected.

    WHY: The audit trail of one org must not name another org's tokens.
    """
    org_a, org_b = _two_orgs(session)
    admin = make_user(session, username="token-admin")
    token, _ = make_api_token(session, org=org_b, created_by=admin)

    constraint = _violated_constraint(
        session, EventLog(event_type=EventType.API_TOKEN_CREATED, org_id=org_a.id, actor_token_id=token.id)
    )

    assert constraint == "fk_event_log_actor_token_org"


def test_request_cannot_point_to_meetup_of_other_org(session: Session):
    """
    A registration request of org A for a meetup of org B is rejected.

    WHY: A request only ever reaches the staff of the org whose token sent it.
    """
    org_a, org_b = _two_orgs(session)
    admin = make_user(session, username="token-admin")
    token, _ = make_api_token(session, org=org_a, created_by=admin)
    meetup_b = make_meetup(session, org=org_b)
    now = datetime.now(UTC)

    constraint = _violated_constraint(
        session,
        RegistrationRequest(
            org_id=org_a.id,
            meetup_id=meetup_b.id,
            phone="+5491144445555",
            telegram_username="alias_tg",
            alias="X",
            accepted_rules_at=now,
            confirmed_adult_at=now,
            created_via_token_id=token.id,
        ),
    )

    assert constraint == "fk_registration_requests_meetup_org"


def test_request_cannot_point_to_guest_of_other_org(session: Session):
    """
    An approved request of org A cannot name a guest of org B.

    WHY: Approving must never attach another org's guest.
    """
    org_a, org_b = _two_orgs(session)
    admin = make_user(session, username="token-admin")
    token, _ = make_api_token(session, org=org_a, created_by=admin)
    meetup_a = make_meetup(session, org=org_a)
    guest_b = make_guest(session, org=org_b)
    now = datetime.now(UTC)

    constraint = _violated_constraint(
        session,
        RegistrationRequest(
            org_id=org_a.id,
            meetup_id=meetup_a.id,
            phone="+5491144445555",
            telegram_username="alias_tg",
            alias="X",
            accepted_rules_at=now,
            confirmed_adult_at=now,
            status="approved",
            guest_id=guest_b.id,
            created_via_token_id=token.id,
        ),
    )

    assert constraint == "fk_registration_requests_guest_org"


def test_event_cannot_point_to_meetup_of_other_org(session: Session):
    """
    An event of org A that names a meetup of org B is rejected.

    WHY: Same as guests, for meetups.
    """
    org_a, org_b = _two_orgs(session)
    meetup = make_meetup(session, org=org_b)

    constraint = _violated_constraint(
        session, EventLog(event_type=EventType.CHECK_IN, org_id=org_a.id, meetup_id=meetup.id)
    )

    assert constraint == "fk_event_log_meetup_org"


def test_same_mazmo_account_allowed_in_two_orgs(session: Session):
    """
    The same Mazmo account can be a guest of two orgs.

    WHY: Each org keeps its own guest for the same person.
    """
    org_a, org_b = _two_orgs(session)

    guest_a = make_guest(session, org=org_a, mazmo_user_id=4242)
    guest_b = make_guest(session, org=org_b, mazmo_user_id=4242)

    assert guest_a.id != guest_b.id
    assert guest_a.org_id == org_a.id
    assert guest_b.org_id == org_b.id


def test_same_mazmo_account_twice_in_one_org_fails(session: Session):
    """
    The same Mazmo account cannot be two guests of one org.

    WHY: Within an org a Mazmo account identifies exactly one guest.
    """
    org_a = make_org(session, name="Org A", slug="org-a")
    make_guest(session, org=org_a, mazmo_user_id=4242)

    constraint = _violated_constraint(
        session, Guest(org_id=org_a.id, mazmo_user_id=MazmoUserId(4242), displayname="Duplicate")
    )

    assert constraint == "uq_guests_org_mazmo_user_id"


def test_same_phone_twice_in_one_org_fails(session: Session):
    """
    The same phone cannot be two guests of one org.

    WHY: Within an org a phone identifies exactly one guest, like a Mazmo account.
    """
    org_a = make_org(session, name="Org A", slug="org-a")
    make_guest(session, org=org_a, mazmo_user_id=None, phone="+5491144445555")

    constraint = _violated_constraint(session, Guest(org_id=org_a.id, displayname="Duplicate", phone="+5491144445555"))

    assert constraint == "uq_guests_org_phone"


def test_same_phone_allowed_in_two_orgs(session: Session):
    """WHY: Each org keeps its own guest for the same person, phone included."""
    org_a, org_b = _two_orgs(session)

    guest_a = make_guest(session, org=org_a, mazmo_user_id=None, phone="+5491144445555")
    guest_b = make_guest(session, org=org_b, mazmo_user_id=None, phone="+5491144445555")

    assert guest_a.id != guest_b.id


def test_deleting_guest_keeps_event_org(session: Session):
    """
    Deleting a guest nulls only event_log.guest_id, never its org_id.

    WHY: ON DELETE SET NULL (guest_id) keeps the event inside its org; a
    plain SET NULL would also null org_id and fail NOT NULL.
    """
    org_a = make_org(session, name="Org A", slug="org-a")
    guest = make_guest(session, org=org_a)
    event = EventLog(event_type=EventType.GUEST_CREATED, org_id=org_a.id, guest_id=guest.id)
    session.add(event)
    session.flush()
    event_id = event.id
    guest_id = guest.id
    session.expunge_all()

    session.execute(text("DELETE FROM guests WHERE id = :id"), {"id": guest_id})
    row = session.execute(
        text("SELECT guest_id, org_id FROM event_log WHERE id = :id"),
        {"id": event_id},
    ).one()

    assert row.guest_id is None
    assert row.org_id == org_a.id


def test_mazmo_profile_is_shared_by_account(session: Session):
    """
    Guests of different orgs with the same Mazmo account see one profile.

    WHY: The Mazmo profile is public data of the account, not of the org.
    """
    org_a, org_b = _two_orgs(session)
    session.add(MazmoProfile(mazmo_user_id=MazmoUserId(4242), age=30))
    session.flush()

    guest_a = make_guest(session, org=org_a, mazmo_user_id=4242)
    guest_b = make_guest(session, org=org_b, mazmo_user_id=4242)

    assert guest_a.mazmo_profile is not None
    assert guest_b.mazmo_profile is not None
    assert guest_a.mazmo_profile.age == 30
    assert guest_b.mazmo_profile.age == 30


def test_mappers_configure_without_warnings():
    """
    configure_mappers() emits no warnings.

    WHY: org_id is part of two composite FKs per table, so several
    relationships write it; each needs overlaps= or SQLAlchemy warns.
    Runs in a fresh interpreter: in this process the mappers were already
    configured (and any warning already emitted) by earlier queries.
    """
    script = (
        "import warnings\n"
        "warnings.simplefilter('error')\n"
        "from sqlalchemy.orm import configure_mappers\n"
        "import app.models.models\n"
        "configure_mappers()\n"
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stderr


def test_make_org_returns_existing_org_by_slug(session: Session):
    """
    make_org is get-or-create by slug.

    WHY: make_guest without org and the org fixture must share one org.
    """
    first = make_org(session)
    second = make_org(session)
    guest = make_guest(session)

    assert first.id == second.id
    assert guest.org_id == first.id
    assert isinstance(first.id, uuid.UUID)


def test_mazmo_profiles_mazmo_user_id_has_no_sequence(session: Session):
    """
    Verify mazmo_profiles.mazmo_user_id has no default, as in migration 0027.

    WHY: it is Mazmo's id, never ours. A lone Integer primary key would get a
    SERIAL in create_all and the tests would run on a schema production lacks.
    """
    default = session.exec(  # type: ignore[call-overload]
        text(
            "SELECT column_default FROM information_schema.columns "
            "WHERE table_name = 'mazmo_profiles' AND column_name = 'mazmo_user_id'"
        )
    ).scalar_one()
    assert default is None
