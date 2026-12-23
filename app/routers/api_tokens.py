"""
API tokens router

With the JWT of a user whose role has api_tokens:manage (org ADMIN or SITE_ADMIN):
POST   /organizations/{org_id}/api-tokens                  -> create a token; the secret is shown once
GET    /organizations/{org_id}/api-tokens                  -> list the org's tokens (never the secrets)
POST   /organizations/{org_id}/api-tokens/{token_id}/roll  -> new secret, old one valid for a grace period
PATCH  /organizations/{org_id}/api-tokens/{token_id}       -> rename, disable or enable, change expiry
DELETE /organizations/{org_id}/api-tokens/{token_id}       -> logical delete

With an API token:
GET    /api-tokens/verify                                  -> whether the calling token is valid

No API token can call the ADMIN routes: they need a user's JWT.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated

import structlog
from fastapi import APIRouter, Body, Depends, HTTPException, Response, status
from sqlmodel import Session, col, select

from app.core.database import get_session
from app.core.deps import get_token_principal, require_org_permission
from app.core.permissions import OrgPermission
from app.models.models import ApiTokenStatus, EventLog, EventType, OrgApiToken, User
from app.openapi_examples.api_tokens_examples import (
    CREATE_API_TOKEN_REQUEST_EXAMPLES,
    CREATE_API_TOKEN_RESPONSES,
    DELETE_API_TOKEN_RESPONSES,
    LIST_API_TOKENS_RESPONSES,
    ROLL_API_TOKEN_REQUEST_EXAMPLES,
    ROLL_API_TOKEN_RESPONSES,
    UPDATE_API_TOKEN_REQUEST_EXAMPLES,
    UPDATE_API_TOKEN_RESPONSES,
    VERIFY_API_TOKEN_RESPONSES,
)
from app.routers.guest_access import get_org_or_404
from app.schemas import (
    ApiToken,
    ApiTokenCreated,
    ApiTokenCreateRequest,
    ApiTokenRollRequest,
    ApiTokenUpdateRequest,
    ApiTokenVerifyResponse,
)
from app.services.api_tokens import TokenPrincipal, generate_secret, hash_secret

log = structlog.get_logger(__name__)
router = APIRouter(tags=["api-tokens"])


def _get_token_in_org_or_404(session: Session, org_id: uuid.UUID, token_id: uuid.UUID) -> OrgApiToken:
    """The org's token, not deleted. Another org's token answers the same 404 as a missing one."""
    token = session.exec(
        select(OrgApiToken)
        .where(OrgApiToken.id == token_id, OrgApiToken.org_id == org_id)
        .where(OrgApiToken.status != ApiTokenStatus.DELETED.value)
    ).first()
    if token is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"Cannot find API token {token_id} in this organization. "
                f"List the organization's tokens via GET /organizations/{org_id}/api-tokens to find the correct id."
            ),
        )
    return token


def _created(token: OrgApiToken, secret: str) -> ApiTokenCreated:
    return ApiTokenCreated(**ApiToken.model_validate(token).model_dump(), secret=secret)


def _event(event_type: EventType, token: OrgApiToken, admin: User, what: str) -> EventLog:
    return EventLog(
        event_type=event_type,
        org_id=token.org_id,
        actor_id=admin.id,
        reason=f"API token '{token.name[:100]}' (id={token.id}) {what}"[:500],
    )


@router.post(
    "/organizations/{org_id}/api-tokens",
    response_model=ApiTokenCreated,
    status_code=status.HTTP_201_CREATED,
    summary="Create an API token of the organization",
    responses=CREATE_API_TOKEN_RESPONSES,
)
async def create_api_token(
    org_id: uuid.UUID,
    payload: Annotated[ApiTokenCreateRequest, Body(openapi_examples=CREATE_API_TOKEN_REQUEST_EXAMPLES)],
    session: Session = Depends(get_session),
    admin: User = Depends(require_org_permission(OrgPermission.API_TOKENS_MANAGE)),
) -> ApiTokenCreated:
    """
    Create a token with the given permissions and optional expiry.

    The response carries the secret: the only time it is shown. Only its
    SHA-256 is stored. Writes EventLog(API_TOKEN_CREATED) in the same commit.
    """
    get_org_or_404(session, org_id)
    assert admin.id is not None
    secret = generate_secret()
    token = OrgApiToken(
        org_id=org_id,
        name=payload.name,
        permissions=[p.value for p in payload.permissions],
        expires_at=payload.expires_at,
        secret_hash=hash_secret(secret),
        created_by_id=admin.id,
    )
    session.add(token)
    session.add(_event(EventType.API_TOKEN_CREATED, token, admin, f"created with {', '.join(token.permissions)}"))
    session.commit()
    session.refresh(token)

    log.info("API token created", admin=admin.username, org_id=str(org_id), token_id=str(token.id))
    return _created(token, secret)


@router.get(
    "/organizations/{org_id}/api-tokens",
    response_model=list[ApiToken],
    summary="List the organization's API tokens",
    responses=LIST_API_TOKENS_RESPONSES,
)
async def list_api_tokens(
    org_id: uuid.UUID,
    session: Session = Depends(get_session),
    _admin: User = Depends(require_org_permission(OrgPermission.API_TOKENS_MANAGE)),
) -> list[OrgApiToken]:
    """The org's tokens that are not deleted, newest first, with their last use. Never the secrets."""
    return list(
        session.exec(
            select(OrgApiToken)
            .where(OrgApiToken.org_id == org_id)
            .where(OrgApiToken.status != ApiTokenStatus.DELETED.value)
            .order_by(col(OrgApiToken.created_at).desc())
        ).all()
    )


