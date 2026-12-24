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

User or API token (token scopes spec 6):
  get_request_principal              -> RequestPrincipal from one Bearer header: a vnt_ secret
                                        goes through authenticate_token, anything else is a JWT
  get_org_access_for(org_id)         -> the user's OrgAccess, or None for a token (cached)
  require_org_access(user, token)    -> OrgActor, if a user has the user permission (None: any
                                        member) or a token of the org has the token permission;
                                        consumes the token's external quota on external routes

Only routes with require_org_access accept an API token. Every other route is JWT only:
a token's secret is not a JWT, so get_current_user rejects it with 401.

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
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from typing import Literal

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
from app.services.actors import ActorRef
from app.services.api_tokens import (
    TOKEN_PREFIX,
    AuthPurpose,
    RateBucket,
    RateLimits,
    RateState,
    TokenAuthenticated,
    TokenIpDenied,
    TokenNotFound,
    TokenPrincipal,
    TokenRateLimited,
    authenticate_token,
    consume_rate,
    rate_limit_headers,
)

log = structlog.get_logger(__name__)

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/token")
# For routes that take a user or an API token: no header is answered by get_request_principal.
oauth2_scheme_optional = OAuth2PasswordBearer(tokenUrl="/auth/token", auto_error=False)
api_token_scheme = HTTPBearer(
    auto_error=False,
    scheme_name="ApiToken",
    description="API token of the organization (vnt_...). Each route says which permission it needs.",
)


def _user_from_jwt(session: Session, token: str) -> User:
    """The User a JWT names. 401 on any failure. Shared by get_current_user and get_request_principal."""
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


def _check_approved(user: User) -> User:
    """The user, if approved and not disabled. 403 otherwise."""
    if not user.is_approved:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account is pending admin approval.",
        )
    if user.is_disabled:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account has been disabled.",
        )
    return user


def get_current_user(
    token: str = Depends(oauth2_scheme),
    session: Session = Depends(get_session),
) -> User:
    """Decode the JWT and return the matching User. Raises 401 on any failure."""
    return _user_from_jwt(session, token)


def get_approved_user(
    current_user: User = Depends(get_current_user),
) -> User:
    """Ensures the authenticated user has been approved and is not disabled."""
    return _check_approved(current_user)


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
        raise _role_lacks_permission(request, access, self.permission)


def _route_summary(request: Request) -> str:
    """The summary of the route being called (every route has one), for 403 messages."""
    route = request.scope.get("route")
    if isinstance(route, APIRoute):
        return route.summary or request.url.path
    return request.url.path


def _role_lacks_permission(request: Request, access: OrgAccess, permission: OrgPermission) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=(
            f"Cannot call '{_route_summary(request)}': your role '{access.role_name}' in organization "
            f"{access.org_id} lacks the '{permission}' permission. "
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


def _record_rate(request: Request, rate: RateState) -> dict[RateBucket, RateState]:
    """
    Keep the state of a quota this request used, and return every one it used so far.

    RequestContextMiddleware writes the Ratelimit headers from here: a Response
    injected in a dependency loses its headers when the route returns its own.
    """
    used: dict[RateBucket, RateState] = {**getattr(request.state, "rate_limits", {}), rate.bucket: rate}
    request.state.rate_limits = used
    return used


def _rate_limited(principal: TokenPrincipal, rate: RateState, used: Iterable[RateState]) -> HTTPException:
    """The 429 of a quota rate went over, with the headers of every quota the request used."""
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=(
            f"Cannot process this request: API token '{principal.name}' used more than {rate.limit} "
            f"units of its '{rate.bucket.value}' quota in 5 minutes. "
            f"Retry after {rate.reset_seconds} seconds."
        ),
        headers=rate_limit_headers(used),
    )


def _authenticate(
    request: Request,
    secret: str | None,
    session: Session,
    settings: Settings,
    now: datetime,
    purpose: AuthPurpose,
) -> TokenPrincipal:
    """Run authenticate_token and turn its answer into the principal, or the 401, 403 or 429."""
    if secret is None:
        raise _invalid_token()
    limits = rate_limits(settings)
    result = authenticate_token(session, secret, now, client_ip(request, settings), purpose=purpose, limits=limits)
    match result:
        case TokenNotFound():
            raise _invalid_token()
        case TokenIpDenied():
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=IP_DENIED_DETAIL)
        case TokenRateLimited(principal=principal, rate=rate):
            raise _rate_limited(principal, rate, [rate])
        case TokenAuthenticated(principal=principal, rate=rate):
            _record_rate(request, rate)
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
    return _authenticate(request, credentials.credentials if credentials else None, session, settings, now, "api")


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
    return _authenticate(request, credentials.credentials if credentials else None, session, settings, now, "verify")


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
            raise _token_lacks_permission(request, principal, permission)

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
        _bind_token(principal)
        return principal


