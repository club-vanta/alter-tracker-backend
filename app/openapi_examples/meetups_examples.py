"""
OpenAPI examples for meetups router endpoints.

Endpoints:
  POST  /organizations/{org_id}/meetups/
  GET   /organizations/{org_id}/meetups/
  GET   /organizations/{org_id}/meetups/{id}
  POST  /organizations/{org_id}/meetups/{id}/sync
  GET   /organizations/{org_id}/meetups/{id}/guests
  POST  /organizations/{org_id}/meetups/{id}/guests/{guest_id}/add-walkin
  POST  /organizations/{org_id}/meetups/{id}/guests/{guest_id}/checkin
  PATCH /organizations/{org_id}/meetups/{id}/guests/{guest_id}/undo-checkin
  PATCH /organizations/{org_id}/meetups/{id}/location
  GET   /organizations/{org_id}/meetups/{id}/weather
  POST  /organizations/{org_id}/meetups/{id}/weather/refresh
  PATCH /organizations/{org_id}/meetups/{id}/finalize
  PATCH /organizations/{org_id}/meetups/{id}/unfinalize
"""

from typing import Any

from app.openapi_examples._constants import (
    CHECKIN_RESPONSE_EXAMPLE,
    GUEST_IN_ORG_BANNED,
    GUEST_IN_ORG_NOT_BANNED,
    GUEST_NORMAL_2,
    MEETUP_EXAMPLE,
    MEETUP_EXAMPLE_2,
    MEETUP_EXAMPLE_FINALIZED,
    MEETUP_EXAMPLE_PAID,
    MEETUP_EXAMPLE_WITH_LOCATION,
    MEETUP_GUEST_VENDOR_EXAMPLE,
    MEETUP_GUEST_WALKIN,
    MEETUP_STATS_EXAMPLE,
    PAYMENT_RESPONSE_EXAMPLE,
    RSVP_ARRIVED,
    RSVP_NOT_ARRIVED,
    SYNC_RESPONSE_EXAMPLE,
)
from app.openapi_examples._error_responses import (
    error_401_invalid_credentials,
    error_403_missing_permission,
    error_403_not_approved,
    error_404_guest,
    error_404_meetup,
    error_404_rsvp,
    error_409_already_checked_in,
    error_409_already_paid,
    error_409_checkin_payment_required,
    error_409_duplicate_meetup,
    error_409_meetup_finalized,
    error_409_meetup_not_finalized,
    error_409_not_checked_in,
    error_409_not_paid,
    error_409_payment_already_disabled,
    error_409_payment_already_enabled,
    error_409_payment_not_required,
    error_409_walkin_already_rsvped,
    error_409_weather_not_ready,
    error_422_validation_guest_type,
    error_422_validation_location,
    error_422_validation_reason,
    error_422_validation_url,
    error_502_mazmo_create_meetup,
    error_502_mazmo_sync,
    error_502_weather_provider,
    error_504_mazmo_create_meetup,
    error_504_mazmo_sync,
    error_504_weather_timeout,
    merge_error_responses,
)

# ── POST /meetups/ ────────────────────────────────────────────────────────────

CREATE_MEETUP_REQUEST_EXAMPLES: dict[str, Any] = {
    "new_meetup": {
        "summary": "Create a new meetup",
        "description": "Link a Mazmo event to track attendance",
        "value": {
            "name": "Alter Córdoba - Marzo 2024",
            "mazmo_meetup_url": "https://mazmo.net/eventos-reuniones-argentina/alter-cordoba-4217",
        },
    },
    "new_paid_meetup": {
        "summary": "Create a new paid-entrance meetup",
        "description": "requires_payment=true blocks check-in until an org admin marks each guest as paid",
        "value": {
            "name": "Alter Buenos Aires - Abril 2024 (Pago)",
            "mazmo_meetup_url": "https://mazmo.net/eventos-reuniones-argentina/alter-bsas-paid-4321",
            "requires_payment": True,
        },
    },
}

