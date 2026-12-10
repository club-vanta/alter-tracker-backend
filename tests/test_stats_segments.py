"""Tests for the org segment statistics: one group of people next to everyone."""

import uuid
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from itertools import count
from typing import Any

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.models.models import (
    Guest,
    MazmoProfile,
    Meetup,
    Organization,
    OrgRole,
    RsvpSource,
    StatsAgeBucket,
    StatsArrivalBand,
    StatsFrequencyBucket,
    StatsLeadTimeBucket,
    StatsSegmentKind,
)
from app.services.stats.arrivals import arrival_band
from app.services.stats.scope import StatsPeriod
from app.services.stats.segments import (
    SEGMENT_GUEST_LIMIT,
    UNKNOWN_GENDER,
    InvalidSegmentError,
    SegmentMeetup,
    SegmentSummary,
    SplitRow,
    StatsSegment,
    segment_stats,
)
from tests.conftest import make_guest, make_meetup, make_org, make_org_member, make_rsvp

ALL_TIME = StatsPeriod(None, None)
MARCH = StatsPeriod(date(2026, 3, 1), date(2026, 4, 1))
_ids = count(7000)


def _meetup(session: Session, org: Organization, month: int, day: int = 5) -> Meetup:
    """A finalized meetup at 22:00 UTC (19:00 in Buenos Aires) on the given day of 2026."""
    n = next(_ids)
    return make_meetup(
        session,
        org=org,
        name=f"Meetup {n}",
        mazmo_meetup_url=f"https://mazmo.net/test/meetup-{n}",
        date=datetime(2026, month, day, 22, tzinfo=UTC),
        is_finalized=True,
    )


def _guest(
    session: Session,
    *,
    org: Organization | None = None,
    gender: str | None = None,
    age: int | None = None,
    avatar_url: str | None = None,
) -> Guest:
    n = next(_ids)
    guest = make_guest(session, org=org, mazmo_user_id=n, mazmo_handle=f"guest{n}", displayname=f"Guest {n}")
    if gender is not None or age is not None or avatar_url is not None:
        session.add(MazmoProfile(mazmo_user_id=guest.mazmo_user_id, gender=gender, age=age, avatar_url=avatar_url))
        session.flush()
    return guest


def _attend(session: Session, guest: Guest, meetup: Meetup, *, minutes_late: int | None = None, **kwargs: Any) -> None:
    arrival = meetup.date + timedelta(minutes=minutes_late) if minutes_late is not None else None
    make_rsvp(session, meetup=meetup, guest=guest, has_arrived=True, arrival_time=arrival, **kwargs)


def _miss(session: Session, guest: Guest, meetup: Meetup, **kwargs: Any) -> None:
    make_rsvp(session, meetup=meetup, guest=guest, **kwargs)


def _stats(
    session: Session,
    org: Organization,
    kind: StatsSegmentKind,
    value: str,
    period: StatsPeriod = ALL_TIME,
    meetup_id: uuid.UUID | None = None,
):
    return segment_stats(session, org.id, period, meetup_id, StatsSegment(kind, value))


# -- StatsSegment and arrival_band --


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        (StatsSegmentKind.AGE, "AGE_12_17"),
        (StatsSegmentKind.VISITS, "SEVEN"),
        (StatsSegmentKind.LEAD_TIME, "YESTERDAY"),
        (StatsSegmentKind.ARRIVAL, "MIDNIGHT"),
        (StatsSegmentKind.GENDER, "  "),
    ],
)
def test_segment_rejects_values_outside_its_kind(kind: StatsSegmentKind, value: str):
    with pytest.raises(InvalidSegmentError):
        StatsSegment(kind, value)


def test_segment_accepts_any_gender_code():
    assert StatsSegment(StatsSegmentKind.GENDER, "NON_BINARY").value == "NON_BINARY"


