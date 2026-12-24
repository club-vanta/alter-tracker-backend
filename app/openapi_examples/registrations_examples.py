"""
OpenAPI examples for registration requests.

Endpoints:
  POST /integrations/registrations - Request to go to the next open alter (API token)
"""

from typing import Any

from app.openapi_examples._error_responses import ResponsesDict, error_403_missing_permission, merge_error_responses
from app.openapi_examples.api_tokens_examples import (
    error_401_invalid_api_token,
    error_403_token_ip_denied,
    error_403_token_lacks_permission,
    error_429_token_rate_limited,
)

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
            "telegram_username": "@Lu_Tg",
            "referred_by": "Caro",
            "accepted_rules": True,
            "confirmed_adult": True,
        },
    },
}

CREATE_REGISTRATION_RESPONSES: dict[int | str, dict[str, Any]] = {
    202: {"description": "Received. Always the same answer for a valid request, with no body."},
    **error_401_invalid_api_token(),
    **merge_error_responses(
        error_403_token_lacks_permission("registrations:create", "Request to go to the next open alter (website form)"),
        error_403_token_ip_denied(),
    ),
    **_single(
        409,
        "Not the next open alter",
        "registration_closed",
        "The alter changed, started or was finalized",
        {"detail": "registration_closed"},
    ),
    **error_429_token_rate_limited("general", 1200),
    **merge_error_responses(
        _single(422, "Invalid field", "invalid_phone", "Not a usable phone number", {"detail": "invalid_phone"}),
        _single(
            422,
            "Invalid field",
            "invalid_telegram",
            "Not a Telegram username (a-z, 0-9 and _, 5 to 32 characters)",
            {"detail": "invalid_telegram"},
        ),
    ),
}

REQUEST_EXAMPLE = {
    "id": "aa11bb22-cc33-4d44-8e55-ff6677889900",
    "alias": "Lu",
    "phone": "+5491144445555",
    "telegram_username": "lu_tg",
    "referred_by": "Caro",
    "status": "pending",
    "created_at": "2026-12-08T21:15:00Z",
    "decided_at": None,
    "decided_by_id": None,
    "decided_by": None,
    "decided_by_token": None,
    "contacted_at": None,
    "contacted_by": None,
    "contacted_by_token": None,
    "guest_id": None,
    "signals": {
        "guest_id": None,
        "guest_banned": False,
        "already_rsvped": False,
        "previous_requests": 1,
        "previous_rejected": 0,
        "guest_telegram_username": None,
        "telegram_owner": {"id": "cc33dd44-ee55-4f66-8a77-1188990011bb", "displayname": "Lucia"},
    },
}

_401_JWT = _single(
    401,
    "Not authenticated",
    "invalid_credentials",
    "Missing or invalid JWT",
    {"detail": "Could not validate credentials"},
)
_404_REQUEST = _single(
    404,
    "Meetup or request not found in this organization",
    "not_found",
    "Same answer for another org, another meetup or a missing id",
    {
        "detail": (
            "Cannot find meetup f1e2d3c4-b5a6-4789-9abc-def012345678 in this organization. List the meetup's "
            "requests via GET /organizations/{org_id}/meetups/"
            "f1e2d3c4-b5a6-4789-9abc-def012345678/registration-requests."
        )
    },
)

LIST_REGISTRATION_REQUESTS_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_single(200, "Requests, newest first, with signals", "requests", "One pending request", [REQUEST_EXAMPLE]),
    **_401_JWT,
    **_404_REQUEST,
}

DECIDE_REGISTRATION_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_single(
        200,
        "Request decided",
        "approved",
        "Approved: the guest is on the list",
        {
            **REQUEST_EXAMPLE,
            "status": "approved",
            "decided_at": "2026-12-09T10:00:00Z",
            "decided_by_id": 2,
            "decided_by": {"id": 2, "username": "rami"},
            "decided_by_token": None,
            "guest_id": "bb22cc33-dd44-4e55-8f66-0077889900aa",
            "signals": {
                **REQUEST_EXAMPLE["signals"],
                "guest_id": "bb22cc33-dd44-4e55-8f66-0077889900aa",
                "already_rsvped": True,
            },
        },
    ),
    **_401_JWT,
    **error_403_missing_permission(),
    **_404_REQUEST,
    409: {
        "description": "Cannot decide",
        "content": {
            "application/json": {
                "examples": {
                    "already_decided": {
                        "summary": "Another staff member decided first",
                        "value": {"detail": "already_decided"},
                    },
                    "meetup_finalized": {"summary": "The meetup is finalized", "value": {"detail": "meetup_finalized"}},
                    "guest_banned": {
                        "summary": "The phone's guest is banned; lift the ban first",
                        "value": {"detail": "guest_banned"},
                    },
                }
            }
        },
    },
}

CONTACT_REGISTRATION_RESPONSES: dict[int | str, dict[str, Any]] = {
    **_single(
        200,
        "Contact recorded, or already recorded",
        "contacted",
        "Who wrote first, and when",
        {
            **REQUEST_EXAMPLE,
            "status": "approved",
            "decided_at": "2026-12-09T10:00:00Z",
            "decided_by_id": 2,
            "decided_by": {"id": 2, "username": "rami"},
            "decided_by_token": None,
            "contacted_at": "2026-12-10T21:30:00Z",
            "contacted_by": {"id": 2, "username": "rami"},
            "contacted_by_token": None,
        },
    ),
    **_401_JWT,
    **error_403_missing_permission(),
    **_404_REQUEST,
    409: {
        "description": "Cannot mark as contacted",
        "content": {
            "application/json": {
                "examples": {
                    "not_approved": {"summary": "The request is not approved", "value": {"detail": "not_approved"}},
                    "meetup_finalized": {"summary": "The meetup is finalized", "value": {"detail": "meetup_finalized"}},
                }
            }
        },
    },
}
