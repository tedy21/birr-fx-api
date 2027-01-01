"""HTTP routes for accounts and authentication. The logic lives in app.auth."""

import re
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request, status
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    EmailStr,
    Field,
    SecretStr,
)

from app import auth
from app.config import Settings, get_settings
from app.db import Transactor
from app.errors import ApiError, error_response
from app.password_slots import run_in_password_slot
from app.rate_limit import limit_logins, limit_registrations
from app.responses import Envelope, envelope

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])

MAX_BIGINT = 2**63 - 1  # The largest ID PostgreSQL can store or compare.

AppSettings = Annotated[Settings, Depends(get_settings)]

_bearer_scheme = HTTPBearer(auto_error=False)


def require_user_id(
    credentials: Annotated[
        HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)
    ],
    settings: AppSettings,
) -> int:
    """Validate `Authorization: Bearer <access_token>` and return the user ID."""
    if (
        credentials is None
        or credentials.scheme.lower() != "bearer"
        or not credentials.credentials
    ):
        raise ApiError(
            status.HTTP_401_UNAUTHORIZED,
            "INVALID_TOKEN",
            "Missing or invalid access token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return auth.verify_access_token(credentials.credentials, settings)


CurrentUserId = Annotated[int, Depends(require_user_id)]


def _strip_text(value: object) -> object:
    return value.strip() if isinstance(value, str) else value


NormalizedEmail = Annotated[
    EmailStr,
    BeforeValidator(_strip_text),
    AfterValidator(str.lower),
]


def _require_printable(value: str) -> str:
    # Also refuses NUL, which PostgreSQL text columns cannot store.
    if not value.isprintable():
        raise ValueError("Must contain only printable characters")
    return value


ApiKeyName = Annotated[
    str,
    BeforeValidator(_strip_text),
    Field(min_length=1, max_length=100),
    AfterValidator(_require_printable),
]


_DATE_TIME_WITH_ZONE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?"
    r"(Z|[+-][0-9]{2}:[0-9]{2})"
)


def _parse_expiry(value: object) -> datetime:
    """Read a date and time with a time zone, and change it to UTC.

    Pydantic alone would also accept numbers, as Unix time.
    """
    if isinstance(value, str) and _DATE_TIME_WITH_ZONE.fullmatch(value):
        try:
            return datetime.fromisoformat(value).astimezone(UTC)
        except (ValueError, OverflowError):
            pass  # Such as 30 February. Python's message would repeat the value.
    raise ValueError(
        "Must be a date and time with a time zone, such as 2030-01-31T00:00:00Z"
    )


ExpiresAt = Annotated[datetime, BeforeValidator(_parse_expiry)]


class RegisterIn(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "email": "user@example.com",
                    "password": "correct-horse-battery-staple",
                }
            ]
        }
    )

    email: NormalizedEmail
    password: SecretStr = Field(min_length=12, max_length=128)


class LoginIn(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "email": "user@example.com",
                    "password": "correct-horse-battery-staple",
                }
            ]
        }
    )

    email: NormalizedEmail
    password: SecretStr = Field(min_length=1, max_length=128)


class ApiKeyIn(BaseModel):
    # Refuse unknown fields: ignoring a misspelled expires_at would create a key
    # that never expires.
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "name": "my-app-key",
                    "expires_at": "2030-01-31T00:00:00Z",
                }
            ]
        },
    )

    name: ApiKeyName
    expires_at: ExpiresAt | None = None  # None means the key never expires.


class RefreshIn(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"examples": [{"refresh_token": "<refresh-token>"}]}
    )

    refresh_token: SecretStr = Field(min_length=1, max_length=128)


