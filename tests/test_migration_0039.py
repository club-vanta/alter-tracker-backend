"""
Migration 0039: each actor pair of meetup_rsvps, registration_requests and guest_displayname_history
names a user or an API token, never both.

Each test goes back to the schema right after 0038 (0039's downgrade), seeds rows like an older
image leaves them and runs 0039's upgrade or downgrade. The test rollback restores the schema.
"""

import uuid
from dataclasses import dataclass

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from app.models.models import GuestDisplaynameHistory, GuestDisplaynameSource, MeetupRsvp, User
from tests.conftest import (
    make_api_token,
    make_guest,
    make_meetup,
    make_org,
    make_registration_request,
    make_rsvp,
    make_user,
)
from tests.migration_helpers import load_migration, run_downgrades_after

CHECKS = {
    "meetup_rsvps": {"ck_meetup_rsvps_one_checkin_actor", "ck_meetup_rsvps_one_payment_actor"},
    "registration_requests": {"ck_registration_requests_one_decider", "ck_registration_requests_one_contact_actor"},
    "guest_displayname_history": {"ck_guest_displayname_history_one_actor"},
}


def _run(session: Session, step: str) -> None:
    with Operations.context(MigrationContext.configure(session.connection())):
        getattr(load_migration("0039"), step)()


def _checks(session: Session, table: str) -> set[str]:
    return {c["name"] for c in sa_inspect(session.connection()).get_check_constraints(table) if c["name"]}


def _all_checks(session: Session) -> set[str]:
    return {name for table in CHECKS for name in _checks(session, table)}


def _sql(session: Session, statement: str, **params: object) -> None:
    session.connection().execute(text(statement), params)


@dataclass
class Seeded:
    admin: User
    token_id: uuid.UUID
    meetup_id: uuid.UUID
    both: uuid.UUID  # check-in and payment by a user, token left behind
    undone: uuid.UUID  # token check-in and payment undone by the old code
    by_token: uuid.UUID  # check-in and payment by a token only
    request_id: uuid.UUID
    history_id: int


def _seed(session: Session) -> Seeded:
    """Rows as an older image leaves them during a rollback window: some with both actors."""
    admin = make_user(session, username="boss")
    org = make_org(session, name="Club", slug="club")
    token = make_api_token(session, org=org, created_by=admin, permissions=("rsvps:edit",))[0]
    meetup = make_meetup(session, org=org)
    guests = [make_guest(session, org=org, mazmo_user_id=i) for i in (1, 2, 3)]
    make_rsvp(session, meetup=meetup, guest=guests[0], has_arrived=True, arrival_order=1, has_paid=True)
    make_rsvp(session, meetup=meetup, guest=guests[1])
    make_rsvp(session, meetup=meetup, guest=guests[2], has_arrived=True, arrival_order=2, has_paid=True)
    request = make_registration_request(session, meetup=meetup, token=token, phone="+5491155550001")
    history = GuestDisplaynameHistory(
        guest_id=guests[0].id, displayname="Alias", source=GuestDisplaynameSource.MANUAL_EDIT, actor_id=admin.id
    )
    session.add(history)
    session.flush()
    assert history.id is not None

    rsvp = "UPDATE meetup_rsvps SET {cols} WHERE guest_id = :g"
    _sql(
        session,
        rsvp.format(cols="checked_in_by_id = :u, checked_in_by_token_id = :t, paid_by_id = :u, paid_by_token_id = :t"),
        u=admin.id,
        t=token.id,
        g=guests[0].id,
    )
    _sql(session, rsvp.format(cols="checked_in_by_token_id = :t, paid_by_token_id = :t"), t=token.id, g=guests[1].id)
    _sql(session, rsvp.format(cols="checked_in_by_token_id = :t, paid_by_token_id = :t"), t=token.id, g=guests[2].id)
    _sql(
        session,
        "UPDATE registration_requests SET decided_by_id = :u, decided_by_token_id = :t, "
        "contacted_by_id = :u, contacted_by_token_id = :t WHERE id = :r",
        u=admin.id,
        t=token.id,
        r=request.id,
    )
    _sql(session, "UPDATE guest_displayname_history SET actor_token_id = :t WHERE id = :h", t=token.id, h=history.id)
    return Seeded(admin, token.id, meetup.id, guests[0].id, guests[1].id, guests[2].id, request.id, history.id)


def _rsvp_actors(session: Session, meetup_id: uuid.UUID, guest_id: uuid.UUID) -> tuple[object, ...]:
    row = session.connection().execute(
        text(
            "SELECT checked_in_by_id, checked_in_by_token_id, paid_by_id, paid_by_token_id "
            "FROM meetup_rsvps WHERE meetup_id = :m AND guest_id = :g"
        ),
        {"m": meetup_id, "g": guest_id},
    )
    return tuple(row.one())


