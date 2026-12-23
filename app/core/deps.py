"""
FastAPI dependency functions for authentication and authorization.

Global dependency chain:
  get_current_user    -> validates JWT, returns User
  get_approved_user   -> calls get_current_user + checks is_approved and not is_disabled
  get_site_admin      -> calls get_approved_user + checks role == SITE_ADMIN

Per-org dependency chain (org_id comes from the path parameter):
  get_org_access(org_id)             -> OrgAccess: the approved user's role and permissions in the org;
                                        every permission for a SITE_ADMIN, 403 for a non-member
  get_org_member(org_id)             -> the user of get_org_access (the member base, roles spec 3.1)
  require_org_permission(permission) -> the user, if get_org_access includes permission
FastAPI caches get_org_access per request: one membership query, however many
of these a route and its router use.

API token chain (integrations, never users; app.services.api_tokens.authenticate_token):
  get_token_principal                -> valid API token of an org, within its window, IP filter
                                        and general quota; returns TokenPrincipal
  get_token_principal_any_ip         -> the same for GET /api-tokens/verify: no IP filter, verify quota
  require_token_permission(perm)     -> calls get_token_principal + checks the permission

JWT routes never accept an API token: its secret is not a JWT, so
get_current_user rejects it with 401.

Usage in a route:
  @router.post("/organizations/{org_id}/meetups/")
  async def create_meetup(
      org_id: uuid.UUID,
      staff: User = Depends(require_org_permission(OrgPermission.MEETUPS_IMPORT)),
      ...
  ): ...
"""

import inspect
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache

import structlog
from fastapi import Depends, HTTPException, Request, status
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer, OAuth2PasswordBearer
from sqlmodel import Session, and_, col, select

from app.core.config import Settings, get_settings
from app.core.database import get_session
from app.core.permissions import OrgPermission
from app.core.security import decode_access_token
from app.core.token_permissions import ApiTokenPermission
from app.models.models import OrgRole, OrgRoleRow, PossibleRoles, User, UserOrganization
from app.services import org_roles
from app.services.api_tokens import (
    AuthPurpose,
    RateLimits,
    TokenAuthenticated,
    TokenIpDenied,
    TokenNotFound,
    TokenPrincipal,
    TokenRateLimited,
    authenticate_token,
    rate_limit_headers,
)

log = structlog.get_logger(__name__)

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/token")
api_token_scheme = HTTPBearer(
    auto_error=False,
    scheme_name="ApiToken",
    description="API token of the organization (vnt_...). Each route says which permission it needs.",
)


def get_current_user(
    token: str = Depends(oauth2_scheme),
    session: Session = Depends(get_session),
) -> User:
    """Decode the JWT and return the matching User. Raises 401 on any failure."""
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )

    payload = decode_access_token(token)
    if payload is None:
        raise credentials_exception

    user = session.exec(select(User).where(User.username == payload["sub"])).first()
    if user is None:
        raise credentials_exception

    return user


def get_approved_user(
    current_user: User = Depends(get_current_user),
) -> User:
    """Ensures the authenticated user has been approved and is not disabled."""
    if not current_user.is_approved:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account is pending admin approval.",
        )
    if current_user.is_disabled:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account has been disabled.",
        )
    return current_user


def _is_site_admin(user: User) -> bool:
    return user.role is not None and user.role.name == PossibleRoles.SITE_ADMIN


def get_site_admin(
    current_user: User = Depends(get_approved_user),
) -> User:
    """Ensures the authenticated user has the SITE_ADMIN global role."""
    if not _is_site_admin(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Site admin privileges required.",
        )
    return current_user


# -- Org access ------------------------------------------------------------------


@dataclass(frozen=True)
class OrgAccess:
    """What the user may do in org_id. The one answer every org route reads (roles spec 5.1)."""

    user: User
    org_id: uuid.UUID
    is_site_admin: bool
    # None for every SITE_ADMIN, member or not: that path does not query the database.
    role_id: uuid.UUID | None
    # For the 403 message; None for a SITE_ADMIN.
    role_name: str | None
    system_key: OrgRole | None
    permissions: frozenset[OrgPermission]

    def can(self, permission: OrgPermission) -> bool:
        return permission in self.permissions


