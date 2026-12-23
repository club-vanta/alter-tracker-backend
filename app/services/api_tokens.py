"""
Org API tokens: secret format, hashing, lookup, and the authentication of a request.

A secret is "vnt_" + 40 random base62 characters + a 6-character base62
checksum of those 40, like Cloudflare's tokens: the prefix lets secret
scanners detect a leaked one, and the checksum rejects typos without a
database lookup. Only sha256(secret) is stored. The secret is long and
random, so a fast hash is enough (no Argon2) and the lookup goes straight
by hash: first secret_hash, then prev_secret_hash while its grace period
lasts.

authenticate_token is the one place that authenticates a token (token scopes
spec 9.3): lookup with the validity window, IP filter, quota and the record
of the use. Every dependency that accepts a token calls it.

Never log the secret, the Authorization header or the hash.
"""

import hashlib
import ipaddress
import math
import secrets
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Literal

import structlog
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import Session, col, delete, or_, select, update

from app.core.token_permissions import ApiTokenPermission, dropped_permissions, effective_permissions
from app.models.models import ApiTokenRateWindow, ApiTokenStatus, OrgApiToken

log = structlog.get_logger(__name__)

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
    # Effective: the stored keys that hold, plus the reads their edits include.
    permissions: frozenset[ApiTokenPermission]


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


def _find_by_secret(session: Session, secret: str, now: datetime) -> OrgApiToken | None:
    """The active token in its validity window this well-formed secret (current, or previous in grace) is of."""
    secret_hash = hash_secret(secret)
    usable = (
        select(OrgApiToken)
        .where(OrgApiToken.status == ApiTokenStatus.ACTIVE.value)
        .where(or_(col(OrgApiToken.expires_at).is_(None), col(OrgApiToken.expires_at) > now))
        .where(or_(col(OrgApiToken.not_before).is_(None), col(OrgApiToken.not_before) <= now))
    )
    token = session.exec(usable.where(OrgApiToken.secret_hash == secret_hash)).first()
    if token is None:
        token = session.exec(
            usable.where(OrgApiToken.prev_secret_hash == secret_hash).where(col(OrgApiToken.prev_expires_at) > now)
        ).first()
    return token


def find_valid_token(session: Session, secret: str, now: datetime) -> OrgApiToken | None:
    """The active token, inside its validity window, this secret (current, or previous within grace) belongs to."""
    if not is_well_formed(secret):
        return None
    return _find_by_secret(session, secret, now)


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


# -- IP filter -------------------------------------------------------------------


def parse_client_ip(value: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """The client IP, or None if missing or not an IP. An IPv4-mapped IPv6 address becomes its IPv4."""
    if value is None:
        return None
    try:
        address = ipaddress.ip_address(value.strip())
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def ip_allowed(ip_in: Sequence[str], ip_not_in: Sequence[str], client_ip: str | None) -> bool:
    """
    Whether a token with this filter may be used from client_ip (token scopes spec 9.1).

    No filter: any caller, even without a known IP. With a filter, a missing or unparsable
    IP fails closed. An empty ip_in allows any IP; ip_not_in always wins.
    """
    if not ip_in and not ip_not_in:
        return True
    address = parse_client_ip(client_ip)
    if address is None:
        return False

    def matches(ranges: Sequence[str]) -> bool:
        return any(address in ipaddress.ip_network(cidr) for cidr in ranges)

    return (not ip_in or matches(ip_in)) and not matches(ip_not_in)


# -- Rate limit ------------------------------------------------------------------

RATE_WINDOW = timedelta(minutes=5)
RATE_WINDOW_SECONDS = int(RATE_WINDOW.total_seconds())
# Windows older than this are deleted when a token starts a new one.
RATE_RETENTION = timedelta(hours=1)


class RateBucket(StrEnum):
    """The quotas of a token (token scopes spec 10.1)."""

    GENERAL = "general"
    EXTERNAL = "external"
    VERIFY = "verify"


@dataclass(frozen=True)
class RateLimits:
    """Units per fixed 5-minute window of each quota, from the settings."""

    general: int
    external: int
    verify: int

    def of(self, bucket: RateBucket) -> int:
        return {RateBucket.GENERAL: self.general, RateBucket.EXTERNAL: self.external, RateBucket.VERIFY: self.verify}[
            bucket
        ]


@dataclass(frozen=True)
class RateState:
    """One quota of one token after a request: for the Ratelimit headers and the 429."""

    bucket: RateBucket
    limit: int
    used: int
    reset_seconds: int

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)

    @property
    def exceeded(self) -> bool:
        return self.used > self.limit


