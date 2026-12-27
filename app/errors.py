"""One error format for every failure, and a request ID on every response."""

import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import FastAPI, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger(__name__)

REQUEST_ID_HEADER = "X-Request-ID"

# Codes for errors that FastAPI and Starlette raise themselves, such as an unknown path.
FRAMEWORK_ERROR_CODES = {
    404: ("NOT_FOUND", "The requested item was not found."),
    405: ("METHOD_NOT_ALLOWED", "This method is not allowed on this path."),
}


class ApiError(Exception):
    """Raise this from a route to send an error in the standard format."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}
        self.headers = headers or {}


def invalid_field(field: str, reason: str) -> ApiError:
    """A 422 for a value that has the right form but is not supported.

    It matches FastAPI's own validation errors, and like them it never repeats
    the submitted value.
    """
    return ApiError(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        "VALIDATION_ERROR",
        "The request is not valid.",
        {"fields": [{"field": field, "reason": reason}]},
    )


def error_response(
    request: Request,
    status_code: int,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> JSONResponse:
    request_id = request.state.request_id
    body = {
        "error": {
            "code": code,
            "message": message,
            "details": details or {},
            "request_id": request_id,
        }
    }
    headers = {REQUEST_ID_HEADER: request_id}
    # A counted request shows its limit even if it fails. See app.rate_limit.
    headers |= getattr(request.state, "rate_limit_headers", {})
    return JSONResponse(body, status_code=status_code, headers=headers)


def _field_errors(exc: RequestValidationError) -> list[dict[str, str]]:
    """Keep only where each problem is and why. Never the submitted value."""
    return [
        {"field": ".".join(str(part) for part in error["loc"]), "reason": error["msg"]}
        for error in exc.errors()
    ]


async def _handle_api_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, ApiError)
    response = error_response(
        request, exc.status_code, exc.code, exc.message, exc.details
    )
    if exc.headers:
        response.headers.update(exc.headers)
    return response


async def _handle_validation_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    return error_response(
        request,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        "VALIDATION_ERROR",
        "The request is not valid.",
        {"fields": _field_errors(exc)},
    )


async def _handle_http_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)
    code, message = FRAMEWORK_ERROR_CODES.get(
        exc.status_code, ("HTTP_ERROR", "The request could not be completed.")
    )
    response = error_response(request, exc.status_code, code, message)
    if exc.headers:  # For example, 405 responses must list the allowed methods.
        response.headers.update(exc.headers)
    return response


async def _handle_database_unavailable(
    request: Request, exc: Exception
) -> JSONResponse:
    # Log only the error type: the message can include the SQL and the database's
    # address. The driver's own type says more, such as QueryCanceled for a timeout.
    cause = getattr(exc, "orig", None) or exc
    logger.warning("Database unavailable: %s", type(cause).__name__)
    return error_response(
        request,
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "SERVICE_UNAVAILABLE",
        "A required service is unavailable.",
    )


async def _handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    # Log the details for us, but send only a general message to the caller.
    logger.exception("Unexpected error", exc_info=exc)
    return error_response(
        request,
        status.HTTP_500_INTERNAL_SERVER_ERROR,
        "INTERNAL_ERROR",
        "Something went wrong on our side.",
    )


async def _add_request_id(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    # Always make our own ID. A client-sent ID could be fake or very long.
    request.state.request_id = f"req_{uuid.uuid4().hex}"
    response = await call_next(request)
    response.headers[REQUEST_ID_HEADER] = request.state.request_id
    return response


def install_error_handling(app: FastAPI) -> None:
    app.middleware("http")(_add_request_id)
    app.add_exception_handler(ApiError, _handle_api_error)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(StarletteHTTPException, _handle_http_error)
    app.add_exception_handler(OperationalError, _handle_database_unavailable)
    # Every pooled connection stayed busy for too long.
    app.add_exception_handler(PoolTimeoutError, _handle_database_unavailable)
    app.add_exception_handler(Exception, _handle_unexpected_error)
