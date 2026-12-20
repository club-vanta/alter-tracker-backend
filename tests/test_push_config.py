"""Tests for the VAPID settings and for loading the key pair."""

from app.core.config import Settings


def test_settings_read_empty_vapid_env_as_none():
    """
    Verify that empty or blank VAPID variables count as not set.

    WHY: docker compose passes "" for an empty variable, and "" must not look
    like a key (it would turn web push on with a broken pair).
    """
    settings = Settings(
        database_url="postgresql+psycopg://u:p@localhost/db",
        jwt_signing_key="k",
        vapid_public_key="",
        vapid_private_key="   ",
    )

    assert settings.vapid_public_key is None
    assert settings.vapid_private_key is None