def rate_window_start(now: datetime) -> datetime:
    """The start of the fixed window now falls in: epoch seconds rounded down to 5 minutes, UTC."""
    epoch = int(now.timestamp())
    return datetime.fromtimestamp(epoch - epoch % RATE_WINDOW_SECONDS, UTC)


def _increment_rate(
    session: Session, token_id: uuid.UUID, bucket: RateBucket, window_start: datetime, weight: int
) -> int:
    """
    Add weight to the window's count and return the new count. Does not commit.

    One atomic statement: two workers adding at once both count, and the second waits
    for the first's row lock only until it commits.
    """
    statement = (
        insert(ApiTokenRateWindow)
        .values(token_id=token_id, bucket=bucket.value, window_start=window_start, count=weight)
        .on_conflict_do_update(
            index_elements=["token_id", "bucket", "window_start"],
            set_={"count": ApiTokenRateWindow.__table__.c.count + weight},  # type: ignore[attr-defined]
        )
        .returning(ApiTokenRateWindow.__table__.c.count)  # type: ignore[attr-defined]
    )
    return int(session.execute(statement).scalar_one())


def _count_use(
    session: Session, token_id: uuid.UUID, bucket: RateBucket, now: datetime, limit: int, weight: int
) -> RateState:
    """Count weight units of the bucket and, on the first hit of a window, drop the token's old windows of it."""
    start = rate_window_start(now)
    used = _increment_rate(session, token_id, bucket, start, weight)
    if used == weight:
        # Only this token and bucket: two workers starting windows of different buckets
        # would otherwise delete the same rows in different orders (deadlock).
        session.execute(
            delete(ApiTokenRateWindow)
            .where(col(ApiTokenRateWindow.token_id) == token_id)
            .where(col(ApiTokenRateWindow.bucket) == bucket.value)
            .where(col(ApiTokenRateWindow.window_start) < now - RATE_RETENTION)
        )
    reset = max(1, math.ceil((start + RATE_WINDOW - now).total_seconds()))
    state = RateState(bucket=bucket, limit=limit, used=used, reset_seconds=reset)
    if used - weight <= limit < used:
        # The request that crossed the limit: once per window, token and bucket.
        log.warning("API token over its quota", token_id=str(token_id), bucket=bucket.value, limit=limit)
    return state


def consume_rate(
    session: Session, token_id: uuid.UUID, bucket: RateBucket, now: datetime, limit: int, weight: int = 1
) -> RateState:
    """
    Count weight units of the token's bucket and commit at once.

    The commit is the point: a route that fails afterwards (a 502 from Mazmo) still counts,
    the row lock is not held during the route, and a 429 counts too.
    """
    state = _count_use(session, token_id, bucket, now, limit, weight)
    session.commit()
    return state


def rate_limit_headers(states: Iterable[RateState]) -> dict[str, str]:
    """Ratelimit and Ratelimit-Policy, one entry per quota used; Retry-After when one is exceeded."""
    states = list(states)
    headers = {
        "Ratelimit": ", ".join(f'"{s.bucket.value}";r={s.remaining};t={s.reset_seconds}' for s in states),
        "Ratelimit-Policy": ", ".join(f'"{s.bucket.value}";q={s.limit};w={RATE_WINDOW_SECONDS}' for s in states),
    }
    exceeded = [s.reset_seconds for s in states if s.exceeded]
    if exceeded:
        headers["Retry-After"] = str(max(exceeded))
    return headers


