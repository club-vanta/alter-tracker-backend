"""
API tokens router

With the JWT of a user whose role has api_tokens:manage (org ADMIN or SITE_ADMIN):
POST   /organizations/{org_id}/api-tokens                  -> create a token; the secret is shown once
GET    /organizations/{org_id}/api-tokens                  -> list the org's tokens (never the secrets)
GET    /organizations/{org_id}/api-tokens/catalog          -> the permission catalog, templates and limits
POST   /organizations/{org_id}/api-tokens/{token_id}/roll  -> new secret, old one valid for a grace period
PATCH  /organizations/{org_id}/api-tokens/{token_id}       -> rename, disable or enable, change permissions,
                                                              window or IP filter
DELETE /organizations/{org_id}/api-tokens/{token_id}       -> logical delete

With an API token:
GET    /api-tokens/verify                                  -> whether the calling token is valid

No API token can call the ADMIN routes: they need a user's JWT.
The rules of a token live in app.services.api_token_admin; this router maps their errors.
"""

import uuid
from datetime import datetime
from typing import Annotated

import structlog
from fastapi import APIRouter, Body, Depends, HTTPException, Response, status
from sqlmodel import Session, col, select

from app.core.database import get_session
from app.core.deps import OrgAccess, get_now, get_org_access, get_token_principal_any_ip, require_org_permission
from app.core.permissions import OrgPermission
from app.core.token_permissions import (
    CONTACT_MAX_DAYS,
    MAX_IP_ENTRIES,
    TOKEN_PERMISSIONS,
    TOKEN_TEMPLATES,
    implied_read,
    in_catalog_order,
)
from app.models.models import ApiTokenStatus, EventType, OrgApiToken, User
from app.openapi_examples.api_tokens_examples import (
    CREATE_API_TOKEN_REQUEST_EXAMPLES,
    CREATE_API_TOKEN_RESPONSES,
    DELETE_API_TOKEN_RESPONSES,
    GET_API_TOKEN_CATALOG_RESPONSES,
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
    ApiTokenCatalog,
    ApiTokenCreated,
    ApiTokenCreateRequest,
    ApiTokenLimits,
    ApiTokenPermissionInfo,
    ApiTokenRollRequest,
    ApiTokenTemplate,
    ApiTokenUpdateRequest,
    ApiTokenVerifyResponse,
)
from app.services.api_token_admin import (
    CreatorCapError,
    InvalidTokenError,
    TokenChanges,
    TokenLimitError,
    TokenSettings,
    create_token,
    roll_token,
    token_event,
    update_token,
)
from app.services.api_tokens import TokenPrincipal

log = structlog.get_logger(__name__)
router = APIRouter(tags=["api-tokens"])

_MANAGE = require_org_permission(OrgPermission.API_TOKENS_MANAGE)


def _get_token_in_org_or_404(session: Session, org_id: uuid.UUID, token_id: uuid.UUID) -> OrgApiToken:
    """
    The org's token, not deleted, locked until the commit. Another org's token answers the same 404 as a missing one.

    Locked so two concurrent changes cannot each pass the rules on the same stale row.
    """
    token = session.exec(
        select(OrgApiToken)
        .where(OrgApiToken.id == token_id, OrgApiToken.org_id == org_id)
        .where(OrgApiToken.status != ApiTokenStatus.DELETED.value)
        .with_for_update()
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
    return ApiTokenCreated(**ApiToken.model_validate(token).model_dump(by_alias=True), secret=secret)


def _rule_error(exc: InvalidTokenError | CreatorCapError | TokenLimitError) -> HTTPException:
    if isinstance(exc, InvalidTokenError):
        code = status.HTTP_422_UNPROCESSABLE_ENTITY
    elif isinstance(exc, CreatorCapError):
        code = status.HTTP_403_FORBIDDEN
    else:
        code = status.HTTP_409_CONFLICT
    return HTTPException(status_code=code, detail=str(exc))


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
    admin: User = Depends(_MANAGE),
    access: OrgAccess = Depends(get_org_access),
    now: datetime = Depends(get_now),
) -> ApiTokenCreated:
    """
    Create a token with the given permissions, optional validity window and optional IP filter.

    The response carries the secret: the only time it is shown. Only its SHA-256 is stored.
    422 if the permissions or restrictions break a rule, 403 if the caller cannot grant a
    permission, 409 past the token limit of the org. Writes EventLog(API_TOKEN_CREATED) in
    the same commit.
    """
    get_org_or_404(session, org_id)
    assert admin.id is not None
    ip_filter = payload.ip_filter
    settings = TokenSettings(
        permissions=list(payload.permissions),
        not_before=payload.not_before,
        expires_at=payload.expires_at,
        ip_in=list(ip_filter.in_) if ip_filter else [],
        ip_not_in=list(ip_filter.not_in) if ip_filter else [],
    )
    try:
        token, secret = create_token(
            session,
            org_id=org_id,
            name=payload.name,
            settings=settings,
            editor=access.permissions,
            actor_id=admin.id,
            now=now,
        )
    except (InvalidTokenError, CreatorCapError, TokenLimitError) as exc:
        raise _rule_error(exc) from None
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
    _admin: User = Depends(_MANAGE),
) -> list[ApiToken]:
    """The org's tokens that are not deleted, newest first, with their last use. Never the secrets."""
    tokens = session.exec(
        select(OrgApiToken)
        .where(OrgApiToken.org_id == org_id)
        .where(OrgApiToken.status != ApiTokenStatus.DELETED.value)
        .order_by(col(OrgApiToken.created_at).desc())
    ).all()
    return [ApiToken.model_validate(token) for token in tokens]


