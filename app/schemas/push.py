"""Schemas of the web push routes."""

import base64
import binascii
from typing import Annotated

from cryptography.hazmat.primitives.asymmetric import ec
from pydantic import AfterValidator, BaseModel, StringConstraints

from app.models.models import PushLang

_BASE64URL = r"^[A-Za-z0-9_-]+={0,2}$"
_P256_POINT_BYTES = 65
_AUTH_BYTES = 16


def _decode_base64url(value: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (binascii.Error, ValueError) as exc:
        raise ValueError("must be base64url") from exc


def _check_p256dh(value: str) -> str:
    """The browser's public key: an uncompressed P-256 point that is on the curve."""
    raw = _decode_base64url(value)
    if len(raw) != _P256_POINT_BYTES or raw[0] != 0x04:
        raise ValueError("must be an uncompressed P-256 point (65 bytes starting with 0x04)")
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)
    except ValueError as exc:
        raise ValueError("is not a point of the P-256 curve") from exc
    return value


def _check_auth(value: str) -> str:
    """The browser's auth secret: 16 random bytes."""
    if len(_decode_base64url(value)) != _AUTH_BYTES:
        raise ValueError("must decode to 16 bytes")
    return value


Endpoint = Annotated[str, StringConstraints(min_length=1, max_length=2048)]


class PushConfigPublic(BaseModel):
    """What Velvet needs to offer push: is it on, the public key, and may this user turn it on."""

    enabled: bool
    public_key: str | None
    eligible: bool


class PushKeys(BaseModel):
    """The keys of PushSubscription.toJSON()."""

    p256dh: Annotated[str, StringConstraints(pattern=_BASE64URL, max_length=128), AfterValidator(_check_p256dh)]
    auth: Annotated[str, StringConstraints(pattern=_BASE64URL, max_length=64), AfterValidator(_check_auth)]


class PushSubscriptionUpsert(BaseModel):
    """Body of PUT /push/subscriptions: PushSubscription.toJSON() plus the language (extra fields are ignored)."""

    endpoint: Endpoint
    keys: PushKeys
    lang: PushLang


class PushSubscriptionDelete(BaseModel):
    """Body of DELETE /push/subscriptions."""

    endpoint: Endpoint
