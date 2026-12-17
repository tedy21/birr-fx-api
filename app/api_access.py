"""Authenticate API keys and enforce their shared Redis request quota."""

from typing import Annotated

from fastapi import Depends, Header, Response, status
from sqlalchemy import Connection

from app.auth import find_active_api_key
from app.config import Settings, get_settings
from app.db import get_connection
from app.errors import ApiError
from app.redis_rate_limit import RedisUnavailable, increment_minute_counter

DbConnection = Annotated[Connection, Depends(get_connection)]
AppSettings = Annotated[Settings, Depends(get_settings)]


def require_api_access(
    connection: DbConnection,
    settings: AppSettings,
    response: Response,
    api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
) -> int:
    """Require an active key and count its request in a shared 60 second window."""
    if not api_key or len(api_key) > 128:
        raise ApiError(
            status.HTTP_401_UNAUTHORIZED,
            "INVALID_API_KEY",
            "A valid X-API-Key header is required.",
            headers={"WWW-Authenticate": "ApiKey"},
        )
    key_id = find_active_api_key(connection, api_key)
    if key_id is None:
        raise ApiError(
            status.HTTP_401_UNAUTHORIZED,
            "INVALID_API_KEY",
            "A valid X-API-Key header is required.",
            headers={"WWW-Authenticate": "ApiKey"},
        )
    try:
        count, reset_after = increment_minute_counter(
            settings.redis_url.get_secret_value(), f"birr:rate:{key_id}"
        )
    except RedisUnavailable as error:
        raise ApiError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "RATE_LIMITER_UNAVAILABLE",
            "A required service is unavailable.",
        ) from error

    limit = settings.api_key_requests_per_minute
    remaining = max(0, limit - count)
    response.headers["X-RateLimit-Limit"] = str(limit)
    response.headers["X-RateLimit-Remaining"] = str(remaining)
    response.headers["X-RateLimit-Reset"] = str(reset_after)
    if count > limit:
        raise ApiError(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "RATE_LIMIT_EXCEEDED",
            "This API key has exceeded its request limit.",
            # A raised error drops the headers set above, so repeat them here.
            headers={
                "X-RateLimit-Limit": str(limit),
                "X-RateLimit-Remaining": str(remaining),
                "Retry-After": str(reset_after),
            },
        )
    return key_id


ApiAccess = Annotated[int, Depends(require_api_access)]
