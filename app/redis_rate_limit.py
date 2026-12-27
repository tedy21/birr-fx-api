"""The single atomic Redis operation used by rate limits."""

import math

from redis.asyncio import Redis

from app.config import Settings
from app.redis_client import redis_guard

# Redis runs a script as one step, so no other command can run in the middle and a
# counter can never be left without an expiry. PTTL is negative for a counter that
# has none: normally a new one, whose window starts now.
_COUNT_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
local ms_left = redis.call('PTTL', KEYS[1])
if ms_left < 0 then
  ms_left = tonumber(ARGV[1])
  redis.call('PEXPIRE', KEYS[1], ms_left)
end
return {count, ms_left}
"""


async def increment_window_counter(
    redis: Redis, settings: Settings, key: str, window_seconds: int
) -> tuple[int, int]:
    """Count one request in a window that starts with the first one.

    Returns the count and the whole seconds until the window ends, rounded up so
    that waiting that long is always enough. Raises RedisUnavailable on failure.
    """
    async with redis_guard(settings):
        count, ms_left = await redis.eval(_COUNT_SCRIPT, 1, key, window_seconds * 1000)
        return int(count), max(1, math.ceil(int(ms_left) / 1000))
