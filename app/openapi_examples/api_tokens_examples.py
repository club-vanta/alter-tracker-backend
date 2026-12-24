"""
OpenAPI examples for the API tokens router.

Endpoints:
  POST   /organizations/{org_id}/api-tokens                 - Create an API token (secret shown once)
  GET    /organizations/{org_id}/api-tokens                 - List the org's API tokens
  GET    /organizations/{org_id}/api-tokens/catalog         - The permission catalog, templates and limits
  POST   /organizations/{org_id}/api-tokens/{token_id}/roll - Roll a token's secret with a grace period
  PATCH  /organizations/{org_id}/api-tokens/{token_id}      - Change name, status, permissions, window, IP filter
  DELETE /organizations/{org_id}/api-tokens/{token_id}      - Logical delete
  GET    /api-tokens/verify                                 - Check that the calling API token is valid
"""

from typing import Any

from app.core.config import Settings
from app.core.deps import IP_DENIED_DETAIL, TOKEN_OTHER_ORG_DETAIL, OrgAccessDependency
from app.openapi_examples._constants import ORG_UUID, TIMESTAMP_2024_03_20, TIMESTAMP_2024_03_23
from app.openapi_examples._error_responses import (
    ResponsesDict,
    error_401_invalid_credentials,
    error_403_missing_permission,
    error_404_org,
    error_422_validation,
    merge_error_responses,
)

TOKEN_UUID = "0a1b2c3d-4e5f-6789-abcd-ef0123456789"
SECRET_EXAMPLE = "vnt_" + "Ab3dEf6hIj9kLm2nOp5qRs8tUv1wXy4zAb7cDe0f" + "00a1B2"

API_TOKEN = {
    "id": TOKEN_UUID,
    "name": "Sitio club-vanta.com",
    "permissions": ["registrations:create"],
    "status": "active",
    "not_before": None,
    "expires_at": None,
    "ip_filter": {"in": [], "not_in": []},
    "created_at": TIMESTAMP_2024_03_20,
    "created_by_id": 1,
    "last_used_at": TIMESTAMP_2024_03_23,
    "prev_expires_at": None,
}


def _single(code: int, description: str, key: str, summary: str, value: Any) -> ResponsesDict:
    return {
        code: {
            "description": description,
            "content": {"application/json": {"examples": {key: {"summary": summary, "value": value}}}},
        }
    }


def error_401_invalid_api_token() -> ResponsesDict:
    """401 - Missing, malformed, unknown, disabled, deleted or expired API token, or before its not_before."""
    return _single(
        401,
        "Invalid API token",
        "invalid_api_token",
        "The token is missing, unknown, disabled, deleted, expired or not valid yet",
        {"detail": "Could not validate API token"},
    )


def error_403_token_lacks_permission(permission: str, summary: str) -> ResponsesDict:
    """403 - The API token lacks the route's permission."""
    return _single(
        403,
        "The API token cannot do this",
        "token_lacks_permission",
        "The token lacks the route's permission",
        {
            "detail": (
                f"Cannot call '{summary}': this API token lacks the '{permission}' permission. "
                "Ask an organization admin to edit the token in the organization's API tokens settings."
            )
        },
    )


def error_403_token_ip_denied() -> ResponsesDict:
    """403 - The token's IP filter denies the caller's IP."""
    return _single(
        403,
        "The API token cannot do this",
        "token_ip_denied",
        "The token's IP filter denies this IP",
        {"detail": IP_DENIED_DETAIL},
    )


def error_403_token_other_org() -> ResponsesDict:
    """403 - The API token belongs to another organization."""
    return _single(
        403,
        "The API token cannot do this",
        "token_other_org",
        "The token is of another organization",
        {"detail": TOKEN_OTHER_ORG_DETAIL.format(org_id=ORG_UUID)},
    )


def error_429_token_rate_limited(bucket: str, limit: int, key: str = "token_rate_limited") -> ResponsesDict:
    """429 - The token used up one of its quotas; Retry-After says when the window ends."""
    return _single(
        429,
        "Quota of the API token used up",
        key,
        f"Over the {bucket} quota",
        {
            "detail": (
                f"Cannot process this request: API token 'Sitio club-vanta.com' used more than {limit} units "
                f"of its '{bucket}' quota in 5 minutes. Retry after 120 seconds."
            )
        },
    )


