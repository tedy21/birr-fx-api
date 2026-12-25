"""HTTP routes for accounts and authentication. The logic lives in app.auth."""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request, status
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    EmailStr,
    Field,
    SecretStr,
)
from sqlalchemy import Connection

from app import auth
from app.config import Settings, get_settings
from app.db import get_transaction
from app.errors import ApiError, error_response
from app.responses import Envelope, envelope

router = APIRouter(prefix="/api/v1/auth")

MAX_BIGINT = 2**63 - 1  # The largest ID PostgreSQL can store or compare.

# "function" commits before the response is sent. FastAPI's default commits after
# it, so a failed commit could follow a success that shows an unsaved API key.
DbTransaction = Annotated[Connection, Depends(get_transaction, scope="function")]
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


class RegisterIn(BaseModel):
    email: NormalizedEmail
    password: SecretStr = Field(min_length=12, max_length=128)


class LoginIn(BaseModel):
    email: NormalizedEmail
    password: SecretStr = Field(min_length=1, max_length=128)


class ApiKeyIn(BaseModel):
    name: ApiKeyName


class RefreshIn(BaseModel):
    refresh_token: SecretStr = Field(min_length=1, max_length=128)


@router.post(
    "/register",
    status_code=status.HTTP_201_CREATED,
    responses={
        409: {"description": "Email already registered"},
        422: {"description": "Invalid input"},
    },
)
def register(
    payload: RegisterIn,
    connection: DbTransaction,
) -> Envelope[auth.UserOut]:
    """Create a new account and return it without its password."""
    return envelope(
        auth.register_user(
            connection, payload.email, payload.password.get_secret_value()
        )
    )


@router.post(
    "/login",
    status_code=status.HTTP_200_OK,
    responses={
        401: {"description": "Invalid email or password"},
        422: {"description": "Invalid input"},
    },
)
def login(
    payload: LoginIn,
    connection: DbTransaction,
    settings: AppSettings,
) -> Envelope[auth.TokenPairOut]:
    """Log in with email and password to receive access and refresh tokens."""
    return envelope(
        auth.login_user(
            connection,
            settings,
            payload.email,
            payload.password.get_secret_value(),
        )
    )


@router.post(
    "/refresh",
    response_model=Envelope[auth.TokenPairOut],
    responses={401: {"description": "Invalid refresh token"}},
)
def refresh(
    payload: RefreshIn,
    request: Request,
    connection: DbTransaction,
    settings: AppSettings,
) -> Envelope[auth.TokenPairOut] | JSONResponse:
    """Rotate a refresh token and revoke its family if an old token is reused."""
    tokens = auth.refresh_user(
        connection, settings, payload.refresh_token.get_secret_value()
    )
    if tokens is None:
        return error_response(
            request,
            status.HTTP_401_UNAUTHORIZED,
            "INVALID_REFRESH_TOKEN",
            "Missing or invalid refresh token.",
        )
    return envelope(tokens)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(payload: RefreshIn, connection: DbTransaction) -> None:
    """Revoke the refresh-token family and end that login session."""
    auth.revoke_refresh_family(connection, payload.refresh_token.get_secret_value())


@router.post("/api-keys", status_code=status.HTTP_201_CREATED)
def create_api_key(
    payload: ApiKeyIn,
    connection: DbTransaction,
    user_id: CurrentUserId,
) -> Envelope[auth.CreatedApiKeyOut]:
    """Create an API key. Its secret is returned only in this response."""
    return envelope(auth.create_api_key(connection, user_id, payload.name))


@router.get("/api-keys")
def list_api_keys(
    connection: DbTransaction,
    user_id: CurrentUserId,
) -> Envelope[list[auth.ApiKeyOut]]:
    """List your active API keys. Revoked and expired keys are left out.

    Neither the key nor its hash is ever returned: use `key_prefix` to tell
    keys apart.
    """
    return envelope(auth.list_api_keys(connection, user_id))


@router.delete(
    "/api-keys/{key_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={404: {"description": "Not your key, or already revoked"}},
)
def revoke_api_key(
    key_id: Annotated[int, Path(gt=0, le=MAX_BIGINT)],
    connection: DbTransaction,
    user_id: CurrentUserId,
) -> None:
    """Revoke one of your API keys. It stops working at once, permanently.

    Revoking it again returns 404, the same as a key that is not yours.
    """
    auth.revoke_api_key(connection, user_id, key_id)
