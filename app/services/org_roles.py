"""
Org roles: the system roles of an organization, what a role may do, and who gets push.

Every org has two system roles, ADMIN and STAFF (org_roles.system_key), made
by ensure_system_roles when the org is created. Writes that need a system role
find it with get_system_role, which also makes it if it is missing (an org
created by an old image during a deploy, roles spec section 4.3).

resolve_permissions turns a role row into its permissions, enforcing the
catalog rules on read. Access checks use it through app.core.deps.

Push recipients and push eligibility are decided here, in one place: a real
membership whose role is the ADMIN system role. A SITE_ADMIN without that
membership can open any org but is neither a recipient nor eligible: the push
of an org is not for people who can merely open it.
"""

import uuid

import structlog
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import Session, and_, col, select

from app.core.permissions import PERMISSIONS, STAFF_DEFAULT_PERMISSIONS, OrgPermission, in_catalog_order
from app.models.models import OrgRole, OrgRoleRow, User, UserOrganization

log = structlog.get_logger(__name__)

SYSTEM_ROLE_NAMES: dict[OrgRole, str] = {OrgRole.ADMIN: "Admin", OrgRole.STAFF: "Staff"}


# The STAFF defaults as stored: catalog order, as every saved role (roles spec 6.2).
STAFF_DEFAULT_STORED: list[str] = [permission.value for permission in in_catalog_order(STAFF_DEFAULT_PERMISSIONS)]


def ensure_system_roles(session: Session, org_id: uuid.UUID) -> dict[OrgRole, OrgRoleRow]:
    """
    The ADMIN and STAFF roles of org_id, adding the ones that are missing. Does not commit.

    Idempotent. Call it under lock_org or for an org nobody can see yet (just created):
    two concurrent calls for the same org would both add the row and one would fail.
    """
    rows = session.exec(
        select(OrgRoleRow).where(col(OrgRoleRow.org_id) == org_id, col(OrgRoleRow.system_key).is_not(None))
    ).all()
    roles = {OrgRole(row.system_key): row for row in rows if row.system_key is not None}
    for key, name in SYSTEM_ROLE_NAMES.items():
        if key in roles:
            continue
        permissions = list(STAFF_DEFAULT_STORED) if key == OrgRole.STAFF else []
        role = OrgRoleRow(org_id=org_id, system_key=key, name=name, permissions=permissions)
        session.add(role)
        roles[key] = role
    session.flush()
    return roles


def get_system_role(session: Session, org_id: uuid.UUID, key: OrgRole) -> OrgRoleRow:
    """The ADMIN or STAFF role of org_id, made if missing. Only from a write, under lock_org."""
    role = session.exec(
        select(OrgRoleRow).where(col(OrgRoleRow.org_id) == org_id, col(OrgRoleRow.system_key) == key)
    ).first()
    if role is not None:
        return role
    log.warning("System role missing, creating it", org_id=str(org_id), system_key=key.value)
    return ensure_system_roles(session, org_id)[key]


# -- What a role may do ---------------------------------------------------------


def resolve_permissions(role: OrgRoleRow) -> frozenset[OrgPermission]:
    """
    The permissions of role, with the catalog rules enforced on read (roles spec 5.1).

    The ADMIN system role has the whole catalog. Any other role has its stored keys,
    without unknown keys (left by a code rollback), keys reserved for ADMIN, and keys
    whose requires are not all granted. Each dropped key logs a warning: a row written
    by hand or by a bug never grants access.
    """
    if role.system_key == OrgRole.ADMIN:
        return frozenset(PERMISSIONS)
    granted: set[OrgPermission] = set()
    for key in role.permissions:
        if key not in OrgPermission:
            log.warning("Unknown permission on role, ignored", role_id=str(role.id), permission=key)
        elif PERMISSIONS[OrgPermission(key)].reserved_for_admin:
            log.warning("Permission reserved for ADMIN on another role, ignored", role_id=str(role.id), permission=key)
        else:
            granted.add(OrgPermission(key))
    # Dropping one key can leave another without its requires: repeat until nothing changes.
    while missing := {p for p in granted if not PERMISSIONS[p].requires <= granted}:
        for permission in missing:
            log.warning(
                "Permission without its requirements on role, ignored",
                role_id=str(role.id),
                permission=permission.value,
                requires=sorted(PERMISSIONS[permission].requires),
            )
        granted -= missing
    return frozenset(granted)


# -- Who gets push ----------------------------------------------------------------


def _admin_membership(org_id: uuid.UUID | None = None) -> list[ColumnElement[bool]]:
    """The filter of a membership with the ADMIN system role, in org_id when given. Needs the join to OrgRoleRow."""
    conditions = [col(OrgRoleRow.system_key) == OrgRole.ADMIN]
    if org_id is not None:
        conditions.append(col(UserOrganization.org_id) == org_id)
    return conditions


_ROLE_JOIN = and_(
    col(OrgRoleRow.id) == col(UserOrganization.role_id),
    col(OrgRoleRow.org_id) == col(UserOrganization.org_id),
)


def user_admin_org_ids(session: Session, user_id: int) -> list[uuid.UUID]:
    """
    The orgs where the user is an ADMIN member, by org id.

    No SITE_ADMIN bypass: a SITE_ADMIN who is not a member of an org is not its admin
    for push. This decides who can turn push on.
    """
    return list(
        session.exec(
            select(UserOrganization.org_id)
            .join(OrgRoleRow, _ROLE_JOIN)
            .where(col(UserOrganization.user_id) == user_id, *_admin_membership())
            .order_by(col(UserOrganization.org_id))
        ).all()
    )


def active_admin_ids(session: Session, org_id: uuid.UUID) -> list[int]:
    """
    The ADMIN members of org_id who are approved and not disabled, by user id.

    Who can still run the org: the last-admin rule (roles spec 6.5) never takes it to zero.
    A SITE_ADMIN counts only through a real ADMIN membership (7.1, rule 6).
    """
    ids = session.exec(
        select(User.id)
        .join(UserOrganization, col(UserOrganization.user_id) == col(User.id))
        .join(OrgRoleRow, _ROLE_JOIN)
        .where(*_admin_membership(org_id), col(User.is_approved).is_(True), col(User.is_disabled).is_(False))
        .order_by(col(User.id))
    ).all()
    return [user_id for user_id in ids if user_id is not None]


def org_admin_recipient_ids(session: Session, org_id: uuid.UUID) -> list[int]:
    """
    The user ids that get the push of org_id: its active admins (active_admin_ids).

    Its own function because the push rule may open to other roles (roles spec 13)
    while the last-admin rule stays on ADMIN.
    """
    return active_admin_ids(session, org_id)
