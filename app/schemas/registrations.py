"""Schemas of registration requests from the website."""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints, field_serializer

from app.core.contact import contact_value
from app.models.models import RegistrationStatus
from app.schemas.events import EventActorTokenPublic
from app.schemas.guests import CheckedInByPublic


def _blank_to_none(value: object) -> object:
    if isinstance(value, str) and not value.strip():
        return None
    return value


class RegistrationCreateRequest(BaseModel):
    """
    Body of POST /integrations/registrations, sent by the website's Worker.

    phone and telegram_username are taken as the person wrote them; the
    backend normalizes them (E.164, and a lowercase handle without @ or
    t.me link). Both consents must be true. An empty referred_by is null.
    """

    meetup_id: uuid.UUID
    alias: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    phone: str = Field(max_length=32)
    # Room for a pasted t.me link: normalize_telegram decides, with its own 422.
    telegram_username: str = Field(max_length=256)
    referred_by: Annotated[
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] | None,
        BeforeValidator(_blank_to_none),
    ] = None
    accepted_rules: Literal[True]
    confirmed_adult: Literal[True]


class TelegramOwnerPublic(BaseModel):
    """Another guest of the org who already has the request's Telegram handle."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    displayname: str


class RegistrationSignalsPublic(BaseModel):
    """
    What staff should know about the request before deciding.

    guest_telegram_username (the handle saved on the phone's guest) and
    telegram_owner (another guest with the request's handle) come from
    contact data: only an org admin gets them, others get null.
    """

    model_config = ConfigDict(from_attributes=True)

    guest_id: uuid.UUID | None
    guest_banned: bool
    already_rsvped: bool
    previous_requests: int
    previous_rejected: int
    guest_telegram_username: str | None
    telegram_owner: TelegramOwnerPublic | None

    # One serializer per type: the return annotation is the field's schema in openapi.json.
    @field_serializer("guest_telegram_username")
    def _contact(self, value: str | None) -> str | None:
        return contact_value(value)

    @field_serializer("telegram_owner")
    def _owner(self, value: TelegramOwnerPublic | None) -> TelegramOwnerPublic | None:
        return contact_value(value)


class RegistrationRequestOut(BaseModel):
    """A registration request as staff see it in Velvet, with its signals."""

    id: uuid.UUID
    alias: str
    phone: str | None
    telegram_username: str | None
    referred_by: str | None
    status: RegistrationStatus
    created_at: datetime
    decided_at: datetime | None
    decided_by_id: int | None
    decided_by: CheckedInByPublic | None
    # The API token that decided or wrote to the person, when no user did.
    decided_by_token: EventActorTokenPublic | None
    contacted_at: datetime | None
    contacted_by: CheckedInByPublic | None
    contacted_by_token: EventActorTokenPublic | None
    guest_id: uuid.UUID | None
    signals: RegistrationSignalsPublic

    @field_serializer("phone", "telegram_username")
    def _contact(self, value: str | None) -> str | None:
        return contact_value(value)
