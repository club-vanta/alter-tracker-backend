"""
Changes to the roles and the members of an organization, with their rules and audit events.

Rules (roles spec 6.2, 6.5 and 7.1):

- A role never grants what its editor lacks, and never a permission reserved for ADMIN.
- A permission is saved only together with every permission in its requires.
- The ADMIN role is not edited nor deleted; STAFF is not renamed nor deleted.
- A role with members is not deleted, and an org has at most MAX_CUSTOM_ROLES custom roles.
- No change takes the active admins of an org from one to zero.

Every function adds to the caller's transaction and never commits. The caller takes
lock_org first and commits once: the change and its EventLog are atomic, and two
writes of the same org never interleave (two removals of the last two admins).
Each function checks everything before it changes anything, so a rejected write
leaves nothing pending in the session.
"""

import uuid
from collections.abc import Iterable

from sqlalchemy import func
from sqlmodel import Session, col, select

from app.core.permissions import PERMISSIONS, OrgPermission, in_catalog_order
from app.models.models import EventLog, EventType, OrgRole, OrgRoleRow, User, UserOrganization
from app.services.org_roles import active_admin_ids, get_system_role, resolve_permissions

MAX_CUSTOM_ROLES = 20
_REASON_MAX = 500


class RoleConflictError(Exception):
    """The write breaks a rule of the roles of the org (409)."""


class InvalidRolePermissionsError(Exception):
    """The permissions break a rule of the catalog: reserved, or without their requires (422)."""


class PermissionEscalationError(Exception):
    """The role would grant a permission its editor lacks (403)."""


class RoleNotFoundError(Exception):
    """No such role in the org (404). A role of another org answers the same."""


class LastAdminError(Exception):
    """The change would leave the org without active admins (409)."""


def _event(event_type: EventType, org_id: uuid.UUID, actor_id: int | None, reason: str) -> EventLog:
    if len(reason) > _REASON_MAX:
        reason = reason[: _REASON_MAX - 3] + "..."
    return EventLog(event_type=event_type, org_id=org_id, actor_id=actor_id, reason=reason)


def _names(permissions: Iterable[OrgPermission]) -> str:
    return ", ".join(permission.value for permission in in_catalog_order(permissions))


def _it(permissions: Iterable[OrgPermission]) -> str:
    return "it" if len(set(permissions)) == 1 else "them"


# -- Permissions of a role -------------------------------------------------------


def normalize_permissions(
    requested: Iterable[OrgPermission],
    *,
    editor: frozenset[OrgPermission],
    current: frozenset[OrgPermission] = frozenset(),
    action: str,
) -> list[str]:
    """
    The permissions to store for a role: without repeats, in catalog order.

    editor is what the editor may do; current what the role grants today. Only the
    permissions the write adds must be the editor's: revoking is never escalation.
    action names the write for the error messages, as "create role 'Caja'".
    """
    wanted = set(requested)
    reserved = [permission for permission in wanted if PERMISSIONS[permission].reserved_for_admin]
    if reserved:
        raise InvalidRolePermissionsError(
            f"Cannot {action}: only the Admin role can have {_names(reserved)}. "
            f"Remove {_it(reserved)} from permissions."
        )
    missing = {required for permission in wanted for required in PERMISSIONS[permission].requires - wanted}
    if missing:
        needing = [permission for permission in wanted if PERMISSIONS[permission].requires & missing]
        raise InvalidRolePermissionsError(
            f"Cannot {action}: {_names(needing)} cannot be on without {_names(missing)}. "
            f"Add {_names(missing)} or remove {_names(needing)}."
        )
    beyond = (wanted - current) - editor
    if beyond:
        raise PermissionEscalationError(
            f"Cannot {action}: your own role lacks {_names(beyond)}, so you cannot grant {_it(beyond)}. "
            "Ask an organization admin to make this change."
        )
    return [permission.value for permission in in_catalog_order(wanted)]


# -- Roles -------------------------------------------------------------------------


_LIST_ORDER: dict[str | None, int] = {OrgRole.ADMIN: 0, OrgRole.STAFF: 1}


def list_roles(session: Session, org_id: uuid.UUID) -> list[tuple[OrgRoleRow, int]]:
    """The roles of org_id with their member counts: ADMIN, STAFF, then custom roles by name."""
    counts = dict(
        session.exec(
            select(UserOrganization.role_id, func.count())
            .where(col(UserOrganization.org_id) == org_id)
            .group_by(col(UserOrganization.role_id))
        ).all()
    )
    roles = session.exec(select(OrgRoleRow).where(col(OrgRoleRow.org_id) == org_id)).all()
    ordered = sorted(roles, key=lambda role: (_LIST_ORDER.get(role.system_key, 2), role.name.lower()))
    return [(role, counts.get(role.id, 0)) for role in ordered]


