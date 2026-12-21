"""
Who is an org admin: access checks, push recipients and push eligibility.

The one place that decides it. The configurable roles feature replaces this
module and get_org_admin (app/core/deps.py) together, and from then on the
recipients and the eligibility follow section 7.3 of the roles spec (branch
docs/org-custom-roles of this repo), not this module.

A real membership with the ADMIN role is what counts for recipients and
eligibility. A SITE_ADMIN without that membership passes access checks
(is_org_admin) but is neither a recipient nor eligible: the push of an org is
not for people who can merely open it.
"""

import uuid

from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import Session, col, select

from app.models.models import OrgRole, PossibleRoles, User, UserOrganization


def _admin_membership(org_id: uuid.UUID | None = None) -> list[ColumnElement[bool]]:
    """The filter of a membership with the ADMIN role, in org_id when given."""
    conditions = [col(UserOrganization.role) == OrgRole.ADMIN]
    if org_id is not None:
        conditions.append(col(UserOrganization.org_id) == org_id)
    return conditions


def is_org_admin(session: Session, user: User, org_id: uuid.UUID) -> bool:
    """True if user is SITE_ADMIN or has the ADMIN role in org_id. The SITE_ADMIN bypass is for access."""
    if user.role and user.role.name == PossibleRoles.SITE_ADMIN:
        return True
    membership = session.exec(
        select(UserOrganization).where(col(UserOrganization.user_id) == user.id, *_admin_membership(org_id))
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
            .where(col(UserOrganization.user_id) == user_id, *_admin_membership())
            .order_by(col(UserOrganization.org_id))
        ).all()
    )


def org_admin_recipient_ids(session: Session, org_id: uuid.UUID) -> list[int]:
    """The user ids that get the push of org_id: ADMIN members, approved and not disabled, by id."""
    ids = session.exec(
        select(User.id)
        .join(UserOrganization, col(UserOrganization.user_id) == col(User.id))
        .where(*_admin_membership(org_id), col(User.is_approved).is_(True), col(User.is_disabled).is_(False))
        .order_by(col(User.id))
    ).all()
    return [user_id for user_id in ids if user_id is not None]
