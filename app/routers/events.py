"""
Events router - org-scoped audit trail API.

GET /organizations/{org_id}/events/                -> all events in org (events:view_all)
GET /organizations/{org_id}/events/meetups/{id}    -> events at a meetup (org member)
GET /organizations/{org_id}/events/guests/{id}     -> events for a guest (org member; staff: bans only)
GET /organizations/{org_id}/events/staff/{id}      -> events by a member (org member; staff: own only)

API tokens call every route with events:read, and never see API_TOKEN_*, ORG_MEMBER_* nor ORG_ROLE_* events.

Every event carries the org_id of the organization it happened in, and an
org's log shows only its own events. Guest events (GUEST_CREATED,
GUEST_MAZMO_LINKED, GUEST_MAZMO_UNLINKED, GUEST_DISPLAYNAME_CHANGED)
belong to the org of the guest.

All endpoints support filtering by:
  - type: Event type(s) comma-separated (see EventType in app/models/models.py for the full list)
  - since/until: Timestamp range
  - limit/offset: Pagination
"""

import uuid
from datetime import datetime

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import selectinload
from sqlmodel import Session, col, select

from app.core.contact import contact_scope
from app.core.database import get_session
from app.core.deps import OrgActor, require_org_access
from app.core.permissions import OrgPermission
from app.core.token_permissions import ApiTokenPermission
from app.models.models import (
    EventLog,
    EventType,
    Meetup,
    User,
    UserOrganization,
)
from app.openapi_examples.api_tokens_examples import with_token_errors
from app.openapi_examples.events_examples import (
    LIST_ALL_EVENTS_RESPONSES,
    LIST_GUEST_EVENTS_RESPONSES,
    LIST_MEETUP_EVENTS_RESPONSES,
    LIST_STAFF_EVENTS_RESPONSES,
)
from app.routers.guest_access import get_guest_in_org_or_404
from app.schemas.events import (
    EventActorPublic,
    EventActorTokenPublic,
    EventGuestPublic,
    EventLogListResponse,
    EventLogPublic,
)

log = structlog.get_logger(__name__)
router = APIRouter(tags=["events"], dependencies=[Depends(contact_scope)])

EVENTS_READ_ALL = require_org_access(OrgPermission.EVENTS_VIEW_ALL, ApiTokenPermission.EVENTS_READ)
EVENTS_READ = require_org_access(None, ApiTokenPermission.EVENTS_READ)

# What events:read never shows an API token (token scopes spec 11): how tokens are set up
# (API_TOKEN_*), and member and role management (ORG_MEMBER_*, ORG_ROLE_*), which in tokens
# is behind members:read. By prefix, so a new type of those families is hidden too.
TOKEN_HIDDEN_EVENT_PREFIXES = ("API_TOKEN_", "ORG_MEMBER_", "ORG_ROLE_")
TOKEN_HIDDEN_EVENT_TYPES = frozenset(e.value for e in EventType if e.value.startswith(TOKEN_HIDDEN_EVENT_PREFIXES))

# Built from the EventType enum so this never goes stale as new event types are added.
_EVENT_TYPE_FILTER_DESCRIPTION = f"Filter by event type(s), comma-separated: {', '.join(e.value for e in EventType)}"


# -- Helpers ------------------------------------------------------------------


def _parse_event_types(type_param: str | None) -> list[str] | None:
    """
    Parse comma-separated event types into a list.

    Returns None if no filter specified (matches all types).
    Validates that each type is a known EventType.
    """
    if not type_param:
        return None

    types = [t.strip().upper() for t in type_param.split(",")]
    valid_types = {e.value for e in EventType}

    for t in types:
        if t not in valid_types:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Invalid event type '{t}' in filter. "
                    f"Valid types are: {', '.join(sorted(valid_types))}. "
                    f"You can combine multiple types with commas, e.g. ?type=CHECK_IN,UNDO_CHECK_IN"
                ),
            )

    return types