def _error_404_api_token() -> ResponsesDict:
    """404 - The token does not exist in this org, belongs to another org, or was deleted."""
    return _single(
        404,
        "API token not found",
        "token_not_found",
        "No such token in this organization",
        {
            "detail": (
                f"Cannot find API token {TOKEN_UUID} in this organization. List the organization's tokens via "
                f"GET /organizations/{ORG_UUID}/api-tokens to find the correct id."
            )
        },
    )


_ADMIN_ERRORS = (error_401_invalid_credentials(), error_403_missing_permission())


def _error_422_token_rule() -> ResponsesDict:
    """422 - The token breaks a rule of the catalog or of its restrictions."""
    examples = {
        "missing_requires": (
            "A permission without what it requires",
            "Cannot create API token: 'payments:edit' requires 'rsvps:read'. Add it, or remove 'payments:edit'.",
        ),
        "contact_without_expiry": (
            "Contact permissions without an expiry",
            "Cannot create API token: a token with contact:read or contact:edit must expire within 365 days "
            "(by 2025-03-20T00:00Z). Set expires_at, or remove the contact permissions.",
        ),
        "registrations_create_combined": (
            "registrations:create with other permissions",
            "Cannot create API token: 'registrations:create' cannot be combined with other permissions. "
            "Create a separate token for the website's form.",
        ),
        "window_backwards": (
            "not_before after expires_at",
            "Cannot create API token: not_before (2027-03-01T00:00Z) must be before expires_at "
            "(2027-01-01T00:00Z). Move one of them.",
        ),
    }
    return {
        422: {
            "description": "The token breaks a rule",
            "content": {
                "application/json": {
                    "examples": {
                        key: {"summary": summary, "value": {"detail": detail}}
                        for key, (summary, detail) in examples.items()
                    }
                }
            },
        }
    }


def _error_422_ip_range() -> ResponsesDict:
    """422 - An IP range with host bits (the message names the right range)."""
    return _single(
        422,
        "The token breaks a rule",
        "ip_range_host_bits",
        "A range with host bits set",
        {
            "detail": [
                {
                    "type": "value_error",
                    "loc": ["body", "ip_filter", "in", 0],
                    "msg": "Value error, '10.0.0.5/24' has host bits set: use 10.0.0.0/24",
                    "input": "10.0.0.5/24",
                }
            ]
        },
    )


def _error_403_creator_cap() -> ResponsesDict:
    """403 - The caller cannot grant one of the permissions (the creator cap)."""
    return _single(
        403,
        "Not a member, or the role lacks the permission",
        "creator_cap",
        "The caller lacks what a permission needs",
        {
            "detail": (
                f"Cannot grant 'events:read': you lack 'events:view_all' in organization {ORG_UUID}. "
                "Ask an organization admin to create this token."
            )
        },
    )


def _error_409_token_limit() -> ResponsesDict:
    return _single(
        409,
        "Token limit of the organization",
        "token_limit",
        "The organization already has 50 tokens",
        {
            "detail": (
                f"Cannot create API token: organization {ORG_UUID} already has 50 tokens, the most it can "
                "have (50). Delete a token it no longer uses first."
            )
        },
    )


RESTRICTED_TOKEN_BODY = {
    "name": "Puerta Alter",
    "permissions": ["meetups:read", "rsvps:edit"],
    "not_before": None,
    "expires_at": "2027-03-01T00:00:00Z",
    "ip_filter": {"in": ["203.0.113.7/32"], "not_in": []},
}

CREATE_API_TOKEN_REQUEST_EXAMPLES: dict[str, Any] = {
    "site_token": {
        "summary": "Token for the website's registration form",
        "value": {"name": "Sitio club-vanta.com", "permissions": ["registrations:create"], "expires_at": None},
    },
    "door_app": {
        "summary": "A door app: expiry and a fixed IP",
        "value": RESTRICTED_TOKEN_BODY,
    },
}

CREATE_API_TOKEN_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_single(
        201,
        "Token created; store the secret now",
        "created",
        "The secret is shown only here",
        {**API_TOKEN, "secret": SECRET_EXAMPLE},
    ),
    **merge_error_responses(
        *_ADMIN_ERRORS,
        _error_403_creator_cap(),
        error_404_org(),
        _error_409_token_limit(),
        error_422_validation(),
        _error_422_token_rule(),
        _error_422_ip_range(),
    ),
}

LIST_API_TOKENS_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_single(200, "The org's tokens, newest first, without secrets", "tokens", "One active token", [API_TOKEN]),
    **merge_error_responses(*_ADMIN_ERRORS),
}

