"""
Org roles: the system roles of an organization, and who is an org admin.

Every org has two system roles, ADMIN and STAFF (org_roles.system_key), made
by ensure_system_roles when the org is created. Writes that need a system role
find it with get_system_role, which also makes it if it is missing (an org
created by an old image during a deploy, roles spec section 4.3).

Who is an org admin is decided here, in one place, for access checks, push
recipients and push eligibility: a real membership whose role is the ADMIN
system role. A SITE_ADMIN without that membership passes access checks
(is_org_admin) but is neither a recipient nor eligible: the push of an org is
not for people who can merely open it.
"""

import uuid

import structlog
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import Session, and_, col, select

from app.core.permissions import PERMISSIONS, STAFF_DEFAULT_PERMISSIONS
from app.models.models import OrgRole, OrgRoleRow, PossibleRoles, User, UserOrganization

log = structlog.get_logger(__name__)

SYSTEM_ROLE_NAMES: dict[OrgRole, str] = {OrgRole.ADMIN: "Admin", OrgRole.STAFF: "Staff"}


def _staff_default_permissions() -> list[str]:
    """The STAFF defaults as stored: catalog order, as every saved role (roles spec 6.2)."""
    return [permission.value for permission in PERMISSIONS if permission in STAFF_DEFAULT_PERMISSIONS]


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
        permissions = _staff_default_permissions() if key == OrgRole.STAFF else []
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


# -- Who is an org admin --------------------------------------------------------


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


def is_org_admin(session: Session, user: User, org_id: uuid.UUID) -> bool:
    """True if user is SITE_ADMIN or has the ADMIN role in org_id. The SITE_ADMIN bypass is for access."""
    if user.role and user.role.name == PossibleRoles.SITE_ADMIN:
        return True
    membership = session.exec(
        select(UserOrganization.user_id)
        .join(OrgRoleRow, _ROLE_JOIN)
        .where(col(UserOrganization.user_id) == user.id, *_admin_membership(org_id))
    ).first()
    return membership is not None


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


def org_admin_recipient_ids(session: Session, org_id: uuid.UUID) -> list[int]:
    """The user ids that get the push of org_id: ADMIN members, approved and not disabled, by id."""
    ids = session.exec(
        select(User.id)
        .join(UserOrganization, col(UserOrganization.user_id) == col(User.id))
        .join(OrgRoleRow, _ROLE_JOIN)
        .where(*_admin_membership(org_id), col(User.is_approved).is_(True), col(User.is_disabled).is_(False))
        .order_by(col(User.id))
    ).all()
    return [user_id for user_id in ids if user_id is not None]