CREATE_MEETUP_RESPONSES: dict[int | str, dict[str, Any]] = {
    201: {
        "description": "Meetup created",
        "content": {
            "application/json": {
                "examples": {
                    "created": {
                        "summary": "Meetup created successfully",
                        "description": "The date is fetched from Mazmo automatically",
                        "value": MEETUP_EXAMPLE,
                    },
                }
            }
        },
    },
    **error_401_invalid_credentials(),
    **error_403_not_approved(),
    **error_409_duplicate_meetup(),
    **error_422_validation_url(),
    **error_502_mazmo_create_meetup(),
    **error_504_mazmo_create_meetup(),
}

# ── GET /meetups/ ─────────────────────────────────────────────────────────────

LIST_MEETUPS_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "All meetups",
        "content": {
            "application/json": {
                "examples": {
                    "meetups_list": {
                        "summary": "Multiple meetups",
                        "description": "Ordered by date descending (newest first)",
                        "value": {
                            "total": 2,
                            "meetups": [MEETUP_EXAMPLE_2, MEETUP_EXAMPLE],
                        },
                    },
                    "empty": {
                        "summary": "No meetups yet",
                        "value": {"total": 0, "meetups": []},
                    },
                }
            }
        },
    },
    **error_401_invalid_credentials(),
    **error_403_not_approved(),
}

# ── GET /meetups/{id} ─────────────────────────────────────────────────────────

GET_MEETUP_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Meetup found",
        "content": {
            "application/json": {
                "examples": {
                    "meetup": {
                        "summary": "Single meetup",
                        "value": MEETUP_EXAMPLE,
                    },
                }
            }
        },
    },
    **error_401_invalid_credentials(),
    **error_403_not_approved(),
    **error_404_meetup(),
}

# ── POST /meetups/{id}/sync ───────────────────────────────────────────────────

SYNC_MEETUP_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Sync completed",
        "content": {
            "application/json": {
                "examples": {
                    "sync_result": {
                        "summary": "Typical sync result",
                        "description": "5 new RSVPs, 12 already in DB",
                        "value": SYNC_RESPONSE_EXAMPLE,
                    },
                    "no_new": {
                        "summary": "No new RSVPs",
                        "description": "All RSVPs already synced",
                        "value": {"inserted": 0, "skipped": 17, "total_in_db": 17},
                    },
                    "first_sync": {
                        "summary": "First sync of a meetup",
                        "description": "All RSVPs are new",
                        "value": {"inserted": 25, "skipped": 0, "total_in_db": 25},
                    },
                }
            }
        },
    },
    **error_401_invalid_credentials(),
    **error_403_not_approved(),
    **error_404_meetup(),
    **error_409_meetup_finalized(),
    **error_502_mazmo_sync(),
    **error_504_mazmo_sync(),
}

# ── GET /meetups/{id}/guests ──────────────────────────────────────────────────

LIST_MEETUP_GUESTS_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Guests at this meetup",
        "content": {
            "application/json": {
                "examples": {
                    "guests_list": {
                        "summary": "Mix of arrived and not arrived",
                        "description": "guest.is_banned reflects org-scoped ban status for this event",
                        "value": {
                            "total": 2,
                            "guests": [
                                {"guest": GUEST_IN_ORG_NOT_BANNED, "rsvp": RSVP_ARRIVED, "prior_visits": 4},
                                {
                                    "guest": {**GUEST_NORMAL_2, "is_banned": False},
                                    "rsvp": RSVP_NOT_ARRIVED,
                                    "prior_visits": 0,
                                },
                            ],
                        },
                    },
                    "with_banned_guest": {
                        "summary": "Guest list with a banned attendee",
                        "description": "is_banned=true lets the frontend show a warning at check-in",
                        "value": {
                            "total": 2,
                            "guests": [
                                {"guest": GUEST_IN_ORG_NOT_BANNED, "rsvp": RSVP_ARRIVED, "prior_visits": 4},
                                {"guest": GUEST_IN_ORG_BANNED, "rsvp": RSVP_NOT_ARRIVED, "prior_visits": 2},
                            ],
                        },
                    },
                    "empty": {
                        "summary": "No RSVPs yet",
                        "description": "Sync the meetup to fetch RSVPs from Mazmo",
                        "value": {"total": 0, "guests": []},
                    },
                }
            }
        },
    },
    **error_401_invalid_credentials(),
    **error_403_not_approved(),
    **error_404_meetup(),
}