def _org_scope(org_id: uuid.UUID):
    """
    WHERE clause for "events visible in this org's audit log".

    Every event carries the org_id of the organization it happened in, so
    the scope is that column and nothing else.
    """
    return col(EventLog.org_id) == org_id


def _build_event_query(
    *,
    org_id: uuid.UUID,
    type_param: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    guest_id: uuid.UUID | None = None,
    meetup_id: str | None = None,
    actor_id: int | None = None,
    exclude_types: frozenset[str] = frozenset(),
):
    """
    Build a SQLModel select query for events in an org with the given filters.

    All filters are optional and combine with AND logic. exclude_types applies after
    the type filter: a type both asked for and excluded is not returned.
    Returns the query (not executed) for further modification.
    """
    query = select(EventLog).where(_org_scope(org_id))

    event_types = _parse_event_types(type_param)
    if event_types:
        query = query.where(EventLog.event_type.in_(event_types))  # type: ignore[union-attr]
    if exclude_types:
        query = query.where(col(EventLog.event_type).not_in(exclude_types))

    if since:
        query = query.where(EventLog.timestamp >= since)
    if until:
        query = query.where(EventLog.timestamp <= until)

    if guest_id is not None:
        query = query.where(EventLog.guest_id == guest_id)

    if meetup_id:
        try:
            meetup_uuid = uuid.UUID(meetup_id)
            query = query.where(EventLog.meetup_id == meetup_uuid)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Invalid meetup_id format: '{meetup_id}' is not a valid UUID. "
                    f"Meetup IDs look like 'a1b2c3d4-e5f6-7890-abcd-ef1234567890'."
                ),
            ) from exc

    if actor_id is not None:
        query = query.where(EventLog.actor_id == actor_id)

    return query


def _hidden_from(actor: OrgActor) -> frozenset[str]:
    """The event types this actor never sees: none for a user, TOKEN_HIDDEN_EVENT_TYPES for a token."""
    return TOKEN_HIDDEN_EVENT_TYPES if actor.token is not None else frozenset()


def _execute_paginated_query(
    session: Session,
    query,
    limit: int,
    offset: int,
) -> EventLogListResponse:
    """Execute a query with pagination and return formatted response."""
    from sqlmodel import func

    count_query = select(func.count()).select_from(query.subquery())
    total = session.exec(count_query).one()

    paginated = (
        query.options(
            selectinload(EventLog.actor),  # type: ignore[arg-type]
            selectinload(EventLog.guest),  # type: ignore[arg-type]
            selectinload(EventLog.actor_token),  # type: ignore[arg-type]
        )
        .order_by(EventLog.timestamp.desc())  # type: ignore[union-attr]
        .offset(offset)
        .limit(limit)
    )
    events = session.exec(paginated).all()

    event_list = []
    for event in events:
        event_public = EventLogPublic(
            id=event.id,  # type: ignore[arg-type]
            event_type=event.event_type,
            timestamp=event.timestamp,
            actor=EventActorPublic.model_validate(event.actor) if event.actor else None,
            actor_token=(
                EventActorTokenPublic(id=event.actor_token.id, name=event.actor_token.name)
                if event.actor_token
                else None
            ),
            guest=EventGuestPublic.model_validate(event.guest) if event.guest else None,
            meetup_id=str(event.meetup_id) if event.meetup_id else None,
            reason=event.reason,
        )
        event_list.append(event_public)

    return EventLogListResponse(
        total=total,
        limit=limit,
        offset=offset,
        events=event_list,
    )


# -- GET /organizations/{org_id}/events/ - All events (org admin) -------------


