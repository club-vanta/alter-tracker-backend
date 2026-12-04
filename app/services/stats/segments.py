"""
Segment statistics: everything about one group of people, next to the same
figures for everyone in the scope.

A segment is a set of guests picked by one trait (StatsSegmentKind): their
Mazmo gender or age, how often they came in the scope, how far ahead they
signed up, or when they got in. Traits of a guest (gender, age, visits) put
every RSVP of that guest in the segment; traits of an RSVP (lead time,
arrival) take in a guest when at least one of their RSVPs in the scope has
it. Once picked, every audience RSVP of the guest in the scope counts, so
"people who arrive late" also shows how often those people do not come.

The scope is the one meetup or the period, as in the other tabs. An org has
a few thousand RSVPs at most, so the scope is loaded once and the segment and
overall figures are worked out from it in Python, with the same rules as the
other tabs (attendance_status_expr, age_bucket, frequency_bucket,
lead_time_bucket).
"""

import statistics
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, select
from sqlmodel import Session, col

from app.models.models import (
    Guest,
    GuestAttendanceStatus,
    GuestMazmoProfile,
    Meetup,
    MeetupRsvp,
    StatsAgeBucket,
    StatsArrivalBand,
    StatsFrequencyBucket,
    StatsLeadTimeBucket,
    StatsSegmentKind,
)
from app.services.attendance import attendance_status_expr
from app.services.stats.arrivals import MAX_OFFSET_MINUTES, MIN_OFFSET_MINUTES, lead_time_bucket
from app.services.stats.demographics import age_bucket
from app.services.stats.retention import attendances_cte, frequency_bucket
from app.services.stats.scope import (
    AUDIENCE_GUEST_TYPES,
    STATS_TZ,
    StatsPeriod,
    finalized_meetup_conditions,
    ratio,
    single_meetup_conditions,
)
from app.services.timeutil import as_utc

# The value of a GENDER segment for guests without a Mazmo gender.
UNKNOWN_GENDER = "UNKNOWN"
SEGMENT_GUEST_LIMIT = 60

# Upper bound (exclusive, minutes from the start) of each arrival band, in enum order.
_ARRIVAL_LIMITS: tuple[tuple[int, StatsArrivalBand], ...] = (
    (0, StatsArrivalBand.EARLY),
    (60, StatsArrivalBand.FIRST_HOUR),
    (120, StatsArrivalBand.SECOND_HOUR),
)

_ARRIVED = (GuestAttendanceStatus.ATTENDED, GuestAttendanceStatus.WALKIN)


class InvalidSegmentError(ValueError):
    """Raised when a segment value does not belong to its kind."""


@dataclass(frozen=True)
class StatsSegment:
    """One trait value to group people by. value is checked against the kind's values."""

    kind: StatsSegmentKind
    value: str

    def __post_init__(self) -> None:
        allowed = _ALLOWED_VALUES.get(self.kind)
        if allowed is not None and self.value not in allowed:
            raise InvalidSegmentError(
                f"Invalid segment: '{self.value}' is not a {self.kind} value. Use one of: {', '.join(allowed)}."
            )
        if self.kind == StatsSegmentKind.GENDER and not self.value.strip():
            raise InvalidSegmentError(
                f"Invalid segment: a GENDER value cannot be blank. Use a Mazmo gender code or {UNKNOWN_GENDER}."
            )


_ALLOWED_VALUES: dict[StatsSegmentKind, tuple[str, ...]] = {
    StatsSegmentKind.AGE: tuple(StatsAgeBucket),
    StatsSegmentKind.VISITS: tuple(StatsFrequencyBucket),
    StatsSegmentKind.LEAD_TIME: tuple(StatsLeadTimeBucket),
    StatsSegmentKind.ARRIVAL: tuple(StatsArrivalBand),
}


def arrival_band(offset_minutes: int) -> StatsArrivalBand:
    """Band of an arrival, in whole minutes from the meetup start."""
    for limit, band in _ARRIVAL_LIMITS:
        if offset_minutes < limit:
            return band
    return StatsArrivalBand.LATER


# -- Result shapes --


@dataclass(frozen=True)
class SegmentSummary:
    """
    Figures for a set of people. people came at least once; attended counts
    attendances (walk-ins included), expected the sign-ups that were not
    cancelled. first_timers are people whose first attendance ever is in the
    scope, and first_timer_return_rate how many of them came again later.
    Medians: plausible ages of people, arrival minutes from the start, and
    local days between signing up and the meetup.
    """

    people: int
    attended: int
    walkin: int
    expected: int
    no_show: int
    no_show_rate: float | None
    avg_visits: float | None
    median_age: float | None
    first_timers: int
    first_timer_return_rate: float | None
    median_arrival_minutes: int | None
    median_lead_days: int | None


