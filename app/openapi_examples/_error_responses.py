"""
Reusable error response factories for OpenAPI examples.

These factories generate consistent error response examples across all routers.
Each factory returns a dict suitable for use in FastAPI's `responses` parameter.

Usage:
    @router.post("/ban", responses={**error_404_guest(), **error_409_already_banned()})
"""

from datetime import UTC, datetime
from typing import Any

from app.services.geocoding import GEOCODING_TIMEOUT_DETAIL, GEOCODING_UNAVAILABLE_DETAIL
from app.services.weather import (
    WEATHER_NO_DATA_DETAIL,
    WEATHER_REFRESH_NO_LOCATION_DETAIL,
    WEATHER_TIMEOUT_DETAIL,
    WEATHER_UNAVAILABLE_DETAIL,
    weather_too_early_detail,
)

WEATHER_TOO_EARLY_EXAMPLE_READY_AT = datetime(2026, 3, 7, 7, 0, tzinfo=UTC)


# Type alias for FastAPI responses dict
ResponsesDict = dict[int | str, dict[str, Any]]


def merge_error_responses(*responses: ResponsesDict) -> ResponsesDict:
    """
    Combine error factories that share a status code into one entry whose
    examples are the union of theirs.

    `{**error_404_guest(), **error_404_org()}` keeps only the last 404, so
    the guest example silently disappears from the docs; this keeps both.
    The first factory's description wins.
    """
    merged: ResponsesDict = {}
    for response in responses:
        for code, entry in response.items():
            if code not in merged:
                merged[code] = {
                    **entry,
                    "content": {
                        "application/json": {"examples": dict(entry["content"]["application/json"]["examples"])}
                    },
                }
            else:
                merged[code]["content"]["application/json"]["examples"].update(
                    entry["content"]["application/json"]["examples"]
                )
    return merged


# ── Generic HTTP Errors ───────────────────────────────────────────────────────


def error_401_invalid_credentials() -> ResponsesDict:
    """401 - Invalid or missing JWT. Use on all endpoints that require authentication."""
    return {
        401: {
            "description": "Invalid or missing credentials",
            "content": {
                "application/json": {
                    "examples": {
                        "missing_token": {
                            "summary": "No token provided",
                            "value": {"detail": "Not authenticated"},
                        },
                        "invalid_token": {
                            "summary": "Invalid or expired JWT",
                            "value": {"detail": "Could not validate credentials"},
                        },
                    }
                }
            },
        }
    }


def error_401_wrong_password() -> ResponsesDict:
    """401 - Wrong username or password. Only for POST /auth/token (form-based login)."""
    return {
        401: {
            "description": "Wrong username or password",
            "content": {
                "application/json": {
                    "examples": {
                        "wrong_password": {
                            "summary": "Wrong username or password",
                            "value": {"detail": "Incorrect username or password."},
                        },
                    }
                }
            },
        }
    }


def error_403_not_approved() -> ResponsesDict:
    """403 - User account not yet approved by admin."""
    return {
        403: {
            "description": "Account not approved or disabled",
            "content": {
                "application/json": {
                    "examples": {
                        "pending_approval": {
                            "summary": "Account pending approval",
                            "value": {"detail": "Your account is pending admin approval. Please try again later."},
                        },
                        "account_disabled": {
                            "summary": "Account disabled",
                            "value": {"detail": "Your account has been disabled."},
                        },
                    }
                }
            },
        }
    }


def error_403_admin_required() -> ResponsesDict:
    """403 - Admin role required for this operation."""
    return {
        403: {
            "description": "Admin role required",
            "content": {
                "application/json": {
                    "examples": {
                        "admin_required": {
                            "summary": "Org admin privileges needed",
                            "value": {"detail": "Organization admin privileges required."},
                        },
                    }
                }
            },
        }
    }


_NOT_MEMBER_EXAMPLE = {
    "summary": "Not a member of the organization",
    "value": {
        "detail": (
            "You do not have access to this organization (org_id=c3d4e5f6-a7b8-9012-cdef-123456789012). "
            "Contact a site admin to be added."
        )
    },
}


def error_403_not_member() -> ResponsesDict:
    """403 - The user is not a member of the path's organization (and not a SITE_ADMIN)."""
    return {
        403: {
            "description": "Not a member of the organization",
            "content": {"application/json": {"examples": {"not_member": _NOT_MEMBER_EXAMPLE}}},
        }
    }


