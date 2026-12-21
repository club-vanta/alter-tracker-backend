"""
Web push: VAPID configuration, subscription storage and message building.

Pure logic and outbound calls, no FastAPI imports. The router in
app/routers/push.py turns the results into HTTP, and app/services/push_dispatch.py
decides what to send and to whom. The design is in
docs/superpowers/specs/2026-12-20-web-push-design.md.

Security rules for this module:
- The VAPID private key and the subscription keys never reach a log.
- A subscription endpoint is logged as its host only (endpoint_host).
"""

import base64
import uuid
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from urllib.parse import urlsplit

import structlog
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from py_vapid import Vapid  # type: ignore[import-untyped]
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import Session, col, delete, select

from app.core.config import Settings, get_settings
from app.models.models import PushSubscription
from app.schemas.push import PushSubscriptionUpsert

log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class PushBatch:
    """The new requests of one meetup that go out in a single push (see push_dispatch.claim_due_batches)."""

    org_id: uuid.UUID
    meetup_id: uuid.UUID
    meetup_name: str
    new_pending: int
    pending_total: int


@dataclass(frozen=True)
class VapidConfig:
    """A validated VAPID key pair, ready to sign pushes."""

    public_key: str
    vapid: Vapid
    subject: str


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def load_vapid_config(settings: Settings) -> VapidConfig | None:
    """
    Load the VAPID pair from settings, or None when web push must stay off.

    None covers: no keys, only one key, a private key that does not parse and a
    public key that is not the one derived from the private key. The last two are
    logged as errors (without the key or the exception text) because they mean the
    secret is wrong, not that push is deliberately off.
    """
    if settings.vapid_public_key is None or settings.vapid_private_key is None:
        log.info("Web push disabled: no VAPID keys")
        return None
    try:
        vapid = Vapid.from_string(settings.vapid_private_key.get_secret_value())
        public_key = vapid.public_key
        if public_key is None:
            raise ValueError("no public key")
        derived = _b64url(public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint))
    except Exception as exc:
        # Never str(exc): library errors can quote the key material.
        log.error("Web push disabled: invalid VAPID private key", error=type(exc).__name__)
        return None
    if derived != settings.vapid_public_key.rstrip("="):
        log.error("Web push disabled: VAPID keys do not match")
        return None
    return VapidConfig(public_key=derived, vapid=vapid, subject=settings.vapid_subject)


@lru_cache
def get_vapid_config() -> VapidConfig | None:
    """
    The loaded VAPID config, cached like get_settings.

    Overrideable in routes with app.dependency_overrides.
    """
    return load_vapid_config(get_settings())


# -- Subscriptions ----------------------------------------------------------------

# The push services of the browsers we support (Chrome and Edge Android, Firefox, Edge on
# Windows, Safari). The server POSTs to the URL the client sends, so only these hosts (and
# their subdomains) are accepted: it keeps the endpoint from pointing at our own network.
PUSH_SERVICE_HOSTS = ("fcm.googleapis.com", "push.services.mozilla.com", "notify.windows.com", "push.apple.com")

# A user who rotates endpoints (a browser that resubscribes) does not pile up rows: past this,
# the least recently updated ones are deleted.
MAX_SUBSCRIPTIONS_PER_USER = 10


def is_supported_push_endpoint(endpoint: str) -> bool:
    """True if endpoint is https, with no port or credentials, on a known push service host."""
    try:
        parts = urlsplit(endpoint)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme != "https" or port is not None or parts.username or parts.password:
        return False
    host = (parts.hostname or "").lower()
    return any(host == known or host.endswith("." + known) for known in PUSH_SERVICE_HOSTS)


def endpoint_host(endpoint: str) -> str:
    """The host of an endpoint, the only part of it that goes to logs (the rest is a capability URL)."""
    try:
        return urlsplit(endpoint).hostname or "unknown"
    except ValueError:
        return "unknown"


def save_subscription(session: Session, user_id: int, payload: PushSubscriptionUpsert, now: datetime) -> None:
    """
    Upsert the subscription by endpoint (it moves to user_id if it was another user's), then
    trim the user to MAX_SUBSCRIPTIONS_PER_USER. Does not commit.
    """
    stmt = pg_insert(PushSubscription).values(
        id=uuid.uuid4(),
        user_id=user_id,
        endpoint=payload.endpoint,
        p256dh=payload.keys.p256dh,
        auth=payload.keys.auth,
        lang=payload.lang.value,
        created_at=now,
        updated_at=now,
    )
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=["endpoint"],
            set_={
                "user_id": stmt.excluded.user_id,
                "p256dh": stmt.excluded.p256dh,
                "auth": stmt.excluded.auth,
                "lang": stmt.excluded.lang,
                "updated_at": stmt.excluded.updated_at,
            },
        )
    )
    keep = session.exec(
        select(PushSubscription.id)
        .where(col(PushSubscription.user_id) == user_id)
        .order_by(col(PushSubscription.updated_at).desc(), col(PushSubscription.id))
        .limit(MAX_SUBSCRIPTIONS_PER_USER)
    ).all()
    session.exec(
        delete(PushSubscription).where(col(PushSubscription.user_id) == user_id, col(PushSubscription.id).not_in(keep))
    )


def delete_subscription(session: Session, user_id: int, endpoint: str) -> bool:
    """Delete the user's own subscription for endpoint; True if there was one. Does not commit."""
    result = session.exec(
        delete(PushSubscription).where(
            col(PushSubscription.user_id) == user_id, col(PushSubscription.endpoint) == endpoint
        )
    )
    return result.rowcount > 0