@cache
def require_token_permission(permission: ApiTokenPermission) -> TokenPermissionCheck:
    """The dependency that requires permission of the calling API token. One object per permission."""
    return TokenPermissionCheck(permission)


def _token_lacks_permission(
    request: Request, principal: TokenPrincipal, permission: ApiTokenPermission
) -> HTTPException:
    log.warning(
        "API token without the permission of the route",
        token_id=str(principal.token_id),
        permission=permission.value,
        route=request.url.path,
    )
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=(
            f"Cannot call '{_route_summary(request)}': this API token lacks the '{permission}' permission. "
            "Ask an organization admin to edit the token in the organization's API tokens settings."
        ),
    )


def _bind_token(principal: TokenPrincipal) -> None:
    """Every log of the request names the token. Only from an async dependency (see TokenPermissionCheck)."""
    structlog.contextvars.bind_contextvars(
        actor_kind="token", token_id=str(principal.token_id), org_id=str(principal.org_id)
    )


# -- User or API token -------------------------------------------------------------


@dataclass(frozen=True)
class RequestPrincipal:
    """Who is calling: a user (JWT) or an API token. Exactly one is set."""

    user: User | None
    token: TokenPrincipal | None

    def __post_init__(self) -> None:
        if (self.user is None) == (self.token is None):
            raise ValueError("Cannot build a RequestPrincipal: exactly one of user and token must be set.")


def _not_authenticated() -> HTTPException:
    """What OAuth2PasswordBearer answers without a bearer header: the 401 of every JWT route."""
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated",
        headers={"WWW-Authenticate": "Bearer"},
    )


def get_request_principal(
    request: Request,
    bearer: str | None = Depends(oauth2_scheme_optional),
    # Never read: declared so the route's OpenAPI security lists the API token scheme too.
    _token_credentials: HTTPAuthorizationCredentials | None = Depends(api_token_scheme),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
    now: datetime = Depends(get_now),
) -> RequestPrincipal:
    """
    Authenticate a user or an API token from the same Authorization: Bearer header (token scopes spec 6.1).

    A vnt_ secret goes the token way (authenticate_token: window, IP filter, general quota).
    Anything else is a JWT, with the same 401 and 403 as get_approved_user.
    Sync: it queries the database, so FastAPI runs it in a thread. Cached per request.
    """
    if bearer is None:
        raise _not_authenticated()
    if bearer.startswith(TOKEN_PREFIX):
        return RequestPrincipal(user=None, token=_authenticate(request, bearer, session, settings, now, "api"))
    return RequestPrincipal(user=_check_approved(_user_from_jwt(session, bearer)), token=None)


def get_org_access_for(
    org_id: uuid.UUID,
    principal: RequestPrincipal = Depends(get_request_principal),
    session: Session = Depends(get_session),
) -> OrgAccess | None:
    """
    The user's access to org_id (resolve_org_access, 403 for a non-member), or None for an API token.

    Cached per request, so contact_scope and require_org_access share one membership query.
    """
    if principal.user is None:
        return None
    return resolve_org_access(session, principal.user, org_id)


def can_see_contact(org_id: uuid.UUID, principal: RequestPrincipal, access: OrgAccess | None) -> bool:
    """
    True if this caller may see the phone, Instagram and Telegram of guests of org_id.

    The one place that decides it, denying by default. A user: guests:contact in their access
    (ADMIN and SITE_ADMIN always have it). An API token: a token of org_id with contact:read.
    """
    if principal.token is not None:
        return principal.token.org_id == org_id and ApiTokenPermission.CONTACT_READ in principal.token.permissions
    return access is not None and access.org_id == org_id and access.can(OrgPermission.GUESTS_CONTACT)