@router.get(
    "/organizations/{org_id}/api-tokens/catalog",
    response_model=ApiTokenCatalog,
    summary="List the API token permission catalog, templates and limits",
    responses=GET_API_TOKEN_CATALOG_RESPONSES,
)
async def get_api_token_catalog(
    org_id: uuid.UUID,
    session: Session = Depends(get_session),
    _admin: User = Depends(_MANAGE),
    access: OrgAccess = Depends(get_org_access),
) -> ApiTokenCatalog:
    """
    What the create and edit forms offer: every permission in catalog order with what it implies
    and requires, the templates and the limits. grantable is false for a permission the caller
    cannot give (the creator cap); today ADMIN and SITE_ADMIN can give every one.
    """
    get_org_or_404(session, org_id)
    permissions: list[ApiTokenPermissionInfo] = []
    for permission, spec in TOKEN_PERMISSIONS.items():
        read = implied_read(permission)
        permissions.append(
            ApiTokenPermissionInfo(
                key=permission,
                resource=spec.resource,
                level=spec.level,
                implies=[read] if read is not None else [],
                requires=in_catalog_order(spec.requires),
                grantable=spec.creator_needs <= access.permissions,
            )
        )
    return ApiTokenCatalog(
        permissions=permissions,
        templates=[ApiTokenTemplate(key=key, permissions=list(keys)) for key, keys in TOKEN_TEMPLATES.items()],
        limits=ApiTokenLimits(max_ip_entries=MAX_IP_ENTRIES, contact_max_days=CONTACT_MAX_DAYS),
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
    admin: User = Depends(_MANAGE),
    access: OrgAccess = Depends(get_org_access),
    now: datetime = Depends(get_now),
) -> ApiTokenCreated:
    """
    Give the token a new secret, same permissions and restrictions.

    The current secret keeps working for grace_seconds (0 kills it at once).
    Only one previous secret is kept: rolling again during a grace period
    kills the oldest one at once. Writes EventLog(API_TOKEN_ROLLED).
    """
    token = _get_token_in_org_or_404(session, org_id, token_id)
    assert admin.id is not None
    try:
        secret = roll_token(
            session, token, grace_seconds=payload.grace_seconds, editor=access.permissions, actor_id=admin.id, now=now
        )
    except CreatorCapError as exc:
        raise _rule_error(exc) from None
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
    summary="Change an API token: name, status, permissions, validity window or IP filter",
    responses=UPDATE_API_TOKEN_RESPONSES,
)
async def update_api_token(
    org_id: uuid.UUID,
    token_id: uuid.UUID,
    payload: Annotated[ApiTokenUpdateRequest, Body(openapi_examples=UPDATE_API_TOKEN_REQUEST_EXAMPLES)],
    session: Session = Depends(get_session),
    admin: User = Depends(_MANAGE),
    access: OrgAccess = Depends(get_org_access),
    now: datetime = Depends(get_now),
) -> ApiToken:
    """
    Change only the fields sent. permissions is the whole new list; ip_filter replaces both
    lists; expires_at and not_before null remove them. The rules are checked on the token as
    it would be stored. Writes EventLog(API_TOKEN_UPDATED) naming what really changed, if anything did.
    """
    token = _get_token_in_org_or_404(session, org_id, token_id)
    assert admin.id is not None
    ip_filter = payload.ip_filter
    changes = TokenChanges(
        sent=frozenset(payload.model_fields_set),
        name=payload.name,
        status=payload.status,
        permissions=list(payload.permissions) if payload.permissions is not None else None,
        not_before=payload.not_before,
        expires_at=payload.expires_at,
        ip_in=list(ip_filter.in_) if ip_filter else None,
        ip_not_in=list(ip_filter.not_in) if ip_filter else None,
    )
    try:
        changed = update_token(session, token, changes, editor=access.permissions, actor_id=admin.id, now=now)
    except (InvalidTokenError, CreatorCapError) as exc:
        raise _rule_error(exc) from None
    session.commit()
    session.refresh(token)

    log.info("API token updated", admin=admin.username, org_id=str(org_id), token_id=str(token.id), changes=changed)
    return ApiToken.model_validate(token)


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
    admin: User = Depends(_MANAGE),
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
    session.add(token_event(EventType.API_TOKEN_DELETED, token, admin.id, "deleted"))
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
    _principal: TokenPrincipal = Depends(get_token_principal_any_ip),
) -> ApiTokenVerifyResponse:
    """
    Answer 200 if the Authorization: Bearer API token is valid and inside its validity
    window, 401 if not, 429 over its own verify quota. Like Cloudflare's, it ignores the
    token's IP filter, and it does not record a use (last_used_at).

    Says nothing else about the token or its org: the Worker uses it only to
    check its own configuration.
    """
    return ApiTokenVerifyResponse(status="active")