# -- Authentication of a request -------------------------------------------------


class _LogThrottle:
    """At most one log per key every interval, in this process. Keys are token ids: a bounded set."""

    def __init__(self, interval: timedelta) -> None:
        self._interval = interval
        self._last: dict[object, datetime] = {}

    def allow(self, key: object, now: datetime) -> bool:
        last = self._last.get(key)
        if last is not None and now - last < self._interval:
            return False
        self._last[key] = now
        return True


_unknown_secret_logs = _LogThrottle(timedelta(minutes=1))
_ip_denied_logs = _LogThrottle(timedelta(minutes=1))
_dropped_permission_logs = _LogThrottle(RATE_WINDOW)

type AuthPurpose = Literal["api", "verify"]


@dataclass(frozen=True)
class TokenAuthenticated:
    principal: TokenPrincipal
    rate: RateState


@dataclass(frozen=True)
class TokenNotFound:
    """Malformed, unknown, disabled, deleted, expired, or before not_before: all look the same (401)."""


@dataclass(frozen=True)
class TokenIpDenied:
    principal: TokenPrincipal


@dataclass(frozen=True)
class TokenRateLimited:
    principal: TokenPrincipal
    rate: RateState


type TokenAuthResult = TokenAuthenticated | TokenNotFound | TokenIpDenied | TokenRateLimited


def _principal(token: OrgApiToken, now: datetime) -> TokenPrincipal:
    """A snapshot of the token: the commits below expire the ORM object."""
    dropped = dropped_permissions(token.permissions)
    if dropped and _dropped_permission_logs.allow(token.id, now):
        log.warning("API token permissions without effect, ignored", token_id=str(token.id), permissions=dropped)
    return TokenPrincipal(
        token_id=token.id, org_id=token.org_id, name=token.name, permissions=effective_permissions(token.permissions)
    )


def authenticate_token(
    session: Session,
    secret: str,
    now: datetime,
    client_ip: str | None,
    *,
    purpose: AuthPurpose,
    limits: RateLimits,
) -> TokenAuthResult:
    """
    Authenticate a request by its API token secret (token scopes spec 9.3), in this order:

    1. Lookup by hash, current or previous in grace, active and inside its validity window.
    2. With purpose "api", the IP filter. A rejection does not count against any quota.
    3. The "general" quota with "api", the "verify" quota with "verify".
    4. With "api", the record of the use (last_used_at). Verify leaves it as it was.

    Commits once: the quota together with last_used_at, or the quota alone for verify or a 429.
    """
    if not is_well_formed(secret):
        log.debug("Malformed API token secret rejected")
        return TokenNotFound()
    token = _find_by_secret(session, secret, now)
    if token is None:
        if _unknown_secret_logs.allow("unknown", now):
            log.warning("Unknown, inactive or out-of-window API token rejected")
        return TokenNotFound()
    principal = _principal(token, now)

    if purpose == "api" and not ip_allowed(token.ip_in, token.ip_not_in, client_ip):
        if _ip_denied_logs.allow(principal.token_id, now):
            log.warning("API token used from a denied IP", token_id=str(principal.token_id), client_ip=client_ip)
        return TokenIpDenied(principal)

    bucket = RateBucket.GENERAL if purpose == "api" else RateBucket.VERIFY
    rate = _count_use(session, principal.token_id, bucket, now, limits.of(bucket), weight=1)
    if rate.exceeded or purpose == "verify":
        session.commit()
    else:
        touch_last_used(session, principal.token_id, now)
    if rate.exceeded:
        return TokenRateLimited(principal, rate)
    return TokenAuthenticated(principal, rate)
