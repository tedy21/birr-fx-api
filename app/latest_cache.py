"""Keep the answers of /rates/latest in Redis for up to 5 minutes.

Every key includes a version number. After an import saves new rates it raises that
number, so requests stop finding the old answers, which then expire by themselves.

The cache only saves time. If it fails, the answer comes from PostgreSQL instead.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Depends
from pydantic import ValidationError
from redis.asyncio import Redis

from app.config import Settings, get_settings
from app.rates import LatestFilters, LatestRates
from app.redis_client import (
    RedisUnavailable,
    build_redis,
    close_redis,
    get_redis,
    redis_guard,
)

logger = logging.getLogger(__name__)

VERSION_KEY = "birr:latest:version"
TTL_SECONDS = 5 * 60
# Reading and writing may each take this long. PostgreSQL answers quickly too, so
# waiting longer for a cache makes no sense.
TIMEOUT_SECONDS = 0.5


def cache_key(version: int, filters: LatestFilters) -> str:
    """A different key for every version and every combination of filters.

    It uses every field of LatestFilters, so a new filter cannot be forgotten. By now
    the values are checked and the defaults applied, and none of them can be "*".
    """
    parts = [f"{name}={value or '*'}" for name, value in filters.model_dump().items()]
    return ":".join(["birr:latest", f"v{version}", *parts])


class LatestCache:
    def __init__(self, redis: Redis, settings: Settings) -> None:
        self._redis = redis
        self._settings = settings

    async def get_or_load(
        self, filters: LatestFilters, load: Callable[[], Awaitable[LatestRates]]
    ) -> LatestRates:
        """Return the cached answer, or load it and cache it for the next request.

        The version is read before load() runs, and the answer is saved under that
        same version. If an import finishes in between, the answer may be old, but
        it is saved under the old version, where no later request looks.
        """
        try:
            async with redis_guard(self._settings, at_most=TIMEOUT_SECONDS):
                version = int(await self._redis.get(VERSION_KEY) or 0)
                key = cache_key(version, filters)
                saved = await self._redis.get(key)
        except RedisUnavailable as error:
            logger.warning("Rate cache not read: %s", error)
            return await load()  # Don't try to write: Redis has just failed.

        if saved is not None:
            try:
                return LatestRates.model_validate_json(saved)
            except ValidationError:
                # Such as an answer from an older release. It is replaced below.
                logger.warning("Rate cache entry ignored: unexpected form")

        latest = await load()
        try:
            async with redis_guard(self._settings, at_most=TIMEOUT_SECONDS):
                await self._redis.set(key, latest.model_dump_json(), ex=TTL_SECONDS)
        except RedisUnavailable as error:
            logger.warning("Rate cache not written: %s", error)
        return latest


def get_latest_cache(
    redis: Annotated[Redis, Depends(get_redis)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> LatestCache:
    return LatestCache(redis, settings)


def start_new_version(settings: Settings) -> bool:
    """Make every cached answer out of date. For the importer, which is not async.

    Call it only after the new rates are committed. Any earlier, and a request could
    still read the old rates and cache them under the new version.
    """
    try:
        asyncio.run(_raise_version(settings))
    except RedisUnavailable as error:
        logger.error(
            "Rate cache not renewed, so it may show old rates for up to %s seconds: %s",
            TTL_SECONDS,
            error,
        )
        return False
    return True


async def _raise_version(settings: Settings) -> None:
    redis = build_redis(settings)
    try:
        async with redis_guard(settings):
            await redis.incr(VERSION_KEY)
    finally:
        await close_redis(redis)
