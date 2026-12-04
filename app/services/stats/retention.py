"""
Retention statistics: who comes for the first time, who comes back, and how
often.

An attendance is an audience RSVP (NORMAL, INVITED) with status ATTENDED or
WALKIN, from attendance_status_expr, on a finalized meetup of the org. Every
metric counts unique guests. A guest's first time is their earliest
attendance in the org over all time, so it never depends on the selected
period: the attendances of all time are one CTE, the first-time flag, the
first date and the total count come from window functions over it, and the
period or the one meetup is a filter on top.
"""

import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import CTE, ColumnElement, func, select, tuple_
from sqlalchemy.orm import aliased
from sqlmodel import Session, col

from app.models.models import (
    Guest,
    GuestAttendanceStatus,
    GuestMazmoProfile,
    Meetup,
    MeetupRsvp,
    StatsComparisonKind,
    StatsFrequencyBucket,
)
from app.services.attendance import attendance_status_expr
from app.services.stats.scope import (
    AUDIENCE_GUEST_TYPES,
    STATS_TZ,
    StatsPeriod,
    finalized_meetup_conditions,
    ratio,
    within,
)
from app.services.timeutil import as_utc

COHORT_MONTHS = 12
LAPSED_MIN_ATTENDANCES = 3
LAPSED_LIMIT = 50
# Later meetups the one-event view follows the night's attendees through.
NIGHT_AFTERWARDS = 6
# Faces per visit band in the period's crowd; the band's full count is in frequency.
CROWD_BAND_LIMIT = 40
# A guest is still coming when they attended one of the org's last RECENT_MEETUPS meetups.
RECENT_MEETUPS = 3

# Upper attendance bound (inclusive) of each frequency bucket; the last one is open.
_FREQUENCY_LIMITS: tuple[tuple[int, StatsFrequencyBucket], ...] = (
    (1, StatsFrequencyBucket.ONE),
    (2, StatsFrequencyBucket.TWO),
    (5, StatsFrequencyBucket.THREE_FIVE),
)

# -- Result shapes --


@dataclass(frozen=True)
class FirstTimer:
    """A guest whose first time was at a meetup, and whether they attended a later one."""

    guest_id: uuid.UUID
    displayname: str
    avatar_url: str | None
    came_back: bool


@dataclass(frozen=True)
class MeetupNewReturning:
    """
    Attendees of one finalized meetup: new ones had their first time there.
    first_timers are the new ones, those who came back first, then by name.
    """

    meetup_id: uuid.UUID
    name: str
    date: datetime
    new: int
    returning: int
    first_timers: list[FirstTimer]


@dataclass(frozen=True)
class CohortRow:
    """
    Guests whose first time was in month ("YYYY-MM", local). retention[i] is
    the share of them who attended in month i + 1 after it; months after the
    current one are left out, so the list can be shorter than 12.
    """

    month: str
    size: int
    retention: list[float]


@dataclass(frozen=True)
class FrequencyRow:
    bucket: StatsFrequencyBucket
    guests: int


@dataclass(frozen=True)
class LapsedRegular:
    """A guest with several attendances before the period and none in it."""

    guest_id: uuid.UUID
    displayname: str
    avatar_url: str | None
    attended_before: int
    last_attended: datetime


@dataclass(frozen=True)
class CrowdGuest:
    """
    An attendee of the period: their attendances in it, the last one, and
    whether they are still coming (attended one of the org's last
    RECENT_MEETUPS meetups, whatever the period).
    """

    guest_id: uuid.UUID
    displayname: str
    avatar_url: str | None
    attended: int
    last_attended: datetime
    recent: bool


@dataclass(frozen=True)
class RetentionSummary:
    """
    Unique guests in scope. came_back is how many of the new guests attended
    again later, even after the period ends, and first_timer_return_rate is
    their share of the new guests.
    """

    attendees: int
    new_guests: int
    came_back: int
    returning: int
    new_share: float | None
    first_timer_return_rate: float | None


@dataclass(frozen=True)
class NightGuest:
    """
    An attendee of the one meetup, with their Mazmo avatar when known. visit
    is which of their attendances it was (1 is their first time),
    days_since_previous the Buenos Aires days since the one before (None on a
    first time), and came_back whether they attended a later meetup.
    """

    guest_id: uuid.UUID
    displayname: str
    avatar_url: str | None
    visit: int
    days_since_previous: int | None
    came_back: bool


