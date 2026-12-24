"""
Schemas for the org statistics endpoints.

Every field is always present in the response, so none has a default; a rate
or average with nothing to divide by is null.
"""

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, field_serializer

from app.core.contact import redact_phone_in_reason
from app.models.models import (
    GuestType,
    StatsAgeBucket,
    StatsArrivalBand,
    StatsComparisonKind,
    StatsFrequencyBucket,
    StatsLeadTimeBucket,
    StatsSegmentKind,
    StatsTemperatureBand,
    StatsVisitHistory,
)
from app.schemas.meetups import MeetupWeatherStatusPublic

# -- Attendance --


class MeetupAttendanceRowPublic(BaseModel):
    """Audience attendance of one finalized meetup. attended includes walkin."""

    meetup_id: uuid.UUID
    name: str
    date: datetime
    signed_up: int
    cancelled: int
    attended: int
    walkin: int
    no_show: int

    model_config = ConfigDict(from_attributes=True)


class AttendanceTotalsPublic(BaseModel):
    """Sums over several meetups. A rate or average with nothing to divide by is null."""

    events: int
    signed_up: int
    cancelled: int
    attended: int
    walkin: int
    no_show: int
    cancellation_rate: float | None
    no_show_rate: float | None
    avg_signed_up_per_event: float | None
    avg_attended_per_event: float | None

    model_config = ConfigDict(from_attributes=True)


class AttendanceStatsPublic(BaseModel):
    """Attendance per meetup and in total, with the figures to compare against."""

    meetups: list[MeetupAttendanceRowPublic]
    totals: AttendanceTotalsPublic
    comparison_kind: StatsComparisonKind | None
    comparison: AttendanceTotalsPublic | None

    model_config = ConfigDict(from_attributes=True)


# -- Arrivals --


class ArrivalBucketPublic(BaseModel):
    """
    Arrivals in one 15 minute bucket starting start_minute minutes from the
    meetup start (negative = before). clock_curve has the same arrivals by the local clock.
    """

    start_minute: int
    arrivals: int

    model_config = ConfigDict(from_attributes=True)


class ClockBucketPublic(BaseModel):
    """
    Arrivals in one quarter hour of the local clock, summed over the meetups in scope.
    start_minute counts from the local midnight starting the night (00:15 after midnight
    is 1455); local_time is its "HH:MM".
    """

    start_minute: int
    local_time: str
    arrivals: int

    model_config = ConfigDict(from_attributes=True)


class ArrivalSummaryPublic(BaseModel):
    """
    *_minutes are offsets from the meetup start (negative = before);
    *_local_time are "HH:MM" of the local clock, counted from midnight starting
    each meetup's night (a start before noon belongs to the night before).
    Over several meetups the offset and clock figures are computed
    separately, so they need not line up when meetups start at different
    hours. peak is the busiest bucket of the curve; peak_local_time
    is the start of the busiest local quarter hour. Means are rounded to the
    minute. arrivals counts the arrivals from 120 minutes before to 720
    minutes after the start; excluded_arrivals counts those outside that
    window, which no other field includes. The optional fields are null when
    nobody arrived inside the window.
    """

    arrivals: int
    excluded_arrivals: int
    peak: ArrivalBucketPublic | None
    peak_local_time: str | None
    mean_minutes: int | None
    p90_minutes: int | None
    mean_local_time: str | None
    p90_local_time: str | None
    first_hour_share: float | None

    model_config = ConfigDict(from_attributes=True)


class LeadTimeRowPublic(BaseModel):
    """Audience sign-ups made in one lead-time bucket. no_show_rate is null with nobody to divide by."""

    bucket: StatsLeadTimeBucket
    signed_up: int
    cancelled: int
    no_show: int
    no_show_rate: float | None

    model_config = ConfigDict(from_attributes=True)


class ArrivalStatsPublic(BaseModel):
    """When people arrive and how far ahead they signed up, with the figures to compare against."""

    curve: list[ArrivalBucketPublic]
    clock_curve: list[ClockBucketPublic]
    summary: ArrivalSummaryPublic
    lead_time: list[LeadTimeRowPublic]
    comparison_kind: StatsComparisonKind | None
    comparison: ArrivalSummaryPublic | None

    model_config = ConfigDict(from_attributes=True)


# -- Demographics --


class GenderGroupPublic(BaseModel):
    """
    One gender group of attendances. key is a Mazmo gender code (null:
    unknown). attended_share is null when nobody attended.
    """

    key: str | None
    attended: int
    attended_share: float | None

    model_config = ConfigDict(from_attributes=True)


