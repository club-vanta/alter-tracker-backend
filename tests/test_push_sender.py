"""Tests of WebPushSender: how it calls pywebpush and what it makes of the answers."""

from unittest.mock import MagicMock, patch

import pytest
import requests
from pywebpush import WebPushException

from app.models.models import PushSubscription
from app.services.push import GONE_STATUS, WebPushSender, load_vapid_config
from tests.conftest import make_push_keys, make_vapid_pair
from tests.test_push_config import _settings


@pytest.fixture()
def sender():
    public, private = make_vapid_pair()
    config = load_vapid_config(_settings(public, private))
    assert config is not None
    sender = WebPushSender(config)
    yield sender
    sender.close()


@pytest.fixture()
def subscription() -> PushSubscription:
    keys = make_push_keys()
    return PushSubscription(
        user_id=1,
        endpoint="https://fcm.googleapis.com/fcm/send/secret-capability-token",
        p256dh=keys["p256dh"],
        auth=keys["auth"],
        lang="es",
    )


def _response(status: int) -> MagicMock:
    response = MagicMock(spec=requests.Response)
    response.status_code = status
    return response


def test_webpush_sender_passes_ttl_topic_urgency_and_timeout(sender: WebPushSender, subscription: PushSubscription):
    """WHY: the TTL, the Topic that collapses pushes of a meetup and the short timeout are part of the design."""
    with patch("app.services.push.webpush", return_value=_response(201)) as webpush:
        status = sender.send(subscription, '{"v":1}', "abc123")

    assert status == 201
    kwargs = webpush.call_args.kwargs
    assert kwargs["subscription_info"] == {
        "endpoint": subscription.endpoint,
        "keys": {"p256dh": subscription.p256dh, "auth": subscription.auth},
    }
    assert kwargs["data"] == '{"v":1}'
    assert kwargs["ttl"] == 43200
    assert kwargs["timeout"] == (3, 3)
    assert kwargs["headers"] == {"Urgency": "normal", "Topic": "abc123"}
    assert kwargs["vapid_claims"] == {"sub": "https://club-vanta.com"}


def test_webpush_sender_returns_the_status_of_a_webpush_exception(
    sender: WebPushSender, subscription: PushSubscription
):
    """WHY: the dispatcher deletes the row on 404 or 410 and keeps it on anything else."""
    error = WebPushException("Push failed", response=_response(410))

    with patch("app.services.push.webpush", side_effect=error):
        assert sender.send(subscription, "{}", "t") == 410


@pytest.mark.parametrize("error", [requests.ConnectionError("down"), requests.TooManyRedirects("loop")])
def test_webpush_sender_returns_none_on_a_network_error(
    sender: WebPushSender, subscription: PushSubscription, error: Exception
):
    """WHY: a network failure says nothing about the subscription, so the row must stay."""
    with patch("app.services.push.webpush", side_effect=error):
        assert sender.send(subscription, "{}", "t") is None


@pytest.mark.parametrize("error", [WebPushException("bad keys"), ValueError("bad point")])
def test_webpush_sender_reports_a_local_validation_error_as_gone(
    sender: WebPushSender, subscription: PushSubscription, error: Exception
):
    """WHY: stored keys that fail before any request will fail forever, so the row has to go."""
    with patch("app.services.push.webpush", side_effect=error):
        assert sender.send(subscription, "{}", "t") == GONE_STATUS


def test_webpush_sender_session_does_not_follow_redirects(sender: WebPushSender):
    """WHY: a push service has no reason to redirect, and following one would send the push elsewhere."""
    assert sender._session.max_redirects == 0  # pyright: ignore[reportPrivateUsage]


def test_webpush_sender_logs_no_endpoint_or_keys(sender: WebPushSender, subscription: PushSubscription):
    """WHY: the endpoint is a capability URL and the keys are secrets."""
    from structlog.testing import capture_logs

    error = WebPushException("Push failed", response=_response(500))

    with capture_logs() as logs, patch("app.services.push.webpush", side_effect=error):
        sender.send(subscription, "{}", "t")

    text = str(logs)
    assert "secret-capability-token" not in text
    assert subscription.p256dh not in text
    assert subscription.auth not in text
