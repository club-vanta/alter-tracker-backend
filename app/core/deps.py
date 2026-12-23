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

API token chain (integrations, never users; app.services.api_tokens):
  get_token_principal                -> valid API token of an org, returns TokenPrincipal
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

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache

from fastapi import Depends, HTTPException, Request, status
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer, OAuth2PasswordBearer
from sqlmodel import Session, and_, col, select

from app.core.database import get_session
from app.core.permissions import OrgPermission
from app.core.security import decode_access_token
from app.models.models import ApiTokenPermission, OrgRole, OrgRoleRow, PossibleRoles, User, UserOrganization
from app.services import org_roles
from app.services.api_tokens import TokenPrincipal, find_valid_token, touch_last_used

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/token")
api_token_scheme = HTTPBearer(auto_error=False, scheme_name="ApiToken")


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


def get_token_principal(
    credentials: HTTPAuthorizationCredentials | None = Depends(api_token_scheme),
    session: Session = Depends(get_session),
) -> TokenPrincipal:
    """
    Authenticate an integration by its API token (Authorization: Bearer vnt_...).

    401 if the header is missing, or the token is malformed, unknown,
    disabled, deleted or expired. Records the use (last_used_at, at most
    once per minute).
    """
    now = datetime.now(UTC)
    token = find_valid_token(session, credentials.credentials, now) if credentials else None
    if token is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate API token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    principal = TokenPrincipal(
        token_id=token.id, org_id=token.org_id, name=token.name, permissions=frozenset(token.permissions)
    )
    touch_last_used(session, token.id, now)
    return principal


def require_token_permission(permission: ApiTokenPermission) -> Callable[[TokenPrincipal], TokenPrincipal]:
    """Dependency factory: a valid API token that has `permission`, or 403."""

    def check(principal: TokenPrincipal = Depends(get_token_principal)) -> TokenPrincipal:
        if permission.value not in principal.permissions:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"This API token lacks the '{permission}' permission.",
            )
        return principal

    return check