@dataclass(frozen=True)
class AfterwardsMeetup:
    """A meetup after the night and which of the night's attendees came to it, in the night's order."""

    meetup_id: uuid.UUID
    name: str
    date: datetime
    guest_ids: list[uuid.UUID]


@dataclass(frozen=True)
class RetentionNight:
    """The one meetup's attendees, most visits first, and the meetups after it."""

    guests: list[NightGuest]
    afterwards: list[AfterwardsMeetup]


@dataclass(frozen=True)
class RetentionStats:
    """
    In one-event mode the lists are empty and lapsed_total is None; night is set only then.
    crowd holds up to CROWD_BAND_LIMIT attendees of each frequency bucket, most attendances
    first, then the latest.
    """

    summary: RetentionSummary
    meetups: list[MeetupNewReturning]
    cohorts: list[CohortRow]
    frequency: list[FrequencyRow]
    lapsed: list[LapsedRegular]
    lapsed_total: int | None
    comparison_kind: StatsComparisonKind | None
    comparison: RetentionSummary | None
    night: RetentionNight | None
    crowd: list[CrowdGuest]


def frequency_bucket(attendances: int) -> StatsFrequencyBucket:
    """Bucket of a guest's attendance count in the period (at least 1)."""
    for limit, bucket in _FREQUENCY_LIMITS:
        if attendances <= limit:
            return bucket
    return StatsFrequencyBucket.SIX_PLUS


# -- Attendances --


def attendances_cte(org_id: uuid.UUID) -> CTE:
    """
    Every audience attendance of the org's finalized meetups of all time, with
    visit (which of the guest's attendances it is, by date then meetup id, so
    two meetups at the same start time still give one first time), is_first
    (visit 1), the date of the guest's previous and first attendances, and the
    guest's total attendances.
    """
    guest = col(MeetupRsvp.guest_id)
    in_order = [col(Meetup.date), col(Meetup.id)]
    visit = func.row_number().over(partition_by=guest, order_by=in_order)
    return (
        select(
            col(MeetupRsvp.guest_id).label("guest_id"),
            col(Meetup.id).label("meetup_id"),
            col(Meetup.date).label("date"),
            visit.label("visit"),
            (visit == 1).label("is_first"),
            func.lag(Meetup.date).over(partition_by=guest, order_by=in_order).label("previous_date"),
            func.min(Meetup.date).over(partition_by=guest).label("first_date"),
            func.count().over(partition_by=guest).label("total"),
        )
        .select_from(Meetup)
        .join(MeetupRsvp, MeetupRsvp.meetup_id == Meetup.id)  # type: ignore[arg-type]
        .where(
            *finalized_meetup_conditions(org_id, StatsPeriod(None, None)),
            MeetupRsvp.guest_type.in_(AUDIENCE_GUEST_TYPES),  # type: ignore[attr-defined]
            attendance_status_expr().in_([GuestAttendanceStatus.ATTENDED.value, GuestAttendanceStatus.WALKIN.value]),
        )
        .cte("attendances")
    )


def _scope(att: CTE, period: StatsPeriod, meetup_id: uuid.UUID | None) -> list[ColumnElement[bool]]:
    """Attendances of the one meetup, or else of the period."""
    if meetup_id is not None:
        return [att.c.meetup_id == meetup_id]
    return within(att.c.date, period.utc_bounds())


# -- Summary --


def _summary(session: Session, att: CTE, scope: list[ColumnElement[bool]]) -> RetentionSummary:
    attendees, new_guests, came_back = session.execute(
        select(
            func.count(att.c.guest_id.distinct()),
            func.count(att.c.guest_id.distinct()).filter(att.c.is_first),
            func.count(att.c.guest_id.distinct()).filter(att.c.is_first, att.c.total > 1),
        ).where(*scope)
    ).one()
    return RetentionSummary(
        attendees=attendees,
        new_guests=new_guests,
        came_back=came_back,
        returning=attendees - new_guests,
        new_share=ratio(new_guests, attendees, 4),
        first_timer_return_rate=ratio(came_back, new_guests, 4),
    )


# -- Aggregate breakdowns --


