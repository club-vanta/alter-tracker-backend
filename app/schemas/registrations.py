"""Schemas of registration requests from the website."""

import uuid
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, Field, StringConstraints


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
        str | None, BeforeValidator(_blank_to_none), StringConstraints(strip_whitespace=True, max_length=200)
    ] = None
    accepted_rules: Literal[True]
    confirmed_adult: Literal[True]