class AgeGroupPublic(BaseModel):
    """
    One age group of attendances, keyed by a StatsAgeBucket. attended_share
    is null when nobody attended.
    """

    key: StatsAgeBucket
    attended: int
    attended_share: float | None

    model_config = ConfigDict(from_attributes=True)


class DemographicSummaryPublic(BaseModel):
    """The figures compared between two scopes. median_age and known_age_share are null when nobody attended."""

    attended: int
    median_age: float | None
    known_age_share: float | None

    model_config = ConfigDict(from_attributes=True)


class DemographicStatsPublic(BaseModel):
    """Gender and age of the people who attend, with the figures to compare against. One RSVP counts once."""

    gender: list[GenderGroupPublic]
    age: list[AgeGroupPublic]
    summary: DemographicSummaryPublic
    comparison_kind: StatsComparisonKind | None
    comparison: DemographicSummaryPublic | None

    model_config = ConfigDict(from_attributes=True)


# -- No-shows --


class NoShowSummaryPublic(BaseModel):
    """
    Expected audience RSVPs (signed up, not cancelled) and no-shows in scope.
    repeat_guests counts the guests with 2 or more no-shows: in the period,
    or for one meetup, those of its no-shows who reach 2 over all time. As a
    one-meetup comparison it holds the period's totals, so only no_show_rate
    compares like with like there.
    """

    expected: int
    no_show: int
    no_show_rate: float | None
    repeat_guests: int

    model_config = ConfigDict(from_attributes=True)


class NoShowMeetupRowPublic(BaseModel):
    """Expected RSVPs and no-shows of one finalized meetup."""

    meetup_id: uuid.UUID
    name: str
    date: datetime
    expected: int
    no_show: int
    no_show_rate: float | None

    model_config = ConfigDict(from_attributes=True)


class NoShowGenderGroupPublic(BaseModel):
    """Expected RSVPs and no-shows of one gender group. key is a Mazmo gender code (null: unknown)."""

    key: str | None
    expected: int
    no_show: int
    no_show_rate: float | None

    model_config = ConfigDict(from_attributes=True)


class NoShowAgeGroupPublic(BaseModel):
    """Expected RSVPs and no-shows of one age group."""

    key: StatsAgeBucket
    expected: int
    no_show: int
    no_show_rate: float | None

    model_config = ConfigDict(from_attributes=True)


class NoShowHistoryGroupPublic(BaseModel):
    """Expected RSVPs and no-shows of guests who had, or had not, come to an earlier meetup of the org."""

    key: StatsVisitHistory
    expected: int
    no_show: int
    no_show_rate: float | None

    model_config = ConfigDict(from_attributes=True)


class NoShowGuestPublic(BaseModel):
    """
    One guest who missed meetups: expected RSVPs, attendances (expected = attended
    + no_show) and the start of the last meetup they missed.
    """

    guest_id: uuid.UUID
    displayname: str
    expected: int
    attended: int
    no_show: int
    last_no_show: datetime

    model_config = ConfigDict(from_attributes=True)


class NoShowStatsPublic(BaseModel):
    """
    Who signs up and does not come, and what those RSVPs have in common.
    Period mode: meetups lists the period's finalized meetups and guests the
    guests with 2 or more no-shows in it. One-meetup mode: meetups is empty
    and guests lists everyone who missed that meetup, counted over all time.
    guests holds the first 50, most no-shows first; guests_total counts them all.
    """

    summary: NoShowSummaryPublic
    meetups: list[NoShowMeetupRowPublic]
    gender: list[NoShowGenderGroupPublic]
    age: list[NoShowAgeGroupPublic]
    history: list[NoShowHistoryGroupPublic]
    lead_time: list[LeadTimeRowPublic]
    guests: list[NoShowGuestPublic]
    guests_total: int
    comparison_kind: StatsComparisonKind | None
    comparison: NoShowSummaryPublic | None

    model_config = ConfigDict(from_attributes=True)


# -- Retention --


class FirstTimerPublic(BaseModel):
    """A guest whose first time was at a meetup, with their Mazmo avatar, and whether they attended a later one."""

    guest_id: uuid.UUID
    displayname: str
    avatar_url: str | None
    came_back: bool

    model_config = ConfigDict(from_attributes=True)


class MeetupNewReturningPublic(BaseModel):
    """
    Unique attendees of one finalized meetup: new ones had their first time there.
    first_timers are the new ones, those who came back first, then by name.
    """

    meetup_id: uuid.UUID
    name: str
    date: datetime
    new: int
    returning: int
    first_timers: list[FirstTimerPublic]

    model_config = ConfigDict(from_attributes=True)