@dataclass(frozen=True)
class SplitRow[K]:
    """People of the segment (count) and of the scope (overall) in one group of a split."""

    key: K
    count: int
    overall: int


@dataclass(frozen=True)
class SegmentMeetup:
    """One finalized meetup of the period: attendances of the segment and of everyone."""

    meetup_id: uuid.UUID
    name: str
    date: datetime
    attended: int
    total_attended: int


@dataclass(frozen=True)
class SegmentGuest:
    """A person of the segment, with their attendances and no-shows in the scope."""

    guest_id: uuid.UUID
    displayname: str
    avatar_url: str | None
    attended: int
    no_show: int
    last_attended: datetime | None


@dataclass(frozen=True)
class SegmentStats:
    """
    The segment and everyone in the scope. Splits count people, except
    lead_time (sign-ups) and arrival (arrivals). For one meetup, frequency
    and meetups are empty: everybody came once.
    """

    kind: StatsSegmentKind
    value: str
    summary: SegmentSummary
    overall: SegmentSummary
    gender: list[SplitRow[str | None]]
    age: list[SplitRow[StatsAgeBucket]]
    frequency: list[SplitRow[StatsFrequencyBucket]]
    lead_time: list[SplitRow[StatsLeadTimeBucket]]
    arrival: list[SplitRow[StatsArrivalBand]]
    meetups: list[SegmentMeetup]
    guests: list[SegmentGuest]
    guests_total: int


# -- Loading --


@dataclass(frozen=True)
class _Rsvp:
    """One audience RSVP of the scope, datetimes as aware UTC."""

    guest_id: uuid.UUID
    meetup_id: uuid.UUID
    meetup_date: datetime
    rsvp_time: datetime
    arrival_time: datetime | None
    status: GuestAttendanceStatus | None

    @property
    def came(self) -> bool:
        return self.status in _ARRIVED

    @property
    def lead_time(self) -> StatsLeadTimeBucket | None:
        """Lead-time bucket of a sign-up; None for walk-ins and RSVPs with no outcome."""
        if self.status is None or self.status == GuestAttendanceStatus.WALKIN:
            return None
        return lead_time_bucket(self.lead_days)

    @property
    def lead_days(self) -> int:
        """Whole local days between signing up and the meetup; signing up after it counts as the same day."""
        days = (self.meetup_date.astimezone(STATS_TZ).date() - self.rsvp_time.astimezone(STATS_TZ).date()).days
        return max(days, 0)

    @property
    def arrival_offset(self) -> int | None:
        """Whole minutes from the start to the check-in, None outside the arrivals tab's window."""
        if not self.came or self.arrival_time is None:
            return None
        offset = (self.arrival_time - self.meetup_date) // timedelta(minutes=1)
        return offset if MIN_OFFSET_MINUTES <= offset < MAX_OFFSET_MINUTES else None


@dataclass(frozen=True)
class _Person:
    """
    A guest with an RSVP in the scope: gender (UNKNOWN when missing), a
    plausible age or None, their first attendance ever and how many they have.
    """

    guest_id: uuid.UUID
    displayname: str
    avatar_url: str | None
    gender: str
    age: int | None
    first_meetup_id: uuid.UUID | None
    total_attended: int

    @property
    def age_group(self) -> StatsAgeBucket:
        return age_bucket(self.age)


def _load_rsvps(session: Session, conditions: list[ColumnElement[bool]]) -> list[_Rsvp]:
    """Meetup starts are cut to the minute, as in the arrivals tab."""
    rows = session.execute(
        select(
            col(MeetupRsvp.guest_id),
            col(Meetup.id),
            col(Meetup.date),
            col(MeetupRsvp.rsvp_time),
            col(MeetupRsvp.arrival_time),
            attendance_status_expr(),
        )
        .select_from(MeetupRsvp)
        .join(Meetup, Meetup.id == MeetupRsvp.meetup_id)  # type: ignore[arg-type]
        .where(MeetupRsvp.guest_type.in_(AUDIENCE_GUEST_TYPES), *conditions)  # type: ignore[attr-defined]
    ).all()
    return [
        _Rsvp(
            guest_id=guest_id,
            meetup_id=meetup_id,
            meetup_date=as_utc(meetup_date).replace(second=0, microsecond=0),
            rsvp_time=as_utc(rsvp_time),
            arrival_time=as_utc(arrival_time) if arrival_time is not None else None,
            status=GuestAttendanceStatus(status) if status is not None else None,
        )
        for guest_id, meetup_id, meetup_date, rsvp_time, arrival_time, status in rows
    ]


