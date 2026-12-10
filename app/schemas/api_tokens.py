"""
Schemas of org API tokens.

ApiToken never carries the secret or its hash. ApiTokenCreated adds the
secret, and is returned only by create and roll: the one time it is shown.
"""

import uuid
from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from app.models.models import ApiTokenPermission, ApiTokenStatus

MAX_GRACE_SECONDS = 30 * 24 * 60 * 60


def _future_or_none(value: datetime | None) -> datetime | None:
    if value is not None and value <= datetime.now(UTC):
        raise ValueError("expires_at must be in the future")
    return value


def _unique_permissions(value: list[ApiTokenPermission]) -> list[ApiTokenPermission]:
    if len(set(value)) != len(value):
        raise ValueError("permissions must not repeat")
    return value


TokenName = Annotated[str, StringConstraints(min_length=1, max_length=100, pattern=r"^\S(.*\S)?$")]
FutureExpiry = Annotated[datetime | None, AfterValidator(_future_or_none)]


class ApiToken(BaseModel):
    """An org API token as admins see it: never the secret."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    permissions: list[ApiTokenPermission]
    status: ApiTokenStatus
    expires_at: datetime | None
    created_at: datetime
    created_by_id: int
    last_used_at: datetime | None
    prev_expires_at: datetime | None


class ApiTokenCreated(ApiToken):
    """A token just created or rolled, with its secret. Shown once: store it now."""

    secret: str


class ApiTokenCreateRequest(BaseModel):
    """Body of POST /organizations/{org_id}/api-tokens."""

    name: TokenName
    permissions: Annotated[list[ApiTokenPermission], Field(min_length=1), AfterValidator(_unique_permissions)]
    expires_at: FutureExpiry = None


class ApiTokenRollRequest(BaseModel):
    """Body of POST .../api-tokens/{token_id}/roll: how long the old secret keeps working."""

    grace_seconds: int = Field(ge=0, le=MAX_GRACE_SECONDS)


class ApiTokenUpdateRequest(BaseModel):
    """
    Body of PATCH .../api-tokens/{token_id}: partial, by model_fields_set.

    status can only toggle between active and disabled; deleting is DELETE.
    expires_at sent as null removes the expiry.
    """

    name: TokenName | None = None
    status: Literal["active", "disabled"] | None = None
    expires_at: FutureExpiry = None


class ApiTokenVerifyResponse(BaseModel):
    """Answer of GET /api-tokens/verify: the token is valid, and nothing else."""

    status: Literal["active"]