def _first_timers(session: Session, att: CTE, period: StatsPeriod) -> dict[uuid.UUID, list[FirstTimer]]:
    """The first timers of each meetup in the period, those who came back first, then by name."""
    rows = session.execute(
        select(att.c.meetup_id, att.c.guest_id, col(Guest.displayname), col(GuestMazmoProfile.avatar_url), att.c.total)
        .join(Guest, Guest.id == att.c.guest_id)  # type: ignore[arg-type]
        .outerjoin(GuestMazmoProfile, GuestMazmoProfile.guest_id == att.c.guest_id)  # type: ignore[arg-type]
        .where(att.c.is_first, *within(att.c.date, period.utc_bounds()))
    ).all()
    by_meetup: defaultdict[uuid.UUID, list[FirstTimer]] = defaultdict(list)
    for meetup_id, guest_id, displayname, avatar_url, total in rows:
        by_meetup[meetup_id].append(
            FirstTimer(guest_id=guest_id, displayname=displayname, avatar_url=avatar_url, came_back=total > 1)
        )
    for first_timers in by_meetup.values():
        first_timers.sort(key=lambda f: (not f.came_back, f.displayname.casefold(), f.guest_id))
    return by_meetup


def _meetups(session: Session, att: CTE, org_id: uuid.UUID, period: StatsPeriod) -> list[MeetupNewReturning]:
    """Every finalized meetup in the period, oldest first, including those nobody attended."""
    query = (
        select(
            col(Meetup.id),
            col(Meetup.name),
            col(Meetup.date),
            func.count(att.c.guest_id).filter(att.c.is_first),
            func.count(att.c.guest_id).filter(att.c.is_first.is_(False)),
        )
        .select_from(Meetup)
        .outerjoin(att, att.c.meetup_id == Meetup.id)
        .where(*finalized_meetup_conditions(org_id, period))
        .group_by(col(Meetup.id), col(Meetup.name), col(Meetup.date))
        .order_by(Meetup.date, Meetup.id)  # type: ignore[arg-type]
    )
    first_timers = _first_timers(session, att, period)
    return [
        MeetupNewReturning(
            meetup_id=meetup_id,
            name=name,
            date=as_utc(when),
            new=new,
            returning=returning,
            first_timers=first_timers.get(meetup_id, []),
        )
        for meetup_id, name, when, new, returning in session.execute(query).all()
    ]


def _month_index(day: datetime | date) -> int:
    return day.year * 12 + day.month - 1


def _cohorts(session: Session, att: CTE, period: StatsPeriod, today: date) -> list[CohortRow]:
    """
    Local months are worked out in Python: the test database stores naive
    UTC timestamps and production timestamptz, so SQL time zone conversion
    would differ between them. The rows are the attendances of the guests
    whose first time is in the period.
    """
    rows = session.execute(
        select(att.c.guest_id, att.c.first_date, att.c.date).where(*within(att.c.first_date, period.utc_bounds()))
    ).all()
    members: defaultdict[int, set[uuid.UUID]] = defaultdict(set)
    returned: defaultdict[tuple[int, int], set[uuid.UUID]] = defaultdict(set)
    for guest_id, first_date, when in rows:
        cohort = _month_index(as_utc(first_date).astimezone(STATS_TZ))
        offset = _month_index(as_utc(when).astimezone(STATS_TZ)) - cohort
        members[cohort].add(guest_id)
        if 1 <= offset <= COHORT_MONTHS:
            returned[cohort, offset].add(guest_id)

    current = _month_index(today)
    return [
        CohortRow(
            month=f"{cohort // 12:04d}-{cohort % 12 + 1:02d}",
            size=len(guests),
            retention=[
                round(len(returned[cohort, offset]) / len(guests), 4)
                for offset in range(1, min(COHORT_MONTHS, current - cohort) + 1)
            ],
        )
        for cohort, guests in sorted(members.items())
    ]


def _frequency(session: Session, att: CTE, period: StatsPeriod) -> list[FrequencyRow]:
    per_guest = (
        select(func.count().label("times"))
        .select_from(att)
        .where(*within(att.c.date, period.utc_bounds()))
        .group_by(att.c.guest_id)
        .subquery()
    )
    guests: defaultdict[StatsFrequencyBucket, int] = defaultdict(int)
    for times, count in session.execute(select(per_guest.c.times, func.count()).group_by(per_guest.c.times)).all():
        guests[frequency_bucket(times)] += count
    return [FrequencyRow(bucket=bucket, guests=guests[bucket]) for bucket in StatsFrequencyBucket]


