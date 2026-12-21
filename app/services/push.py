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
from typing import Protocol
from urllib.parse import urlsplit

import requests
import structlog
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from py_vapid import Vapid  # type: ignore[import-untyped]
from pywebpush import WebPushException, webpush
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import Session, col, delete, select

from app.core.config import Settings, get_settings
from app.models.models import PushLang, PushSubscription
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
        derived = _b64url(
            vapid.public_key.public_bytes(  # pyright: ignore[reportOptionalMemberAccess]
                Encoding.X962, PublicFormat.UncompressedPoint
            )
        )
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


def save_subscription(session: Session, user_id: int, payload: PushSubscriptionUpsert, now: datetime) -> bool:
    """
    Upsert the subscription by endpoint, then trim the user to MAX_SUBSCRIPTIONS_PER_USER.
    Does not commit.

    An endpoint that is already another user's is never taken over (nothing is written and the
    result is False): whoever knows an endpoint could otherwise steal the pushes of a device.
    The device frees it by unsubscribing (DELETE by its owner) or when the push service reports it gone.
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
    saved = session.execute(
        stmt.on_conflict_do_update(
            index_elements=["endpoint"],
            where=col(PushSubscription.user_id) == stmt.excluded.user_id,
            set_={
                "user_id": stmt.excluded.user_id,
                "p256dh": stmt.excluded.p256dh,
                "auth": stmt.excluded.auth,
                "lang": stmt.excluded.lang,
                "updated_at": stmt.excluded.updated_at,
            },
        ).returning(col(PushSubscription.id))
    ).first()
    if saved is None:
        return False
    keep = session.exec(
        select(PushSubscription.id)
        .where(col(PushSubscription.user_id) == user_id)
        .order_by(col(PushSubscription.updated_at).desc(), col(PushSubscription.id))
        .limit(MAX_SUBSCRIPTIONS_PER_USER)
    ).all()
    session.exec(
        delete(PushSubscription).where(col(PushSubscription.user_id) == user_id, col(PushSubscription.id).not_in(keep))
    )
    return True


def delete_subscription(session: Session, user_id: int, endpoint: str) -> bool:
    """Delete the user's own subscription for endpoint; True if there was one. Does not commit."""
    result = session.exec(
        delete(PushSubscription).where(
            col(PushSubscription.user_id) == user_id, col(PushSubscription.endpoint) == endpoint
        )
    )
    return result.rowcount > 0


# -- Payload ----------------------------------------------------------------------

MAX_MEETUP_NAME_CHARS = 60

# How long the push service keeps a push for a device that is offline (12 hours).
PUSH_TTL_SECONDS = 12 * 60 * 60

# (connect, read) seconds. The send runs in a thread of the API, so it cannot wait long.
SEND_TIMEOUT = (3, 3)

# Status that makes the dispatcher delete the subscription. A local validation error is reported
# as this too: the stored keys are bad, and the push can never be sent.
GONE_STATUS = 410


def _short(name: str, limit: int) -> str:
    """name cut to limit characters, ending in "..." when it was longer."""
    return name if len(name) <= limit else name[: limit - 3] + "..."


def build_payload(batch: PushBatch, lang: PushLang) -> dict[str, str | int]:
    """
    The push message of a batch, in the subscription's language.

    Only the meetup name (from the org) goes in it: never a phone, Instagram, Telegram or alias,
    because it shows on the lock screen. url is relative so the service worker resolves it
    against its own origin. Keys and texts are the contract with Velvet's service worker.
    """
    name = _short(batch.meetup_name, MAX_MEETUP_NAME_CHARS)
    if lang == PushLang.EN:
        title = (
            f"1 new request for {name}" if batch.new_pending == 1 else f"{batch.new_pending} new requests for {name}"
        )
        body = f"Waiting for review: {batch.pending_total}"
    else:
        title = (
            f"1 solicitud nueva para {name}"
            if batch.new_pending == 1
            else f"{batch.new_pending} solicitudes nuevas para {name}"
        )
        body = f"Pendientes de revisar: {batch.pending_total}"
    return {
        "v": 1,
        "title": title,
        "body": body,
        "tag": f"registration-requests:{batch.meetup_id}",
        "url": f"/meetups/{batch.meetup_id}?tab=requests&org={batch.org_id}",
    }


# -- Sending ----------------------------------------------------------------------


class PushSender(Protocol):
    """Sends one push; returns the HTTP status of the push service, or None on a network error."""

    def send(self, subscription: PushSubscription, payload: str, topic: str) -> int | None: ...

    def close(self) -> None: ...


class WebPushSender:
    """PushSender over pywebpush, with one requests session that is reused for a whole tick."""

    def __init__(self, config: VapidConfig) -> None:
        self._config = config
        self._session = requests.Session()
        # A push service has no reason to redirect a POST, and requests would follow it.
        self._session.max_redirects = 0

    def close(self) -> None:
        self._session.close()

    def send(self, subscription: PushSubscription, payload: str, topic: str) -> int | None:
        """
        Send payload (a JSON string) to the subscription.

        201 and 202 are success. A WebPushException carries the status of the push service.
        A local validation error (WebPushException without a response, or a ValueError from
        cryptography) is reported as 410, because the stored keys are bad for good.
        A network error is None: the row stays and the next push tries again.
        """
        try:
            response = webpush(
                subscription_info={
                    "endpoint": subscription.endpoint,
                    "keys": {"p256dh": subscription.p256dh, "auth": subscription.auth},
                },
                data=payload,
                vapid_private_key=self._config.vapid,
                # A new dict per send: pywebpush writes aud and exp into it.
                vapid_claims={"sub": self._config.subject},
                ttl=PUSH_TTL_SECONDS,
                # pywebpush types timeout as a float, but passes it to requests, which takes a pair.
                timeout=SEND_TIMEOUT,  # type: ignore[arg-type]
                headers={"Urgency": "normal", "Topic": topic},
                requests_session=self._session,
            )
        except WebPushException as exc:
            return exc.response.status_code if exc.response is not None else GONE_STATUS
        except requests.RequestException:
            # Before ValueError: InvalidURL is both, and it is a network-side error here.
            return None
        except ValueError:
            return GONE_STATUS
        return response.status_code if isinstance(response, requests.Response) else None
