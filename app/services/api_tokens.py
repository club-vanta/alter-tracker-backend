"""
Org API tokens: secret format, hashing and lookup.

A secret is "vnt_" + 40 random base62 characters + a 6-character base62
checksum of those 40, like Cloudflare's tokens: the prefix lets secret
scanners detect a leaked one, and the checksum rejects typos without a
database lookup. Only sha256(secret) is stored. The secret is long and
random, so a fast hash is enough (no Argon2) and the lookup goes straight
by hash: first secret_hash, then prev_secret_hash while its grace period
lasts.
"""

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlmodel import Session, col, or_, select, update

from app.models.models import ApiTokenStatus, OrgApiToken

TOKEN_PREFIX = "vnt_"
BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
BODY_LENGTH = 40
CHECKSUM_LENGTH = 6
SECRET_LENGTH = len(TOKEN_PREFIX) + BODY_LENGTH + CHECKSUM_LENGTH
LAST_USED_RESOLUTION = timedelta(minutes=1)


@dataclass(frozen=True)
class TokenPrincipal:
    """Who is calling when a request authenticates with an API token."""

    token_id: uuid.UUID
    org_id: uuid.UUID
    name: str
    permissions: frozenset[str]


def _checksum(body: str) -> str:
    """Base62 of the first 4 bytes of sha256(body), left-padded with 0 to 6 (62^6 > 2^32)."""
    value = int.from_bytes(hashlib.sha256(body.encode()).digest()[:4], "big")
    digits = ""
    while value:
        value, digit = divmod(value, 62)
        digits = BASE62[digit] + digits
    return digits.rjust(CHECKSUM_LENGTH, "0")


def generate_secret() -> str:
    """A new random secret: vnt_ + 40 base62 + checksum."""
    body = "".join(secrets.choice(BASE62) for _ in range(BODY_LENGTH))
    return TOKEN_PREFIX + body + _checksum(body)


def is_well_formed(secret: str) -> bool:
    """Prefix, length, alphabet and checksum, without touching the database."""
    if len(secret) != SECRET_LENGTH or not secret.startswith(TOKEN_PREFIX):
        return False
    rest = secret[len(TOKEN_PREFIX) :]
    if any(char not in BASE62 for char in rest):
        return False
    body, checksum = rest[:BODY_LENGTH], rest[BODY_LENGTH:]
    return secrets.compare_digest(_checksum(body), checksum)


def hash_secret(secret: str) -> str:
    """The stored form of a secret: its SHA-256, hex."""
    return hashlib.sha256(secret.encode()).hexdigest()


def find_valid_token(session: Session, secret: str, now: datetime) -> OrgApiToken | None:
    """The active, unexpired token this secret (current, or previous within grace) belongs to."""
    if not is_well_formed(secret):
        return None
    secret_hash = hash_secret(secret)
    usable = (
        select(OrgApiToken)
        .where(OrgApiToken.status == ApiTokenStatus.ACTIVE.value)
        .where(or_(col(OrgApiToken.expires_at).is_(None), col(OrgApiToken.expires_at) > now))
    )
    token = session.exec(usable.where(OrgApiToken.secret_hash == secret_hash)).first()
    if token is None:
        token = session.exec(
            usable.where(OrgApiToken.prev_secret_hash == secret_hash).where(col(OrgApiToken.prev_expires_at) > now)
        ).first()
    return token


def touch_last_used(session: Session, token_id: uuid.UUID, now: datetime) -> None:
    """Record a use of the token, at most once per minute, and commit."""
    session.execute(
        update(OrgApiToken)
        .where(col(OrgApiToken.id) == token_id)
        .where(
            or_(
                col(OrgApiToken.last_used_at).is_(None),
                col(OrgApiToken.last_used_at) < now - LAST_USED_RESOLUTION,
            )
        )
        .values(last_used_at=now)
    )
    session.commit()