def _lapsed(session: Session, att: CTE, period: StatsPeriod) -> tuple[list[LapsedRegular], int]:
    """
    Guests with LAPSED_MIN_ATTENDANCES or more attendances before the period
    start and none in the period: the first LAPSED_LIMIT and the full count.
    The caller guarantees the period has a start.
    """
    start, _ = period.utc_bounds()
    before = att.c.date < start
    attended_before = func.count().filter(before)
    last_attended = func.max(att.c.date).filter(before)
    total = func.count().over().label("lapsed_total")
    query = (
        select(
            att.c.guest_id,
            col(Guest.displayname).label("displayname"),
            col(GuestMazmoProfile.avatar_url).label("avatar_url"),
            attended_before.label("attended_before"),
            last_attended.label("last_attended"),
            total,
        )
        .select_from(att)
        .join(Guest, Guest.id == att.c.guest_id)  # type: ignore[arg-type]
        .outerjoin(GuestMazmoProfile, GuestMazmoProfile.guest_id == att.c.guest_id)  # type: ignore[arg-type]
        .group_by(att.c.guest_id, col(Guest.displayname), col(GuestMazmoProfile.avatar_url))
        .having(
            attended_before >= LAPSED_MIN_ATTENDANCES,
            func.count().filter(*within(att.c.date, period.utc_bounds())) == 0,
        )
        .order_by(attended_before.desc(), last_attended.desc(), att.c.guest_id)
        .limit(LAPSED_LIMIT)
    )
    rows = session.execute(query).all()
    lapsed = [
        LapsedRegular(
            guest_id=row.guest_id,
            displayname=row.displayname,
            avatar_url=row.avatar_url,
            attended_before=row.attended_before,
            last_attended=as_utc(row.last_attended),
        )
        for row in rows
    ]
    return lapsed, rows[0].lapsed_total if rows else 0


def _crowd(session: Session, att: CTE, org_id: uuid.UUID, period: StatsPeriod) -> list[CrowdGuest]:
    """Up to CROWD_BAND_LIMIT attendees of each frequency bucket of the period."""
    recent_meetups = (
        select(col(Meetup.id))
        .where(*finalized_meetup_conditions(org_id, StatsPeriod(None, None)))
        .order_by(col(Meetup.date).desc(), col(Meetup.id).desc())
        .limit(RECENT_MEETUPS)
    )
    recent = set(session.execute(select(att.c.guest_id).where(att.c.meetup_id.in_(recent_meetups))).scalars())
    attended = func.count().label("attended")
    last_attended = func.max(att.c.date).label("last_attended")
    rows = session.execute(
        select(att.c.guest_id, col(Guest.displayname), col(GuestMazmoProfile.avatar_url), attended, last_attended)
        .join(Guest, Guest.id == att.c.guest_id)  # type: ignore[arg-type]
        .outerjoin(GuestMazmoProfile, GuestMazmoProfile.guest_id == att.c.guest_id)  # type: ignore[arg-type]
        .where(*within(att.c.date, period.utc_bounds()))
        .group_by(att.c.guest_id, col(Guest.displayname), col(GuestMazmoProfile.avatar_url))
        .order_by(attended.desc(), last_attended.desc(), att.c.guest_id)
    ).all()
    shown: Counter[StatsFrequencyBucket] = Counter()
    crowd: list[CrowdGuest] = []
    for guest_id, displayname, avatar_url, times, last in rows:
        bucket = frequency_bucket(times)
        if shown[bucket] == CROWD_BAND_LIMIT:
            continue
        shown[bucket] += 1
        crowd.append(
            CrowdGuest(
                guest_id=guest_id,
                displayname=displayname,
                avatar_url=avatar_url,
                attended=times,
                last_attended=as_utc(last),
                recent=guest_id in recent,
            )
        )
    return crowd


# -- One event --


def _local_days_between(earlier: datetime, later: datetime) -> int:
    return (as_utc(later).astimezone(STATS_TZ).date() - as_utc(earlier).astimezone(STATS_TZ).date()).days