def test_arrival_band_edges():
    assert [arrival_band(m) for m in [-1, 0, 59, 60, 119, 120]] == [
        StatsArrivalBand.EARLY,
        StatsArrivalBand.FIRST_HOUR,
        StatsArrivalBand.FIRST_HOUR,
        StatsArrivalBand.SECOND_HOUR,
        StatsArrivalBand.SECOND_HOUR,
        StatsArrivalBand.LATER,
    ]


# -- Membership by trait of the guest --


def test_gender_segment_summary_next_to_everyone(session: Session):
    org = make_org(session)
    first, second = _meetup(session, org, 3), _meetup(session, org, 4)
    woman = _guest(session, gender="FEMALE", age=30)
    other_woman = _guest(session, gender="FEMALE", age=40)
    man = _guest(session, gender="MALE", age=50)
    _attend(session, woman, first, minutes_late=10)
    _attend(session, woman, second, minutes_late=30)
    _miss(session, other_woman, first)
    _attend(session, other_woman, second, minutes_late=50)
    _attend(session, man, first, minutes_late=70)

    stats = _stats(session, org, StatsSegmentKind.GENDER, "FEMALE")

    assert stats.summary == SegmentSummary(
        people=2,
        attended=3,
        walkin=0,
        expected=4,
        no_show=1,
        no_show_rate=0.25,
        avg_visits=1.5,
        median_age=35.0,
        first_timers=2,
        first_timer_return_rate=0.5,
        median_arrival_minutes=30,
        median_lead_days=0,
    )
    assert stats.overall.people == 3
    assert stats.overall.attended == 4
    assert stats.overall.median_age == 40.0
    assert stats.gender == [SplitRow("FEMALE", 2, 2), SplitRow("MALE", 0, 1)]


def test_gender_segment_unknown_takes_guests_without_profile(session: Session):
    org = make_org(session)
    meetup = _meetup(session, org, 3)
    anonymous, blank = _guest(session), _guest(session, gender=" ", age=33)
    known = _guest(session, gender="MALE")
    for guest in (anonymous, blank, known):
        _attend(session, guest, meetup)

    stats = _stats(session, org, StatsSegmentKind.GENDER, UNKNOWN_GENDER)

    assert stats.summary.people == 2
    assert stats.gender == [SplitRow("MALE", 0, 1), SplitRow(None, 2, 2)]
    assert {g.guest_id for g in stats.guests} == {anonymous.id, blank.id}


def test_age_segment_uses_plausible_ages_and_lists_every_bucket(session: Session):
    org = make_org(session)
    meetup = _meetup(session, org, 3)
    older, fake = _guest(session, age=55), _guest(session, age=126)
    younger = _guest(session, age=20)
    for guest in (older, fake, younger):
        _attend(session, guest, meetup)

    stats = _stats(session, org, StatsSegmentKind.AGE, StatsAgeBucket.AGE_50_PLUS)
    unknown = _stats(session, org, StatsSegmentKind.AGE, StatsAgeBucket.UNKNOWN)

    assert [g.guest_id for g in stats.guests] == [older.id]
    assert stats.summary.median_age == 55.0
    assert [row.key for row in stats.age] == list(StatsAgeBucket)
    assert {row.key: (row.count, row.overall) for row in stats.age if row.overall} == {
        StatsAgeBucket.AGE_18_24: (0, 1),
        StatsAgeBucket.AGE_50_PLUS: (1, 1),
        StatsAgeBucket.UNKNOWN: (0, 1),
    }
    assert [g.guest_id for g in unknown.guests] == [fake.id]
    assert unknown.summary.median_age is None


# -- Membership by visits in the scope --


