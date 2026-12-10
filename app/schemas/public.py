"""Schemas for the public, unauthenticated site endpoints."""

import uuid
from datetime import datetime

from pydantic import BaseModel


class PublicAlter(BaseModel):
    """
    One alter as shown on the public site. Never includes venue or attendee data.

    accepts_registrations is true only for the next open alter, the one the
    site's registration form offers (and sends back as meetup_id).
    """

    id: uuid.UUID
    short_name: str
    title: str
    date: datetime
    mazmo_url: str
    cover_url: str | None
    excerpt: str | None
    accepts_registrations: bool


class PublicAltersResponse(BaseModel):
    alters: list[PublicAlter]