def member_count(session: Session, role: OrgRoleRow) -> int:
    """How many members have role."""
    return session.exec(
        select(func.count()).select_from(UserOrganization).where(col(UserOrganization.role_id) == role.id)
    ).one()


def _role_with_name(
    session: Session, org_id: uuid.UUID, name: str, *, other_than: uuid.UUID | None
) -> OrgRoleRow | None:
    """The role of org_id with this name, case ignored as the unique index does, other than other_than."""
    query = select(OrgRoleRow).where(
        col(OrgRoleRow.org_id) == org_id, func.lower(col(OrgRoleRow.name)) == func.lower(name)
    )
    if other_than is not None:
        query = query.where(col(OrgRoleRow.id) != other_than)
    return session.exec(query).first()


def _name_taken(org_id: uuid.UUID, name: str, owner: OrgRoleRow, action: str) -> RoleConflictError:
    return RoleConflictError(
        f"Cannot {action}: role '{owner.name}' of organization {org_id} already has that name "
        "(names ignore case). Choose another name."
    )


def create_role(
    session: Session,
    org_id: uuid.UUID,
    *,
    name: str,
    permissions: Iterable[OrgPermission],
    editor: frozenset[OrgPermission],
    actor_id: int | None,
) -> OrgRoleRow:
    """A new custom role of org_id, with its ORG_ROLE_CREATED event."""
    action = f"create role '{name}'"
    custom = session.exec(
        select(func.count())
        .select_from(OrgRoleRow)
        .where(col(OrgRoleRow.org_id) == org_id, col(OrgRoleRow.system_key).is_(None))
    ).one()
    if custom >= MAX_CUSTOM_ROLES:
        raise RoleConflictError(
            f"Cannot {action}: organization {org_id} already has {MAX_CUSTOM_ROLES} custom roles, "
            "the most it can have. Delete a role it no longer uses first."
        )
    if owner := _role_with_name(session, org_id, name, other_than=None):
        raise _name_taken(org_id, name, owner, action)
    stored = normalize_permissions(permissions, editor=editor, action=action)

    role = OrgRoleRow(org_id=org_id, name=name, permissions=stored, created_by_id=actor_id)
    session.add(role)
    granted = ", ".join(stored) or "no permissions"
    session.add(
        _event(EventType.ORG_ROLE_CREATED, org_id, actor_id, f"Role '{name}' ({role.id}) created with {granted}")
    )
    return role


def update_role(
    session: Session,
    role: OrgRoleRow,
    *,
    name: str | None,
    permissions: Iterable[OrgPermission] | None,
    editor: frozenset[OrgPermission],
    actor_id: int | None,
) -> bool:
    """
    Rename role or replace its permissions, with an ORG_ROLE_UPDATED event. False if nothing changed.

    STAFF takes permissions, and its own name (so a form can send every field).
    """
    action = f"update role '{role.name}'"
    if role.system_key == OrgRole.ADMIN:
        raise RoleConflictError(
            f"Cannot {action}: the Admin role always has every permission and cannot be edited. "
            "Create a custom role, or edit Staff, to give other members more permissions."
        )
    renamed = name is not None and name != role.name
    if renamed and role.system_key is not None:
        raise RoleConflictError(
            f"Cannot {action}: system roles keep their name. Create a custom role to use the name '{name}'."
        )
    if renamed and name is not None and (owner := _role_with_name(session, role.org_id, name, other_than=role.id)):
        raise _name_taken(role.org_id, name, owner, action)
    current = resolve_permissions(role)
    stored = None
    if permissions is not None:
        stored = normalize_permissions(permissions, editor=editor, current=current, action=action)

    changes: list[str] = []
    if renamed and name is not None:
        changes.append(f"renamed from '{role.name}'")
        role.name = name
    if stored is not None:
        new = frozenset(OrgPermission(key) for key in stored)
        if granted := new - current:
            changes.append(f"granted {_names(granted)}")
        if revoked := current - new:
            changes.append(f"revoked {_names(revoked)}")
    if changes:
        if stored is not None:
            # Also drops keys resolve_permissions ignores (left by a rollback).
            role.permissions = stored
        session.add(role)
        session.add(
            _event(
                EventType.ORG_ROLE_UPDATED,
                role.org_id,
                actor_id,
                f"Role '{role.name}' ({role.id}): {'; '.join(changes)}",
            )
        )
    return bool(changes)


