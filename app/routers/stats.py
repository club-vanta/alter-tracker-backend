"""
Stats router - org-scoped statistics over finalized meetups.

GET /organizations/{org_id}/stats/attendance -> attendance per meetup and in total (stats:view)
GET /organizations/{org_id}/stats/arrivals   -> arrival times and sign-up lead time (stats:view)
GET /organizations/{org_id}/stats/no-shows   -> who signs up and does not come, and what they share (stats:view)
GET /organizations/{org_id}/stats/demographics -> gender and age of attendees (stats:view)
GET /organizations/{org_id}/stats/retention  -> new and returning guests, cohorts, lapsed regulars (stats:view)
GET /organizations/{org_id}/stats/operations -> guest types, payments, check-ins, busiest door slot, bans (stats:view)
GET /organizations/{org_id}/stats/weather    -> rain and temperature against attendance (stats:view)
GET /organizations/{org_id}/stats/segment    -> everything about one group of people, next to everyone (stats:view)

API tokens call every route with stats:read.
"""

import uuid
from dataclasses import dataclass
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlmodel import Session

from app.core.contact import contact_scope
from app.core.database import get_session
from app.core.deps import OrgActor, require_org_access
from app.core.permissions import OrgPermission
from app.core.token_permissions import ApiTokenPermission
from app.models.models import StatsSegmentKind
from app.openapi_examples.api_tokens_examples import with_token_errors
from app.openapi_examples.stats_examples import (
    ARRIVAL_STATS_RESPONSES,
    ATTENDANCE_STATS_RESPONSES,
    DEMOGRAPHIC_STATS_RESPONSES,
    NO_SHOW_STATS_RESPONSES,
    OPERATIONS_STATS_RESPONSES,
    RETENTION_STATS_RESPONSES,
    SEGMENT_STATS_RESPONSES,
    WEATHER_STATS_RESPONSES,
)
from app.schemas import (
    ArrivalStatsPublic,
    AttendanceStatsPublic,
    DemographicStatsPublic,
    NoShowStatsPublic,
    OperationsStatsPublic,
    RetentionStatsPublic,
    SegmentStatsPublic,
    WeatherStatsPublic,
)
from app.services.stats.arrivals import arrival_stats
from app.services.stats.attendance import attendance_stats
from app.services.stats.demographics import demographic_stats
from app.services.stats.no_shows import no_show_stats
from app.services.stats.operations import operations_stats
from app.services.stats.retention import retention_stats
from app.services.stats.scope import InvalidStatsPeriodError, StatsPeriod, is_finalized_meetup_of_org
from app.services.stats.segments import InvalidSegmentError, StatsSegment, segment_stats
from app.services.stats.weather import weather_stats

# contact_scope: the ban list carries ban reasons, which may hold a typed phone (token scopes spec 8.2).
router = APIRouter(tags=["stats"], dependencies=[Depends(contact_scope)])

STATS_READ = require_org_access(OrgPermission.STATS_VIEW, ApiTokenPermission.STATS_READ)


@dataclass(frozen=True)
class StatsScope:
    """The validated period and optional meetup focus shared by every stats endpoint."""

    period: StatsPeriod
    meetup_id: uuid.UUID | None


def stats_scope(
    org_id: uuid.UUID,
    from_date: Annotated[
        date | None, Query(alias="from", description="First local date to include. Omit for no lower bound.")
    ] = None,
    to_date: Annotated[
        date | None, Query(alias="to", description="Local date the period ends before. Omit for no upper bound.")
    ] = None,
    meetup_id: Annotated[
        uuid.UUID | None, Query(description="Focus on one finalized meetup instead of the whole period.")
    ] = None,
    session: Session = Depends(get_session),
    # Declared so FastAPI resolves auth first: 401/403 must win over this dependency's 404/422.
    _actor: OrgActor = Depends(STATS_READ),
) -> StatsScope:
    try:
        period = StatsPeriod(from_date, to_date)
    except InvalidStatsPeriodError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"Cannot compute stats: 'from' ({from_date}) must be before 'to' ({to_date}). Pick a later 'to' date."
            ),
        ) from None

    if meetup_id is not None and not is_finalized_meetup_of_org(session, org_id, meetup_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"Cannot compute stats: meetup {meetup_id} is not a finalized meetup of organization {org_id}. "
                "List the org's meetups to find a finalized one."
            ),
        )

    return StatsScope(period=period, meetup_id=meetup_id)


@router.get(
    "/organizations/{org_id}/stats/attendance",
    response_model=AttendanceStatsPublic,
    summary="Attendance of finalized meetups in a period",
    responses=with_token_errors(ATTENDANCE_STATS_RESPONSES, STATS_READ, "Attendance of finalized meetups in a period"),
)
async def get_attendance_stats(
    org_id: uuid.UUID,
    scope: StatsScope = Depends(stats_scope),
    session: Session = Depends(get_session),
    _actor: OrgActor = Depends(STATS_READ),
) -> AttendanceStatsPublic:
    return AttendanceStatsPublic.model_validate(attendance_stats(session, org_id, scope.period, scope.meetup_id))