def _load_people(session: Session, org_id: uuid.UUID, guest_ids: set[uuid.UUID]) -> dict[uuid.UUID, _Person]:
    if not guest_ids:
        return {}
    att = attendances_cte(org_id)
    firsts = (
        select(att.c.guest_id, att.c.meetup_id.label("first_meetup_id"), att.c.total)
        .where(att.c.is_first, att.c.guest_id.in_(guest_ids))
        .subquery()
    )
    rows = session.execute(
        select(
            col(Guest.id),
            col(Guest.displayname),
            col(GuestMazmoProfile.avatar_url),
            col(GuestMazmoProfile.gender),
            col(GuestMazmoProfile.age),
            firsts.c.first_meetup_id,
            firsts.c.total,
        )
        .select_from(Guest)
        .outerjoin(GuestMazmoProfile, GuestMazmoProfile.guest_id == Guest.id)  # type: ignore[arg-type]
        .outerjoin(firsts, firsts.c.guest_id == Guest.id)
        .where(col(Guest.id).in_(guest_ids))
    ).all()
    return {
        guest_id: _Person(
            guest_id=guest_id,
            displayname=displayname,
            avatar_url=avatar_url,
            gender=(gender or "").strip() or UNKNOWN_GENDER,
            age=age if age_bucket(age) != StatsAgeBucket.UNKNOWN else None,
            first_meetup_id=first_meetup_id,
            total_attended=total or 0,
        )
        for guest_id, displayname, avatar_url, gender, age, first_meetup_id, total in rows
    }


# -- Membership --


def _member_ids(
    segment: StatsSegment, people: dict[uuid.UUID, _Person], by_guest: dict[uuid.UUID, list[_Rsvp]]
) -> set[uuid.UUID]:
    def has(trait: Callable[[_Rsvp], str | None]) -> set[uuid.UUID]:
        return {guest for guest, rsvps in by_guest.items() if any(trait(r) == segment.value for r in rsvps)}

    match segment.kind:
        case StatsSegmentKind.GENDER:
            return {guest for guest, person in people.items() if person.gender == segment.value}
        case StatsSegmentKind.AGE:
            return {guest for guest, person in people.items() if person.age_group == segment.value}
        case StatsSegmentKind.VISITS:
            return {
                guest
                for guest, rsvps in by_guest.items()
                if (times := sum(r.came for r in rsvps)) and frequency_bucket(times) == segment.value
            }
        case StatsSegmentKind.LEAD_TIME:
            return has(lambda r: r.lead_time)
        case StatsSegmentKind.ARRIVAL:
            return has(lambda r: None if (offset := r.arrival_offset) is None else arrival_band(offset))


# -- Figures --


def _median(values: list[int]) -> float | None:
    return statistics.median(values) if values else None


def _summary(rsvps: list[_Rsvp], people: dict[uuid.UUID, _Person], scope_meetups: set[uuid.UUID]) -> SegmentSummary:
    came = {r.guest_id for r in rsvps if r.came}
    statuses = Counter(r.status for r in rsvps)
    attended = statuses[GuestAttendanceStatus.ATTENDED] + statuses[GuestAttendanceStatus.WALKIN]
    expected = statuses[GuestAttendanceStatus.ATTENDED] + statuses[GuestAttendanceStatus.NO_SHOW]
    first_timers = [people[g] for g in came if people[g].first_meetup_id in scope_meetups]
    median_age = _median([age for g in came if (age := people[g].age) is not None])
    median_arrival = _median([offset for r in rsvps if (offset := r.arrival_offset) is not None])
    median_lead = _median([r.lead_days for r in rsvps if r.lead_time is not None])
    return SegmentSummary(
        people=len(came),
        attended=attended,
        walkin=statuses[GuestAttendanceStatus.WALKIN],
        expected=expected,
        no_show=statuses[GuestAttendanceStatus.NO_SHOW],
        no_show_rate=ratio(statuses[GuestAttendanceStatus.NO_SHOW], expected, 4),
        avg_visits=ratio(attended, len(came), 2),
        median_age=round(median_age, 1) if median_age is not None else None,
        first_timers=len(first_timers),
        first_timer_return_rate=ratio(sum(p.total_attended > 1 for p in first_timers), len(first_timers), 4),
        median_arrival_minutes=round(median_arrival) if median_arrival is not None else None,
        median_lead_days=round(median_lead) if median_lead is not None else None,
    )


def _split[K](keys: Iterable[K], segment: Iterable[K], overall: Iterable[K]) -> list[SplitRow[K]]:
    """One row per key, in the order given, counting how often each key occurs in segment and overall."""
    in_segment, in_overall = Counter(segment), Counter(overall)
    return [SplitRow(key=key, count=in_segment[key], overall=in_overall[key]) for key in keys]