def delete_role(session: Session, role: OrgRoleRow, *, actor_id: int | None) -> None:
    """Delete a custom role nobody has, with its ORG_ROLE_DELETED event."""
    action = f"delete role '{role.name}'"
    if role.system_key is not None:
        raise RoleConflictError(f"Cannot {action}: Admin and Staff are system roles and every organization keeps them.")
    if members := member_count(session, role):
        raise RoleConflictError(
            f"Cannot {action}: {members} member{'s' if members != 1 else ''} of organization {role.org_id} "
            f"still {'have' if members != 1 else 'has'} it. Give them another role first with "
            f"PATCH /organizations/{role.org_id}/members/{{user_id}}."
        )
    session.add(_event(EventType.ORG_ROLE_DELETED, role.org_id, actor_id, f"Role '{role.name}' ({role.id}) deleted"))
    session.delete(role)


# -- Members -----------------------------------------------------------------------


def find_member_role(
    session: Session,
    org_id: uuid.UUID,
    *,
    role_id: uuid.UUID | None,
    legacy: OrgRole | None,
    editor: frozenset[OrgPermission],
) -> OrgRoleRow:
    """
    The role a member write asks for: a role of org_id by id, or a system role by its legacy name.

    A role of another org is not found, as an unknown one, so no id of another org leaks.
    The role may not grant what the editor lacks (roles spec 7.1, rule 2): never true in v1,
    where only ADMIN assigns roles, but self-assigning a stronger role is the way up once it opens.
    """
    if role_id is not None:
        role = session.exec(
            select(OrgRoleRow).where(col(OrgRoleRow.id) == role_id, col(OrgRoleRow.org_id) == org_id)
        ).first()
        if role is None:
            raise RoleNotFoundError(
                f"Cannot assign role {role_id}: it is not a role of organization {org_id}. "
                f"List the organization's roles with GET /organizations/{org_id}/roles to find the correct id."
            )
    elif legacy is not None:
        role = get_system_role(session, org_id, legacy)
    else:
        raise ValueError("Cannot find a member role: pass role_id or legacy (the request schema sends one).")
    if beyond := resolve_permissions(role) - editor:
        raise PermissionEscalationError(
            f"Cannot assign role '{role.name}': it grants {_names(beyond)}, which your own role lacks. "
            "Ask an organization admin to make this change."
        )
    return role


def _check_not_last_admin(session: Session, membership: UserOrganization, user: User, action: str) -> None:
    """LastAdminError if user is the only active admin of the membership's org (roles spec 6.5)."""
    if membership.role_row.system_key != OrgRole.ADMIN:
        return
    if active_admin_ids(session, membership.org_id) == [user.id]:
        raise LastAdminError(
            f"Cannot {action} '{user.username}': they are the last admin of organization {membership.org_id}. "
            "Give the ADMIN role to another member first."
        )


def add_member(
    session: Session, org_id: uuid.UUID, *, user: User, role: OrgRoleRow, actor_id: int | None
) -> UserOrganization:
    """A new membership of user in org_id, with its ORG_MEMBER_ADDED event."""
    assert user.id is not None
    membership = UserOrganization(user_id=user.id, org_id=org_id, role_id=role.id)
    session.add(membership)
    session.add(
        _event(
            EventType.ORG_MEMBER_ADDED,
            org_id,
            actor_id,
            f"User '{user.username}' (id={user.id}) added with role '{role.name}'",
        )
    )
    return membership


def change_member_role(
    session: Session, membership: UserOrganization, *, role: OrgRoleRow, actor_id: int | None
) -> bool:
    """Give the member role, with its ORG_MEMBER_ROLE_CHANGED event. False if they already had it."""
    old = membership.role_row
    if old.id == role.id:
        return False
    if role.system_key != OrgRole.ADMIN:
        _check_not_last_admin(session, membership, membership.user, "change the role of")
    user = membership.user
    membership.role_id = role.id
    membership.role_row = role
    session.add(membership)
    session.add(
        _event(
            EventType.ORG_MEMBER_ROLE_CHANGED,
            membership.org_id,
            actor_id,
            f"User '{user.username}' (id={user.id}): role '{old.name}' -> '{role.name}'",
        )
    )
    return True


def remove_member(session: Session, membership: UserOrganization, *, actor_id: int | None) -> None:
    """Delete the membership, with its ORG_MEMBER_REMOVED event."""
    user = membership.user
    _check_not_last_admin(session, membership, user, "remove")
    session.add(
        _event(
            EventType.ORG_MEMBER_REMOVED,
            membership.org_id,
            actor_id,
            f"User '{user.username}' (id={user.id}) removed (role '{membership.role_row.name}')",
        )
    )
    session.delete(membership)