@router.get(
    "/organizations/{org_id}/stats/arrivals",
    response_model=ArrivalStatsPublic,
    summary="Arrival times and sign-up lead time of finalized meetups",
    responses=with_token_errors(
        ARRIVAL_STATS_RESPONSES, STATS_READ, "Arrival times and sign-up lead time of finalized meetups"
    ),
)
async def get_arrival_stats(
    org_id: uuid.UUID,
    scope: StatsScope = Depends(stats_scope),
    session: Session = Depends(get_session),
    _actor: OrgActor = Depends(STATS_READ),
) -> ArrivalStatsPublic:
    return ArrivalStatsPublic.model_validate(arrival_stats(session, org_id, scope.period, scope.meetup_id))


@router.get(
    "/organizations/{org_id}/stats/no-shows",
    response_model=NoShowStatsPublic,
    summary="Who signs up for finalized meetups and does not come",
    responses=with_token_errors(
        NO_SHOW_STATS_RESPONSES, STATS_READ, "Who signs up for finalized meetups and does not come"
    ),
)
async def get_no_show_stats(
    org_id: uuid.UUID,
    scope: StatsScope = Depends(stats_scope),
    session: Session = Depends(get_session),
    _actor: OrgActor = Depends(STATS_READ),
) -> NoShowStatsPublic:
    return NoShowStatsPublic.model_validate(no_show_stats(session, org_id, scope.period, scope.meetup_id))


@router.get(
    "/organizations/{org_id}/stats/demographics",
    response_model=DemographicStatsPublic,
    summary="Gender and age of the people who attend finalized meetups",
    responses=with_token_errors(
        DEMOGRAPHIC_STATS_RESPONSES, STATS_READ, "Gender and age of the people who attend finalized meetups"
    ),
)
async def get_demographic_stats(
    org_id: uuid.UUID,
    scope: StatsScope = Depends(stats_scope),
    session: Session = Depends(get_session),
    _actor: OrgActor = Depends(STATS_READ),
) -> DemographicStatsPublic:
    return DemographicStatsPublic.model_validate(demographic_stats(session, org_id, scope.period, scope.meetup_id))


@router.get(
    "/organizations/{org_id}/stats/retention",
    response_model=RetentionStatsPublic,
    summary="New and returning guests of finalized meetups",
    responses=with_token_errors(RETENTION_STATS_RESPONSES, STATS_READ, "New and returning guests of finalized meetups"),
)
async def get_retention_stats(
    org_id: uuid.UUID,
    scope: StatsScope = Depends(stats_scope),
    session: Session = Depends(get_session),
    _actor: OrgActor = Depends(STATS_READ),
) -> RetentionStatsPublic:
    return RetentionStatsPublic.model_validate(retention_stats(session, org_id, scope.period, scope.meetup_id))


@router.get(
    "/organizations/{org_id}/stats/operations",
    response_model=OperationsStatsPublic,
    summary="Door operations of finalized meetups: guest types, payments, check-ins and bans",
    responses=with_token_errors(
        OPERATIONS_STATS_RESPONSES,
        STATS_READ,
        "Door operations of finalized meetups: guest types, payments, check-ins and bans",
    ),
)
async def get_operations_stats(
    org_id: uuid.UUID,
    scope: StatsScope = Depends(stats_scope),
    session: Session = Depends(get_session),
    _actor: OrgActor = Depends(STATS_READ),
) -> OperationsStatsPublic:
    return OperationsStatsPublic.model_validate(operations_stats(session, org_id, scope.period, scope.meetup_id))


@router.get(
    "/organizations/{org_id}/stats/weather",
    response_model=WeatherStatsPublic,
    summary="Temperature against attendance, or the hourly weather of one meetup",
    responses=with_token_errors(
        WEATHER_STATS_RESPONSES, STATS_READ, "Temperature against attendance, or the hourly weather of one meetup"
    ),
)
async def get_weather_stats(
    org_id: uuid.UUID,
    scope: StatsScope = Depends(stats_scope),
    session: Session = Depends(get_session),
    _actor: OrgActor = Depends(STATS_READ),
) -> WeatherStatsPublic:
    return WeatherStatsPublic.model_validate(weather_stats(session, org_id, scope.period, scope.meetup_id))


@router.get(
    "/organizations/{org_id}/stats/segment",
    response_model=SegmentStatsPublic,
    summary="Everything about one group of people in finalized meetups, next to everyone",
    responses=with_token_errors(
        SEGMENT_STATS_RESPONSES,
        STATS_READ,
        "Everything about one group of people in finalized meetups, next to everyone",
    ),
)
async def get_segment_stats(
    org_id: uuid.UUID,
    kind: Annotated[StatsSegmentKind, Query(description="What the group shares.")],
    value: Annotated[
        str,
        Query(
            description=(
                "The shared value: a member of the enum for the kind, or a Mazmo gender code "
                "(UNKNOWN for no gender) for GENDER."
            )
        ),
    ],
    scope: StatsScope = Depends(stats_scope),
    session: Session = Depends(get_session),
    _actor: OrgActor = Depends(STATS_READ),
) -> SegmentStatsPublic:
    try:
        segment = StatsSegment(kind, value)
    except InvalidSegmentError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from None
    return SegmentStatsPublic.model_validate(segment_stats(session, org_id, scope.period, scope.meetup_id, segment))
