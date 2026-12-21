"""Tests of the push dispatcher loop and its start and stop in the API lifespan."""

import asyncio
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session
from structlog.testing import capture_logs

from app.jobs import push_dispatcher
from app.jobs.push_dispatcher import DispatcherHandle, run_dispatcher, start_push_dispatcher, stop_push_dispatcher
from app.main import app
from app.services.push import WebPushSender, get_vapid_config, load_vapid_config
from tests.conftest import make_vapid_pair
from tests.test_push_config import _settings


def _run(stop: asyncio.Event) -> asyncio.Task[None]:
    return asyncio.create_task(run_dispatcher(stop, threading.Event(), MagicMock(), MagicMock()))


def test_start_push_dispatcher_returns_none_without_config():
    """WHY: with no VAPID keys nothing may run, and the API must start as before."""
    assert start_push_dispatcher(None) is None


async def test_start_push_dispatcher_starts_and_stops_with_a_valid_config():
    """WHY: with keys the task must run and then stop cleanly on shutdown."""
    public, private = make_vapid_pair()
    config = load_vapid_config(_settings(public, private))

    with patch.object(push_dispatcher, "run_tick", return_value=0) as run_tick, capture_logs() as logs:
        handle = start_push_dispatcher(config)
        assert handle is not None
        await asyncio.sleep(0.05)
        await stop_push_dispatcher(handle)

    assert run_tick.call_count == 1
    session_factory, sender_factory = run_tick.call_args.args[:2]
    with session_factory() as session:
        assert isinstance(session, Session)
    sender = sender_factory()
    assert isinstance(sender, WebPushSender)
    sender.close()
    assert handle.task.done()
    enabled = [entry for entry in logs if entry["event"] == "Web push enabled"]
    assert enabled[0]["public_key_prefix"] == public[:8]
    assert private not in str(logs)


async def test_dispatcher_runs_a_tick_and_stops_when_asked(monkeypatch: pytest.MonkeyPatch):
    """WHY: the loop ticks on its own schedule and ends when asked."""
    monkeypatch.setattr(push_dispatcher, "TICK_SECONDS", 0.01)
    stop = asyncio.Event()

    with patch.object(push_dispatcher, "run_tick", return_value=0) as run_tick:
        task = _run(stop)
        await asyncio.sleep(0.1)
        stop.set()
        await asyncio.wait_for(task, 2)

    assert run_tick.call_count >= 2


async def test_dispatcher_survives_a_crashing_tick(monkeypatch: pytest.MonkeyPatch):
    """WHY: one bad tick (database down, a bug) must not end push for the rest of the process life."""
    monkeypatch.setattr(push_dispatcher, "TICK_SECONDS", 0.01)
    stop = asyncio.Event()

    with (
        patch.object(
            push_dispatcher, "run_tick", side_effect=[RuntimeError("boom"), 0, 0, 0, 0, 0, 0, 0, 0, 0]
        ) as run_tick,
        capture_logs() as logs,
    ):
        task = _run(stop)
        await asyncio.sleep(0.1)
        stop.set()
        await asyncio.wait_for(task, 2)

    assert run_tick.call_count >= 2
    assert [entry["event"] for entry in logs if entry["log_level"] == "error"] == ["Push tick crashed"]


async def test_stop_push_dispatcher_logs_and_returns_when_the_task_hangs(monkeypatch: pytest.MonkeyPatch):
    """WHY: a stuck tick must not block the shutdown of the API."""
    monkeypatch.setattr(push_dispatcher, "STOP_WAIT_SECONDS", 0.05)

    async def hang() -> None:
        await asyncio.sleep(60)

    handle = DispatcherHandle(task=asyncio.create_task(hang()), stop=asyncio.Event(), thread_stop=threading.Event())

    with capture_logs() as logs:
        await stop_push_dispatcher(handle)

    assert handle.stop.is_set()
    assert handle.thread_stop.is_set()
    assert [entry["event"] for entry in logs] == ["Push dispatcher did not stop in time"]


def test_app_lifespan_does_not_start_the_dispatcher_in_tests(client: TestClient):
    """
    Verify that the test environment has no VAPID configuration.

    WHY: the lifespan would start the dispatcher against the dev database. If someone puts
    keys in .env and this fails, tests/conftest.py no longer blanks them before the app loads.
    """
    assert get_vapid_config() is None


def test_app_lifespan_starts_and_stops_the_dispatcher_when_configured():
    """WHY: the lifespan is what ties the dispatcher to the life of the API process."""
    handle = MagicMock()
    with (
        patch("app.main.start_push_dispatcher", return_value=handle) as start,
        patch("app.main.stop_push_dispatcher", new=AsyncMock()) as stop,
        TestClient(app),
    ):
        start.assert_called_once()
        stop.assert_not_called()

    stop.assert_awaited_once_with(handle)
