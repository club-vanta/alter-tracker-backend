"""
Push dispatcher: announces new registration requests, as a task of the API process.

It runs in the lifespan of the API (both uvicorn workers), only when there is a valid VAPID
configuration. Every TICK_SECONDS it runs one tick (app/services/push_dispatch.py) in a thread,
so the event loop never waits on the database or on a push service. The design, and why it is not
its own container, is in docs/superpowers/specs/2026-12-20-web-push-design.md ("Donde corre el envio").

Safety
------
- Two workers tick at once: the claim takes a Postgres advisory lock, so only one claims.
- A tick that raises is logged with its traceback and the loop goes on. One bad tick never ends it.
- Shutdown: stop_push_dispatcher sets the stop flags and waits up to STOP_WAIT_SECONDS. A send in
  progress takes at most 6 seconds (3 connect, 3 read), and the rest of the batch is dropped
  (a push is sent at most once). If the task hangs anyway it is logged and shutdown goes on.
"""

import asyncio
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

import structlog
from sqlmodel import Session

from app.core.database import SessionFactory, engine
from app.services.push import PushSender, VapidConfig, WebPushSender
from app.services.push_dispatch import TICK_SECONDS, run_tick

log = structlog.get_logger(__name__)

# Docker gives the app container 20 seconds to stop (stop_grace_period in docker-compose.yml).
STOP_WAIT_SECONDS = 8


@dataclass(frozen=True)
class DispatcherHandle:
    """A running dispatcher: its task and the two flags that ask it to stop."""

    task: asyncio.Task[None]
    stop: asyncio.Event
    # Read by the thread of the tick, to stop sending between two pushes.
    thread_stop: threading.Event


async def run_dispatcher(
    stop: asyncio.Event,
    thread_stop: threading.Event,
    session_factory: SessionFactory,
    sender_factory: Callable[[], PushSender],
) -> None:
    """Tick every TICK_SECONDS until stop is set. A tick that raises is logged and the loop goes on."""
    while not stop.is_set():
        try:
            await asyncio.to_thread(run_tick, session_factory, sender_factory, datetime.now(UTC), thread_stop.is_set)
        except Exception:
            log.exception("Push tick crashed")
        try:
            await asyncio.wait_for(stop.wait(), TICK_SECONDS)
        except TimeoutError:
            pass  # the normal wait between two ticks


def start_push_dispatcher(config: VapidConfig | None) -> DispatcherHandle | None:
    """Start the dispatcher when web push is configured; None (and nothing runs) when it is not."""
    if config is None:
        return None
    log.info("Web push enabled", public_key_prefix=config.public_key[:8])
    stop = asyncio.Event()
    thread_stop = threading.Event()

    def open_session() -> Session:
        return Session(engine)

    def make_sender() -> PushSender:
        return WebPushSender(config)

    task = asyncio.create_task(run_dispatcher(stop, thread_stop, open_session, make_sender))
    return DispatcherHandle(task=task, stop=stop, thread_stop=thread_stop)


async def stop_push_dispatcher(handle: DispatcherHandle) -> None:
    """Ask the dispatcher to stop and wait up to STOP_WAIT_SECONDS; a hang is logged, not raised."""
    handle.stop.set()
    handle.thread_stop.set()
    try:
        await asyncio.wait_for(handle.task, STOP_WAIT_SECONDS)
    except TimeoutError:
        log.warning("Push dispatcher did not stop in time")
