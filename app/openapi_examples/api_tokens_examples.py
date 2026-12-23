"""
OpenAPI examples for the API tokens router.

Endpoints:
  POST   /organizations/{org_id}/api-tokens                 - Create an API token (secret shown once)
  GET    /organizations/{org_id}/api-tokens                 - List the org's API tokens
  POST   /organizations/{org_id}/api-tokens/{token_id}/roll - Roll a token's secret with a grace period
  PATCH  /organizations/{org_id}/api-tokens/{token_id}      - Rename, disable or enable, change expiry
  DELETE /organizations/{org_id}/api-tokens/{token_id}      - Logical delete
  GET    /api-tokens/verify                                 - Check that the calling API token is valid
"""

from typing import Any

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
    "expires_at": None,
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


def _error_401_invalid_api_token() -> ResponsesDict:
    """401 - Missing, malformed, unknown, disabled, deleted or expired API token."""
    return _single(
        401,
        "Invalid API token",
        "invalid_api_token",
        "The token is missing, unknown, disabled, deleted or expired",
        {"detail": "Could not validate API token"},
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

CREATE_API_TOKEN_REQUEST_EXAMPLES: dict[str, Any] = {
    "site_token": {
        "summary": "Token for the website's registration form",
        "value": {"name": "Sitio club-vanta.com", "permissions": ["registrations:create"], "expires_at": None},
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
    **merge_error_responses(*_ADMIN_ERRORS, error_404_org(), error_422_validation()),
}

LIST_API_TOKENS_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_single(200, "The org's tokens, newest first, without secrets", "tokens", "One active token", [API_TOKEN]),
    **merge_error_responses(*_ADMIN_ERRORS),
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
    **merge_error_responses(*_ADMIN_ERRORS, _error_404_api_token(), error_422_validation()),
}

UPDATE_API_TOKEN_REQUEST_EXAMPLES: dict[str, Any] = {
    "disable": {"summary": "Pause the token", "value": {"status": "disabled"}},
    "rename": {"summary": "Rename the token", "value": {"name": "Sitio (formulario /anotate)"}},
    "no_expiry": {"summary": "Remove the expiry", "value": {"expires_at": None}},
}

UPDATE_API_TOKEN_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_single(200, "Token updated", "disabled", "Disabled token", {**API_TOKEN, "status": "disabled"}),
    **merge_error_responses(*_ADMIN_ERRORS, _error_404_api_token(), error_422_validation()),
}

DELETE_API_TOKEN_RESPONSES: dict[int | str, dict[str, Any]] = {
    204: {"description": "Token deleted; it stops working at once"},
    **merge_error_responses(*_ADMIN_ERRORS, _error_404_api_token()),
}

VERIFY_API_TOKEN_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_single(200, "The token is valid", "active", "Valid token", {"status": "active"}),
    **_error_401_invalid_api_token(),
}