def _gender_split(
    member_came: set[uuid.UUID], all_came: set[uuid.UUID], people: dict[uuid.UUID, _Person]
) -> list[SplitRow[str | None]]:
    """Genders anybody came with, largest overall first, unknown (None) last."""

    def gender(guest: uuid.UUID) -> str | None:
        code = people[guest].gender
        return None if code == UNKNOWN_GENDER else code

    overall = Counter(gender(g) for g in all_came)
    keys = sorted(overall, key=lambda key: (key is None, -overall[key], key or ""))
    return _split(keys, (gender(g) for g in member_came), (gender(g) for g in all_came))


def _times_came(rsvps: Iterable[_Rsvp]) -> dict[uuid.UUID, int]:
    return Counter(r.guest_id for r in rsvps if r.came)


def _meetups(
    session: Session, org_id: uuid.UUID, period: StatsPeriod, members: set[uuid.UUID], rsvps: list[_Rsvp]
) -> list[SegmentMeetup]:
    """Every finalized meetup in the period, oldest first, including those nobody attended."""
    segment = Counter(r.meetup_id for r in rsvps if r.came and r.guest_id in members)
    everyone = Counter(r.meetup_id for r in rsvps if r.came)
    rows = session.execute(
        select(col(Meetup.id), col(Meetup.name), col(Meetup.date))
        .where(*finalized_meetup_conditions(org_id, period))
        .order_by(col(Meetup.date), col(Meetup.id))
    ).all()
    return [
        SegmentMeetup(
            meetup_id=meetup_id,
            name=name,
            date=as_utc(when),
            attended=segment[meetup_id],
            total_attended=everyone[meetup_id],
        )
        for meetup_id, name, when in rows
    ]


def _guests(
    members: set[uuid.UUID], people: dict[uuid.UUID, _Person], by_guest: dict[uuid.UUID, list[_Rsvp]]
) -> list[SegmentGuest]:
    """Every member, most attendances first, then most no-shows, then by name."""
    guests = [
        SegmentGuest(
            guest_id=guest,
            displayname=people[guest].displayname,
            avatar_url=people[guest].avatar_url,
            attended=sum(r.came for r in by_guest[guest]),
            no_show=sum(r.status == GuestAttendanceStatus.NO_SHOW for r in by_guest[guest]),
            last_attended=max((r.meetup_date for r in by_guest[guest] if r.came), default=None),
        )
        for guest in members
    ]
    return sorted(guests, key=lambda g: (-g.attended, -g.no_show, g.displayname.casefold(), g.guest_id))


# -- Entry point --


def segment_stats(
    session: Session,
    org_id: uuid.UUID,
    period: StatsPeriod,
    meetup_id: uuid.UUID | None,
    segment: StatsSegment,
) -> SegmentStats:
    """
    The segment's figures and everyone's in the one meetup or else the period.
    The caller guarantees meetup_id is a finalized meetup of the org.
    """
    conditions = (
        single_meetup_conditions(org_id, meetup_id)
        if meetup_id is not None
        else finalized_meetup_conditions(org_id, period)
    )
    rsvps = _load_rsvps(session, conditions)
    by_guest: defaultdict[uuid.UUID, list[_Rsvp]] = defaultdict(list)
    for rsvp in rsvps:
        by_guest[rsvp.guest_id].append(rsvp)
    people = _load_people(session, org_id, set(by_guest))
    members = _member_ids(segment, people, by_guest)
    member_rsvps = [r for r in rsvps if r.guest_id in members]
    scope_meetups = {r.meetup_id for r in rsvps}
    member_times, all_times = _times_came(member_rsvps), _times_came(rsvps)
    guests = _guests(members, people, by_guest)
    one_meetup = meetup_id is not None

    return SegmentStats(
        kind=segment.kind,
        value=segment.value,
        summary=_summary(member_rsvps, people, scope_meetups),
        overall=_summary(rsvps, people, scope_meetups),
        gender=_gender_split(set(member_times), set(all_times), people),
        age=_split(
            StatsAgeBucket,
            (people[g].age_group for g in member_times),
            (people[g].age_group for g in all_times),
        ),
        frequency=[]
        if one_meetup
        else _split(
            StatsFrequencyBucket,
            (frequency_bucket(n) for n in member_times.values()),
            (frequency_bucket(n) for n in all_times.values()),
        ),
        lead_time=_split(
            StatsLeadTimeBucket,
            (bucket for r in member_rsvps if (bucket := r.lead_time) is not None),
            (bucket for r in rsvps if (bucket := r.lead_time) is not None),
        ),
        arrival=_split(
            StatsArrivalBand,
            (arrival_band(offset) for r in member_rsvps if (offset := r.arrival_offset) is not None),
            (arrival_band(offset) for r in rsvps if (offset := r.arrival_offset) is not None),
        ),
        meetups=[] if one_meetup else _meetups(session, org_id, period, members, rsvps),
        guests=guests[:SEGMENT_GUEST_LIMIT],
        guests_total=len(guests),
    )