def test_visits_segment_counts_attendances_in_the_period(session: Session):
    org = make_org(session)
    january, march, march_late = _meetup(session, org, 1), _meetup(session, org, 3), _meetup(session, org, 3, 20)
    regular, once = _guest(session), _guest(session)
    _attend(session, regular, january)
    _attend(session, regular, march)
    _attend(session, regular, march_late)
    _attend(session, once, march)

    stats = _stats(session, org, StatsSegmentKind.VISITS, StatsFrequencyBucket.TWO, MARCH)

    assert [g.guest_id for g in stats.guests] == [regular.id]
    assert stats.summary.attended == 2
    assert stats.summary.first_timers == 0
    assert stats.frequency == [
        SplitRow(StatsFrequencyBucket.ONE, 0, 1),
        SplitRow(StatsFrequencyBucket.TWO, 1, 1),
        SplitRow(StatsFrequencyBucket.THREE_FIVE, 0, 0),
        SplitRow(StatsFrequencyBucket.SIX_PLUS, 0, 0),
    ]
    assert stats.meetups == [
        SegmentMeetup(march.id, march.name, march.date, attended=1, total_attended=2),
        SegmentMeetup(march_late.id, march_late.name, march_late.date, attended=1, total_attended=1),
    ]


# -- Membership by trait of an RSVP --


def test_lead_time_segment_takes_every_rsvp_of_its_people(session: Session):
    org = make_org(session)
    early, late = _meetup(session, org, 3), _meetup(session, org, 4)
    planner, impulsive = _guest(session), _guest(session)
    _attend(session, planner, early, rsvp_time=early.date - timedelta(days=10))
    _miss(session, planner, late, rsvp_time=late.date - timedelta(hours=1))
    _attend(session, impulsive, late, rsvp_time=late.date - timedelta(hours=2))

    stats = _stats(session, org, StatsSegmentKind.LEAD_TIME, StatsLeadTimeBucket.EIGHT_FOURTEEN)

    assert [(g.guest_id, g.attended, g.no_show) for g in stats.guests] == [(planner.id, 1, 1)]
    assert stats.summary.no_show_rate == 0.5
    assert stats.summary.median_lead_days == 5
    assert {row.key: (row.count, row.overall) for row in stats.lead_time if row.overall} == {
        StatsLeadTimeBucket.SAME_DAY: (1, 2),
        StatsLeadTimeBucket.EIGHT_FOURTEEN: (1, 1),
    }


def test_arrival_segment_ignores_arrivals_outside_the_window(session: Session):
    org = make_org(session)
    meetup = _meetup(session, org, 3)
    late, early, odd = _guest(session), _guest(session), _guest(session)
    _attend(session, late, meetup, minutes_late=150)
    _attend(session, early, meetup, minutes_late=-5)
    _attend(session, odd, meetup, minutes_late=24 * 60)

    stats = _stats(session, org, StatsSegmentKind.ARRIVAL, StatsArrivalBand.LATER)

    assert [g.guest_id for g in stats.guests] == [late.id]
    assert stats.summary.median_arrival_minutes == 150
    assert stats.arrival == [
        SplitRow(StatsArrivalBand.EARLY, 0, 1),
        SplitRow(StatsArrivalBand.FIRST_HOUR, 0, 0),
        SplitRow(StatsArrivalBand.SECOND_HOUR, 0, 0),
        SplitRow(StatsArrivalBand.LATER, 1, 1),
    ]


# -- Scope, guests and empty segments --


def test_one_meetup_scope_has_no_frequency_or_meetups(session: Session):
    org = make_org(session)
    march, april = _meetup(session, org, 3), _meetup(session, org, 4)
    guest = _guest(session, gender="FEMALE")
    _attend(session, guest, march)
    _attend(session, guest, april)

    stats = _stats(session, org, StatsSegmentKind.GENDER, "FEMALE", meetup_id=april.id)

    assert (stats.frequency, stats.meetups) == ([], [])
    assert stats.summary.attended == 1
    assert stats.summary.first_timers == 0
    assert stats.guests[0].last_attended == april.date


def test_staff_and_other_orgs_are_left_out(session: Session):
    org, other = make_org(session), make_org(session, name="Other", slug="other")
    meetup, foreign = _meetup(session, org, 3), _meetup(session, other, 3)
    staff, guest = _guest(session, gender="FEMALE"), _guest(session, org=other, gender="FEMALE")
    _attend(session, staff, meetup, guest_type="STAFF")
    _attend(session, guest, foreign)

    stats = _stats(session, org, StatsSegmentKind.GENDER, "FEMALE")

    assert stats.summary.people == 0
    assert stats.guests == []