# ── POST /meetups/{id}/guests/{guest_id}/add-walkin ────────────────────────────

ADD_WALKIN_RESPONSES: dict[int | str, dict[str, Any]] = {
    201: {
        "description": "Walk-in guest added",
        "content": {
            "application/json": {
                "examples": {
                    "walkin_added": {
                        "summary": "Guest added as walk-in",
                        "description": "source=WALKIN (is_walkin=true) tells this RSVP apart from a Mazmo-synced one",
                        "value": MEETUP_GUEST_WALKIN,
                    },
                }
            }
        },
    },
    **error_401_invalid_credentials(),
    **error_403_not_approved(),
    **merge_error_responses(error_404_meetup(), error_404_guest()),
    **error_409_walkin_already_rsvped(),
    **error_409_meetup_finalized(),
}

# ── POST /meetups/{id}/guests/{guest_id}/checkin ───────────────────────────────

CHECKIN_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Guest checked in",
        "content": {
            "application/json": {
                "examples": {
                    "checked_in": {
                        "summary": "Successful check-in",
                        "description": "Returns arrival order and who performed the check-in",
                        "value": CHECKIN_RESPONSE_EXAMPLE,
                    },
                }
            }
        },
    },
    **error_401_invalid_credentials(),
    **error_403_not_approved(),
    **error_404_meetup(),
    **error_404_rsvp(),
    **error_409_already_checked_in(),
    **error_409_checkin_payment_required(),
    **error_409_meetup_finalized(),
}

# ── PATCH /meetups/{id}/guests/{guest_id}/undo-checkin ─────────────────────────

UNDO_CHECKIN_REQUEST_EXAMPLES: dict[str, Any] = {
    "undo_mistake": {
        "summary": "Undo accidental check-in",
        "description": "A reason is required for the audit trail",
        "value": {
            "reason": "Checked in the wrong person by mistake",
        },
    },
}

UNDO_CHECKIN_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Check-in undone",
        "content": {
            "application/json": {
                "examples": {
                    "undone": {
                        "summary": "Check-in reversed",
                        "description": "Guest is back to not-arrived state",
                        "value": GUEST_IN_ORG_NOT_BANNED,
                    },
                }
            }
        },
    },
    **error_401_invalid_credentials(),
    **error_403_not_approved(),
    **error_404_meetup(),
    **error_404_rsvp(),
    **error_409_not_checked_in(),
    **error_422_validation_reason(),
}

# ── PATCH /meetups/{id}/guests/{guest_id}/payment ──────────────────────────────

MARK_PAYMENT_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Guest marked as paid",
        "content": {
            "application/json": {
                "examples": {
                    "paid": {
                        "summary": "Payment recorded",
                        "description": "Returns who marked the payment and when",
                        "value": PAYMENT_RESPONSE_EXAMPLE,
                    },
                }
            }
        },
    },
    **error_401_invalid_credentials(),
    **error_403_not_approved(),
    **error_404_meetup(),
    **error_404_rsvp(action="mark payment"),
    **error_409_already_paid(),
    **error_409_meetup_finalized(),
    **error_409_payment_not_required(),
}

# ── PATCH /meetups/{id}/guests/{guest_id}/payment/undo ─────────────────────────

UNDO_PAYMENT_REQUEST_EXAMPLES: dict[str, Any] = {
    "undo_mistake": {
        "summary": "Undo an accidental payment mark",
        "description": "A reason is required for the audit trail",
        "value": {
            "reason": "Marked the wrong guest as paid by mistake",
        },
    },
}