def resolve_org_access(session: Session, user: User, org_id: uuid.UUID) -> OrgAccess:
    """
    The access of an approved user to org_id. SITE_ADMIN gets every permission; a non-member gets 403.

    A plain function, not a dependency, so a caller that is not on the JWT chain can use it too.
    One query: the membership joined to its role.
    """
    if _is_site_admin(user):
        return OrgAccess(
            user=user,
            org_id=org_id,
            is_site_admin=True,
            role_id=None,
            role_name=None,
            system_key=None,
            permissions=frozenset(OrgPermission),
        )

    role = session.exec(
        select(OrgRoleRow)
        .join(
            UserOrganization,
            and_(
                col(UserOrganization.role_id) == col(OrgRoleRow.id),
                col(UserOrganization.org_id) == col(OrgRoleRow.org_id),
            ),
        )
        .where(col(UserOrganization.user_id) == user.id, col(UserOrganization.org_id) == org_id)
    ).first()
    if role is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"You do not have access to this organization (org_id={org_id}). Contact a site admin to be added."
            ),
        )
    return OrgAccess(
        user=user,
        org_id=org_id,
        is_site_admin=False,
        role_id=role.id,
        role_name=role.name,
        system_key=OrgRole(role.system_key) if role.system_key is not None else None,
        permissions=org_roles.resolve_permissions(role),
    )


def get_org_access(
    org_id: uuid.UUID,
    current_user: User = Depends(get_approved_user),
    session: Session = Depends(get_session),
) -> OrgAccess:
    """Dependency: the current user's access to org_id (see resolve_org_access). Cached per request by FastAPI."""
    return resolve_org_access(session, current_user, org_id)


def get_org_member(access: OrgAccess = Depends(get_org_access)) -> User:
    """The current user, if a member of org_id (any role) or a SITE_ADMIN. 403 otherwise."""
    return access.user


class OrgPermissionCheck:
    """
    Dependency: the current user, if their access to org_id includes permission. 403 otherwise.

    A class, not a closure, so a test can read which permission a route asks for.
    Build it with require_org_permission, never directly.
    """

    def __init__(self, permission: OrgPermission) -> None:
        self.permission = permission

    def __call__(self, request: Request, access: OrgAccess = Depends(get_org_access)) -> User:
        if access.can(self.permission):
            return access.user
        route = request.scope.get("route")
        summary = route.summary if isinstance(route, APIRoute) else request.url.path
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"Cannot call '{summary}': your role '{access.role_name}' in organization {access.org_id} "
                f"lacks the '{self.permission}' permission. "
                "Ask an organization admin to grant it in the organization's roles settings."
            ),
        )


@cache
def require_org_permission(permission: OrgPermission) -> OrgPermissionCheck:
    """
    The dependency that requires permission in the path's org_id. One object per permission.

    Cached so every route that asks for the same permission shares one dependency,
    which keeps the request cache and openapi.json stable (roles spec 5.2).
    """
    return OrgPermissionCheck(permission)


def can_see_contact(access: OrgAccess) -> bool:
    """
    True if this access may see and write the phone, Instagram and Telegram of guests.

    The one place that decides it: guests:contact, which ADMIN and SITE_ADMIN always have.
    """
    return access.can(OrgPermission.GUESTS_CONTACT)


# -- API tokens --------------------------------------------------------------------


def get_now() -> datetime:
    """The time of this request, UTC. A dependency so tests can move it across a window or a not_before."""
    return datetime.now(UTC)


def client_ip(request: Request, settings: Settings) -> str | None:
    """
    The caller's IP for the IP filter of API tokens (token scopes spec 9.1).

    With client_ip_header set (production: CF-Connecting-IP), that header, or None when absent.
    Without it, the TCP peer, except with json_logs (production without the setting): behind the
    tunnel the peer is always cloudflared, so None, and a token with an IP filter fails closed.
    """
    if settings.client_ip_header:
        return request.headers.get(settings.client_ip_header)
    if settings.json_logs:
        return None
    return request.client.host if request.client else None


def warn_if_client_ip_unknown(settings: Settings) -> None:
    """At startup: in production (json_logs) without client_ip_header, every token with an IP filter fails closed."""
    if settings.json_logs and not settings.client_ip_header:
        log.warning("CLIENT_IP_HEADER is not set: every API token with an IP filter will be rejected")


def rate_limits(settings: Settings) -> RateLimits:
    return RateLimits(
        general=settings.api_token_rate_general,
        external=settings.api_token_rate_external,
        verify=settings.api_token_rate_verify,
    )


