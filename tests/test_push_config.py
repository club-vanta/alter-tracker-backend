"""Tests for the VAPID settings and for loading the key pair."""

import pytest
from structlog.testing import capture_logs

from app.core.config import Settings
from app.services.push import load_vapid_config
from tests.conftest import make_vapid_pair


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
        vapid_private_key="   ",  # type: ignore[arg-type]
    )

    assert settings.vapid_public_key is None
    assert settings.vapid_private_key is None


# -- Loading the key pair -------------------------------------------------------


def _settings(public: str | None, private: str | None) -> Settings:
    return Settings(
        database_url="postgresql+psycopg://u:p@localhost/db",
        jwt_signing_key="k",
        vapid_public_key=public,
        vapid_private_key=private,  # type: ignore[arg-type]
    )


def test_vapid_config_is_none_without_keys():
    """
    Verify that no keys means web push is off.

    WHY: the backend must start and every test must pass without VAPID variables.
    """
    assert load_vapid_config(_settings(None, None)) is None


@pytest.mark.parametrize("which", ["only_public", "only_private"])
def test_vapid_config_is_none_with_only_one_key(which: str):
    """
    Verify that a lone key does not enable web push.

    WHY: half a pair cannot sign anything, and starting the dispatcher with it
    would fail on every send.
    """
    public, private = make_vapid_pair()

    config = load_vapid_config(_settings(public, None) if which == "only_public" else _settings(None, private))

    assert config is None


def test_vapid_config_is_none_and_logs_error_when_keys_do_not_match():
    """
    Verify that a public key from another pair disables push and logs an error.

    WHY: browsers would subscribe with a key the server cannot sign for, and every
    push would be rejected.
    """
    public, _ = make_vapid_pair()
    _, other_private = make_vapid_pair()

    with capture_logs() as logs:
        config = load_vapid_config(_settings(public, other_private))

    assert config is None
    errors = [entry for entry in logs if entry["log_level"] == "error"]
    assert [entry["event"] for entry in errors] == ["Web push disabled: VAPID keys do not match"]
    assert other_private not in str(logs)


def test_vapid_config_is_none_and_logs_error_for_garbage_private_key():
    """
    Verify that an unparseable private key disables push without leaking it.

    WHY: a typo in the secret must not crash the API at startup or end up in the logs.
    """
    public, _ = make_vapid_pair()

    with capture_logs() as logs:
        config = load_vapid_config(_settings(public, "not-a-key-at-all"))

    assert config is None
    errors = [entry for entry in logs if entry["log_level"] == "error"]
    assert [entry["event"] for entry in errors] == ["Web push disabled: invalid VAPID private key"]
    assert "not-a-key-at-all" not in str(logs)


def test_vapid_config_loads_a_matching_pair():
    """
    Verify that a matching pair loads and signs for a push service.

    WHY: the dispatcher signs every send with this object.
    """
    public, private = make_vapid_pair()

    config = load_vapid_config(_settings(public, private))

    assert config is not None
    assert config.public_key == public
    assert config.subject == "https://club-vanta.com"
    headers = config.vapid.sign({"sub": config.subject, "aud": "https://fcm.googleapis.com"})
    assert headers["Authorization"].startswith("vapid ")
