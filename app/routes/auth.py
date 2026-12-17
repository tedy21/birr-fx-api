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

DbTransaction = Annotated[Connection, Depends(get_transaction)]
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


class RegisterIn(BaseModel):
    email: NormalizedEmail
    password: SecretStr = Field(min_length=12, max_length=128)


class LoginIn(BaseModel):
    email: NormalizedEmail
    password: SecretStr = Field(min_length=1, max_length=128)


class ApiKeyIn(BaseModel):
    name: str = Field(min_length=1, max_length=100, strip_whitespace=True)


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


@router.post("/keys", status_code=status.HTTP_201_CREATED)
def create_api_key(
    payload: ApiKeyIn,
    connection: DbTransaction,
    user_id: CurrentUserId,
) -> Envelope[auth.CreatedApiKeyOut]:
    """Create an API key. Its secret is returned only in this response."""
    return envelope(auth.create_api_key(connection, user_id, payload.name))


@router.get("/keys")
def list_api_keys(
    connection: DbTransaction,
    user_id: CurrentUserId,
) -> Envelope[list[auth.ApiKeyOut]]:
    """List key names and prefixes without exposing any key secrets."""
    return envelope(auth.list_api_keys(connection, user_id))


@router.delete("/keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
def revoke_api_key(
    key_id: Annotated[int, Path(gt=0)],
    connection: DbTransaction,
    user_id: CurrentUserId,
) -> None:
    """Revoke one of the current user's active API keys."""
    auth.revoke_api_key(connection, user_id, key_id)