UNDO_PAYMENT_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Payment mark undone",
        "content": {
            "application/json": {
                "examples": {
                    "undone": {
                        "summary": "Payment mark reversed",
                        "description": "Guest is back to not-paid state",
                        "value": GUEST_NORMAL_2,
                    },
                }
            }
        },
    },
    **error_401_invalid_credentials(),
    **error_403_not_approved(),
    **error_404_meetup(),
    **error_404_rsvp(action="undo payment"),
    **error_409_not_paid(),
    **error_422_validation_reason(),
}

# ── PATCH /meetups/{id}/enable-payment ────────────────────────────────────────

ENABLE_PAYMENT_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Meetup marked as requiring payment",
        "content": {
            "application/json": {
                "examples": {
                    "enabled": {
                        "summary": "Event switched to paid",
                        "description": "Check-in is now blocked for guests without has_paid=true",
                        "value": MEETUP_EXAMPLE_PAID,
                    },
                }
            }
        },
    },
    **error_401_invalid_credentials(),
    **error_403_not_approved(),
    **error_404_meetup(),
    **error_409_meetup_finalized(),
    **error_409_payment_already_enabled(),
}

# ── PATCH /meetups/{id}/disable-payment ───────────────────────────────────────

DISABLE_PAYMENT_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Meetup marked as not requiring payment",
        "content": {
            "application/json": {
                "examples": {
                    "disabled": {
                        "summary": "Event switched to free",
                        "description": "Check-in no longer checks has_paid for this meetup",
                        "value": MEETUP_EXAMPLE,
                    },
                }
            }
        },
    },
    **error_401_invalid_credentials(),
    **error_403_not_approved(),
    **error_404_meetup(),
    **error_409_meetup_finalized(),
    **error_409_payment_already_disabled(),
}

# -- PATCH /meetups/{id}/location ----------------------------------------------

UPDATE_LOCATION_REQUEST_EXAMPLES: dict[str, Any] = {
    "set": {
        "summary": "Set the venue",
        "description": "Label, latitude and longitude are set together",
        "value": {
            "location_label": "Club Vanta, Palermo, Buenos Aires",
            "latitude": -34.5875,
            "longitude": -58.4306,
        },
    },
    "clear": {
        "summary": "Clear the venue",
        "description": "All three fields null removes the location",
        "value": {"location_label": None, "latitude": None, "longitude": None},
    },
}

UPDATE_LOCATION_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Meetup location updated (also allowed on finalized meetups)",
        "content": {
            "application/json": {
                "examples": {
                    "set": {
                        "summary": "Location set",
                        "value": MEETUP_EXAMPLE_WITH_LOCATION,
                    },
                    "cleared": {
                        "summary": "Location cleared",
                        "value": MEETUP_EXAMPLE,
                    },
                }
            }
        },
    },
    **merge_error_responses(
        error_401_invalid_credentials(),
        error_403_missing_permission(),
        error_404_meetup(),
        error_422_validation_location(),
    ),
}

# -- GET /meetups/{id}/weather and POST /meetups/{id}/weather/refresh ----------

WEATHER_EXAMPLE = {
    "avg_temperature": 18.4,
    "avg_apparent_temperature": 17.1,
    "total_precipitation_mm": 0.0,
    "max_wind_kmh": 14.2,
    "rained": False,
    "fetched_at": "2024-03-24T10:15:00Z",
    "source": "open-meteo-historical-forecast",
}

READ_WEATHER_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Weather of the meetup and where it stands",
        "content": {
            "application/json": {
                "examples": {
                    "ok": {
                        "summary": "Weather fetched",
                        "value": {"status": "OK", "weather": WEATHER_EXAMPLE, "ready": True},
                    },
                    "partial": {
                        "summary": "The provider lacked precipitation: null means no data, rained is null too",
                        "value": {
                            "status": "OK",
                            "weather": {**WEATHER_EXAMPLE, "total_precipitation_mm": None, "rained": None},
                            "ready": True,
                        },
                    },
                    "no_location": {
                        "summary": "The meetup has no coordinates",
                        "value": {"status": "NO_LOCATION", "weather": None, "ready": False},
                    },
                    "pending": {
                        "summary": "Located, but the window is not over plus 2 hours",
                        "value": {"status": "PENDING", "weather": None, "ready": False},
                    },
                    "not_fetched": {
                        "summary": "Ready, but no row yet",
                        "value": {"status": "NOT_FETCHED", "weather": None, "ready": True},
                    },
                }
            }
        },
    },
    **merge_error_responses(
        error_401_invalid_credentials(),
        error_403_not_approved(),
        error_404_meetup(),
    ),
}