class CohortRowPublic(BaseModel):
    """
    Guests whose first time was in month ("YYYY-MM", Buenos Aires). retention[i] is the
    share of them who attended in month i + 1 after it. Months that have not happened
    yet are left out, so the list can be shorter than 12.
    """

    month: str
    size: int
    retention: list[float]

    model_config = ConfigDict(from_attributes=True)


class FrequencyRowPublic(BaseModel):
    """Unique guests with a number of attendances in the period, in one StatsFrequencyBucket."""

    bucket: StatsFrequencyBucket
    guests: int

    model_config = ConfigDict(from_attributes=True)


class LapsedRegularPublic(BaseModel):
    """A guest with several attendances before the period and none in it."""

    guest_id: uuid.UUID
    displayname: str
    avatar_url: str | None
    attended_before: int
    last_attended: datetime

    model_config = ConfigDict(from_attributes=True)


class CrowdGuestPublic(BaseModel):
    """
    An attendee of the period, with their Mazmo avatar: attendances in the period, the
    last one, and recent when they attended one of the org's last 3 meetups.
    """

    guest_id: uuid.UUID
    displayname: str
    avatar_url: str | None
    attended: int
    last_attended: datetime
    recent: bool

    model_config = ConfigDict(from_attributes=True)


class RetentionSummaryPublic(BaseModel):
    """
    Unique guests in scope. new_share and first_timer_return_rate are null with nothing to
    divide by. came_back is how many new guests attended again later and, like the return
    rate, counts attendances even after the period ends.
    """

    attendees: int
    new_guests: int
    came_back: int
    returning: int
    new_share: float | None
    first_timer_return_rate: float | None

    model_config = ConfigDict(from_attributes=True)


class NightGuestPublic(BaseModel):
    """
    An attendee of the one meetup, with their Mazmo avatar when known. visit is which of
    their attendances it was (1 is their first time), days_since_previous the Buenos Aires
    days since the one before (null on a first time), and came_back whether they attended
    a later meetup.
    """

    guest_id: uuid.UUID
    displayname: str
    avatar_url: str | None
    visit: int
    days_since_previous: int | None
    came_back: bool

    model_config = ConfigDict(from_attributes=True)


class AfterwardsMeetupPublic(BaseModel):
    """
    A finalized meetup after the one meetup, with which of the one meetup's attendees came
    to it, in the order of RetentionNightPublic.guests.
    """

    meetup_id: uuid.UUID
    name: str
    date: datetime
    guest_ids: list[uuid.UUID]

    model_config = ConfigDict(from_attributes=True)


class RetentionNightPublic(BaseModel):
    """The one meetup's attendees, most visits first, and the next finalized meetups after it, oldest first."""

    guests: list[NightGuestPublic]
    afterwards: list[AfterwardsMeetupPublic]

    model_config = ConfigDict(from_attributes=True)


class RetentionStatsPublic(BaseModel):
    """
    New and returning guests, cohorts, frequency and lapsed regulars, with the figures to
    compare against. For one meetup the lists are empty, lapsed_total is null and night is
    set; for a period night is null, and without a start lapsed is empty and lapsed_total
    is null.
    """

    summary: RetentionSummaryPublic
    meetups: list[MeetupNewReturningPublic]
    cohorts: list[CohortRowPublic]
    frequency: list[FrequencyRowPublic]
    lapsed: list[LapsedRegularPublic]
    lapsed_total: int | None
    comparison_kind: StatsComparisonKind | None
    comparison: RetentionSummaryPublic | None
    night: RetentionNightPublic | None
    crowd: list[CrowdGuestPublic]

    model_config = ConfigDict(from_attributes=True)


# -- Operations --


class GuestTypeRowPublic(BaseModel):
    """Attended RSVPs of one guest type; share is of all attended, null when nobody attended."""

    guest_type: GuestType
    attended: int
    share: float | None

    model_config = ConfigDict(from_attributes=True)


class OperationsPaymentStatsPublic(BaseModel):
    """
    Attended RSVPs of the meetups that require payment. Only NORMAL guests pay; every other
    type is exempt. paid_share is paid / (paid + pending), null when nobody owes entry.
    """

    paying_events: int
    paid: int
    pending: int
    exempt: int
    cancelled_but_paid: int
    paid_share: float | None

    model_config = ConfigDict(from_attributes=True)