@dataclass(frozen=True)
class OrgActor:
    """Who acts on org_id in this request, already checked against the route's rule. Exactly one of user and token."""

    org_id: uuid.UUID
    user: User | None
    token: TokenPrincipal | None
    # The user's access (None for a token): for rules that depend on more than the route's permission.
    access: OrgAccess | None

    def actor_ref(self) -> ActorRef:
        """For the actor columns of the rows and the EventLog the route writes."""
        return ActorRef(
            user_id=self.user.id if self.user is not None else None,
            token_id=self.token.token_id if self.token is not None else None,
        )

    def log_fields(self, user_key: Literal["staff", "admin"]) -> dict[str, str]:
        """For structlog: the username under the route's usual key, or the token's id and name."""
        if self.token is not None:
            return {"token_id": str(self.token.token_id), "token_name": self.token.name}
        assert self.user is not None
        return {user_key: self.user.username}


TOKEN_OTHER_ORG_DETAIL = (
    "Cannot use this API token here: it belongs to another organization. Use a token created in organization {org_id}."
)


class OrgAccessDependency:
    """
    Dependency: the OrgActor of the request, if a user meets user_permission (None: any member)
    or an API token of the org has token_permission. 401, 403 or 429 otherwise.

    check is the sync part, with all the I/O: membership, the external quota. The async
    __call__ only binds the actor to the log context, which a sync dependency cannot do.
    __signature__ makes FastAPI resolve check as __call__'s dependency, so a test can
    override check per instance. Build it with require_org_access, never directly.
    """

    def __init__(self, user_permission: OrgPermission | None, token_permission: ApiTokenPermission, external: int):
        self.user_permission = user_permission
        self.token_permission = token_permission
        self.external = external

        def check(
            request: Request,
            org_id: uuid.UUID,
            principal: RequestPrincipal = Depends(get_request_principal),
            access: OrgAccess | None = Depends(get_org_access_for),
            session: Session = Depends(get_session),
            settings: Settings = Depends(get_settings),
            now: datetime = Depends(get_now),
        ) -> OrgActor:
            token = principal.token
            if token is None:
                assert access is not None  # get_org_access_for resolves every user
                if user_permission is not None and not access.can(user_permission):
                    raise _role_lacks_permission(request, access, user_permission)
                return OrgActor(org_id=org_id, user=principal.user, token=None, access=access)

            if token.org_id != org_id:
                log.warning("API token used on another organization", token_id=str(token.token_id), org_id=str(org_id))
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN, detail=TOKEN_OTHER_ORG_DETAIL.format(org_id=org_id)
                )
            if token_permission not in token.permissions:
                raise _token_lacks_permission(request, token, token_permission)
            if external:
                rate = consume_rate(
                    session, token.token_id, RateBucket.EXTERNAL, now, settings.api_token_rate_external, external
                )
                used = _record_rate(request, rate)
                if rate.exceeded:
                    raise _rate_limited(token, rate, used.values())
            return OrgActor(org_id=org_id, user=None, token=token, access=None)

        self.check = check
        self.__signature__ = inspect.Signature(
            [
                inspect.Parameter(
                    "actor",
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    default=Depends(check),
                    annotation=OrgActor,
                )
            ]
        )

    async def __call__(self, actor: OrgActor) -> OrgActor:
        if actor.token is not None:
            _bind_token(actor.token)
        else:
            assert actor.user is not None
            structlog.contextvars.bind_contextvars(actor_kind="user", user=actor.user.username)
        return actor


def require_org_access(
    user: OrgPermission | None, token: ApiTokenPermission, *, external: int = 0
) -> OrgAccessDependency:
    """
    The dependency of a route that users and API tokens may call (token scopes spec 6.2).

    user: the permission a user needs in org_id, None for any member (SITE_ADMIN always passes).
    token: the permission an API token of org_id needs. A route only for users never uses this.
    external: the route's weight in the token's external quota (it calls Mazmo, weather or
    geocoding); 0 for none. Cached: one object per combination, so the request cache and
    openapi.json stay stable.
    The external quota is consumed before FastAPI validates the query, so a request that ends
    in 422 also uses its units (spec 10.2 counts rejected requests too).
    """
    return _org_access_dependency(user, token, external)


@cache
def _org_access_dependency(user: OrgPermission | None, token: ApiTokenPermission, external: int) -> OrgAccessDependency:
    # Positional only, so external=0 and an omitted external are the same cache key.
    return OrgAccessDependency(user, token, external)