def test_upgrade_clears_what_an_older_image_left_and_adds_the_checks(session: Session):
    """
    Verify that the upgrade clears the token of every pair whose user is set, and the token of a
    check-in or payment that is no longer there, keeps a token-only row, and adds the five CHECKs.

    WHY: during a rollback the old image undoes a token check-in without clearing the token, and a
    person's check-in then fills both columns; the upgrade must not fail on them (spec 17).
    """
    # Arrange
    run_downgrades_after(session, "0038")
    seeded = _seed(session)
    assert _all_checks(session).isdisjoint(set().union(*CHECKS.values()))

    # Act
    _run(session, "upgrade")

    # Assert
    admin_id, token_id = seeded.admin.id, seeded.token_id
    assert _rsvp_actors(session, seeded.meetup_id, seeded.both) == (admin_id, None, admin_id, None)
    assert _rsvp_actors(session, seeded.meetup_id, seeded.undone) == (None, None, None, None)
    assert _rsvp_actors(session, seeded.meetup_id, seeded.by_token) == (None, token_id, None, token_id)
    request = session.connection().execute(
        text(
            "SELECT decided_by_id, decided_by_token_id, contacted_by_id, contacted_by_token_id "
            "FROM registration_requests WHERE id = :r"
        ),
        {"r": seeded.request_id},
    )
    assert tuple(request.one()) == (admin_id, None, admin_id, None)
    history = session.connection().execute(
        text("SELECT actor_id, actor_token_id FROM guest_displayname_history WHERE id = :h"), {"h": seeded.history_id}
    )
    assert tuple(history.one()) == (admin_id, None)
    for table, names in CHECKS.items():
        assert names <= _checks(session, table)


@pytest.mark.parametrize(
    ("statement", "constraint"),
    [
        (
            "UPDATE meetup_rsvps SET checked_in_by_id = :u, checked_in_by_token_id = :t",
            "ck_meetup_rsvps_one_checkin_actor",
        ),
        ("UPDATE meetup_rsvps SET paid_by_id = :u, paid_by_token_id = :t", "ck_meetup_rsvps_one_payment_actor"),
        (
            "UPDATE registration_requests SET decided_by_id = :u, decided_by_token_id = :t",
            "ck_registration_requests_one_decider",
        ),
        (
            "UPDATE registration_requests SET contacted_by_id = :u, contacted_by_token_id = :t",
            "ck_registration_requests_one_contact_actor",
        ),
        (
            "UPDATE guest_displayname_history SET actor_id = :u, actor_token_id = :t",
            "ck_guest_displayname_history_one_actor",
        ),
    ],
)
def test_check_rejects_a_row_with_a_user_and_a_token(session: Session, statement: str, constraint: str):
    """
    Verify that, after the upgrade, each pair with both actors fails with its CHECK.

    WHY: ActorRef keeps the code from writing both; the CHECK keeps the data from having both.
    The migration's CHECKs, not the models': autogenerate does not compare CHECKs.
    """
    # Arrange
    run_downgrades_after(session, "0038")
    _run(session, "upgrade")
    admin = make_user(session, username="boss")
    org = make_org(session, name="Club", slug="club")
    token = make_api_token(session, org=org, created_by=admin, permissions=("rsvps:edit",))[0]
    meetup = make_meetup(session, org=org)
    guest = make_guest(session, org=org, mazmo_user_id=1)
    make_rsvp(session, meetup=meetup, guest=guest, has_arrived=True, arrival_order=1, has_paid=True)
    make_registration_request(session, meetup=meetup, token=token, phone="+5491155550001")
    session.add(GuestDisplaynameHistory(guest_id=guest.id, displayname="Alias", source=GuestDisplaynameSource.SYNC))
    session.flush()

    # Act
    with pytest.raises(IntegrityError) as exc, session.begin_nested():
        _sql(session, statement, u=admin.id, t=token.id)

    # Assert
    assert exc.value.orig.diag.constraint_name == constraint  # type: ignore[union-attr]


def test_downgrade_drops_the_checks_and_keeps_token_rows(session: Session):
    """
    Verify that the downgrade removes the five CHECKs and keeps what a token wrote.

    WHY: the rollback of PR C runs this downgrade before starting the previous image.
    """
    # Arrange
    admin = make_user(session, username="boss")
    org = make_org(session, name="Club", slug="club")
    token = make_api_token(session, org=org, created_by=admin, permissions=("rsvps:edit",))[0]
    meetup = make_meetup(session, org=org)
    guest = make_guest(session, org=org, mazmo_user_id=1)
    rsvp = make_rsvp(session, meetup=meetup, guest=guest, has_arrived=True, arrival_order=1)
    rsvp.checked_in_by_token_id = token.id
    session.add(rsvp)
    session.flush()

    # Act
    _run(session, "downgrade")

    # Assert
    assert _all_checks(session).isdisjoint(set().union(*CHECKS.values()))
    assert session.get(MeetupRsvp, (meetup.id, guest.id)).checked_in_by_token_id == token.id  # type: ignore[union-attr]