class StaffCheckinsPublic(BaseModel):
    """
    Check-ins by one staff user, or by one API token (token_id and token_name, with user_id null).
    user_id, username, token_id and token_name are all null for check-ins with no recorded checker.
    """

    user_id: int | None
    username: str | None
    token_id: uuid.UUID | None
    token_name: str | None
    checkins: int

    model_config = ConfigDict(from_attributes=True)


class BusiestSlotPublic(BaseModel):
    """The quarter hour with the most check-ins; local_time is its "HH:MM" start in Buenos Aires."""

    meetup_id: uuid.UUID
    meetup_name: str
    local_time: str
    checkins: int

    model_config = ConfigDict(from_attributes=True)


class BanRowPublic(BaseModel):
    """
    A ban logged in scope. reason and actor_username are null when not recorded or the actor was deleted.
    actor_token_id and actor_token_name name the API token that banned, when no user did.
    """

    guest_id: uuid.UUID
    displayname: str
    reason: str | None
    timestamp: datetime
    actor_username: str | None
    actor_token_id: uuid.UUID | None
    actor_token_name: str | None

    model_config = ConfigDict(from_attributes=True)

    # The banner's free text: a phone typed there is contact data too.
    @field_serializer("reason")
    def _reason(self, value: str | None) -> str | None:
        return redact_phone_in_reason(value)


class OperationsSummaryPublic(BaseModel):
    """The figures compared between two scopes. avg_peak_checkins is the mean of each meetup's busiest quarter hour."""

    attended: int
    paid_share: float | None
    avg_peak_checkins: float | None
    bans: int

    model_config = ConfigDict(from_attributes=True)


class OperationsStatsPublic(BaseModel):
    """
    Door operations over every guest type, with the figures to compare against. payments is
    null when no meetup in scope requires payment; ban_list holds the newest 20 of summary.bans.
    """

    summary: OperationsSummaryPublic
    guest_types: list[GuestTypeRowPublic]
    payments: OperationsPaymentStatsPublic | None
    staff: list[StaffCheckinsPublic]
    busiest: BusiestSlotPublic | None
    ban_list: list[BanRowPublic]
    comparison_kind: StatsComparisonKind | None
    comparison: OperationsSummaryPublic | None

    model_config = ConfigDict(from_attributes=True)


# -- Weather --


class WeatherMeetupRowPublic(BaseModel):
    """
    One finalized meetup with its attendance and weather. The weather fields are
    null without a value: all of them when the meetup has no weather row,
    rained and total_precipitation_mm when the provider had no precipitation
    data, and before_avg_temperature when it had no temperature in the 3 hours
    before the start. has_weather is true when the meetup has a weather row.
    """

    meetup_id: uuid.UUID
    name: str
    date: datetime
    attended: int
    no_show_rate: float | None
    avg_temperature: float | None
    rained: bool | None
    total_precipitation_mm: float | None
    before_avg_temperature: float | None
    has_weather: bool

    model_config = ConfigDict(from_attributes=True)


class TemperatureBandRowPublic(BaseModel):
    """
    Meetups whose average temperature falls in one band. avg_attended is the mean
    attended per event; no_show_rate is pooled over the band (all no-shows over
    all expected guests, not an average of rates). Both are null for an empty band.
    """

    band: StatsTemperatureBand
    events: int
    avg_attended: float | None
    no_show_rate: float | None

    model_config = ConfigDict(from_attributes=True)


class WeatherWindowPublic(BaseModel):
    """
    The weather in the 3 hours before a meetup's start: averages of temperature
    and apparent temperature, total precipitation and rained (>= 0.2 mm), each
    null when the provider had no value for it there.
    """

    avg_temperature: float | None
    avg_apparent_temperature: float | None
    total_precipitation_mm: float | None
    rained: bool | None

    model_config = ConfigDict(from_attributes=True)


class WeatherHourPublic(BaseModel):
    """
    One stored hour of a meetup's weather. time is the UTC start of the hour;
    offset_minutes runs from the meetup start to it, negative before (the hour
    that contains a 22:30 start is -30). weather_code is the WMO code and is_day
    whether the sun is up. Values are null where the provider had none.
    """

    time: datetime
    offset_minutes: int
    temperature: float | None
    apparent_temperature: float | None
    precipitation_mm: float | None
    weather_code: int | None
    is_day: bool | None

    model_config = ConfigDict(from_attributes=True)


