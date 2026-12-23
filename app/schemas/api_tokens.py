"""
Schemas of org API tokens.

ApiToken never carries the secret or its hash. ApiTokenCreated adds the
secret, and is returned only by create and roll: the one time it is shown.

The rules that cross fields (requires, contact expiry, not_before before
expires_at) are checked by app.services.api_token_admin on the resulting
token, not here: a PATCH is partial.
"""

import ipaddress
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema

from app.core.token_permissions import (
    MAX_IP_ENTRIES,
    ApiTokenPermission,
    TokenLevel,
    TokenResource,
    shown_permissions,
)
from app.models.models import ApiTokenStatus, OrgApiToken

MAX_GRACE_SECONDS = 30 * 24 * 60 * 60
_IPV4_MAPPED = ipaddress.IPv6Network("::ffff:0:0/96")


def _future_or_none(value: datetime | None) -> datetime | None:
    if value is not None and value <= datetime.now(UTC):
        raise ValueError("expires_at must be in the future")
    return value


def _unique_permissions(value: list[ApiTokenPermission]) -> list[ApiTokenPermission]:
    if len(set(value)) != len(value):
        raise ValueError("permissions must not repeat")
    return value


def _not_null[T](value: T | None) -> T:
    """An explicit null in a PATCH: the column cannot be empty (the default None is never validated)."""
    if value is None:
        raise ValueError("cannot be null; leave the field out to keep its value")
    return value


def _normalize_cidr(value: str) -> str:
    """A range as stored: strict CIDR (no host bits), never IPv4-mapped IPv6. A bare IP is its /32 or /128."""
    try:
        network = ipaddress.ip_network(value, strict=True)
    except ValueError:
        try:
            corrected = ipaddress.ip_network(value, strict=False)
        except ValueError:
            raise ValueError(f"'{value}' is not an IP range in CIDR notation, like 203.0.113.7/32") from None
        raise ValueError(f"'{value}' has host bits set: use {corrected}") from None
    if isinstance(network, ipaddress.IPv6Network) and network.network_address.scope_id is not None:
        raise ValueError(f"'{value}' has a zone index (%...): write the range without it")
    if isinstance(network, ipaddress.IPv6Network) and network.subnet_of(_IPV4_MAPPED):
        ipv4 = ipaddress.IPv4Network((int(network.network_address) & 0xFFFFFFFF, network.prefixlen - 96))
        raise ValueError(f"'{value}' is an IPv4-mapped range: use {ipv4}")
    return str(network)


def _normalize_ranges(values: list[str]) -> list[str]:
    ranges = [_normalize_cidr(value) for value in values]
    if len(set(ranges)) != len(ranges):
        raise ValueError("IP ranges must not repeat")
    return ranges


TokenName = Annotated[str, StringConstraints(min_length=1, max_length=100, pattern=r"^\S(.*\S)?$")]
# AwareDatetime: a date without a zone is 422, not a TypeError against datetime.now(UTC).
FutureExpiry = Annotated[AwareDatetime | None, AfterValidator(_future_or_none)]
IpRanges = Annotated[
    list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=49)]],
    Field(max_length=MAX_IP_ENTRIES),
    AfterValidator(_normalize_ranges),
]
TokenPermissions = Annotated[list[ApiTokenPermission], Field(min_length=1), AfterValidator(_unique_permissions)]


class ApiTokenIpFilter(BaseModel):
    """
    The IP filter of a token, like Cloudflare's: in empty allows any IP; not_in always wins.

    `in` is a Python keyword, so the field is in_ with the alias "in" on both sides.
    """

    model_config = ConfigDict(validate_by_name=True, validate_by_alias=True, serialize_by_alias=True)

    in_: list[str] = Field(alias="in")
    not_in: list[str]


class ApiTokenIpFilterRequest(BaseModel):
    """An IP filter as sent: CIDR ranges (a single IP as /32 or /128), at most MAX_IP_ENTRIES per list."""

    model_config = ConfigDict(validate_by_name=True, validate_by_alias=True, serialize_by_alias=True)

    in_: IpRanges = Field(alias="in")
    not_in: IpRanges


