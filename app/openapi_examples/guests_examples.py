"""
OpenAPI examples for guests router endpoints.

Every route is scoped to an organization: a guest of another
organization answers 404, the same as one that does not exist.

Endpoints:
  POST  /organizations/{org_id}/guests/mazmo                          - Create a guest by Mazmo username
  POST  /organizations/{org_id}/guests/manual                         - Create a guest without a Mazmo account
  GET   /organizations/{org_id}/guests/                               - List the org's guests, optional ?q= search
  POST  /organizations/{org_id}/guests/refresh-mazmo                  - Refresh the org's Mazmo-linked guests
  GET   /organizations/{org_id}/guests/{guest_id}                     - Get a single guest by internal id
  GET   /organizations/{org_id}/guests/by-mazmo-handle/{mazmo_handle} - Get a single guest by Mazmo handle
  PATCH /organizations/{org_id}/guests/{guest_id}/link-mazmo          - Link an existing guest to a Mazmo account
  PATCH /organizations/{org_id}/guests/{guest_id}/unlink-mazmo        - Unlink a guest's Mazmo account
  PATCH /organizations/{org_id}/guests/{guest_id}                     - Edit displayname/instagram_username/phone
  POST  /organizations/{org_id}/guests/{keep_id}/merge                - Merge another guest of the org into this one
  GET   /organizations/{org_id}/guests/{guest_id}/displayname-history - Get a guest's displayname history

Ban management lives in the organizations router:
  GET   /organizations/{org_id}/guests/banned
  PATCH /organizations/{org_id}/guests/{id}/ban
  PATCH /organizations/{org_id}/guests/{id}/unban
"""

from typing import Any

from app.openapi_examples._constants import (
    GUEST_MANUAL,
    GUEST_NORMAL,
    GUEST_NORMAL_2,
    TIMESTAMP_2024_03_15,
    TIMESTAMP_2024_03_20,
    TIMESTAMP_2024_03_23,
)
from app.openapi_examples._error_responses import (
    ResponsesDict,
    error_401_invalid_credentials,
    error_403_not_approved,
    error_404_guest,
    error_404_guest_mazmo_handle,
    error_404_mazmo_username_not_found,
    error_404_org,
    error_409_guest_already_exists,
    error_422_validation_username,
    error_504_mazmo_create_guest,
    merge_error_responses,
)

# -- Errors specific to guest routes --


def _error_409_phone_taken() -> ResponsesDict:
    """409 - Another guest of the org has this phone: the client can offer to merge them."""
    return {
        409: {
            "description": "Phone belongs to another guest of the org",
            "content": {
                "application/json": {
                    "examples": {
                        "phone_taken": {
                            "summary": "Another guest of this organization has the number",
                            "value": {"detail": {"code": "phone_taken", "guest_id": GUEST_NORMAL_2["id"]}},
                        },
                    }
                }
            },
        }
    }


def _error_422_invalid_phone() -> ResponsesDict:
    """422 - The phone cannot be normalized to a usable number."""
    return {
        422: {
            "description": "Invalid phone",
            "content": {
                "application/json": {
                    "examples": {
                        "invalid_phone": {
                            "summary": "Not a usable number (for example, a 15 without area code)",
                            "value": {"detail": "invalid_phone"},
                        },
                    }
                }
            },
        }
    }


def _error_422_invalid_telegram() -> ResponsesDict:
    """422 - The Telegram handle breaks Telegram's rules."""
    return {
        422: {
            "description": "Invalid Telegram handle",
            "content": {
                "application/json": {
                    "examples": {
                        "invalid_telegram": {
                            "summary": "Not a Telegram username (a-z, 0-9 and _, 5 to 32 characters)",
                            "value": {"detail": "invalid_telegram"},
                        },
                    }
                }
            },
        }
    }


def _error_409_mazmo_taken() -> ResponsesDict:
    """409 - The Mazmo account is another guest's: the client can offer to merge them."""
    return {
        409: {
            "description": "Mazmo account belongs to another guest of the org",
            "content": {
                "application/json": {
                    "examples": {
                        "mazmo_taken": {
                            "summary": "Another guest of this organization has the account",
                            "value": {"detail": {"code": "mazmo_taken", "guest_id": GUEST_NORMAL["id"]}},
                        },
                    }
                }
            },
        }
    }


