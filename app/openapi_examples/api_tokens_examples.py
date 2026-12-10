"""
OpenAPI examples for the API tokens router.

Endpoints:
  GET /api-tokens/verify - Check that the calling API token is valid
"""

from typing import Any

from app.openapi_examples._error_responses import ResponsesDict


def _error_401_invalid_api_token() -> ResponsesDict:
    """401 - Missing, malformed, unknown, disabled, deleted or expired API token."""
    return {
        401: {
            "description": "Invalid API token",
            "content": {
                "application/json": {
                    "examples": {
                        "invalid_api_token": {
                            "summary": "The token is missing, unknown, disabled, deleted or expired",
                            "value": {"detail": "Could not validate API token"},
                        },
                    }
                }
            },
        }
    }


VERIFY_API_TOKEN_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "The token is valid",
        "content": {
            "application/json": {"examples": {"active": {"summary": "Valid token", "value": {"status": "active"}}}}
        },
    },
    **_error_401_invalid_api_token(),
}