def test_guests_are_capped_most_attendances_first(session: Session):
    org = make_org(session)
    march, april = _meetup(session, org, 3), _meetup(session, org, 4)
    regular = _guest(session, gender="MALE")
    _attend(session, regular, march)
    _attend(session, regular, april)
    for _ in range(SEGMENT_GUEST_LIMIT):
        _attend(session, _guest(session, gender="MALE"), march)

    stats = _stats(session, org, StatsSegmentKind.GENDER, "MALE")

    assert stats.guests_total == SEGMENT_GUEST_LIMIT + 1
    assert len(stats.guests) == SEGMENT_GUEST_LIMIT
    assert stats.guests[0].guest_id == regular.id


def test_empty_segment_has_null_rates(session: Session):
    org = make_org(session)
    _attend(session, _guest(session, gender="MALE"), _meetup(session, org, 3))

    summary = _stats(session, org, StatsSegmentKind.GENDER, "FEMALE").summary

    assert summary == SegmentSummary(0, 0, 0, 0, 0, None, None, None, 0, None, None, None)


def test_walkin_never_checked_in_is_not_a_person_of_the_segment(session: Session):
    """
    WHY: a walk-in RSVP that was never checked in has no attendance outcome, so
    it must not put its guest in the segment's people list with 0 and 0.
    """
    org = make_org(session)
    meetup = _meetup(session, org, 3)
    came, phantom = _guest(session, gender="FEMALE"), _guest(session, gender="FEMALE")
    _attend(session, came, meetup)
    _miss(session, phantom, meetup, source=RsvpSource.WALKIN)

    stats = _stats(session, org, StatsSegmentKind.GENDER, "FEMALE")

    assert [g.guest_id for g in stats.guests] == [came.id]
    assert stats.guests_total == 1


def test_last_attended_is_the_meetup_start_to_the_second(session: Session):
    """
    WHY: guests[].last_attended must equal meetups[].date of the same meetup;
    only arrival offsets cut the start to the minute, as the arrivals tab does.
    """
    org = make_org(session)
    meetup = _meetup(session, org, 3)
    meetup.date = meetup.date.replace(second=30)
    session.flush()
    guest = _guest(session, gender="FEMALE")
    arrival = datetime(2026, 3, 5, 22, 5, 10, tzinfo=UTC)
    make_rsvp(session, meetup=meetup, guest=guest, has_arrived=True, arrival_time=arrival)

    stats = _stats(session, org, StatsSegmentKind.GENDER, "FEMALE")

    assert stats.guests[0].last_attended == stats.meetups[0].date == datetime(2026, 3, 5, 22, 0, 30, tzinfo=UTC)
    assert stats.summary.median_arrival_minutes == 5


def test_medians_round_half_up_like_the_arrivals_tab(session: Session):
    """WHY: Python's round() goes to even, so a median of 2.5 minutes showed 2 while the arrivals tab shows 3."""
    org = make_org(session)
    meetup = _meetup(session, org, 3)
    first, second = _guest(session, gender="FEMALE"), _guest(session, gender="FEMALE")
    _attend(session, first, meetup, minutes_late=2, rsvp_time=meetup.date - timedelta(days=2))
    _attend(session, second, meetup, minutes_late=3, rsvp_time=meetup.date - timedelta(days=3))

    summary = _stats(session, org, StatsSegmentKind.GENDER, "FEMALE").summary

    assert (summary.median_arrival_minutes, summary.median_lead_days) == (3, 3)


# -- Route --


def _url(org: Organization) -> str:
    return f"/organizations/{org.id}/stats/segment"


def test_segment_stats_returns_401_without_auth(client: TestClient, org: Organization):
    resp = client.get(_url(org), params={"kind": "AGE", "value": "AGE_50_PLUS"})

    assert resp.status_code == status.HTTP_401_UNAUTHORIZED