class WeatherEventPublic(MeetupWeatherStatusPublic):
    """
    The weather standing of one meetup (as GET .../meetups/{id}/weather, whose
    weather is the during window) plus the window before its start and every
    stored hour from 3 hours before the start hour through 6 hours after the
    start. before is null and hours empty when the meetup has no weather row.
    """

    before: WeatherWindowPublic | None
    hours: list[WeatherHourPublic]

    model_config = ConfigDict(from_attributes=True)


class WeatherStatsPublic(BaseModel):
    """
    How temperature relates to attendance, over finalized meetups.

    Aggregate mode (no meetup_id): event is null. meetups lists every meetup in
    the period by date ascending. temperature_bands and temperature_bands_before
    always have all five bands in order, lower bound inclusive, over
    avg_temperature and before_avg_temperature respectively; a meetup without
    that temperature joins no band of that list.

    One-event mode (meetup_id): event is set; meetups and both band lists are empty.

    The tab compares groups of events against each other instead of against
    another period, so comparison_kind and comparison are always null.
    """

    event: WeatherEventPublic | None
    meetups: list[WeatherMeetupRowPublic]
    temperature_bands: list[TemperatureBandRowPublic]
    temperature_bands_before: list[TemperatureBandRowPublic]
    comparison_kind: None
    comparison: None

    model_config = ConfigDict(from_attributes=True)


# -- Segment --


class SegmentSummaryPublic(BaseModel):
    """
    Figures for a set of people. people came at least once; attended counts attendances
    (walk-ins included) and expected the sign-ups that were not cancelled. first_timers
    are people whose first attendance ever is in the scope, first_timer_return_rate the
    share of them who came again. Medians: plausible ages, arrival minutes from the start
    (inside the arrivals window) and Buenos Aires days between signing up and the meetup.
    Rates and medians are null with nothing to measure.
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

    model_config = ConfigDict(from_attributes=True)


class SegmentGenderRowPublic(BaseModel):
    """People of one Mazmo gender (null: unknown) in the segment (count) and in the scope (overall)."""

    key: str | None
    count: int
    overall: int

    model_config = ConfigDict(from_attributes=True)


class SegmentAgeRowPublic(BaseModel):
    """People of one age bucket in the segment (count) and in the scope (overall)."""

    key: StatsAgeBucket
    count: int
    overall: int

    model_config = ConfigDict(from_attributes=True)


class SegmentFrequencyRowPublic(BaseModel):
    """People with a number of attendances in the scope, in the segment (count) and overall."""

    key: StatsFrequencyBucket
    count: int
    overall: int

    model_config = ConfigDict(from_attributes=True)


class SegmentLeadTimeRowPublic(BaseModel):
    """Sign-ups made a number of days ahead, by the segment (count) and by everyone (overall)."""

    key: StatsLeadTimeBucket
    count: int
    overall: int

    model_config = ConfigDict(from_attributes=True)


class SegmentArrivalRowPublic(BaseModel):
    """Arrivals in one band from the start, of the segment (count) and of everyone (overall)."""

    key: StatsArrivalBand
    count: int
    overall: int

    model_config = ConfigDict(from_attributes=True)


class SegmentMeetupPublic(BaseModel):
    """One finalized meetup of the period: attendances of the segment and of everyone."""

    meetup_id: uuid.UUID
    name: str
    date: datetime
    attended: int
    total_attended: int

    model_config = ConfigDict(from_attributes=True)


class SegmentGuestPublic(BaseModel):
    """A person of the segment, with their Mazmo avatar, attendances and no-shows in the scope."""

    guest_id: uuid.UUID
    displayname: str
    avatar_url: str | None
    attended: int
    no_show: int
    last_attended: datetime | None

    model_config = ConfigDict(from_attributes=True)


class SegmentStatsPublic(BaseModel):
    """
    One group of people (kind and value) next to everyone in the scope. Splits count
    people, except lead_time (sign-ups) and arrival (arrivals). For one meetup, frequency
    and meetups are empty. guests holds the first 60 people, most attendances first;
    guests_total counts them all.
    """

    kind: StatsSegmentKind
    value: str
    summary: SegmentSummaryPublic
    overall: SegmentSummaryPublic
    gender: list[SegmentGenderRowPublic]
    age: list[SegmentAgeRowPublic]
    frequency: list[SegmentFrequencyRowPublic]
    lead_time: list[SegmentLeadTimeRowPublic]
    arrival: list[SegmentArrivalRowPublic]
    meetups: list[SegmentMeetupPublic]
    guests: list[SegmentGuestPublic]
    guests_total: int

    model_config = ConfigDict(from_attributes=True)
