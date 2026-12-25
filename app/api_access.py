"""Authenticate API keys and enforce their shared Redis request quota."""

import logging
from typing import Annotated

from fastapi import Depends, Header, Request, Response, status
from sqlalchemy import Connection

from app.auth import find_active_api_key
from app.config import Settings, get_settings
from app.db import get_connection
from app.errors import ApiError
from app.redis_rate_limit import RedisUnavailable, increment_minute_counter

logger = logging.getLogger(__name__)

DbConnection = Annotated[Connection, Depends(get_connection)]
AppSettings = Annotated[Settings, Depends(get_settings)]


def require_api_access(
    connection: DbConnection,
    settings: AppSettings,
    request: Request,
    response: Response,
    api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
) -> int:
    """Require an active key and count its request in a shared 60-second window.

    The key is checked first, so refused keys are never counted.
    """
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
        count, seconds_left = increment_minute_counter(
            settings.redis_url.get_secret_value(), f"birr:rate:{key_id}"
        )
    except RedisUnavailable as error:
        logger.warning("Rate limiter unavailable: %s", error)
        raise ApiError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "RATE_LIMITER_UNAVAILABLE",
            "A required service is unavailable.",
        ) from error

    limit = settings.api_key_requests_per_minute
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
            "This API key has exceeded its request limit.",
            headers={"Retry-After": str(seconds_left)},
        )
    return key_id


ApiAccess = Annotated[int, Depends(require_api_access)]
