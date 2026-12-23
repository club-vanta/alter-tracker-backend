"""Schemas for organizations and org membership."""

import uuid
from datetime import datetime
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.models import OrgRole


class OrgCreate(BaseModel):
    """Request body to create a new organization."""

    name: str = Field(min_length=2, max_length=128)
    slug: str = Field(min_length=2, max_length=64, pattern=r"^[a-z0-9-]+$")


class OrgPublic(BaseModel):
    """Public representation of an organization."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    slug: str
    created_at: datetime


class OrgListResponse(BaseModel):
    total: int
    organizations: list[OrgPublic]


class OrgMemberPublic(BaseModel):
    """
    A user's membership in an organization, with their role.

    role is the legacy field: ADMIN for the ADMIN system role, STAFF for any other.
    It stays for clients that predate custom roles.
    """

    model_config = ConfigDict(from_attributes=True)

    user_id: int
    org_id: uuid.UUID
    role: OrgRole
    username: str
    role_id: uuid.UUID
    role_name: str
    role_system_key: OrgRole | None


class OrgUpdate(BaseModel):
    """Request body to partially update an organization's name and/or slug."""

    name: str | None = Field(default=None, min_length=2, max_length=128)
    slug: str | None = Field(default=None, min_length=2, max_length=64, pattern=r"^[a-z0-9-]+$")


class AddOrgMemberRequest(BaseModel):
    """
    Body of POST and PATCH /organizations/{org_id}/members/{user_id}: the member's role.

    Exactly one of role_id (any role of the org) or role (legacy: a system role).
    """

    role_id: uuid.UUID | None = None
    role: OrgRole | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> Self:
        if (self.role_id is None) == (self.role is None):
            raise ValueError(
                "Cannot set the member role: send exactly one of role_id or role. "
                "List the roles with GET /organizations/{org_id}/roles to find a role_id"
            )
        return self


class OrgMemberListResponse(BaseModel):
    total: int
    members: list[OrgMemberPublic]


class GeocodeResult(BaseModel):
    """One address match from the geocoding search."""

    label: str
    latitude: float
    longitude: float