def test_segment_stats_returns_403_for_staff_member(
    client: TestClient, session: Session, org: Organization, staff_user, staff_headers: dict
):
    make_org_member(session, org=org, user=staff_user, role=OrgRole.STAFF)

    resp = client.get(_url(org), params={"kind": "AGE", "value": "AGE_50_PLUS"}, headers=staff_headers)

    assert resp.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.parametrize("params", [{"kind": "AGE", "value": "OLD"}, {"kind": "HEIGHT", "value": "TALL"}, {}])
def test_segment_stats_returns_422_for_a_bad_segment(
    client: TestClient, org: Organization, admin_headers: dict, params: dict
):
    resp = client.get(_url(org), params=params, headers=admin_headers)

    assert resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


def test_segment_stats_returns_404_for_meetup_of_other_org(
    client: TestClient, session: Session, org: Organization, admin_headers: dict
):
    foreign = _meetup(session, make_org(session, name="Other", slug="other"), 3)

    resp = client.get(
        _url(org), params={"kind": "AGE", "value": "UNKNOWN", "meetup_id": str(foreign.id)}, headers=admin_headers
    )

    assert resp.status_code == status.HTTP_404_NOT_FOUND


def _one_row[E: StrEnum](enum: type[E], member: E) -> list[dict[str, Any]]:
    """A split over every member of enum where only member has the one person, in the segment and overall."""
    return [{"key": key.value, "count": int(key == member), "overall": int(key == member)} for key in enum]


def test_segment_stats_returns_200_with_exact_body(
    client: TestClient, session: Session, org: Organization, admin_headers: dict
):
    meetup = _meetup(session, org, 3)
    guest = _guest(session, gender="FEMALE", age=52, avatar_url="https://cdn.mazmo.net/g.jpg")
    _attend(session, guest, meetup, minutes_late=20, rsvp_time=meetup.date - timedelta(days=2))

    resp = client.get(
        _url(org),
        params={"kind": "AGE", "value": "AGE_50_PLUS", "from": "2026-03-01", "to": "2026-04-01"},
        headers=admin_headers,
    )

    summary = {
        "people": 1,
        "attended": 1,
        "walkin": 0,
        "expected": 1,
        "no_show": 0,
        "no_show_rate": 0.0,
        "avg_visits": 1.0,
        "median_age": 52.0,
        "first_timers": 1,
        "first_timer_return_rate": 0.0,
        "median_arrival_minutes": 20,
        "median_lead_days": 2,
    }
    when = "2026-03-05T22:00:00Z"
    assert resp.status_code == status.HTTP_200_OK
    assert resp.json() == {
        "kind": "AGE",
        "value": "AGE_50_PLUS",
        "summary": summary,
        "overall": summary,
        "gender": [{"key": "FEMALE", "count": 1, "overall": 1}],
        "age": _one_row(StatsAgeBucket, StatsAgeBucket.AGE_50_PLUS),
        "frequency": _one_row(StatsFrequencyBucket, StatsFrequencyBucket.ONE),
        "lead_time": _one_row(StatsLeadTimeBucket, StatsLeadTimeBucket.TWO_THREE),
        "arrival": _one_row(StatsArrivalBand, StatsArrivalBand.FIRST_HOUR),
        "meetups": [
            {"meetup_id": str(meetup.id), "name": meetup.name, "date": when, "attended": 1, "total_attended": 1}
        ],
        "guests": [
            {
                "guest_id": str(guest.id),
                "displayname": guest.displayname,
                "avatar_url": "https://cdn.mazmo.net/g.jpg",
                "attended": 1,
                "no_show": 0,
                "last_attended": when,
            }
        ],
        "guests_total": 1,
    }


def test_people_who_only_cancelled_are_not_listed(session: Session):
    org = make_org(session)
    meetup = _meetup(session, org, 3)
    came, cancelled = _guest(session, gender="FEMALE"), _guest(session, gender="FEMALE")
    _attend(session, came, meetup)
    _miss(session, cancelled, meetup, cancelled_rsvp=True)

    stats = _stats(session, org, StatsSegmentKind.GENDER, "FEMALE")

    assert [g.guest_id for g in stats.guests] == [came.id]
    assert stats.guests_total == 1
