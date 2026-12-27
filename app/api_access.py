"""Authenticate API keys and enforce their shared Redis request quota."""

from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Annotated

from fastapi import Depends, Header, Request, Response, status
from sqlalchemy import Connection

from app.auth import find_active_api_key
from app.db import get_connector
from app.errors import ApiError
from app.rate_limit import MINUTE, AppSettings, SharedRedis, enforce_limit


def check_api_key(
    connect: Annotated[
        Callable[[], AbstractContextManager[Connection]], Depends(get_connector)
    ],
    api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
) -> int:
    """Require an active key and return its ID.

    The database connection goes back to the pool here, before the request waits
    for Redis. Otherwise a slow Redis would soon leave none for other requests.
    """
    key_id = None
    if api_key and len(api_key) <= 128:
        with connect() as connection:
            key_id = find_active_api_key(connection, api_key)
    if key_id is None:
        raise ApiError(
            status.HTTP_401_UNAUTHORIZED,
            "INVALID_API_KEY",
            "A valid X-API-Key header is required.",
            headers={"WWW-Authenticate": "ApiKey"},
        )
    return key_id


async def require_api_access(
    key_id: Annotated[int, Depends(check_api_key)],
    settings: AppSettings,
    redis: SharedRedis,
    request: Request,
    response: Response,
) -> None:
    """Require an active key and count its request in a shared 60-second window.

    The key is checked first, so refused keys are never counted.
    """
    await enforce_limit(
        request,
        response,
        settings,
        redis,
        counter=f"birr:rate:{key_id}",
        limit=settings.api_key_requests_per_minute,
        window_seconds=MINUTE,
        message="This API key has exceeded its request limit.",
    )