GET_API_TOKEN_CATALOG_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_single(
        200,
        "The catalog, in the order of the grid",
        "catalog",
        "Two permissions, one template",
        {
            "permissions": [
                {
                    "key": "guests:read",
                    "resource": "guests",
                    "level": "read",
                    "implies": [],
                    "requires": [],
                    "grantable": True,
                },
                {
                    "key": "guests:edit",
                    "resource": "guests",
                    "level": "edit",
                    "implies": ["guests:read"],
                    "requires": [],
                    "grantable": True,
                },
            ],
            "templates": [
                {"key": "door_app", "permissions": ["meetups:read", "rsvps:edit", "guests:read", "bans:read"]}
            ],
            "limits": {"max_ip_entries": 20, "contact_max_days": 365},
        },
    ),
    **merge_error_responses(*_ADMIN_ERRORS, error_404_org()),
}

ROLL_API_TOKEN_REQUEST_EXAMPLES: dict[str, Any] = {
    "one_day_grace": {"summary": "Old secret valid one more day", "value": {"grace_seconds": 86400}},
    "immediate": {"summary": "Leaked: kill the old secret now", "value": {"grace_seconds": 0}},
}

ROLL_API_TOKEN_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_single(
        200,
        "New secret; the old one works until prev_expires_at",
        "rolled",
        "Rolled with a one day grace period",
        {**API_TOKEN, "prev_expires_at": TIMESTAMP_2024_03_23, "secret": SECRET_EXAMPLE},
    ),
    **merge_error_responses(*_ADMIN_ERRORS, _error_403_creator_cap(), _error_404_api_token(), error_422_validation()),
}

UPDATE_API_TOKEN_REQUEST_EXAMPLES: dict[str, Any] = {
    "disable": {"summary": "Pause the token", "value": {"status": "disabled"}},
    "rename": {"summary": "Rename the token", "value": {"name": "Sitio (formulario /anotate)"}},
    "no_expiry": {"summary": "Remove the expiry", "value": {"expires_at": None}},
    "permissions": {
        "summary": "Replace the permissions (the whole new list)",
        "value": {"permissions": ["meetups:read", "rsvps:edit", "bans:read"]},
    },
    "ip_filter": {
        "summary": "Allow one network, block one address in it",
        "value": {"ip_filter": {"in": ["203.0.113.0/24"], "not_in": ["203.0.113.99/32"]}},
    },
    "remove_ip_filter": {"summary": "Remove the IP filter", "value": {"ip_filter": {"in": [], "not_in": []}}},
}

UPDATE_API_TOKEN_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_single(200, "Token updated", "disabled", "Disabled token", {**API_TOKEN, "status": "disabled"}),
    **merge_error_responses(
        *_ADMIN_ERRORS,
        _error_403_creator_cap(),
        _error_404_api_token(),
        error_422_validation(),
        _error_422_token_rule(),
        _error_422_ip_range(),
    ),
}

DELETE_API_TOKEN_RESPONSES: dict[int | str, dict[str, Any]] = {
    204: {"description": "Token deleted; it stops working at once"},
    **merge_error_responses(*_ADMIN_ERRORS, _error_404_api_token()),
}

VERIFY_API_TOKEN_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_single(200, "The token is valid", "active", "Valid token", {"status": "active"}),
    **merge_error_responses(error_401_invalid_api_token(), error_429_token_rate_limited("verify", 30)),
}


def with_token_errors(responses: ResponsesDict, access: OrgAccessDependency, summary: str) -> ResponsesDict:
    """
    The responses of an org route that also takes API tokens (require_org_access): its own,
    plus the token's 401, its 403s (permission, other org, IP filter) and its 429s.

    summary is the route's summary, which the permission 403 quotes.
    """
    success = {code: entry for code, entry in responses.items() if int(code) < 400}
    errors = {code: entry for code, entry in responses.items() if int(code) >= 400}
    defaults = Settings.model_fields
    quotas = [error_429_token_rate_limited("general", defaults["api_token_rate_general"].default)]
    if access.external:
        external = defaults["api_token_rate_external"].default
        quotas.append(error_429_token_rate_limited("external", external, key="token_external_rate_limited"))
    return {
        **success,
        **merge_error_responses(
            errors,
            error_401_invalid_api_token(),
            error_403_token_lacks_permission(access.token_permission.value, summary),
            error_403_token_other_org(),
            error_403_token_ip_denied(),
            *quotas,
        ),
    }
