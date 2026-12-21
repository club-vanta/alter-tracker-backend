"""
OpenAPI examples for the web push routes.

Endpoints:
  GET    /push/config         - Is push on, the public key, and may this user turn it on
  PUT    /push/subscriptions  - Save this browser's subscription
  DELETE /push/subscriptions  - Remove it
"""

from typing import Any

from app.openapi_examples._error_responses import (
    ResponsesDict,
    error_401_invalid_credentials,
    error_403_not_approved,
    merge_error_responses,
)

PUT_SUBSCRIPTION_REQUEST_EXAMPLES: dict[str, Any] = {
    "chrome": {
        "summary": "Chrome on Android (FCM)",
        "value": {
            "endpoint": "https://fcm.googleapis.com/fcm/send/dQw4w9WgXcQ:APA91bExample",
            "keys": {
                "p256dh": "BNcRdreALRFXTkOOUHK1EtK2wtaz5Ry4YfYCA_0QTpQtUbVlUls0VJXg7A8u-Ts1XbjhazAkj7I99e8QcYP7DkM",
                "auth": "tBHItJI5svbpez7KI4CCXg",
            },
            "lang": "es",
        },
    },
    "safari": {
        "summary": "Safari on iOS (Apple)",
        "value": {
            "endpoint": "https://web.push.apple.com/QGexample",
            "keys": {
                "p256dh": "BNcRdreALRFXTkOOUHK1EtK2wtaz5Ry4YfYCA_0QTpQtUbVlUls0VJXg7A8u-Ts1XbjhazAkj7I99e8QcYP7DkM",
                "auth": "tBHItJI5svbpez7KI4CCXg",
            },
            "lang": "en",
        },
    },
}

DELETE_SUBSCRIPTION_REQUEST_EXAMPLES: dict[str, Any] = {
    "chrome": {
        "summary": "The endpoint saved before",
        "value": {"endpoint": "https://fcm.googleapis.com/fcm/send/dQw4w9WgXcQ:APA91bExample"},
    },
}


def _single(code: int, description: str, key: str, summary: str, detail: str) -> ResponsesDict:
    return {
        code: {
            "description": description,
            "content": {"application/json": {"examples": {key: {"summary": summary, "value": {"detail": detail}}}}},
        }
    }


GET_PUSH_CONFIG_RESPONSES: ResponsesDict = {
    200: {
        "description": "Push configuration for this user",
        "content": {
            "application/json": {
                "examples": {
                    "enabled": {
                        "summary": "Push is on and the user is an org admin",
                        "value": {
                            "enabled": True,
                            "public_key": "BNcRdreALRFXTkOOUHK1EtK2wtaz5Ry4Yf",
                            "eligible": True,
                        },
                    },
                    "disabled": {
                        "summary": "The backend has no VAPID keys",
                        "value": {"enabled": False, "public_key": None, "eligible": True},
                    },
                }
            }
        },
    },
    **merge_error_responses(error_401_invalid_credentials(), error_403_not_approved()),
}

PUT_SUBSCRIPTION_RESPONSES: ResponsesDict = {
    204: {"description": "Saved"},
    **merge_error_responses(
        error_401_invalid_credentials(),
        error_403_not_approved(),
        _single(
            403, "Not an org admin", "push_not_eligible", "The user is not an ADMIN of any org", "push_not_eligible"
        ),
        _single(409, "Push is off", "push_disabled", "The backend has no VAPID keys", "push_disabled"),
        _single(
            409,
            "Endpoint belongs to another user",
            "push_endpoint_taken",
            "Another user already registered this browser; unsubscribe and subscribe again to get a new endpoint",
            "push_endpoint_taken",
        ),
        _single(
            422,
            "Unsupported push service",
            "unsupported_push_service",
            "The endpoint is not https on a known push service host",
            "unsupported_push_service",
        ),
    ),
}

DELETE_SUBSCRIPTION_RESPONSES: ResponsesDict = {
    204: {"description": "Removed, or there was nothing of this user to remove"},
    **merge_error_responses(error_401_invalid_credentials(), error_403_not_approved()),
}