@router.post(
    "/register",
    status_code=status.HTTP_201_CREATED,
    # Runs before the other dependencies, so a refused request never opens a
    # database connection or hashes a password.
    dependencies=[Depends(limit_registrations)],
    responses={
        409: {"description": "Email already registered"},
        422: {"description": "Invalid input"},
        429: {"description": "Too many attempts from this IP address"},
    },
)
async def register(
    payload: RegisterIn,
    begin: Transactor,
    settings: AppSettings,
) -> Envelope[auth.UserOut]:
    """Create a new account and return it without its password."""

    def save() -> auth.UserOut:
        with begin() as connection:
            return auth.register_user(
                connection, payload.email, payload.password.get_secret_value()
            )

    return envelope(await run_in_password_slot(settings, save))


@router.post(
    "/login",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(limit_logins)],  # Also runs first, as for /register.
    responses={
        401: {"description": "Invalid email or password"},
        422: {"description": "Invalid input"},
        429: {"description": "Too many attempts from this IP address"},
    },
)
async def login(
    payload: LoginIn,
    begin: Transactor,
    settings: AppSettings,
) -> Envelope[auth.TokenPairOut]:
    """Log in with email and password to receive access and refresh tokens."""

    def check() -> auth.TokenPairOut:
        with begin() as connection:
            return auth.login_user(
                connection,
                settings,
                payload.email,
                payload.password.get_secret_value(),
            )

    return envelope(await run_in_password_slot(settings, check))


@router.post(
    "/refresh",
    response_model=Envelope[auth.TokenPairOut],
    responses={401: {"description": "Invalid refresh token"}},
)
def refresh(
    payload: RefreshIn,
    request: Request,
    begin: Transactor,
    settings: AppSettings,
) -> Envelope[auth.TokenPairOut] | JSONResponse:
    """Rotate a refresh token and revoke its family if an old token is reused."""
    with begin() as connection:
        tokens = auth.refresh_user(
            connection, settings, payload.refresh_token.get_secret_value()
        )
    # Committed by now, also when there are no tokens: a reused token has just
    # revoked its family.
    if tokens is None:
        return error_response(
            request,
            status.HTTP_401_UNAUTHORIZED,
            "INVALID_REFRESH_TOKEN",
            "Missing or invalid refresh token.",
        )
    return envelope(tokens)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(payload: RefreshIn, begin: Transactor) -> None:
    """Revoke the refresh-token family and end that login session."""
    with begin() as connection:
        auth.revoke_refresh_family(connection, payload.refresh_token.get_secret_value())


@router.post(
    "/api-keys",
    status_code=status.HTTP_201_CREATED,
    responses={409: {"description": "The account already has 3 active keys"}},
)
def create_api_key(
    payload: ApiKeyIn,
    begin: Transactor,
    user_id: CurrentUserId,
) -> Envelope[auth.CreatedApiKeyOut]:
    """Create an API key. Its secret is returned only in this response.

    `expires_at` is optional and cannot be changed later. It needs a time zone,
    such as `2030-01-31T00:00:00Z`. The key is refused from that moment. Without
    it, the key works until you revoke it.

    An account can have 3 active keys. Revoked and expired keys do not count.
    """
    with begin() as connection:
        created = auth.create_api_key(
            connection, user_id, payload.name, payload.expires_at
        )
    # Only shown once it is really saved.
    return envelope(created)


@router.get("/api-keys")
def list_api_keys(
    begin: Transactor,
    user_id: CurrentUserId,
) -> Envelope[list[auth.ApiKeyOut]]:
    """List your active API keys. Revoked and expired keys are left out.

    Neither the key nor its hash is ever returned: use `key_prefix` to tell
    keys apart.
    """
    with begin() as connection:
        return envelope(auth.list_api_keys(connection, user_id))


@router.delete(
    "/api-keys/{key_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={404: {"description": "Not your key, or already revoked"}},
)
def revoke_api_key(
    key_id: Annotated[int, Path(gt=0, le=MAX_BIGINT)],
    begin: Transactor,
    user_id: CurrentUserId,
) -> None:
    """Revoke one of your API keys. It stops working at once, permanently.

    Revoking it again returns 404, the same as a key that is not yours.
    """
    with begin() as connection:
        auth.revoke_api_key(connection, user_id, key_id)
