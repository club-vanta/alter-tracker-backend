"""
Schemas of the roles of an organization (roles spec 6.1 and 6.2).

Permissions are typed OrgPermission everywhere: an unknown key in a request is
a validation error (422), and the enum is in openapi.json for Velvet. Responses
are always built from resolve_permissions, never from the stored array, so a
key left by a code rollback never fails a response.
"""

import uuid
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints

from app.core.permissions import OrgPermission, OrgPermissionGroup
from app.models.models import OrgRole

RoleName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]


class OrgPermissionInfo(BaseModel):
    """One permission of the catalog, for the roles settings. Velvet holds its name and description."""

    key: OrgPermission
    group: OrgPermissionGroup
    reserved_for_admin: bool
    requires: list[OrgPermission]


class OrgRolePublic(BaseModel):
    """A role of the organization. ADMIN lists the whole catalog, computed."""

    id: uuid.UUID
    name: str
    system_key: OrgRole | None
    permissions: list[OrgPermission]
    member_count: int
    editable: bool
    deletable: bool


class OrgRoleListResponse(BaseModel):
    """The catalog and the roles of the org: ADMIN, STAFF, then custom roles by name."""

    permissions: list[OrgPermissionInfo]
    roles: list[OrgRolePublic]


class OrgRoleCreateRequest(BaseModel):
    """Body of POST /organizations/{org_id}/roles. A new role may start with no permissions."""

    name: RoleName
    permissions: list[OrgPermission] = Field(default_factory=list)


class OrgRoleUpdateRequest(BaseModel):
    """
    Body of PATCH /organizations/{org_id}/roles/{role_id}. Fields left out do not change.

    permissions is the whole list the role keeps, not a diff.
    """

    name: RoleName | None = None
    permissions: list[OrgPermission] | None = None
