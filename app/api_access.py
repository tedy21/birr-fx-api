"""Authenticate API keys and enforce their shared Redis request quota."""

from typing import Annotated

from fastapi import Depends, Header, Request, Response, status
from sqlalchemy import Connection

from app.auth import find_active_api_key
from app.db import get_connection
from app.errors import ApiError
from app.rate_limit import MINUTE, AppSettings, enforce_limit

DbConnection = Annotated[Connection, Depends(get_connection)]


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
    enforce_limit(
        request,
        response,
        settings,
        counter=f"birr:rate:{key_id}",
        limit=settings.api_key_requests_per_minute,
        window_seconds=MINUTE,
        message="This API key has exceeded its request limit.",
    )
    return key_id


ApiAccess = Annotated[int, Depends(require_api_access)]