class ApiToken(BaseModel):
    """An org API token as admins see it: never the secret."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    # The chosen keys (stored and effective), without the reads their edits include.
    permissions: list[ApiTokenPermission]
    status: ApiTokenStatus
    not_before: datetime | None
    expires_at: datetime | None
    ip_filter: ApiTokenIpFilter
    created_at: datetime
    created_by_id: int
    last_used_at: datetime | None
    prev_expires_at: datetime | None

    @model_validator(mode="before")
    @classmethod
    def _from_row(cls, data: Any) -> Any:
        """A row has ip_in and ip_not_in, and may hold keys an older or newer code wrote."""
        if not isinstance(data, OrgApiToken):
            return data
        return {
            "id": data.id,
            "name": data.name,
            "permissions": shown_permissions(data.permissions),
            "status": data.status,
            "not_before": data.not_before,
            "expires_at": data.expires_at,
            "ip_filter": {"in": list(data.ip_in), "not_in": list(data.ip_not_in)},
            "created_at": data.created_at,
            "created_by_id": data.created_by_id,
            "last_used_at": data.last_used_at,
            "prev_expires_at": data.prev_expires_at,
        }


class ApiTokenCreated(ApiToken):
    """A token just created or rolled, with its secret. Shown once: store it now."""

    secret: str


class ApiTokenCreateRequest(BaseModel):
    """Body of POST /organizations/{org_id}/api-tokens."""

    name: TokenName
    permissions: TokenPermissions
    not_before: AwareDatetime | None = None
    expires_at: FutureExpiry = None
    # Without it, no filter.
    ip_filter: ApiTokenIpFilterRequest | None = None


class ApiTokenRollRequest(BaseModel):
    """Body of POST .../api-tokens/{token_id}/roll: how long the old secret keeps working."""

    grace_seconds: int = Field(ge=0, le=MAX_GRACE_SECONDS)


class ApiTokenUpdateRequest(BaseModel):
    """
    Body of PATCH .../api-tokens/{token_id}: partial, by model_fields_set.

    status can only toggle between active and disabled; deleting is DELETE.
    expires_at and not_before sent as null remove them. name, status,
    permissions and ip_filter cannot be null (422): to remove the IP filter,
    send {"in": [], "not_in": []}. permissions is the whole new list.
    """

    name: Annotated[TokenName | SkipJsonSchema[None], AfterValidator(_not_null)] = None
    status: Annotated[Literal["active", "disabled"] | SkipJsonSchema[None], AfterValidator(_not_null)] = None
    permissions: Annotated[TokenPermissions | SkipJsonSchema[None], AfterValidator(_not_null)] = None
    not_before: AwareDatetime | None = None
    expires_at: FutureExpiry = None
    ip_filter: Annotated[ApiTokenIpFilterRequest | SkipJsonSchema[None], AfterValidator(_not_null)] = None


class ApiTokenVerifyResponse(BaseModel):
    """Answer of GET /api-tokens/verify: the token is valid, and nothing else."""

    status: Literal["active"]


# -- Catalog (GET .../api-tokens/catalog) -------------------------------------------


class ApiTokenPermissionInfo(BaseModel):
    """One key of the catalog, with its rules. grantable: the caller may give it (the creator cap)."""

    key: ApiTokenPermission
    resource: TokenResource
    level: TokenLevel
    implies: list[ApiTokenPermission]
    requires: list[ApiTokenPermission]
    grantable: bool


class ApiTokenTemplate(BaseModel):
    """A starting point for the create form. Velvet holds its name and description."""

    key: str
    permissions: list[ApiTokenPermission]


class ApiTokenLimits(BaseModel):
    max_ip_entries: int
    contact_max_days: int


class ApiTokenCatalog(BaseModel):
    """What the create and edit forms offer: every key in catalog order, the templates and the limits."""

    permissions: list[ApiTokenPermissionInfo]
    templates: list[ApiTokenTemplate]
    limits: ApiTokenLimits
