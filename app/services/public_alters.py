"""Business logic for the public alters listing."""

from datetime import datetime

from sqlmodel import Session, col, select

from app.models.models import Meetup, Organization
from app.schemas.public import PublicAlter
from app.services.registrations import next_open_meetup_id
from app.services.short_name import short_name


def list_public_alters(session: Session, org: Organization, now: datetime) -> list[PublicAlter]:
    """
    Return the org's meetups as public alters, newest first.

    accepts_registrations is true only for the next open alter
    (next_open_meetup_id). Behind the response cache it can be up to
    max-age stale; a request for an alter that closed meanwhile gets 409
    registration_closed.
    """
    open_id = next_open_meetup_id(session, org.id, now)
    meetups = session.exec(select(Meetup).where(Meetup.org_id == org.id).order_by(col(Meetup.date).desc())).all()
    return [
        PublicAlter(
            id=meetup.id,
            short_name=short_name(meetup.name),
            title=meetup.name,
            date=meetup.date,
            mazmo_url=meetup.mazmo_meetup_url,
            cover_url=meetup.cover_url,
            excerpt=meetup.excerpt,
            accepts_registrations=meetup.id == open_id,
        )
        for meetup in meetups
    ]