def _invalid_token() -> HTTPException:
    """A new exception per request: one shared instance would share its traceback across threads."""
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate API token",
        headers={"WWW-Authenticate": "Bearer"},
    )


IP_DENIED_DETAIL = (
    "Cannot use this API token from this IP address. Ask an organization admin to update the token's IP filter."
)


def _authenticate(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None,
    session: Session,
    settings: Settings,
    now: datetime,
    purpose: AuthPurpose,
) -> TokenPrincipal:
    """Run authenticate_token and turn its answer into the principal, or the 401, 403 or 429."""
    if credentials is None:
        raise _invalid_token()
    limits = rate_limits(settings)
    result = authenticate_token(
        session, credentials.credentials, now, client_ip(request, settings), purpose=purpose, limits=limits
    )
    match result:
        case TokenNotFound():
            raise _invalid_token()
        case TokenIpDenied():
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=IP_DENIED_DETAIL)
        case TokenRateLimited(principal=principal, rate=rate):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    f"Cannot process this request: API token '{principal.name}' used more than {rate.limit} "
                    f"units of its '{rate.bucket.value}' quota in 5 minutes. "
                    f"Retry after {rate.reset_seconds} seconds."
                ),
                headers=rate_limit_headers([rate]),
            )
        case TokenAuthenticated(principal=principal, rate=rate):
            # RequestContextMiddleware writes the Ratelimit headers from here: a Response
            # injected in a dependency loses its headers when the route returns its own.
            request.state.rate_limits = {**getattr(request.state, "rate_limits", {}), rate.bucket: rate}
            return principal


def get_token_principal(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(api_token_scheme),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
    now: datetime = Depends(get_now),
) -> TokenPrincipal:
    """
    Authenticate an integration by its API token (Authorization: Bearer vnt_...).

    401 if the header is missing, or the token is malformed, unknown, disabled,
    deleted, expired or before its not_before. 403 from an IP its filter denies.
    429 over its general quota. Records the use (last_used_at, at most once per minute).
    """
    return _authenticate(request, credentials, session, settings, now, "api")


def get_token_principal_any_ip(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(api_token_scheme),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
    now: datetime = Depends(get_now),
) -> TokenPrincipal:
    """
    get_token_principal for GET /api-tokens/verify, like Cloudflare's: no IP filter, its own
    verify quota, and last_used_at untouched. A leaked secret used from a denied IP can then
    neither use up the integration's general quota nor hide its abuse behind a fresh last use.
    """
    return _authenticate(request, credentials, session, settings, now, "verify")


class TokenPermissionCheck:
    """
    Dependency: the calling API token, if it has permission. 403 otherwise.

    check is the sync part (FastAPI runs it in a thread); the async __call__ only binds
    the token to the log context, which a sync dependency cannot do: it runs on a copy of
    the context. __signature__ makes FastAPI resolve check as __call__'s dependency, so a
    test can override check. Build it with require_token_permission, never directly.
    """

    def __init__(self, permission: ApiTokenPermission) -> None:
        self.permission = permission

        def check(request: Request, principal: TokenPrincipal = Depends(get_token_principal)) -> TokenPrincipal:
            if permission in principal.permissions:
                return principal
            route = request.scope.get("route")
            summary = route.summary if isinstance(route, APIRoute) else request.url.path
            log.warning(
                "API token without the permission of the route",
                token_id=str(principal.token_id),
                permission=permission.value,
                route=request.url.path,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"Cannot call '{summary}': this API token lacks the '{permission}' permission. "
                    "Ask an organization admin to edit the token in the organization's API tokens settings."
                ),
            )

        self.check = check
        self.__signature__ = inspect.Signature(
            [
                inspect.Parameter(
                    "principal",
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    default=Depends(check),
                    annotation=TokenPrincipal,
                )
            ]
        )

    async def __call__(self, principal: TokenPrincipal) -> TokenPrincipal:
        structlog.contextvars.bind_contextvars(
            actor_kind="token", token_id=str(principal.token_id), org_id=str(principal.org_id)
        )
        return principal


@cache
def require_token_permission(permission: ApiTokenPermission) -> TokenPermissionCheck:
    """The dependency that requires permission of the calling API token. One object per permission."""
    return TokenPermissionCheck(permission)
