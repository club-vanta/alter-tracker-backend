"""
Access helpers for organization-scoped guest routes.

Every route that resolves a guest by id goes through
get_guest_in_org_or_404, so a guest of another organization answers 404
with the same text as a guest that does not exist. A 403 would confirm
that the guest exists somewhere else.

These helpers raise HTTPException, so they live with the routers and not
in app/services/.
"""

import uuid

from fastapi import HTTPException, status
from sqlalchemy.orm import selectinload
from sqlmodel import Session, select

from app.models.models import Guest, Organization


def get_org_or_404(session: Session, org_id: uuid.UUID) -> Organization:
    """
    Return the organization, or raise 404.

    get_org_member lets a SITE_ADMIN through for any org_id, so routes
    that create rows under the org check it exists first: otherwise the
    insert would fail on the foreign key with a 500.
    """
    org = session.get(Organization, org_id)
    if not org:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Organization {org_id} not found.",
        )
    return org


def get_guest_in_org_or_404(
    session: Session,
    org_id: uuid.UUID,
    guest_id: uuid.UUID,
    *,
    load_profile: bool = False,
) -> Guest:
    """
    Return the guest with this id in this organization, or raise 404.

    The 404 text is the same whether the guest exists in another
    organization or not at all. load_profile eager-loads mazmo_profile
    for routes that return the guest.
    """
    query = select(Guest).where(Guest.id == guest_id, Guest.org_id == org_id)
    if load_profile:
        query = query.options(selectinload(Guest.mazmo_profile))  # type: ignore[arg-type]
    guest = session.exec(query).first()
    if not guest:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"Guest with id={guest_id} does not exist in this organization. "
                f"Guests are added when they RSVP to a meetup and we sync from Mazmo, "
                f"or when registered via POST /organizations/{org_id}/guests/mazmo or "
                f"POST /organizations/{org_id}/guests/manual. "
                f"List this organization's guests via GET /organizations/{org_id}/guests/ to find the correct id."
            ),
        )
    return guest
