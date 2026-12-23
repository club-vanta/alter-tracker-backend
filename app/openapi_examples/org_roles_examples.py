"""
OpenAPI examples for the org roles router.

Endpoints:
  GET    /organizations/{org_id}/roles            - The permission catalog and the org's roles
  POST   /organizations/{org_id}/roles            - Create a custom role
  PATCH  /organizations/{org_id}/roles/{role_id}  - Rename a role or replace its permissions
  DELETE /organizations/{org_id}/roles/{role_id}  - Delete a custom role nobody has
"""

from typing import Any

from app.core.permissions import PERMISSIONS, in_catalog_order
from app.openapi_examples._constants import (
    ALL_PERMISSIONS,
    ORG_UUID,
    ROLE_ADMIN_UUID,
    ROLE_CUSTOM_UUID,
    ROLE_STAFF_UUID,
)
from app.openapi_examples._error_responses import (
    ResponsesDict,
    error_401_invalid_credentials,
    error_403_missing_permission,
    error_404_org,
    merge_error_responses,
)

ROLE_ADMIN = {
    "id": ROLE_ADMIN_UUID,
    "name": "Admin",
    "system_key": "ADMIN",
    "permissions": ALL_PERMISSIONS,
    "member_count": 1,
    "editable": False,
    "deletable": False,
}

ROLE_STAFF = {
    "id": ROLE_STAFF_UUID,
    "name": "Staff",
    "system_key": "STAFF",
    "permissions": ["door:checkin", "guests:edit", "meetups:import"],
    "member_count": 4,
    "editable": True,
    "deletable": False,
}

ROLE_CUSTOM = {
    "id": ROLE_CUSTOM_UUID,
    "name": "Caja",
    "system_key": None,
    "permissions": ["door:checkin", "payments:manage"],
    "member_count": 2,
    "editable": True,
    "deletable": True,
}

CATALOG = [
    {
        "key": permission.value,
        "group": spec.group.value,
        "reserved_for_admin": spec.reserved_for_admin,
        "requires": [required.value for required in in_catalog_order(spec.requires)],
    }
    for permission, spec in PERMISSIONS.items()
]


