"""
Registration requests from the website, for people without a Mazmo account.

The next open alter of an org is defined only here (next_open_meetup_id):
the public listing marks it with accepts_registrations, and a request is
accepted only for it.
"""

import uuid
from datetime import datetime

from sqlmodel import Session, col, select

from app.models.models import Meetup


def next_open_meetup_id(session: Session, org_id: uuid.UUID, now: datetime) -> uuid.UUID | None:
    """The org's next open alter: not started, not finalized, the earliest (lowest id on a tie)."""
    return session.exec(
        select(Meetup.id)
        .where(Meetup.org_id == org_id, Meetup.date > now, col(Meetup.is_finalized).is_(False))
        .order_by(col(Meetup.date), col(Meetup.id))
        .limit(1)
    ).first()
