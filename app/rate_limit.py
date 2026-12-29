"""Refuse requests with 429 when one API key or client sends too many."""

import ipaddress
import logging
from typing import Annotated

from fastapi import Depends, Request, Response, status
from redis.asyncio import Redis

from app.config import PRIVATE_NETWORKS, Settings, get_settings
from app.errors import ApiError
from app.redis_client import RedisUnavailable, get_redis
from app.redis_rate_limit import increment_window_counter

logger = logging.getLogger(__name__)

AppSettings = Annotated[Settings, Depends(get_settings)]
SharedRedis = Annotated[Redis, Depends(get_redis)]

MINUTE = 60
HOUR = 60 * MINUTE


async def enforce_limit(
    request: Request,
    response: Response,
    settings: Settings,
    redis: Redis,
    *,
    counter: str,
    limit: int,
    window_seconds: int,
    message: str,
) -> None:
    """Count this request, show the limit in its headers, and refuse it if over.

    If Redis is unavailable the request is refused with 503, never let through.
    """
    try:
        count, seconds_left = await increment_window_counter(
            redis, settings, counter, window_seconds
        )
    except RedisUnavailable as error:
        logger.warning("Rate limiter unavailable: %s", error)
        raise ApiError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "RATE_LIMITER_UNAVAILABLE",
            "A required service is unavailable.",
        ) from error

    limit_headers = {
        "X-RateLimit-Limit": str(limit),
        "X-RateLimit-Remaining": str(max(0, limit - count)),
    }
    response.headers.update(limit_headers)
    # Errors use a new response, so error_response() adds these headers again.
    request.state.rate_limit_headers = limit_headers
    if count > limit:
        raise ApiError(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "RATE_LIMIT_EXCEEDED",
            message,
            headers={"Retry-After": str(seconds_left)},
        )


def _client_address(request: Request, settings: Settings) -> str:
    """Find the caller's address, as far as the host's proxies can be trusted.

    Never read X-Forwarded-For here, because anyone can send it. Uvicorn has
    already used it to set request.client, but only if the connection came from a
    proxy listed in FORWARDED_ALLOW_IPS.

    Behind Cloudflare, CLIENT_IP_HEADER names the header that Cloudflare sets
    itself. It is ignored if the connection came from a public address. That does NOT
    prove that Cloudflare sent it: every connection from the host's own network looks
    the same. Only Cloudflare, by refusing or replacing a fake header, protects it.

    If the header is missing, repeated or invalid, callers share one limit.
    """
    address = request.client.host if request.client else ""
    if settings.client_ip_header and _is_private(address):
        values = request.headers.getlist(settings.client_ip_header)
        if len(values) == 1:
            return values[0]
    return address


def _is_private(address: str) -> bool:
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False
    return any(parsed in network for network in PRIVATE_NETWORKS)


def client_network(request: Request, settings: Settings) -> str:
    """The IP address, or IPv6 network, to count a request under."""
    try:
        address = ipaddress.ip_address(_client_address(request, settings))
    except ValueError:
        return "unknown"  # Clients without a usable address share one limit.
    if isinstance(address, ipaddress.IPv4Address):
        return str(address)
    if address.ipv4_mapped:  # ::ffff:192.0.2.1 is 192.0.2.1 written as IPv6.
        return str(address.ipv4_mapped)
    # One IPv6 user usually has a whole /64 network, so counting single addresses
    # would let them take a new one for every attempt.
    return str(ipaddress.IPv6Network((int(address), 64), strict=False))


async def limit_logins(
    request: Request, response: Response, settings: AppSettings, redis: SharedRedis
) -> None:
    await enforce_limit(
        request,
        response,
        settings,
        redis,
        counter=f"birr:login:{client_network(request, settings)}",
        limit=settings.login_attempts_per_minute,
        window_seconds=MINUTE,
        message="Too many login attempts. Try again later.",
    )


async def limit_registrations(
    request: Request, response: Response, settings: AppSettings, redis: SharedRedis
) -> None:
    await enforce_limit(
        request,
        response,
        settings,
        redis,
        counter=f"birr:register:{client_network(request, settings)}",
        limit=settings.registration_attempts_per_hour,
        window_seconds=HOUR,
        message="Too many registration attempts. Try again later.",
    )