def _entry(code: int, description: str, examples: dict[str, tuple[str, str]]) -> ResponsesDict:
    """One response whose examples are {key: (summary, detail)}."""
    return {
        code: {
            "description": description,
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


_ROLE_NOT_FOUND = _entry(
    404,
    "Role not found in this organization",
    {
        "role_not_found": (
            "No such role in this organization (a role of another org answers the same)",
            f"Cannot find role {ROLE_CUSTOM_UUID} in organization {ORG_UUID}. "
            f"List the organization's roles with GET /organizations/{ORG_UUID}/roles to find the correct id.",
        )
    },
)

_NAME_TAKEN = (
    "Another role of the org has that name (case ignored)",
    f"Cannot create role 'caja': role 'Caja' of organization {ORG_UUID} already has that name "
    "(names ignore case). Choose another name.",
)

_INVALID_PERMISSIONS = _entry(
    422,
    "Permissions break a rule of the catalog",
    {
        "reserved": (
            "A permission reserved for the Admin role",
            "Cannot create role 'Caja': only the Admin role can have members:manage. Remove it from permissions.",
        ),
        "missing_requires": (
            "A permission without the permissions it needs",
            "Cannot create role 'Caja': guests:merge cannot be on without guests:contact. "
            "Add guests:contact or remove guests:merge.",
        ),
    },
)

_ESCALATION = _entry(
    403,
    "The role would grant what the editor lacks",
    {
        "escalation": (
            "The editor's role lacks a permission the write grants",
            "Cannot create role 'Caja': your own role lacks stats:view, so you cannot grant it. "
            "Ask an organization admin to make this change.",
        )
    },
)

_COMMON_ERRORS = (error_403_missing_permission(),)


# -- GET /organizations/{org_id}/roles -------------------------------------------

LIST_ROLES_RESPONSES: ResponsesDict = {
    200: {
        "description": "The permission catalog and the roles of the organization",
        "content": {
            "application/json": {
                "examples": {
                    "roles": {
                        "summary": "Admin, Staff and a custom role",
                        "value": {"permissions": CATALOG, "roles": [ROLE_ADMIN, ROLE_STAFF, ROLE_CUSTOM]},
                    }
                }
            }
        },
    },
    **error_401_invalid_credentials(),
    **merge_error_responses(*_COMMON_ERRORS, error_404_org()),
}

# -- POST /organizations/{org_id}/roles ------------------------------------------

CREATE_ROLE_REQUEST_EXAMPLES: dict[str, Any] = {
    "cashier": {
        "summary": "A role that checks in and charges",
        "value": {"name": "Caja", "permissions": ["door:checkin", "payments:manage"]},
    },
    "empty": {"summary": "A role with no permissions yet", "value": {"name": "Puerta"}},
}

CREATE_ROLE_RESPONSES: ResponsesDict = {
    201: {
        "description": "Role created",
        "content": {
            "application/json": {"examples": {"created": {"summary": "New custom role", "value": ROLE_CUSTOM}}}
        },
    },
    **error_401_invalid_credentials(),
    **merge_error_responses(
        *_COMMON_ERRORS,
        _ESCALATION,
        error_404_org(),
        _entry(
            409,
            "The name is taken, or the org has the most custom roles",
            {
                "name_taken": _NAME_TAKEN,
                "too_many_roles": (
                    "The org already has 20 custom roles",
                    f"Cannot create role 'Caja': organization {ORG_UUID} already has 20 custom roles, the most it "
                    "can have. Delete a role it no longer uses first.",
                ),
            },
        ),
        _INVALID_PERMISSIONS,
    ),
}

# -- PATCH /organizations/{org_id}/roles/{role_id} -------------------------------

UPDATE_ROLE_REQUEST_EXAMPLES: dict[str, Any] = {
    "permissions": {
        "summary": "Replace the permissions (the whole list the role keeps)",
        "value": {"permissions": ["door:checkin", "payments:manage", "door:guest_type"]},
    },
    "rename": {"summary": "Rename a custom role", "value": {"name": "Caja y puerta"}},
}

UPDATE_ROLE_RESPONSES: ResponsesDict = {
    200: {
        "description": "Role updated, or unchanged",
        "content": {"application/json": {"examples": {"updated": {"summary": "Updated role", "value": ROLE_CUSTOM}}}},
    },
    **error_401_invalid_credentials(),
    **merge_error_responses(
        *_COMMON_ERRORS,
        _ESCALATION,
        _ROLE_NOT_FOUND,
        _entry(
            409,
            "Admin is not editable, Staff keeps its name, or the name is taken",
            {
                "admin_not_editable": (
                    "The Admin role always has every permission",
                    "Cannot update role 'Admin': the Admin role always has every permission and cannot be edited. "
                    "Create a custom role, or edit Staff, to give other members more permissions.",
                ),
                "system_name": (
                    "Staff cannot be renamed",
                    "Cannot update role 'Staff': system roles keep their name. "
                    "Create a custom role to use the name 'Puerta'.",
                ),
                "name_taken": _NAME_TAKEN,
            },
        ),
        _INVALID_PERMISSIONS,
    ),
}

# -- DELETE /organizations/{org_id}/roles/{role_id} ------------------------------

DELETE_ROLE_RESPONSES: ResponsesDict = {
    # A 204 has no content: it goes beside merge_error_responses, not in it.
    204: {"description": "Role deleted"},
    **error_401_invalid_credentials(),
    **merge_error_responses(
        *_COMMON_ERRORS,
        _ROLE_NOT_FOUND,
        _entry(
            409,
            "A system role, or a role members still have",
            {
                "system_role": (
                    "Admin and Staff are never deleted",
                    "Cannot delete role 'Staff': Admin and Staff are system roles and every organization keeps them.",
                ),
                "has_members": (
                    "Members still have the role",
                    f"Cannot delete role 'Caja': 2 members of organization {ORG_UUID} still have it. "
                    f"Give them another role first with PATCH /organizations/{ORG_UUID}/members/{{user_id}}.",
                ),
            },
        ),
    ),
}
