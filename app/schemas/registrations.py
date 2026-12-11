"""Schemas of registration requests from the website."""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints, field_serializer

from app.core.contact import contact_value
from app.models.models import RegistrationStatus
from app.schemas.guests import CheckedInByPublic


def _blank_to_none(value: object) -> object:
    if isinstance(value, str) and not value.strip():
        return None
    return value


class RegistrationCreateRequest(BaseModel):
    """
    Body of POST /integrations/registrations, sent by the website's Worker.

    phone is taken as the person wrote it; the backend normalizes it to
    E.164. Both consents must be true. An empty referred_by is null.
    """

    meetup_id: uuid.UUID
    alias: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    phone: str = Field(max_length=32)
    referred_by: Annotated[
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] | None,
        BeforeValidator(_blank_to_none),
    ] = None
    accepted_rules: Literal[True]
    confirmed_adult: Literal[True]


class RegistrationSignalsPublic(BaseModel):
    """What staff should know about the request's phone before deciding."""

    model_config = ConfigDict(from_attributes=True)

    guest_id: uuid.UUID | None
    guest_banned: bool
    already_rsvped: bool
    previous_requests: int
    previous_rejected: int


class RegistrationRequestOut(BaseModel):
    """A registration request as staff see it in Velvet, with its signals."""

    id: uuid.UUID
    alias: str
    phone: str | None
    referred_by: str | None
    status: RegistrationStatus
    created_at: datetime
    decided_at: datetime | None
    decided_by_id: int | None
    decided_by: CheckedInByPublic | None
    contacted_at: datetime | None
    contacted_by: CheckedInByPublic | None
    guest_id: uuid.UUID | None
    signals: RegistrationSignalsPublic

    @field_serializer("phone")
    def _contact(self, value: str | None) -> str | None:
        return contact_value(value)