def _error_409_already_linked() -> ResponsesDict:
    """409 - The guest already has a Mazmo account."""
    return {
        409: {
            "description": "Guest already linked",
            "content": {
                "application/json": {
                    "examples": {
                        "already_linked": {
                            "summary": "The guest is already linked",
                            "value": {
                                "detail": (
                                    "Cannot link: guest 'Juan El Fiestero' (id=e5f6a7b8-c9d0-1234-efab-345678901234) "
                                    "is already linked to Mazmo handle '@fiestero_feliz'. Unlink first via PATCH "
                                    "/organizations/{org_id}/guests/e5f6a7b8-c9d0-1234-efab-345678901234/unlink-mazmo "
                                    "if you need to change it."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


def _error_409_unlink_blocked() -> ResponsesDict:
    """409 - The guest is not linked, or has an active ban that the unlink would let them evade."""
    guest_id = "e5f6a7b8-c9d0-1234-efab-345678901234"
    return {
        409: {
            "description": "Guest not linked, or banned",
            "content": {
                "application/json": {
                    "examples": {
                        "not_linked": {
                            "summary": "The guest has no Mazmo account",
                            "value": {
                                "detail": (
                                    f"Cannot unlink: guest 'Juan El Fiestero' (id={guest_id}) "
                                    "is not linked to a Mazmo account."
                                )
                            },
                        },
                        "banned": {
                            "summary": "The guest has an active ban in this organization",
                            "value": {
                                "detail": (
                                    f"Cannot unlink: guest 'Juan El Fiestero' (id={guest_id}) has an active ban "
                                    "in this organization (reason: 'acoso en la puerta'). Unlinking is blocked "
                                    "because it would free Mazmo handle '@fiestero_feliz' to be re-registered via "
                                    "POST /organizations/{org_id}/guests/mazmo as a brand-new, unbanned guest. "
                                    "If you genuinely need to unlink, first unban them via "
                                    f"PATCH /organizations/{{org_id}}/guests/{guest_id}/unban, then retry."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


def _error_409_merge_conflict() -> ResponsesDict:
    """409 - The merge would have to pick between two Mazmo accounts or two phones."""
    return {
        409: {
            "description": "Both guests have a different Mazmo account or phone",
            "content": {
                "application/json": {
                    "examples": {
                        "merge_conflict": {
                            "summary": "Both guests have a different Mazmo account",
                            "value": {"detail": {"code": "merge_conflict", "field": "mazmo_user_id"}},
                        },
                    }
                }
            },
        }
    }


def _error_422_same_guest() -> ResponsesDict:
    """422 - keep and absorb are the same guest."""
    return {
        422: {
            "description": "Same guest",
            "content": {
                "application/json": {
                    "examples": {
                        "same_guest": {
                            "summary": "absorb_id is the guest in the path",
                            "value": {
                                "detail": (
                                    "Cannot merge: keep and absorb are the same guest "
                                    "(id=e5f6a7b8-c9d0-1234-efab-345678901234). "
                                    "Pick the duplicate guest of this organization as absorb_id."
                                )
                            },
                        },
                    }
                }
            },
        }
    }


# -- POST /organizations/{org_id}/guests/mazmo -----------------------------------------

CREATE_MAZMO_GUEST_REQUEST_EXAMPLES: dict[str, Any] = {
    "by_username": {
        "summary": "Look up by Mazmo handle",
        "description": "Staff knows the handle but not the numeric ID",
        "value": {"username": "cindydark"},
    },
    "with_instagram": {
        "summary": "Look up by Mazmo handle, with Instagram",
        "value": {"username": "cindydark", "instagram_username": "cindy.dark"},
    },
}


def _error_403_contact_admin_only() -> dict[int | str, dict[str, Any]]:
    return {
        403: {
            "description": "Writing contact data takes guests:contact, or contact:edit for an API token",
            "content": {
                "application/json": {
                    "examples": {
                        "contact_admin_only": {
                            "summary": "Phone, Instagram or Telegram sent without guests:contact or contact:edit",
                            "value": {"detail": "contact_admin_only"},
                        }
                    }
                }
            },
        }
    }


CREATE_MAZMO_GUEST_RESPONSES: dict[int | str, dict[str, Any]] = {
    201: {
        "description": "Guest created from Mazmo profile",
        "content": {
            "application/json": {
                "examples": {
                    "created": {
                        "summary": "Guest successfully registered from Mazmo lookup",
                        "value": GUEST_NORMAL,
                    },
                }
            }
        },
    },
    **merge_error_responses(
        error_401_invalid_credentials(),
        error_403_not_approved(),
        _error_403_contact_admin_only(),
        error_404_mazmo_username_not_found(),
        error_409_guest_already_exists(),
        error_422_validation_username(),
        error_504_mazmo_create_guest(),
        error_404_org(),
    ),
}

# -- POST /organizations/{org_id}/guests/manual ----------------------------------------

CREATE_MANUAL_GUEST_REQUEST_EXAMPLES: dict[str, Any] = {
    "basic": {
        "summary": "Guest without a Mazmo account",
        "description": "Someone at the door who doesn't have a Mazmo profile",
        "value": {"displayname": "Recien Llegado Sin Mazmo"},
    },
    "with_instagram": {
        "summary": "With Instagram handle",
        "value": {"displayname": "Recien Llegado Sin Mazmo", "instagram_username": "recien.llegado"},
    },
}

CREATE_MANUAL_GUEST_RESPONSES: dict[int | str, dict[str, Any]] = {
    201: {
        "description": "Guest created without a Mazmo account",
        "content": {
            "application/json": {
                "examples": {
                    "created": {
                        "summary": "Manual guest successfully registered",
                        "value": GUEST_MANUAL,
                    },
                }
            }
        },
    },
    **merge_error_responses(
        error_401_invalid_credentials(),
        error_403_not_approved(),
        _error_403_contact_admin_only(),
        error_404_org(),
    ),
}

# -- GET /organizations/{org_id}/guests/ -----------------------------------------------

LIST_GUESTS_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "The organization's guests (no ban context)",
        "content": {
            "application/json": {
                "examples": {
                    "guests_list": {
                        "summary": "Guests of this organization",
                        "description": "Identity only - ban status is org-scoped and not included here",
                        "value": {
                            "total": 2,
                            "guests": [GUEST_NORMAL_2, GUEST_NORMAL],
                        },
                    },
                    "empty": {
                        "summary": "No guests yet",
                        "description": "No guests until a meetup is synced or a guest is registered",
                        "value": {"total": 0, "guests": []},
                    },
                }
            }
        },
    },
    **merge_error_responses(
        error_401_invalid_credentials(),
        error_403_not_approved(),
        error_404_org(),
    ),
}

# -- POST /organizations/{org_id}/guests/refresh-mazmo ---------------------------------

REFRESH_MAZMO_GUESTS_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Refresh completed",
        "content": {
            "application/json": {
                "examples": {
                    "all_found": {
                        "summary": "Every linked guest refreshed",
                        "value": {"total": 312, "refreshed": 312, "not_found": 0},
                    },
                    "some_missing": {
                        "summary": "Mazmo left some guests out",
                        "description": "not_found guests keep their previous data",
                        "value": {"total": 312, "refreshed": 309, "not_found": 3},
                    },
                }
            }
        },
    },
    **merge_error_responses(
        error_401_invalid_credentials(),
        error_403_not_approved(),
        error_404_org(),
    ),
    502: {
        "description": "Mazmo API error",
        "content": {
            "application/json": {
                "examples": {
                    "mazmo_api_error": {
                        "summary": "Mazmo returned an HTTP error",
                        "value": {
                            "detail": (
                                "Cannot refresh guests: Mazmo API returned HTTP error 503. "
                                "No guest data was changed. Try again in a few minutes."
                            )
                        },
                    },
                }
            }
        },
    },
    504: {
        "description": "Mazmo API timeout",
        "content": {
            "application/json": {
                "examples": {
                    "mazmo_timeout": {
                        "summary": "Could not connect to Mazmo",
                        "value": {
                            "detail": (
                                "Cannot refresh guests: could not connect to Mazmo API. "
                                "Error: Connection timed out. No guest data was changed. Try again in a few moments."
                            )
                        },
                    },
                }
            }
        },
    },
}

# -- GET /organizations/{org_id}/guests/{guest_id} -------------------------------------

GET_GUEST_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Guest found",
        "content": {
            "application/json": {
                "examples": {
                    "guest": {
                        "summary": "Guest identity",
                        "description": "Ban status is not included - check org-scoped endpoints for ban info",
                        "value": GUEST_NORMAL,
                    },
                }
            }
        },
    },
    **merge_error_responses(
        error_401_invalid_credentials(),
        error_403_not_approved(),
        error_404_guest(),
    ),
}

# -- GET /organizations/{org_id}/guests/by-mazmo-handle/{mazmo_handle} -----------------

GET_GUEST_BY_MAZMO_HANDLE_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Guest found",
        "content": {
            "application/json": {
                "examples": {
                    "guest": {
                        "summary": "Guest identity",
                        "value": GUEST_NORMAL,
                    },
                }
            }
        },
    },
    **merge_error_responses(
        error_401_invalid_credentials(),
        error_403_not_approved(),
        error_404_guest_mazmo_handle(),
    ),
}

# -- PATCH /organizations/{org_id}/guests/{guest_id}/link-mazmo ------------------------

LINK_MAZMO_REQUEST_EXAMPLES: dict[str, Any] = {
    "link": {
        "summary": "Link to a Mazmo account",
        "value": {"username": "cindydark"},
    },
}

LINK_MAZMO_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Guest linked to Mazmo",
        "content": {
            "application/json": {
                "examples": {
                    "linked": {
                        "summary": "Guest now has a Mazmo account attached",
                        "value": GUEST_NORMAL,
                    },
                }
            }
        },
    },
    **merge_error_responses(
        error_401_invalid_credentials(),
        error_403_not_approved(),
        error_404_guest(),
        error_404_mazmo_username_not_found(),
        _error_409_already_linked(),
        _error_409_mazmo_taken(),
        error_504_mazmo_create_guest(),
    ),
}

# -- PATCH /organizations/{org_id}/guests/{guest_id}/unlink-mazmo ----------------------

UNLINK_MAZMO_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Guest unlinked from Mazmo",
        "content": {
            "application/json": {
                "examples": {
                    "unlinked": {
                        "summary": "Guest no longer has a Mazmo account attached",
                        "value": GUEST_MANUAL,
                    },
                }
            }
        },
    },
    **merge_error_responses(
        error_401_invalid_credentials(),
        error_403_not_approved(),
        error_404_guest(),
        _error_409_unlink_blocked(),
    ),
}

# -- PATCH /organizations/{org_id}/guests/{guest_id} -----------------------------------

UPDATE_GUEST_REQUEST_EXAMPLES: dict[str, Any] = {
    "update_name": {
        "summary": "Fix a typo in the display name",
        "value": {"displayname": "Nombre Corregido"},
    },
    "add_instagram": {
        "summary": "Add an Instagram handle after the fact",
        "value": {"instagram_username": "nuevo.handle"},
    },
    "clear_instagram": {
        "summary": "Remove the Instagram handle",
        "description": "Sending instagram_username as null clears it. Omitting the key entirely leaves it untouched.",
        "value": {"instagram_username": None},
    },
    "set_phone": {
        "summary": "Set the phone, in any format",
        "description": "Stored as E.164; Argentine mobiles always as +549... Sending phone as null clears it.",
        "value": {"phone": "011 15 4444-5555"},
    },
    "set_telegram": {
        "summary": "Set the Telegram handle, with or without @ or t.me link",
        "description": "Stored lowercase without @. Sending telegram_username as null clears it.",
        "value": {"telegram_username": "@Nuevo_Handle"},
    },
}


UPDATE_GUEST_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Guest updated",
        "content": {
            "application/json": {
                "examples": {
                    "updated": {
                        "summary": "Guest identity after the edit",
                        "value": GUEST_NORMAL,
                    },
                }
            }
        },
    },
    **merge_error_responses(
        error_401_invalid_credentials(),
        error_403_not_approved(),
        _error_403_contact_admin_only(),
        error_404_guest(),
        _error_409_phone_taken(),
        _error_422_invalid_phone(),
        _error_422_invalid_telegram(),
    ),
}

# -- POST /organizations/{org_id}/guests/{keep_id}/merge -----------------------------

MERGE_GUESTS_REQUEST_EXAMPLES: dict[str, Any] = {
    "merge_sync_duplicate": {
        "summary": "Merge the guest the sync created into the one from the website",
        "value": {"absorb_id": GUEST_NORMAL["id"]},
    },
}

MERGE_GUESTS_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Guests merged; returns the kept guest",
        "content": {
            "application/json": {
                "examples": {
                    "merged": {
                        "summary": "The kept guest, now with the Mazmo account and the phone",
                        "value": {**GUEST_MANUAL, "mazmo_user_id": 12345, "mazmo_handle": "fiestero_feliz"},
                    },
                }
            }
        },
    },
    **merge_error_responses(
        error_401_invalid_credentials(),
        error_403_not_approved(),
        error_404_guest(),
        _error_409_merge_conflict(),
        _error_422_same_guest(),
    ),
}

# -- GET /organizations/{org_id}/guests/{guest_id}/displayname-history -----------------

GET_DISPLAYNAME_HISTORY_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Guest's full displayname history, newest first",
        "content": {
            "application/json": {
                "examples": {
                    "history": {
                        "summary": "A guest whose name changed twice",
                        "value": {
                            "total": 3,
                            "history": [
                                {
                                    "displayname": "Juan P.",
                                    "source": "SYNC",
                                    "recorded_at": TIMESTAMP_2024_03_23,
                                    "actor": None,
                                    "actor_token": None,
                                },
                                {
                                    "displayname": "Juan Perez",
                                    "source": "MANUAL_EDIT",
                                    "recorded_at": TIMESTAMP_2024_03_20,
                                    "actor": {"id": 2, "username": "carlos_staff"},
                                    "actor_token": None,
                                },
                                {
                                    "displayname": "Juan",
                                    "source": "SYNC",
                                    "recorded_at": TIMESTAMP_2024_03_15,
                                    "actor": None,
                                    "actor_token": None,
                                },
                            ],
                        },
                    },
                }
            }
        },
    },
    **merge_error_responses(
        error_401_invalid_credentials(),
        error_403_not_approved(),
        error_404_guest(),
    ),
}
