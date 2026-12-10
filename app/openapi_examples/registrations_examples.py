"""
OpenAPI examples for registration requests.

Endpoints:
  POST /integrations/registrations - Request to go to the next open alter (API token)
"""

from typing import Any

from app.openapi_examples._error_responses import ResponsesDict

MEETUP_EXAMPLE_UUID = "f1e2d3c4-b5a6-4789-9abc-def012345678"


def _single(code: int, description: str, key: str, summary: str, value: Any) -> ResponsesDict:
    return {
        code: {
            "description": description,
            "content": {"application/json": {"examples": {key: {"summary": summary, "value": value}}}},
        }
    }


CREATE_REGISTRATION_REQUEST_EXAMPLES: dict[str, Any] = {
    "from_form": {
        "summary": "What the website's form sends",
        "value": {
            "meetup_id": MEETUP_EXAMPLE_UUID,
            "alias": "Lu",
            "phone": "+54 9 11 4444-5555",
            "referred_by": "Caro",
            "accepted_rules": True,
            "confirmed_adult": True,
        },
    },
}

CREATE_REGISTRATION_RESPONSES: dict[int | str, dict[str, Any]] = {
    202: {"description": "Received. Always the same answer for a valid request, with no body."},
    **_single(
        401,
        "Invalid API token",
        "invalid_api_token",
        "The token is missing, unknown, disabled, deleted or expired",
        {"detail": "Could not validate API token"},
    ),
    **_single(
        403,
        "Token without permission",
        "missing_permission",
        "The token lacks registrations:create",
        {"detail": "This API token lacks the 'registrations:create' permission."},
    ),
    **_single(
        409,
        "Not the next open alter",
        "registration_closed",
        "The alter changed, started or was finalized",
        {"detail": "registration_closed"},
    ),
    **_single(422, "Invalid field", "invalid_phone", "Not a usable phone number", {"detail": "invalid_phone"}),
}