@router.get(
    "/organizations/{org_id}/events/",
    response_model=EventLogListResponse,
    summary="List all events in this organization (org admin only)",
    responses=with_token_errors(
        LIST_ALL_EVENTS_RESPONSES, EVENTS_READ_ALL, "List all events in this organization (org admin only)"
    ),
)
async def list_all_events(
    org_id: uuid.UUID,
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(EVENTS_READ_ALL),
    type: str | None = Query(
        default=None,
        description=_EVENT_TYPE_FILTER_DESCRIPTION,
    ),
    since: datetime | None = Query(default=None, description="Events after this timestamp"),
    until: datetime | None = Query(default=None, description="Events before this timestamp"),
    guest_id: uuid.UUID | None = Query(default=None, description="Filter by guest id"),
    meetup_id: str | None = Query(default=None, description="Filter by meetup UUID"),
    actor_id: int | None = Query(default=None, description="Filter by staff member ID"),
    limit: int = Query(default=50, ge=1, le=100, description="Events per page (max 100)"),
    offset: int = Query(default=0, ge=0, description="Skip N events"),
) -> EventLogListResponse:
    """
    List all events in the organization with optional filtering.

    Org admin-only endpoint for full audit trail access. Supports filtering
    by event type, timestamp range, guest, meetup, and actor.

    Returns paginated results ordered by timestamp descending (newest first).
    """
    query = _build_event_query(
        org_id=org_id,
        type_param=type,
        since=since,
        until=until,
        guest_id=guest_id,
        meetup_id=meetup_id,
        actor_id=actor_id,
        exclude_types=_hidden_from(actor),
    )

    return _execute_paginated_query(session, query, limit, offset)


# -- GET /organizations/{org_id}/events/meetups/{id} - Events at a meetup ----


@router.get(
    "/organizations/{org_id}/events/meetups/{meetup_id}",
    response_model=EventLogListResponse,
    summary="List events at a specific meetup",
    responses=with_token_errors(LIST_MEETUP_EVENTS_RESPONSES, EVENTS_READ, "List events at a specific meetup"),
)
async def list_meetup_events(
    org_id: uuid.UUID,
    meetup_id: uuid.UUID,
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(EVENTS_READ),
    type: str | None = Query(
        default=None,
        description=_EVENT_TYPE_FILTER_DESCRIPTION,
    ),
    since: datetime | None = Query(default=None, description="Events after this timestamp"),
    until: datetime | None = Query(default=None, description="Events before this timestamp"),
    limit: int = Query(default=50, ge=1, le=100, description="Events per page (max 100)"),
    offset: int = Query(default=0, ge=0, description="Skip N events"),
) -> EventLogListResponse:
    """
    List events at a specific meetup.

    All org members can view meetup events to see check-in activity,
    who checked in guests, and any undone check-ins.
    """
    meetup = session.get(Meetup, meetup_id)
    if not meetup or meetup.org_id != org_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"Meetup {meetup_id} not found in this organization. "
                f"List this org's meetups via GET /organizations/{org_id}/meetups/."
            ),
        )

    query = _build_event_query(
        org_id=org_id,
        type_param=type,
        since=since,
        until=until,
        meetup_id=str(meetup_id),
        exclude_types=_hidden_from(actor),
    )

    return _execute_paginated_query(session, query, limit, offset)


# -- GET /organizations/{org_id}/events/guests/{id} - Events for a guest -----


