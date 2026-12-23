"""
Org roles router

With the JWT of a user whose role has roles:manage (org ADMIN or SITE_ADMIN):
GET    /organizations/{org_id}/roles            -> the permission catalog and the org's roles
POST   /organizations/{org_id}/roles            -> create a custom role
PATCH  /organizations/{org_id}/roles/{role_id}  -> rename a role or replace its permissions
DELETE /organizations/{org_id}/roles/{role_id}  -> delete a custom role nobody has

The rules live in app.services.org_role_admin. Writes take the org lock and commit once.
"""

import uuid
from typing import Annotated

import structlog
from fastapi import APIRouter, Body, Depends, HTTPException, status
from sqlmodel import Session, col, select

from app.core.contact import contact_scope_user
from app.core.database import get_session
from app.core.deps import OrgAccess, get_org_access, require_org_permission
from app.core.permissions import PERMISSIONS, OrgPermission, in_catalog_order
from app.models.models import OrgRole, OrgRoleRow, User
from app.openapi_examples.org_roles_examples import (
    CREATE_ROLE_REQUEST_EXAMPLES,
    CREATE_ROLE_RESPONSES,
    DELETE_ROLE_RESPONSES,
    LIST_ROLES_RESPONSES,
    UPDATE_ROLE_REQUEST_EXAMPLES,
    UPDATE_ROLE_RESPONSES,
)
from app.routers.guest_access import get_org_or_404
from app.schemas import (
    OrgPermissionInfo,
    OrgRoleCreateRequest,
    OrgRoleListResponse,
    OrgRolePublic,
    OrgRoleUpdateRequest,
)
from app.services.org_lock import lock_org
from app.services.org_role_admin import (
    InvalidRolePermissionsError,
    PermissionEscalationError,
    RoleConflictError,
    create_role,
    delete_role,
    list_roles,
    member_count,
    update_role,
)
from app.services.org_roles import resolve_permissions

log = structlog.get_logger(__name__)
# contact_scope_user as on every members route: the access is cached, so it costs no query.
router = APIRouter(
    prefix="/organizations/{org_id}/roles", tags=["org-roles"], dependencies=[Depends(contact_scope_user)]
)


def _role_out(role: OrgRoleRow, members: int) -> OrgRolePublic:
    return OrgRolePublic(
        id=role.id,
        name=role.name,
        system_key=OrgRole(role.system_key) if role.system_key is not None else None,
        permissions=in_catalog_order(resolve_permissions(role)),
        member_count=members,
        editable=role.system_key != OrgRole.ADMIN,
        deletable=role.system_key is None,
    )


def _get_role_in_org_or_404(session: Session, org_id: uuid.UUID, role_id: uuid.UUID) -> OrgRoleRow:
    """The org's role. A role of another org answers the same 404 as a missing one."""
    # populate_existing: get_org_access may have loaded this row (the editor's own role) before lock_org.
    role = session.exec(
        select(OrgRoleRow)
        .where(col(OrgRoleRow.id) == role_id, col(OrgRoleRow.org_id) == org_id)
        .execution_options(populate_existing=True)
    ).first()
    if role is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"Cannot find role {role_id} in organization {org_id}. "
                f"List the organization's roles with GET /organizations/{org_id}/roles to find the correct id."
            ),
        )
    return role


def _rule_error(exc: Exception) -> HTTPException:
    """The HTTP answer to a rule of org_role_admin; the message is already actionable."""
    if isinstance(exc, InvalidRolePermissionsError):
        code = status.HTTP_422_UNPROCESSABLE_ENTITY
    elif isinstance(exc, PermissionEscalationError):
        code = status.HTTP_403_FORBIDDEN
    else:
        code = status.HTTP_409_CONFLICT
    return HTTPException(status_code=code, detail=str(exc))


@router.get(
    "",
    response_model=OrgRoleListResponse,
    summary="List the permission catalog and the organization's roles",
    responses=LIST_ROLES_RESPONSES,
)
async def list_org_roles(
    org_id: uuid.UUID,
    session: Session = Depends(get_session),
    _admin: User = Depends(require_org_permission(OrgPermission.ROLES_MANAGE)),
) -> OrgRoleListResponse:
    """
    The catalog (for the roles settings) and the roles: ADMIN, STAFF, then custom roles by name.

    Permissions are the resolved ones: ADMIN lists the whole catalog, and a key the
    catalog no longer has is left out.
    """
    get_org_or_404(session, org_id)
    return OrgRoleListResponse(
        permissions=[
            OrgPermissionInfo(
                key=permission,
                group=spec.group,
                reserved_for_admin=spec.reserved_for_admin,
                requires=in_catalog_order(spec.requires),
            )
            for permission, spec in PERMISSIONS.items()
        ],
        roles=[_role_out(role, members) for role, members in list_roles(session, org_id)],
    )