def error_403_missing_permission() -> ResponsesDict:
    """403 - The user's role in the organization lacks the route's permission, or they are not a member."""
    return {
        403: {
            "description": "Not a member, or the role lacks the permission",
            "content": {
                "application/json": {
                    "examples": {
                        "missing_permission": {
                            "summary": "The role lacks the route's permission",
                            "value": {
                                "detail": (
                                    "Cannot call 'Ban a guest in this organization (org admin only)': your role "
                                    "'Staff' in organization c3d4e5f6-a7b8-9012-cdef-123456789012 lacks the "
                                    "'guests:ban' permission. Ask an organization admin to grant it in the "
                                    "organization's roles settings."
                                )
                            },
                        },
                        "not_member": _NOT_MEMBER_EXAMPLE,
                    }
                }
            },
        }
    }


def error_403_site_admin_required() -> ResponsesDict:
    """403 - Site admin role required for this operation."""
    return {
        403: {
            "description": "Site admin role required",
            "content": {
                "application/json": {
                    "examples": {
                        "site_admin_required": {
                            "summary": "Site admin privileges needed",
                            "value": {"detail": "Site admin privileges required."},
                        },
                    }
                }
            },
        }
    }


def error_403_staff_own_events_only() -> ResponsesDict:
    """403 - Staff can only view their own events."""
    return {
        403: {
            "description": "Staff can only view their own events",
            "content": {
                "application/json": {
                    "examples": {
                        "not_own_events": {
                            "summary": "Cannot view another staff member's events",
                            "value": {
                                "detail": (
                                    "You can only view your own events. "
                                    "You are user id=2, but requested events for user id=5. "
                                    "Admins can view any staff member's events."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


# ── 400 Bad Request Errors ────────────────────────────────────────────────────


def error_400_self_approve_revoke() -> ResponsesDict:
    """400 - Admin cannot revoke their own approval. Only for PATCH /staff/{id}/approve."""
    return {
        400: {
            "description": "Invalid self-operation",
            "content": {
                "application/json": {
                    "examples": {
                        "self_revoke": {
                            "summary": "Cannot revoke own approval",
                            "value": {"detail": "Admins cannot revoke their own approval."},
                        },
                    }
                }
            },
        }
    }


def error_400_self_role() -> ResponsesDict:
    """400 - Admin cannot demote themselves. Only for PATCH /staff/{id}/role."""
    return {
        400: {
            "description": "Invalid self-operation",
            "content": {
                "application/json": {
                    "examples": {
                        "self_demote": {
                            "summary": "Cannot demote yourself",
                            "value": {"detail": "Admins cannot demote themselves."},
                        },
                    }
                }
            },
        }
    }


def error_400_self_disable() -> ResponsesDict:
    """400 - Admin cannot disable their own account. Only for PATCH /staff/{id}/disable."""
    return {
        400: {
            "description": "Invalid self-operation",
            "content": {
                "application/json": {
                    "examples": {
                        "self_disable": {
                            "summary": "Cannot disable own account",
                            "value": {"detail": "Admins cannot disable their own account."},
                        },
                    }
                }
            },
        }
    }


def error_400_invalid_event_type() -> ResponsesDict:
    """400 - Invalid event type in filter."""
    return {
        400: {
            "description": "Invalid event type filter",
            "content": {
                "application/json": {
                    "examples": {
                        "invalid_type": {
                            "summary": "Unknown event type",
                            "value": {
                                "detail": (
                                    "Invalid event type 'INVALID' in filter. "
                                    "Valid types are: BAN, CHECK_IN, UNBAN, UNDO_CHECK_IN. "
                                    "You can combine multiple types with commas, e.g. ?type=CHECK_IN,UNDO_CHECK_IN"
                                )
                            },
                        },
                    }
                }
            },
        }
    }


# ── 404 Not Found Errors ──────────────────────────────────────────────────────


def error_404_staff() -> ResponsesDict:
    """404 - Staff user not found."""
    return {
        404: {
            "description": "Staff user not found",
            "content": {
                "application/json": {
                    "examples": {
                        "staff_not_found": {
                            "summary": "Staff ID does not exist",
                            "value": {"detail": "Staff user not found."},
                        },
                    }
                }
            },
        }
    }


def error_404_guest() -> ResponsesDict:
    """404 - Guest not found in this organization (same text whether it exists in another org or not at all)."""
    return {
        404: {
            "description": "Guest not found",
            "content": {
                "application/json": {
                    "examples": {
                        "guest_not_found": {
                            "summary": "Guest not in this organization",
                            "value": {
                                "detail": (
                                    "Guest with id=a1b2c3d4-e5f6-7890-abcd-ef1234567890 does not exist in this "
                                    "organization. Guests are added when they RSVP to a meetup and we sync from "
                                    "Mazmo, or when registered via "
                                    "POST /organizations/c3d4e5f6-a7b8-9012-cdef-123456789012/guests/mazmo or "
                                    "POST /organizations/c3d4e5f6-a7b8-9012-cdef-123456789012/guests/manual. "
                                    "List this organization's guests via "
                                    "GET /organizations/c3d4e5f6-a7b8-9012-cdef-123456789012/guests/ "
                                    "to find the correct id."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


def error_404_guest_mazmo_handle() -> ResponsesDict:
    """404 - No guest with that Mazmo handle in this org. Only for GET .../guests/by-mazmo-handle/{mazmo_handle}."""
    return {
        404: {
            "description": "Guest not found by Mazmo handle",
            "content": {
                "application/json": {
                    "examples": {
                        "guest_handle_not_found": {
                            "summary": "Handle not registered in this organization",
                            "value": {
                                "detail": (
                                    "No guest with Mazmo handle 'unknownuser' found in this organization. "
                                    "They may not have RSVPed to any of its meetups yet, or may not have a Mazmo "
                                    "account at all. Use "
                                    "POST /organizations/c3d4e5f6-a7b8-9012-cdef-123456789012/guests/mazmo "
                                    "to register them by handle, or "
                                    "POST /organizations/c3d4e5f6-a7b8-9012-cdef-123456789012/guests/manual "
                                    "if they don't use Mazmo."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


def error_404_mazmo_username_not_found() -> ResponsesDict:
    """404 - Username not found on Mazmo."""
    return {
        404: {
            "description": "Username not found on Mazmo",
            "content": {
                "application/json": {
                    "examples": {
                        "username_not_found": {
                            "summary": "Mazmo doesn't know this username",
                            "value": {
                                "detail": (
                                    "Username 'unknownuser' was not found on Mazmo. Check the spelling and try again."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


def error_404_meetup() -> ResponsesDict:
    """404 - Meetup not found."""
    return {
        404: {
            "description": "Meetup not found",
            "content": {
                "application/json": {
                    "examples": {
                        "meetup_not_found": {
                            "summary": "Meetup UUID does not exist",
                            "value": {
                                "detail": (
                                    "Meetup with id=a1b2c3d4-e5f6-7890-abcd-ef1234567890 does not exist. "
                                    "It may have been deleted, or the UUID is incorrect. "
                                    "List all meetups via GET /meetups/ to find the correct ID."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


def error_404_org() -> ResponsesDict:
    """404 - Organization not found."""
    return {
        404: {
            "description": "Organization not found",
            "content": {
                "application/json": {
                    "examples": {
                        "org_not_found": {
                            "summary": "Organization UUID does not exist",
                            "value": {"detail": "Organization c3d4e5f6-a7b8-9012-cdef-123456789012 not found."},
                        },
                    }
                }
            },
        }
    }


def error_404_rsvp(action: str = "check in") -> ResponsesDict:
    """404 - Guest not RSVPed to this meetup. `action` customizes the leading verb (e.g. "mark payment")."""
    return {
        404: {
            "description": "Guest not RSVPed to meetup",
            "content": {
                "application/json": {
                    "examples": {
                        "not_rsvped": {
                            "summary": "Guest didn't RSVP to this meetup",
                            "value": {
                                "detail": (
                                    f"Cannot {action}: guest id=a1b2c3d4-e5f6-7890-abcd-ef1234567890 is not RSVPed. "
                                    f"Either: (1) they haven't RSVPed on Mazmo yet, "
                                    f"(2) RSVP list needs syncing - try POST /meetups/{{meetup_id}}/sync, "
                                    f"or (3) wrong ID - check GET /meetups/{{meetup_id}}/guests."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


# ── 409 Conflict Errors ───────────────────────────────────────────────────────


def error_409_username_taken() -> ResponsesDict:
    """409 - Username already exists."""
    return {
        409: {
            "description": "Username already taken",
            "content": {
                "application/json": {
                    "examples": {
                        "username_taken": {
                            "summary": "Username already registered",
                            "value": {"detail": "Username 'maria_admin' is already taken."},
                        },
                    }
                }
            },
        }
    }


def error_409_already_disabled() -> ResponsesDict:
    """409 - Account is already disabled."""
    return {
        409: {
            "description": "Account already disabled",
            "content": {
                "application/json": {
                    "examples": {
                        "already_disabled": {
                            "summary": "Cannot disable twice",
                            "value": {"detail": "This account is already disabled."},
                        },
                    }
                }
            },
        }
    }


def error_409_not_disabled() -> ResponsesDict:
    """409 - Account is not currently disabled."""
    return {
        409: {
            "description": "Account not disabled",
            "content": {
                "application/json": {
                    "examples": {
                        "not_disabled": {
                            "summary": "Cannot enable an active account",
                            "value": {"detail": "This account is not disabled."},
                        },
                    }
                }
            },
        }
    }


def error_409_already_banned() -> ResponsesDict:
    """409 - Guest is already banned."""
    return {
        409: {
            "description": "Guest already banned",
            "content": {
                "application/json": {
                    "examples": {
                        "already_banned": {
                            "summary": "Cannot ban twice",
                            "value": {
                                "detail": (
                                    "Cannot ban guest: 'usuario_problematico' "
                                    "(id=a1b2c3d4-e5f6-7890-abcd-ef1234567890) "
                                    "is already banned. They were banned on 2024-03-20 18:30:00+00:00 "
                                    "for reason: 'Comportamiento agresivo'. To update the ban reason, "
                                    "unban first via PATCH /organizations/{org_id}/guests/"
                                    "a1b2c3d4-e5f6-7890-abcd-ef1234567890/unban, then re-ban."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


def error_409_not_banned() -> ResponsesDict:
    """409 - Guest is not currently banned."""
    return {
        409: {
            "description": "Guest not banned",
            "content": {
                "application/json": {
                    "examples": {
                        "not_banned": {
                            "summary": "Cannot unban a non-banned guest",
                            "value": {
                                "detail": (
                                    "Cannot unban guest: 'fiestero_feliz' "
                                    "(id=a1b2c3d4-e5f6-7890-abcd-ef1234567890) "
                                    "is not currently banned. They may have been unbanned by another admin. "
                                    "Check audit trail at GET /organizations/{org_id}/events/guests/"
                                    "a1b2c3d4-e5f6-7890-abcd-ef1234567890."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


def error_409_already_checked_in() -> ResponsesDict:
    """409 - Guest already checked in."""
    return {
        409: {
            "description": "Guest already checked in",
            "content": {
                "application/json": {
                    "examples": {
                        "already_checked_in": {
                            "summary": "Cannot check in twice",
                            "value": {
                                "detail": (
                                    "Cannot check in: guest 'fiestero_feliz' "
                                    "(id=a1b2c3d4-e5f6-7890-abcd-ef1234567890) "
                                    "is already checked in. They arrived at 2024-03-23 20:05:32+00:00 "
                                    "(arrival #1). "
                                    "To undo this, use PATCH /meetups/{meetup_id}/guests/"
                                    "a1b2c3d4-e5f6-7890-abcd-ef1234567890/undo-checkin."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


def error_409_not_checked_in() -> ResponsesDict:
    """409 - Guest not currently checked in."""
    return {
        409: {
            "description": "Guest not checked in",
            "content": {
                "application/json": {
                    "examples": {
                        "not_checked_in": {
                            "summary": "Cannot undo non-existent check-in",
                            "value": {
                                "detail": (
                                    "Cannot undo check-in: guest 'fiestero_feliz' "
                                    "(id=a1b2c3d4-e5f6-7890-abcd-ef1234567890) is not currently checked in. "
                                    "They may have been un-checked by someone else. "
                                    "See event log: GET /events/meetups/{meetup_id}?type=CHECK_IN,UNDO_CHECK_IN"
                                )
                            },
                        },
                    }
                }
            },
        }
    }


def error_409_payment_not_required() -> ResponsesDict:
    """409 - Meetup does not require payment."""
    return {
        409: {
            "description": "Meetup does not require payment",
            "content": {
                "application/json": {
                    "examples": {
                        "payment_not_required": {
                            "summary": "Cannot mark payment on a free event",
                            "value": {
                                "detail": (
                                    "Cannot mark payment: meetup 'Alter Córdoba - Marzo 2024' "
                                    "does not require payment. "
                                    "Enable it first via PATCH /meetups/{meetup_id}/enable-payment."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


def error_409_already_paid() -> ResponsesDict:
    """409 - Guest already marked as paid."""
    return {
        409: {
            "description": "Guest already paid",
            "content": {
                "application/json": {
                    "examples": {
                        "already_paid": {
                            "summary": "Cannot mark payment twice",
                            "value": {
                                "detail": (
                                    "Cannot mark payment: guest 'fiestero_feliz' "
                                    "(id=a1b2c3d4-e5f6-7890-abcd-ef1234567890) "
                                    "already paid at 2024-03-23 19:30:00+00:00. "
                                    "To undo this, use PATCH /meetups/{meetup_id}/guests/"
                                    "a1b2c3d4-e5f6-7890-abcd-ef1234567890/payment/undo."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


def error_409_not_paid() -> ResponsesDict:
    """409 - Guest is not currently marked as paid."""
    return {
        409: {
            "description": "Guest not marked as paid",
            "content": {
                "application/json": {
                    "examples": {
                        "not_paid": {
                            "summary": "Cannot undo a non-existent payment mark",
                            "value": {
                                "detail": (
                                    "Cannot undo payment: guest 'fiestero_feliz' "
                                    "(id=a1b2c3d4-e5f6-7890-abcd-ef1234567890) is not currently marked as paid. "
                                    "They may have had their payment undone by someone else. "
                                    "See event log: GET /events/meetups/{meetup_id}"
                                    "?type=PAYMENT_RECORDED,PAYMENT_REVOKED"
                                )
                            },
                        },
                    }
                }
            },
        }
    }


def error_409_checkin_payment_required() -> ResponsesDict:
    """409 - Guest hasn't paid the entrance fee for a paid meetup. Only for POST .../checkin."""
    return {
        409: {
            "description": "Guest has not paid",
            "content": {
                "application/json": {
                    "examples": {
                        "payment_required": {
                            "summary": "Cannot check in an unpaid guest at a paid event",
                            "value": {
                                "detail": (
                                    "Cannot check in: guest 'fiestero_feliz' "
                                    "(id=a1b2c3d4-e5f6-7890-abcd-ef1234567890) "
                                    "has not paid the entrance fee for 'Alter Buenos Aires - Abril 2024 (Pago)'. "
                                    "Mark the payment first via PATCH /meetups/{meetup_id}/guests/"
                                    "a1b2c3d4-e5f6-7890-abcd-ef1234567890/payment."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


def error_409_payment_already_enabled() -> ResponsesDict:
    """409 - Meetup already requires payment. Only for PATCH .../enable-payment."""
    return {
        409: {
            "description": "Meetup already requires payment",
            "content": {
                "application/json": {
                    "examples": {
                        "already_enabled": {
                            "summary": "Cannot enable payment twice",
                            "value": {
                                "detail": (
                                    "Cannot enable payment: meetup 'Alter Córdoba - Marzo 2024' "
                                    "already requires payment. "
                                    "To switch it back to free, use PATCH /meetups/{meetup_id}/disable-payment."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


def error_409_payment_already_disabled() -> ResponsesDict:
    """409 - Meetup does not currently require payment. Only for PATCH .../disable-payment."""
    return {
        409: {
            "description": "Meetup does not require payment",
            "content": {
                "application/json": {
                    "examples": {
                        "already_disabled": {
                            "summary": "Cannot disable payment twice",
                            "value": {
                                "detail": (
                                    "Cannot disable payment: meetup 'Alter Córdoba - Marzo 2024' "
                                    "does not currently require payment. "
                                    "To make it a paid event, use PATCH /meetups/{meetup_id}/enable-payment."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


def error_409_meetup_finalized() -> ResponsesDict:
    """409 - Meetup is already finalized."""
    return {
        409: {
            "description": "Meetup already finalized",
            "content": {
                "application/json": {
                    "examples": {
                        "meetup_finalized": {
                            "summary": "Cannot modify a finalized meetup",
                            "value": {
                                "detail": (
                                    "Cannot perform this action: meetup 'Alter Córdoba - Marzo 2024' "
                                    "was finalized on 2024-03-23 23:59:00+00:00. "
                                    "Finalized meetups no longer accept check-ins, walk-ins, syncs, payments, "
                                    "guest type changes, or payment requirement changes. "
                                    "An org admin can reopen it via "
                                    "PATCH /organizations/{org_id}/meetups/{meetup_id}/unfinalize."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


def error_409_meetup_not_finalized() -> ResponsesDict:
    """409 - Meetup is not currently finalized."""
    return {
        409: {
            "description": "Meetup not finalized",
            "content": {
                "application/json": {
                    "examples": {
                        "meetup_not_finalized": {
                            "summary": "Cannot un-finalize a non-finalized meetup",
                            "value": {
                                "detail": (
                                    "Cannot un-finalize: meetup 'Alter Córdoba - Marzo 2024' "
                                    "is not currently finalized."
                                ),
                            },
                        },
                    }
                }
            },
        }
    }


def error_409_guest_already_exists() -> ResponsesDict:
    """409 - A guest of this org already has this mazmo_user_id."""
    return {
        409: {
            "description": "Guest already exists",
            "content": {
                "application/json": {
                    "examples": {
                        "guest_exists": {
                            "summary": "mazmo_user_id already in this organization",
                            "value": {
                                "detail": (
                                    "Cannot create guest: mazmo_user_id=12345 already exists in this "
                                    "organization as 'Juan El Fiestero' (id=e5f6a7b8-c9d0-1234-efab-345678901234). "
                                    "If you want to add them to a meetup, use "
                                    "POST /organizations/c3d4e5f6-a7b8-9012-cdef-123456789012/meetups/{meetup_id}/"
                                    "guests/e5f6a7b8-c9d0-1234-efab-345678901234/add-walkin."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


def error_409_walkin_already_rsvped() -> ResponsesDict:
    """409 - Guest already has an RSVP for this meetup."""
    return {
        409: {
            "description": "Guest already RSVPed",
            "content": {
                "application/json": {
                    "examples": {
                        "already_rsvped": {
                            "summary": "Guest already has an RSVP (Mazmo sync or previous walk-in)",
                            "value": {
                                "detail": (
                                    "Cannot add walk-in: guest 'fiestero_feliz' "
                                    "(id=a1b2c3d4-e5f6-7890-abcd-ef1234567890) "
                                    "already has an RSVP for this meetup. "
                                    "They may have RSVPed on Mazmo or been added as a walk-in previously."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


def error_409_duplicate_meetup() -> ResponsesDict:
    """409 - Meetup with this Mazmo URL already exists."""
    return {
        409: {
            "description": "Duplicate meetup URL",
            "content": {
                "application/json": {
                    "examples": {
                        "duplicate_url": {
                            "summary": "Mazmo URL already tracked",
                            "value": {
                                "detail": (
                                    "Cannot create meetup: a meetup with this Mazmo URL already exists. "
                                    "Existing meetup: id=a1b2c3d4-e5f6-7890-abcd-ef1234567890, "
                                    "name='Alter Córdoba - Marzo 2024', date=2024-03-23 19:00:00+00:00. "
                                    "Each Mazmo event can only be tracked once."
                                )
                            },
                        },
                        "tracked_by_other_org": {
                            "summary": "Mazmo URL tracked by another organization (not named)",
                            "value": {
                                "detail": (
                                    "Cannot create meetup: this Mazmo event is already tracked by another "
                                    "organization. Each Mazmo event can only be tracked once. Check the URL, "
                                    "or ask a site admin."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


# ── 422 Validation Errors ─────────────────────────────────────────────────────


def error_422_validation() -> ResponsesDict:
    """422 - Generic validation error (missing required field). Use when no more specific variant applies."""
    return {
        422: {
            "description": "Validation error",
            "content": {
                "application/json": {
                    "examples": {
                        "missing_required_field": {
                            "summary": "Missing required field",
                            "value": {
                                "detail": [
                                    {
                                        "type": "missing",
                                        "loc": ["body", "field_name"],
                                        "msg": "Field required",
                                        "input": {},
                                    }
                                ]
                            },
                        },
                    }
                }
            },
        }
    }


def error_422_validation_password() -> ResponsesDict:
    """422 - Password too short. Only for POST /auth/register."""
    return {
        422: {
            "description": "Validation error",
            "content": {
                "application/json": {
                    "examples": {
                        "password_too_short": {
                            "summary": "Password too short",
                            "value": {
                                "detail": [
                                    {
                                        "type": "string_too_short",
                                        "loc": ["body", "password"],
                                        "msg": "String should have at least 15 characters",
                                        "input": "short",
                                        "ctx": {"min_length": 15},
                                    }
                                ]
                            },
                        },
                    }
                }
            },
        }
    }


def error_422_validation_url() -> ResponsesDict:
    """422 - Invalid Mazmo URL format. Only for POST /meetups/."""
    return {
        422: {
            "description": "Validation error",
            "content": {
                "application/json": {
                    "examples": {
                        "invalid_url": {
                            "summary": "Invalid Mazmo URL format",
                            "value": {
                                "detail": [
                                    {
                                        "type": "value_error",
                                        "loc": ["body", "mazmo_meetup_url"],
                                        "msg": "Value error, URL must match pattern: https://mazmo.net/{community}/{thread-slug}",
                                        "input": "https://invalid-url.com/meetup",
                                    }
                                ]
                            },
                        },
                    }
                }
            },
        }
    }


def error_422_validation_reason() -> ResponsesDict:
    """422 - Reason too short. For endpoints that require a reason field (ban, disable, undo-checkin)."""
    return {
        422: {
            "description": "Validation error",
            "content": {
                "application/json": {
                    "examples": {
                        "reason_too_short": {
                            "summary": "Reason too short",
                            "value": {
                                "detail": [
                                    {
                                        "type": "string_too_short",
                                        "loc": ["body", "reason"],
                                        "msg": "String should have at least 5 characters",
                                        "input": "bad",
                                        "ctx": {"min_length": 5},
                                    }
                                ]
                            },
                        },
                    }
                }
            },
        }
    }


def error_422_validation_location() -> ResponsesDict:
    """422 - Meetup location set partially or out of range. Only for PATCH .../location."""
    return {
        422: {
            "description": "Validation error",
            "content": {
                "application/json": {
                    "examples": {
                        "partial_location": {
                            "summary": "Label without coordinates",
                            "value": {
                                "detail": [
                                    {
                                        "type": "value_error",
                                        "loc": ["body"],
                                        "msg": (
                                            "Value error, Cannot set location: location_label, latitude and "
                                            "longitude must be set together. Send all three, or all null to "
                                            "clear the location."
                                        ),
                                        "input": {"location_label": "Club Vanta", "latitude": None, "longitude": None},
                                    }
                                ]
                            },
                        },
                        "latitude_out_of_range": {
                            "summary": "Latitude outside [-90, 90]",
                            "value": {
                                "detail": [
                                    {
                                        "type": "value_error",
                                        "loc": ["body"],
                                        "msg": (
                                            "Value error, Cannot set location: latitude must be "
                                            "between -90 and 90, got 91.0."
                                        ),
                                        "input": {"location_label": "Club Vanta", "latitude": 91, "longitude": -58.4},
                                    }
                                ]
                            },
                        },
                    }
                }
            },
        }
    }


def error_422_validation_guest_type() -> ResponsesDict:
    """422 - guest_type is not one of NORMAL/INVITED/VENDOR/STAFF."""
    return {
        422: {
            "description": "Validation error",
            "content": {
                "application/json": {
                    "examples": {
                        "invalid_guest_type": {
                            "summary": "guest_type is not a recognized category",
                            "value": {
                                "detail": [
                                    {
                                        "type": "enum",
                                        "loc": ["body", "guest_type"],
                                        "msg": "Input should be 'NORMAL', 'INVITED', 'VENDOR' or 'STAFF'",
                                        "input": "BOGUS",
                                    }
                                ]
                            },
                        },
                    }
                }
            },
        }
    }


def error_422_validation_username() -> ResponsesDict:
    """422 - Empty username. Only for POST /organizations/{org_id}/guests/mazmo (create by username)."""
    return {
        422: {
            "description": "Validation error",
            "content": {
                "application/json": {
                    "examples": {
                        "username_empty": {
                            "summary": "Username cannot be empty",
                            "value": {
                                "detail": [
                                    {
                                        "type": "string_too_short",
                                        "loc": ["body", "username"],
                                        "msg": "String should have at least 1 character",
                                        "input": "",
                                        "ctx": {"min_length": 1},
                                    }
                                ]
                            },
                        },
                    }
                }
            },
        }
    }


# ── 502/504 Gateway Errors ────────────────────────────────────────────────────


def error_502_geocoding_unavailable() -> ResponsesDict:
    """502 - The address search provider (Photon) failed. Only for GET /geocode."""
    return {
        502: {
            "description": "Address search unavailable",
            "content": {
                "application/json": {
                    "examples": {
                        "geocoding_unavailable": {
                            "summary": "Photon returned an error or unreadable data",
                            "value": {"detail": GEOCODING_UNAVAILABLE_DETAIL},
                        },
                    }
                }
            },
        }
    }


def error_504_geocoding_timeout() -> ResponsesDict:
    """504 - The address search provider (Photon) did not respond in time. Only for GET /geocode."""
    return {
        504: {
            "description": "Address search timed out",
            "content": {
                "application/json": {
                    "examples": {
                        "geocoding_timeout": {
                            "summary": "Photon did not respond in time",
                            "value": {"detail": GEOCODING_TIMEOUT_DETAIL},
                        },
                    }
                }
            },
        }
    }


def error_502_mazmo_create_meetup() -> ResponsesDict:
    """502 - Mazmo API returned an error during meetup creation. Only for POST /meetups/."""
    return {
        502: {
            "description": "Mazmo API error",
            "content": {
                "application/json": {
                    "examples": {
                        "mazmo_error": {
                            "summary": "Mazmo returned an error",
                            "value": {
                                "detail": (
                                    "Cannot create meetup: Mazmo API returned an error. "
                                    "Error: HTTP 404 - Event not found. "
                                    "This could mean the Mazmo URL is invalid or the event doesn't exist. "
                                    "Verify the URL is correct and points to a valid Mazmo event page."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


def error_502_mazmo_sync() -> ResponsesDict:
    """502 - Mazmo API returned an error during sync. Only for POST /meetups/{id}/sync."""
    return {
        502: {
            "description": "Mazmo API error",
            "content": {
                "application/json": {
                    "examples": {
                        "mazmo_api_error": {
                            "summary": "Mazmo returned an HTTP error",
                            "value": {
                                "detail": (
                                    "Sync failed: Mazmo API returned HTTP error 404. "
                                    "The event may have been deleted on Mazmo, or their API is having issues. "
                                    "Check if the meetup URL is still valid on Mazmo's website."
                                )
                            },
                        },
                        "mazmo_parse_error": {
                            "summary": "Mazmo response parse failed",
                            "value": {
                                "detail": (
                                    "Sync failed: Mazmo returned data in an unexpected format. "
                                    "Error: Missing 'date' field in response. "
                                    "This could indicate Mazmo changed their API. Please report this issue."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


def error_504_mazmo_create_meetup() -> ResponsesDict:
    """504 - Mazmo unreachable during meetup creation. Only for POST /meetups/."""
    return {
        504: {
            "description": "Mazmo API timeout",
            "content": {
                "application/json": {
                    "examples": {
                        "mazmo_timeout": {
                            "summary": "Could not connect to Mazmo",
                            "value": {
                                "detail": (
                                    "Cannot create meetup: failed to connect to Mazmo API. "
                                    "This is likely a temporary network issue. Error: Connection timed out. "
                                    "Try again in a few moments, or check if Mazmo is experiencing an outage."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


def error_504_mazmo_sync() -> ResponsesDict:
    """504 - Mazmo unreachable during sync. Only for POST /meetups/{id}/sync."""
    return {
        504: {
            "description": "Mazmo API timeout",
            "content": {
                "application/json": {
                    "examples": {
                        "mazmo_timeout": {
                            "summary": "Could not connect to Mazmo",
                            "value": {
                                "detail": (
                                    "Sync failed: could not connect to Mazmo API. "
                                    "This is likely a temporary network issue. Error: Connection timed out. "
                                    "Try again in a few moments."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


def error_504_mazmo_create_guest() -> ResponsesDict:
    """504 - Mazmo unreachable during guest creation. Only for POST /organizations/{org_id}/guests/mazmo."""
    return {
        504: {
            "description": "Mazmo API timeout",
            "content": {
                "application/json": {
                    "examples": {
                        "mazmo_timeout": {
                            "summary": "Could not connect to Mazmo",
                            "value": {
                                "detail": (
                                    "Cannot create guest: failed to connect to Mazmo API. "
                                    "Error: Connection timed out. Try again in a few moments."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


def error_409_weather_not_ready() -> ResponsesDict:
    """409 - The meetup cannot be refreshed yet. Only for POST /meetups/{id}/weather/refresh."""
    return {
        409: {
            "description": "Weather cannot be refreshed",
            "content": {
                "application/json": {
                    "examples": {
                        "no_location": {
                            "summary": "The meetup has no coordinates",
                            "value": {"detail": WEATHER_REFRESH_NO_LOCATION_DETAIL},
                        },
                        "too_early": {
                            "summary": "The event has not finished or the provider has not published the hours yet",
                            "value": {"detail": weather_too_early_detail(WEATHER_TOO_EARLY_EXAMPLE_READY_AT)},
                        },
                    }
                }
            },
        }
    }


def error_502_weather_provider() -> ResponsesDict:
    """502 - Open-Meteo failed or had no data. Only for POST /meetups/{id}/weather/refresh."""
    return {
        502: {
            "description": "Weather provider error",
            "content": {
                "application/json": {
                    "examples": {
                        "no_data": {
                            "summary": "The provider answered without data for that place and time",
                            "value": {"detail": WEATHER_NO_DATA_DETAIL},
                        },
                        "unavailable": {
                            "summary": "The provider returned an error or unreadable data",
                            "value": {"detail": WEATHER_UNAVAILABLE_DETAIL},
                        },
                    }
                }
            },
        }
    }


def error_504_weather_timeout() -> ResponsesDict:
    """504 - Open-Meteo did not respond in time. Only for POST /meetups/{id}/weather/refresh."""
    return {
        504: {
            "description": "Weather provider timed out",
            "content": {
                "application/json": {
                    "examples": {
                        "timeout": {
                            "summary": "The provider did not respond in time",
                            "value": {"detail": WEATHER_TIMEOUT_DETAIL},
                        },
                    }
                }
            },
        }
    }
