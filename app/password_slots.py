"""Limit how many passwords are hashed at once, so logins cannot use up the memory."""

import asyncio
import logging
from collections.abc import Callable
from weakref import WeakKeyDictionary

from fastapi import status
from fastapi.concurrency import run_in_threadpool

from app.config import Settings
from app.errors import ApiError

logger = logging.getLogger(__name__)

# How long a login or registration waits for its turn, in seconds.
WAIT_SECONDS = 5.0

# A semaphore works in only one event loop. A server process has exactly one, so this
# is one limit for the whole process. Only tests have several.
_slots: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    WeakKeyDictionary()
)


async def run_in_password_slot[T](settings: Settings, work: Callable[[], T]) -> T:
    """Wait for a turn, then run work that hashes one password in a worker thread.

    Argon2 needs 64 MiB for each hash, on purpose: that makes guessing expensive.
    The hashing itself is never made weaker here, only its number at one moment.
    A request that waits too long is refused with 503.

    The slot comes before the worker thread, and `work` opens its own database
    connection. Requests that wait here then hold neither, so they cannot slow down
    the other routes.
    """
    slots = _slots.setdefault(
        asyncio.get_running_loop(), asyncio.Semaphore(settings.password_hashes_at_once)
    )
    try:
        async with asyncio.timeout(WAIT_SECONDS):
            await slots.acquire()
    except TimeoutError as error:
        logger.warning("Too many passwords to hash at once")
        raise ApiError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "SERVICE_UNAVAILABLE",
            "A required service is unavailable.",
        ) from error
    # A thread cannot be stopped. If this request is cancelled, its hash still runs and
    # uses memory, so the slot belongs to the work and not to the request.
    running = asyncio.create_task(run_in_threadpool(work))
    running.add_done_callback(lambda _: slots.release())
    return await asyncio.shield(running)
