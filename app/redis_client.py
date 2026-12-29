"""The app's one Redis client: a shared connection pool with strict time limits."""

import asyncio
import logging
import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, Request
from redis.asyncio import BlockingConnectionPool, Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)


class RedisUnavailable(Exception):
    """Redis could not be reached, was too slow or returned an error.

    The message is safe to log: it never includes the address or password.
    """


def build_redis(settings: Settings) -> Redis:
    """Create a client with its own pool. It connects only when first used."""
    pool = BlockingConnectionPool.from_url(
        settings.redis_url.get_secret_value(),
        # When every connection is busy, a request waits for one to be free.
        max_connections=settings.redis_max_connections,
        timeout=settings.redis_deadline_seconds,
        socket_connect_timeout=settings.redis_connect_timeout_seconds,
        socket_timeout=settings.redis_command_timeout_seconds,
        # Never repeat a command. Redis may have run it before the reply was lost,
        # so a repeat could count one request twice. It would also take longer.
        retry=Retry(NoBackoff(), 0),
        # Version 3 adds nothing we use, and if a server lacks it, the library logs
        # the server's address.
        protocol=2,
    )
    return Redis.from_pool(pool)  # Closing this client also closes the pool.


async def close_redis(redis: Redis) -> None:
    """Close every pooled connection. A failure must not stop the shutdown."""
    try:
        await redis.aclose()
    except (RedisError, OSError) as error:
        logger.warning("Redis did not close cleanly: %s", type(error).__name__)


@asynccontextmanager
async def redis_guard(
    settings: Settings, at_most: float = math.inf
) -> AsyncIterator[None]:
    """Limit the total time spent on Redis, and report every failure in one way.

    `at_most` can make the usual limit shorter, never longer.

    The client's own timeouts cover one step each. Waiting for a free connection,
    connecting, logging in and running a command are several steps, so together
    they need a limit too.
    """
    try:
        async with asyncio.timeout(min(settings.redis_deadline_seconds, at_most)):
            yield
    # ValueError and TypeError mean that the reply did not have the expected form.
    except (RedisError, OSError, ValueError, TypeError) as error:
        # Only the type: the error's own message can include the address.
        raise RedisUnavailable(
            f"Redis request failed: {type(error).__name__}"
        ) from error


async def get_redis(request: Request) -> Redis:
    """The shared client, which app.main creates at startup."""
    return request.app.state.redis


async def check_redis(
    redis: Annotated[Redis, Depends(get_redis)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> bool:
    """Whether Redis can save something, which every rate limit needs.

    A Redis with full memory still answers a ping, but refuses to save.
    """
    try:
        async with redis_guard(settings):
            await redis.set("birr:health", "1", px=1000)
    except RedisUnavailable as error:
        logger.warning("Redis check failed: %s", error)
        return False
    return True