def _night_guests(session: Session, att: CTE, meetup_id: uuid.UUID) -> list[NightGuest]:
    rows = session.execute(
        select(
            att.c.guest_id,
            col(Guest.displayname),
            col(GuestMazmoProfile.avatar_url),
            att.c.visit,
            att.c.date,
            att.c.previous_date,
            att.c.total,
        )
        .join(Guest, Guest.id == att.c.guest_id)  # type: ignore[arg-type]
        .outerjoin(GuestMazmoProfile, GuestMazmoProfile.guest_id == att.c.guest_id)  # type: ignore[arg-type]
        .where(att.c.meetup_id == meetup_id)
        .order_by(att.c.visit.desc(), att.c.guest_id)
    ).all()
    return [
        NightGuest(
            guest_id=guest_id,
            displayname=displayname,
            avatar_url=avatar_url,
            visit=visit,
            days_since_previous=None if previous is None else _local_days_between(previous, when),
            came_back=visit < total,
        )
        for guest_id, displayname, avatar_url, visit, when, previous, total in rows
    ]


def _afterwards(
    session: Session, att: CTE, org_id: uuid.UUID, meetup_id: uuid.UUID, guests: list[NightGuest]
) -> list[AfterwardsMeetup]:
    """
    The NIGHT_AFTERWARDS finalized meetups after the night, in the same date
    then id order as visits, each with the night's guests who came to it.
    """
    night = aliased(Meetup)
    later = session.execute(
        select(col(Meetup.id), col(Meetup.name), col(Meetup.date))
        .select_from(Meetup)
        .join(night, night.id == meetup_id)  # type: ignore[arg-type]
        .where(
            *finalized_meetup_conditions(org_id, StatsPeriod(None, None)),
            tuple_(col(Meetup.date), col(Meetup.id)) > tuple_(col(night.date), col(night.id)),
        )
        .order_by(Meetup.date, Meetup.id)  # type: ignore[arg-type]
        .limit(NIGHT_AFTERWARDS)
    ).all()
    came: defaultdict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    for guest_id, later_id in session.execute(
        select(att.c.guest_id, att.c.meetup_id).where(
            att.c.meetup_id.in_([later_id for later_id, _, _ in later]),
            att.c.guest_id.in_([g.guest_id for g in guests]),
        )
    ).all():
        came[later_id].add(guest_id)

    return [
        AfterwardsMeetup(
            meetup_id=later_id,
            name=name,
            date=as_utc(when),
            guest_ids=[g.guest_id for g in guests if g.guest_id in came[later_id]],
        )
        for later_id, name, when in later
    ]


def _night(session: Session, att: CTE, org_id: uuid.UUID, meetup_id: uuid.UUID) -> RetentionNight:
    guests = _night_guests(session, att, meetup_id)
    return RetentionNight(guests=guests, afterwards=_afterwards(session, att, org_id, meetup_id, guests))


# -- Entry point --


def retention_stats(
    session: Session,
    org_id: uuid.UUID,
    period: StatsPeriod,
    meetup_id: uuid.UUID | None,
    *,
    today: date | None = None,
) -> RetentionStats:
    """
    Retention for the whole period (compared with the previous period), or for
    one meetup (compared with the whole period; its night instead of the
    breakdowns). today bounds
    the cohort months and defaults to the current Buenos Aires date. The
    caller guarantees meetup_id is a finalized meetup of the org.
    """
    att = attendances_cte(org_id)

    if meetup_id is not None:
        return RetentionStats(
            summary=_summary(session, att, _scope(att, period, meetup_id)),
            meetups=[],
            cohorts=[],
            frequency=[],
            lapsed=[],
            lapsed_total=None,
            comparison_kind=StatsComparisonKind.PERIOD_AVERAGE,
            comparison=_summary(session, att, _scope(att, period, None)),
            night=_night(session, att, org_id, meetup_id),
            crowd=[],
        )

    previous = period.previous()
    lapsed, lapsed_total = _lapsed(session, att, period) if period.start is not None else ([], None)
    return RetentionStats(
        summary=_summary(session, att, _scope(att, period, None)),
        meetups=_meetups(session, att, org_id, period),
        cohorts=_cohorts(session, att, period, today or datetime.now(STATS_TZ).date()),
        frequency=_frequency(session, att, period),
        lapsed=lapsed,
        lapsed_total=lapsed_total,
        comparison_kind=StatsComparisonKind.PREVIOUS_PERIOD if previous else None,
        comparison=_summary(session, att, _scope(att, previous, None)) if previous else None,
        night=None,
        crowd=_crowd(session, att, org_id, period),
    )