@router.get(
    "/organizations/{org_id}/events/guests/{guest_id}",
    response_model=EventLogListResponse,
    summary="List events for a specific guest in this organization",
    responses=with_token_errors(
        LIST_GUEST_EVENTS_RESPONSES, EVENTS_READ, "List events for a specific guest in this organization"
    ),
)
async def list_guest_events(
    org_id: uuid.UUID,
    guest_id: uuid.UUID,
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(EVENTS_READ),
    type: str | None = Query(
        default=None,
        description=_EVENT_TYPE_FILTER_DESCRIPTION,
    ),
    since: datetime | None = Query(default=None, description="Events after this timestamp"),
    until: datetime | None = Query(default=None, description="Events before this timestamp"),
    meetup_id: str | None = Query(default=None, description="Filter by meetup UUID"),
    limit: int = Query(default=50, ge=1, le=100, description="Events per page (max 100)"),
    offset: int = Query(default=0, ge=0, description="Skip N events"),
) -> EventLogListResponse:
    """
    List events for a specific guest in this organization.

    Authorization:
      - Any org member: only BAN/UNBAN events (need to know who's banned)
      - With events:view_all (org admin, SITE_ADMIN): all events for this guest in this org
      - An API token with events:read: all events, but the ones hidden from tokens
    """
    get_guest_in_org_or_404(session, org_id, guest_id)

    if actor.access is not None and not actor.access.can(OrgPermission.EVENTS_VIEW_ALL):
        if type:
            requested = _parse_event_types(type) or []
            ban_types = {EventType.BAN.value, EventType.UNBAN.value}
            allowed = [t for t in requested if t in ban_types]
            if not allowed:
                return EventLogListResponse(total=0, limit=limit, offset=offset, events=[])
            type = ",".join(allowed)
        else:
            type = f"{EventType.BAN.value},{EventType.UNBAN.value}"

    query = _build_event_query(
        org_id=org_id,
        type_param=type,
        since=since,
        until=until,
        guest_id=guest_id,
        meetup_id=meetup_id,
        exclude_types=_hidden_from(actor),
    )

    return _execute_paginated_query(session, query, limit, offset)


# -- GET /organizations/{org_id}/events/staff/{id} - Events by a staff member -


@router.get(
    "/organizations/{org_id}/events/staff/{staff_id}",
    response_model=EventLogListResponse,
    summary="List events by a specific staff member in this organization",
    responses=with_token_errors(
        LIST_STAFF_EVENTS_RESPONSES, EVENTS_READ, "List events by a specific staff member in this organization"
    ),
)
async def list_staff_events(
    org_id: uuid.UUID,
    staff_id: int,
    session: Session = Depends(get_session),
    actor: OrgActor = Depends(EVENTS_READ),
    type: str | None = Query(
        default=None,
        description=_EVENT_TYPE_FILTER_DESCRIPTION,
    ),
    since: datetime | None = Query(default=None, description="Events after this timestamp"),
    until: datetime | None = Query(default=None, description="Events before this timestamp"),
    guest_id: uuid.UUID | None = Query(default=None, description="Filter by guest id"),
    meetup_id: str | None = Query(default=None, description="Filter by meetup UUID"),
    limit: int = Query(default=50, ge=1, le=100, description="Events per page (max 100)"),
    offset: int = Query(default=0, ge=0, description="Skip N events"),
) -> EventLogListResponse:
    """
    List events performed by a specific staff member in this organization.

    Authorization:
      - Any org member: only their own events (staff_id must match current user)
      - With events:view_all (org admin, SITE_ADMIN): any staff member's events in this org
      - An API token with events:read: any member's events. A user who is not a member of
        this org is 404 like a missing one, so a token cannot probe other orgs' users.
    """
    if actor.access is None:
        target_user = session.exec(
            select(User)
            .join(UserOrganization, col(UserOrganization.user_id) == col(User.id))
            .where(col(User.id) == staff_id, col(UserOrganization.org_id) == org_id)
        ).first()
    else:
        target_user = session.get(User, staff_id)
    if not target_user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"Staff member with id={staff_id} not found. "
                f"This user may have been deleted. "
                f"List all staff via GET /staff/ (site admin only)."
            ),
        )

    access = actor.access
    if access is not None and not access.can(OrgPermission.EVENTS_VIEW_ALL) and access.user.id != staff_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"You can only view your own events. "
                f"You are user id={access.user.id}, but requested events for user id={staff_id}. "
                f"Org admins can view any staff member's events."
            ),
        )

    query = _build_event_query(
        org_id=org_id,
        type_param=type,
        since=since,
        until=until,
        guest_id=guest_id,
        meetup_id=meetup_id,
        actor_id=staff_id,
        exclude_types=_hidden_from(actor),
    )

    return _execute_paginated_query(session, query, limit, offset)
