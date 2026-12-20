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
from dataclasses import dataclass
from functools import lru_cache

import structlog
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from py_vapid import Vapid  # type: ignore[import-untyped]

from app.core.config import Settings, get_settings

log = structlog.get_logger(__name__)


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