REFRESH_WEATHER_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Weather fetched again and stored over the previous snapshot",
        "content": {
            "application/json": {"examples": {"refreshed": {"summary": "Refreshed", "value": WEATHER_EXAMPLE}}}
        },
    },
    **merge_error_responses(
        error_401_invalid_credentials(),
        error_403_missing_permission(),
        error_404_meetup(),
        error_409_weather_not_ready(),
        error_502_weather_provider(),
        error_504_weather_timeout(),
    ),
}

# ── PATCH /meetups/{id}/finalize ──────────────────────────────────────────────

FINALIZE_MEETUP_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Meetup finalized",
        "content": {
            "application/json": {
                "examples": {
                    "finalized": {
                        "summary": "Meetup successfully finalized",
                        "description": "No more check-ins or syncs allowed after this",
                        "value": MEETUP_EXAMPLE_FINALIZED,
                    },
                }
            }
        },
    },
    **error_401_invalid_credentials(),
    **error_403_not_approved(),
    **error_404_meetup(),
    **error_409_meetup_finalized(),
}

# ── PATCH /meetups/{id}/unfinalize ────────────────────────────────────────────

UNFINALIZE_MEETUP_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Meetup un-finalized",
        "content": {
            "application/json": {
                "examples": {
                    "unfinalized": {
                        "summary": "Meetup successfully un-finalized",
                        "description": "Check-ins and syncs are allowed again",
                        "value": MEETUP_EXAMPLE,
                    },
                }
            }
        },
    },
    **error_401_invalid_credentials(),
    **error_403_not_approved(),
    **error_404_meetup(),
    **error_409_meetup_not_finalized(),
}

# ── PATCH /meetups/{id}/guests/{guest_id}/type ─────────────────────────────────

UPDATE_GUEST_TYPE_REQUEST_EXAMPLES: dict[str, Any] = {
    "classify_vendor": {
        "summary": "Classify a guest as a vendor",
        "description": "Vendors bring their own stand and are exempt from the payment gate",
        "value": {"guest_type": "VENDOR"},
    },
    "classify_invited": {
        "summary": "Classify a guest as personally invited",
        "description": "Invited guests were personally invited by the organizer and don't pay entry",
        "value": {"guest_type": "INVITED"},
    },
    "revert_to_normal": {
        "summary": "Revert a guest back to normal",
        "description": "Normal guests are subject to the meetup's requires_payment flag like anyone else",
        "value": {"guest_type": "NORMAL"},
    },
}

UPDATE_GUEST_TYPE_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Guest type updated",
        "content": {
            "application/json": {
                "examples": {
                    "updated": {
                        "summary": "Guest reclassified as vendor",
                        "description": "This guest is now exempt from the payment check-in gate",
                        "value": MEETUP_GUEST_VENDOR_EXAMPLE,
                    },
                }
            }
        },
    },
    **error_401_invalid_credentials(),
    **error_403_not_approved(),
    **error_404_meetup(),
    **error_404_rsvp(action="change guest type"),
    **error_409_meetup_finalized(),
    **error_422_validation_guest_type(),
}

# ── GET /meetups/{id}/stats ─────────────────────────────────────────────────

MEETUP_STATS_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Meetup statistics",
        "content": {
            "application/json": {
                "examples": {
                    "stats": {
                        "summary": "Grouped attendance/payment/guest-type stats",
                        "value": MEETUP_STATS_EXAMPLE,
                    },
                }
            }
        },
    },
    **error_401_invalid_credentials(),
    **error_403_not_approved(),
    **error_404_meetup(),
}