@router.post(
    "/organizations/{org_id}/api-tokens/{token_id:uuid}/roll",
    response_model=ApiTokenCreated,
    summary="Roll an API token's secret, with a grace period for the old one",
    responses=ROLL_API_TOKEN_RESPONSES,
)
async def roll_api_token(
    org_id: uuid.UUID,
    token_id: uuid.UUID,
    payload: Annotated[ApiTokenRollRequest, Body(openapi_examples=ROLL_API_TOKEN_REQUEST_EXAMPLES)],
    session: Session = Depends(get_session),
    admin: User = Depends(require_org_permission(OrgPermission.API_TOKENS_MANAGE)),
) -> ApiTokenCreated:
    """
    Give the token a new secret, same permissions.

    The current secret keeps working for grace_seconds (0 kills it at once).
    Only one previous secret is kept: rolling again during a grace period
    kills the oldest one at once. Writes EventLog(API_TOKEN_ROLLED).
    """
    token = _get_token_in_org_or_404(session, org_id, token_id)
    secret = generate_secret()
    if payload.grace_seconds > 0:
        token.prev_secret_hash = token.secret_hash
        token.prev_expires_at = datetime.now(UTC) + timedelta(seconds=payload.grace_seconds)
    else:
        token.prev_secret_hash = None
        token.prev_expires_at = None
    token.secret_hash = hash_secret(secret)
    session.add(token)
    session.add(
        _event(EventType.API_TOKEN_ROLLED, token, admin, f"rolled, old secret valid for {payload.grace_seconds}s")
    )
    session.commit()
    session.refresh(token)

    log.info(
        "API token rolled",
        admin=admin.username,
        org_id=str(org_id),
        token_id=str(token.id),
        grace_seconds=payload.grace_seconds,
    )
    return _created(token, secret)


@router.patch(
    "/organizations/{org_id}/api-tokens/{token_id:uuid}",
    response_model=ApiToken,
    summary="Rename, disable or enable an API token, or change its expiry",
    responses=UPDATE_API_TOKEN_RESPONSES,
)
async def update_api_token(
    org_id: uuid.UUID,
    token_id: uuid.UUID,
    payload: Annotated[ApiTokenUpdateRequest, Body(openapi_examples=UPDATE_API_TOKEN_REQUEST_EXAMPLES)],
    session: Session = Depends(get_session),
    admin: User = Depends(require_org_permission(OrgPermission.API_TOKENS_MANAGE)),
) -> OrgApiToken:
    """
    Change only the fields sent. name and status cannot be null; expires_at
    null removes the expiry. Writes EventLog(API_TOKEN_UPDATED) naming the
    fields that really changed, if any did.
    """
    token = _get_token_in_org_or_404(session, org_id, token_id)
    requested = {
        field: getattr(payload, field)
        for field in payload.model_fields_set
        if field == "expires_at" or getattr(payload, field) is not None
    }
    changed = sorted(field for field, value in requested.items() if getattr(token, field) != value)
    for field in changed:
        setattr(token, field, requested[field])
    if changed:
        session.add(token)
        session.add(_event(EventType.API_TOKEN_UPDATED, token, admin, f"updated: {', '.join(changed)}"))
        session.commit()
        session.refresh(token)

    log.info("API token updated", admin=admin.username, org_id=str(org_id), token_id=str(token.id), fields=changed)
    return token


@router.delete(
    "/organizations/{org_id}/api-tokens/{token_id:uuid}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete an API token",
    responses=DELETE_API_TOKEN_RESPONSES,
)
async def delete_api_token(
    org_id: uuid.UUID,
    token_id: uuid.UUID,
    session: Session = Depends(get_session),
    admin: User = Depends(require_org_permission(OrgPermission.API_TOKENS_MANAGE)),
) -> Response:
    """
    Stop the token for good. Logical: status = deleted and the row stays,
    so events keep naming it; it leaves the list and every route answers
    404 for it. Writes EventLog(API_TOKEN_DELETED).
    """
    token = _get_token_in_org_or_404(session, org_id, token_id)
    token.status = ApiTokenStatus.DELETED.value
    token.prev_secret_hash = None
    token.prev_expires_at = None
    session.add(token)
    session.add(_event(EventType.API_TOKEN_DELETED, token, admin, "deleted"))
    session.commit()

    log.info("API token deleted", admin=admin.username, org_id=str(org_id), token_id=str(token_id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/api-tokens/verify",
    response_model=ApiTokenVerifyResponse,
    summary="Check that the calling API token is valid",
    responses=VERIFY_API_TOKEN_RESPONSES,
)
async def verify_api_token(
    _principal: TokenPrincipal = Depends(get_token_principal),
) -> ApiTokenVerifyResponse:
    """
    Answer 200 if the Authorization: Bearer API token is valid, 401 if not.

    Says nothing else about the token or its org: the Worker uses it only to
    check its own configuration.
    """
    return ApiTokenVerifyResponse(status="active")
