"""
Web push router (any approved user; only org admins can subscribe)

GET    /push/config         -> is push on, the public key, and may this user turn it on
PUT    /push/subscriptions  -> save this browser's subscription (upsert by endpoint)
DELETE /push/subscriptions  -> remove it (204 always: it only deletes the user's own row)

The pushes themselves are sent by the dispatcher in the API lifespan
(app/jobs/push_dispatcher.py). Endpoints are capability URLs: only their host is logged.
"""

from datetime import UTC, datetime
from typing import Annotated

import structlog
from fastapi import APIRouter, Body, Depends, HTTPException, Response, status
from sqlmodel import Session

from app.core.database import get_session
from app.core.deps import get_approved_user
from app.models.models import User
from app.openapi_examples.push_examples import (
    DELETE_SUBSCRIPTION_REQUEST_EXAMPLES,
    DELETE_SUBSCRIPTION_RESPONSES,
    GET_PUSH_CONFIG_RESPONSES,
    PUT_SUBSCRIPTION_REQUEST_EXAMPLES,
    PUT_SUBSCRIPTION_RESPONSES,
)
from app.schemas import PushConfigPublic, PushSubscriptionDelete, PushSubscriptionUpsert
from app.services.org_admins import user_admin_org_ids
from app.services.push import (
    VapidConfig,
    delete_subscription,
    endpoint_host,
    get_vapid_config,
    is_supported_push_endpoint,
    save_subscription,
)

log = structlog.get_logger(__name__)
router = APIRouter(prefix="/push", tags=["push"])


@router.get(
    "/config",
    response_model=PushConfigPublic,
    summary="Web push configuration for the current user",
    responses=GET_PUSH_CONFIG_RESPONSES,
)
async def get_push_config(
    user: User = Depends(get_approved_user),
    session: Session = Depends(get_session),
    config: VapidConfig | None = Depends(get_vapid_config),
) -> PushConfigPublic:
    """enabled: the backend has VAPID keys. eligible: the user is an ADMIN member of some org."""
    assert user.id is not None
    return PushConfigPublic(
        enabled=config is not None,
        public_key=config.public_key if config else None,
        eligible=bool(user_admin_org_ids(session, user.id)),
    )


@router.put(
    "/subscriptions",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Save this browser's push subscription",
    responses=PUT_SUBSCRIPTION_RESPONSES,
)
async def put_subscription(
    payload: Annotated[PushSubscriptionUpsert, Body(openapi_examples=PUT_SUBSCRIPTION_REQUEST_EXAMPLES)],
    user: User = Depends(get_approved_user),
    session: Session = Depends(get_session),
    config: VapidConfig | None = Depends(get_vapid_config),
) -> Response:
    """
    Errors, in this order: 409 push_disabled, 403 push_not_eligible, 422 unsupported_push_service,
    409 push_endpoint_taken (the endpoint belongs to another user: the browser has to unsubscribe and subscribe again).
    """
    assert user.id is not None
    if config is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="push_disabled")
    if not user_admin_org_ids(session, user.id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="push_not_eligible")
    if not is_supported_push_endpoint(payload.endpoint):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="unsupported_push_service")

    if not save_subscription(session, user.id, payload, datetime.now(UTC)):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="push_endpoint_taken")
    session.commit()
    log.info("Push subscription saved", user_id=user.id, endpoint_host=endpoint_host(payload.endpoint))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete(
    "/subscriptions",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Remove this browser's push subscription",
    responses=DELETE_SUBSCRIPTION_RESPONSES,
)
async def delete_subscription_route(
    payload: Annotated[PushSubscriptionDelete, Body(openapi_examples=DELETE_SUBSCRIPTION_REQUEST_EXAMPLES)],
    user: User = Depends(get_approved_user),
    session: Session = Depends(get_session),
) -> Response:
    """Deletes the row only if it is the user's; otherwise it does nothing and answers the same."""
    assert user.id is not None
    removed = delete_subscription(session, user.id, payload.endpoint)
    session.commit()
    if removed:
        log.info("Push subscription deleted", user_id=user.id, endpoint_host=endpoint_host(payload.endpoint))
    return Response(status_code=status.HTTP_204_NO_CONTENT)