@router.post(
    "",
    response_model=OrgRolePublic,
    status_code=status.HTTP_201_CREATED,
    summary="Create a custom role of the organization",
    responses=CREATE_ROLE_RESPONSES,
)
async def create_org_role(
    org_id: uuid.UUID,
    payload: Annotated[OrgRoleCreateRequest, Body(openapi_examples=CREATE_ROLE_REQUEST_EXAMPLES)],
    session: Session = Depends(get_session),
    admin: User = Depends(require_org_permission(OrgPermission.ROLES_MANAGE)),
    access: OrgAccess = Depends(get_org_access),
) -> OrgRolePublic:
    """
    Create a custom role. Writes EventLog(ORG_ROLE_CREATED) in the same commit.

    409 for a name already used in the org (case ignored) or past 20 custom roles;
    422 for a permission reserved for ADMIN or without the permissions it requires.
    """
    lock_org(session, org_id)
    get_org_or_404(session, org_id)
    try:
        role = create_role(
            session,
            org_id,
            name=payload.name,
            permissions=payload.permissions,
            editor=access.permissions,
            actor_id=admin.id,
        )
    except (RoleConflictError, InvalidRolePermissionsError, PermissionEscalationError) as exc:
        raise _rule_error(exc) from None
    session.commit()
    session.refresh(role)

    log.info("Org role created", org_id=str(org_id), role_id=str(role.id), admin=admin.username)
    return _role_out(role, 0)


@router.patch(
    "/{role_id:uuid}",
    response_model=OrgRolePublic,
    summary="Rename a role or replace its permissions",
    responses=UPDATE_ROLE_RESPONSES,
)
async def update_org_role(
    org_id: uuid.UUID,
    role_id: uuid.UUID,
    payload: Annotated[OrgRoleUpdateRequest, Body(openapi_examples=UPDATE_ROLE_REQUEST_EXAMPLES)],
    session: Session = Depends(get_session),
    admin: User = Depends(require_org_permission(OrgPermission.ROLES_MANAGE)),
    access: OrgAccess = Depends(get_org_access),
) -> OrgRolePublic:
    """
    Rename a custom role and/or replace the permissions of a custom role or STAFF.

    permissions is the whole list the role keeps. Writes EventLog(ORG_ROLE_UPDATED)
    in the same commit, and nothing when nothing changes. 409 for the ADMIN role,
    a new name for STAFF, or a name already used; 422 as POST.
    """
    lock_org(session, org_id)
    role = _get_role_in_org_or_404(session, org_id, role_id)
    try:
        changed = update_role(
            session,
            role,
            name=payload.name,
            permissions=payload.permissions,
            editor=access.permissions,
            actor_id=admin.id,
        )
    except (RoleConflictError, InvalidRolePermissionsError, PermissionEscalationError) as exc:
        raise _rule_error(exc) from None
    if changed:
        session.commit()
        session.refresh(role)
        log.info("Org role updated", org_id=str(org_id), role_id=str(role_id), admin=admin.username)
    return _role_out(role, member_count(session, role))


@router.delete(
    "/{role_id:uuid}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a custom role nobody has",
    responses=DELETE_ROLE_RESPONSES,
)
async def delete_org_role(
    org_id: uuid.UUID,
    role_id: uuid.UUID,
    session: Session = Depends(get_session),
    admin: User = Depends(require_org_permission(OrgPermission.ROLES_MANAGE)),
) -> None:
    """
    Delete a custom role. Writes EventLog(ORG_ROLE_DELETED) in the same commit.

    409 for a system role, or a role members still have (give them another role first).
    """
    lock_org(session, org_id)
    role = _get_role_in_org_or_404(session, org_id, role_id)
    try:
        delete_role(session, role, actor_id=admin.id)
    except RoleConflictError as exc:
        raise _rule_error(exc) from None
    session.commit()

    log.info("Org role deleted", org_id=str(org_id), role_id=str(role_id), admin=admin.username)
