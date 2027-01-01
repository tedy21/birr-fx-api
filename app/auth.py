"""Account registration, login and token helpers. No HTTP code here."""

import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import status
from pydantic import AfterValidator, BaseModel, ConfigDict
from sqlalchemy import (
    ColumnElement,
    Connection,
    and_,
    func,
    insert,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.config import Settings
from app.errors import ApiError, invalid_field
from app.models import ApiKey, RefreshToken, User

# Argon2id with argon2-cffi's recommended defaults (64 MiB, 3 passes, 4 lanes).
_password_hasher = PasswordHasher()
# Used when an email is unknown so login timing does not reveal whether it exists.
_DUMMY_PASSWORD_HASH = _password_hasher.hash("dummy-password-for-timing-equalization")

JWT_ALGORITHM = "HS256"

MAX_ACTIVE_API_KEYS = 3


class UserOut(BaseModel):
    """Public account fields. Never includes the password or its hash."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "id": 1,
                    "email": "user@example.com",
                    "created_at": "2026-01-07T08:00:00Z",
                }
            ]
        }
    )

    id: int
    email: str
    created_at: datetime


class TokenPairOut(BaseModel):
    """Access and refresh tokens returned by login and refresh."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "access_token": "<jwt-access-token>",
                    "refresh_token": "<refresh-token>",
                    "token_type": "bearer",
                    "expires_in": 900,
                }
            ]
        }
    )

    access_token: str
    refresh_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int


# PostgreSQL returns times in its session's time zone. Responses always use UTC.
UtcDatetime = Annotated[datetime, AfterValidator(lambda value: value.astimezone(UTC))]


class ApiKeyOut(BaseModel):
    """Safe details of an API key. Never includes the key or its hash."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "id": 1,
                    "name": "my-app-key",
                    "key_prefix": "birr_ab12cd34",
                    "created_at": "2026-01-07T08:00:00Z",
                    "expires_at": "2030-01-31T00:00:00Z",
                    "revoked_at": None,
                }
            ]
        }
    )

    id: int
    name: str
    key_prefix: str
    created_at: UtcDatetime
    expires_at: UtcDatetime | None  # None means the key never expires.
    revoked_at: UtcDatetime | None


class CreatedApiKeyOut(ApiKeyOut):
    """A new key's details with the key itself. Only creation returns this."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "id": 1,
                    "name": "my-app-key",
                    "key_prefix": "birr_ab12cd34",
                    "created_at": "2026-01-07T08:00:00Z",
                    "expires_at": "2030-01-31T00:00:00Z",
                    "revoked_at": None,
                    "key": "birr_<secret-api-key>",
                }
            ]
        }
    )

    key: str


def hash_password(password: str) -> str:
    """Hash a password with Argon2id and a fresh random salt."""
    return _password_hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    """Verify a password against its stored Argon2 hash."""
    try:
        return _password_hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def hash_token(token: str) -> str:
    """Hash a high-entropy random token with SHA-256."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_access_token(
    user_id: int, settings: Settings, now: datetime | None = None
) -> str:
    """Issue a signed JWT access token for API key management routes."""
    issued_at = now or datetime.now(UTC)
    expires_at = issued_at + timedelta(minutes=settings.access_token_ttl_minutes)
    payload = {
        "sub": str(user_id),
        "type": "access",
        "iat": issued_at,
        "exp": expires_at,
        "jti": uuid.uuid4().hex,
    }
    return jwt.encode(
        payload,
        settings.jwt_secret.get_secret_value(),
        algorithm=JWT_ALGORITHM,
    )


def verify_access_token(token: str, settings: Settings) -> int:
    """Validate an access token's signature, algorithm, expiry and type.

    Returns the authenticated user's ID, or raises 401 without leaking details.
    """
    unauthorized = _invalid_access_token()
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret.get_secret_value(),
            algorithms=[JWT_ALGORITHM],
            options={"require": ["exp", "iat", "sub", "type"]},
        )
    except jwt.InvalidTokenError as error:
        raise unauthorized from error

    if payload.get("type") != "access":
        raise unauthorized

    subject = payload.get("sub")
    if not isinstance(subject, str) or not subject.isascii() or not subject.isdigit():
        raise unauthorized
    user_id = int(subject)
    if user_id <= 0:
        raise unauthorized
    return user_id


def register_user(connection: Connection, email: str, password: str) -> UserOut:
    """Create a new user account, or fail with 409 if the email already exists.

    Expects `email` to be validated and lowercased by the caller.
    """
    password_hash = hash_password(password)

    # Let PostgreSQL's unique constraint settle concurrent registrations atomically.
    statement = (
        pg_insert(User)
        .values(email=email, password_hash=password_hash)
        .on_conflict_do_nothing(constraint="uq_users_email")
        .returning(User.id, User.email, User.created_at)
    )
    row = connection.execute(statement).first()
    if row is None:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            "EMAIL_ALREADY_REGISTERED",
            "An account with this email already exists.",
        )
    return UserOut(**row._mapping)


def login_user(
    connection: Connection,
    settings: Settings,
    email: str,
    password: str,
    now: datetime | None = None,
) -> TokenPairOut:
    """Authenticate email/password and issue a 15-minute access + 7-day refresh token.

    Only the SHA-256 hash of the refresh token is persisted in the database.
    """
    row = connection.execute(
        select(User.id, User.password_hash).where(User.email == email)
    ).first()

    # Always run Argon2 verification so unknown emails take the same time as
    # wrong passwords.
    password_hash = row.password_hash if row is not None else _DUMMY_PASSWORD_HASH
    password_ok = verify_password(password_hash, password)
    if row is None or not password_ok:
        raise ApiError(
            status.HTTP_401_UNAUTHORIZED,
            "INVALID_CREDENTIALS",
            "Invalid email or password.",
        )

    issued_at = now or datetime.now(UTC)
    raw_refresh_token = secrets.token_urlsafe(32)
    refresh_expires_at = issued_at + timedelta(days=settings.refresh_token_ttl_days)
    connection.execute(
        insert(RefreshToken).values(
            user_id=row.id,
            token_hash=hash_token(raw_refresh_token),
            family_id=uuid.uuid4(),
            expires_at=refresh_expires_at,
        )
    )

    access_token = create_access_token(row.id, settings, now=issued_at)
    return TokenPairOut(
        access_token=access_token,
        refresh_token=raw_refresh_token,
        expires_in=settings.access_token_ttl_minutes * 60,
    )


def refresh_user(
    connection: Connection,
    settings: Settings,
    raw_refresh_token: str,
    now: datetime | None = None,
) -> TokenPairOut | None:
    """Rotate a refresh token; replay revokes every token in its family.

    Return None on an invalid token so the HTTP layer can send a 401 response
    normally, allowing the transaction containing replay revocation to commit.
    """
    issued_at = now or datetime.now(UTC)
    token_hash = hash_token(raw_refresh_token)
    if _lock_token_family(connection, token_hash) is None:
        return None
    # Read the token only after locking, so its used and revoked times are current.
    token = connection.execute(
        select(RefreshToken).where(RefreshToken.token_hash == token_hash)
    ).one()

    if token.used_at is not None:
        connection.execute(
            update(RefreshToken)
            .where(
                RefreshToken.family_id == token.family_id,
                RefreshToken.revoked_at.is_(None),
            )
            .values(revoked_at=issued_at)
        )
        return None
    if token.revoked_at is not None or token.expires_at <= issued_at:
        return None

    connection.execute(
        update(RefreshToken)
        .where(RefreshToken.id == token.id)
        .values(used_at=issued_at)
    )
    next_refresh_token = secrets.token_urlsafe(32)
    connection.execute(
        insert(RefreshToken).values(
            user_id=token.user_id,
            token_hash=hash_token(next_refresh_token),
            family_id=token.family_id,
            expires_at=issued_at + timedelta(days=settings.refresh_token_ttl_days),
        )
    )
    return TokenPairOut(
        access_token=create_access_token(token.user_id, settings, now=issued_at),
        refresh_token=next_refresh_token,
        expires_in=settings.access_token_ttl_minutes * 60,
    )


def revoke_refresh_family(connection: Connection, raw_refresh_token: str) -> None:
    """Revoke a refresh-token family, ending the user's current session."""
    family_id = _lock_token_family(connection, hash_token(raw_refresh_token))
    if family_id is None:
        raise _invalid_refresh_token()
    connection.execute(
        update(RefreshToken)
        .where(
            RefreshToken.family_id == family_id,
            RefreshToken.revoked_at.is_(None),
        )
        .values(revoked_at=datetime.now(UTC))
    )


def _lock_token_family(connection: Connection, token_hash: str) -> uuid.UUID | None:
    """Make refresh, replay and logout for one login session take turns.

    Every family keeps its first token, so locking that row locks the family.
    Locking only the submitted token would let a refresh in progress add a new
    token that a revocation at the same moment cannot see.
    """
    family_id = connection.scalar(
        select(RefreshToken.family_id).where(RefreshToken.token_hash == token_hash)
    )
    if family_id is None:
        return None
    connection.execute(
        select(RefreshToken.id)
        .where(RefreshToken.family_id == family_id)
        .order_by(RefreshToken.id)
        .limit(1)
        .with_for_update()
    )
    return family_id


def _invalid_access_token() -> ApiError:
    return ApiError(
        status.HTTP_401_UNAUTHORIZED,
        "INVALID_TOKEN",
        "Missing or invalid access token.",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _invalid_refresh_token() -> ApiError:
    return ApiError(
        status.HTTP_401_UNAUTHORIZED,
        "INVALID_REFRESH_TOKEN",
        "Missing or invalid refresh token.",
    )


def _is_active_api_key() -> ColumnElement[bool]:
    """The one meaning of "active": not revoked, and not yet expired."""
    return and_(
        ApiKey.revoked_at.is_(None),
        # PostgreSQL's clock decides, so every API server agrees.
        or_(ApiKey.expires_at.is_(None), ApiKey.expires_at > func.now()),
    )


def _check_api_key_limit(connection: Connection, user_id: int) -> None:
    """Refuse with 409 if the user already has the most active keys allowed.

    Locks the user's row until the transaction ends, so requests to create keys
    for one user take turns. The caller must insert in this same transaction.
    """
    # This UPDATE changes nothing, but it locks the row. SELECT ... FOR UPDATE
    # would be unsafe under REPEATABLE READ: the count below could miss a key saved
    # during the wait. After an UPDATE, PostgreSQL refuses that transaction instead.
    # It does not block this user's logins, because the row's ID stays the same.
    owner = connection.scalar(
        update(User)
        .where(User.id == user_id)
        .values(password_hash=User.password_hash)
        .returning(User.id)
    )
    if owner is None:  # The token is valid, but its account no longer exists.
        raise _invalid_access_token()

    # Keep this a separate query. Under READ COMMITTED, which app.db sets, it
    # starts after the wait above and so sees a key that the last request saved.
    active = connection.scalar(
        select(func.count())
        .select_from(ApiKey)
        .where(ApiKey.user_id == user_id, _is_active_api_key())
    )
    if active >= MAX_ACTIVE_API_KEYS:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            "API_KEY_LIMIT_REACHED",
            f"An account can have at most {MAX_ACTIVE_API_KEYS} active API keys."
            " Revoke one to create another.",
        )


def create_api_key(
    connection: Connection,
    user_id: int,
    name: str,
    expires_at: datetime | None = None,
) -> CreatedApiKeyOut:
    """Create a high-entropy key; return plaintext once and persist only its hash.

    `expires_at` must include a time zone. None means the key never expires.
    """
    # Compare with PostgreSQL's clock, because that clock also decides later
    # whether the key has expired.
    if expires_at is not None and expires_at <= connection.scalar(select(func.now())):
        raise invalid_field("body.expires_at", "Must be in the future")
    _check_api_key_limit(connection, user_id)
    raw_key = f"birr_{secrets.token_urlsafe(32)}"
    key_prefix = raw_key[:12]
    row = connection.execute(
        insert(ApiKey)
        .values(
            user_id=user_id,
            name=name,
            key_hash=hash_token(raw_key),
            key_prefix=key_prefix,
            expires_at=expires_at,
        )
        .returning(
            ApiKey.id,
            ApiKey.name,
            ApiKey.key_prefix,
            ApiKey.created_at,
            ApiKey.expires_at,
            ApiKey.revoked_at,
        )
    ).one()
    return CreatedApiKeyOut(**row._mapping, key=raw_key)


def list_api_keys(connection: Connection, user_id: int) -> list[ApiKeyOut]:
    """List a user's active keys: not revoked, and not yet expired."""
    rows = connection.execute(
        select(
            ApiKey.id,
            ApiKey.name,
            ApiKey.key_prefix,
            ApiKey.created_at,
            ApiKey.expires_at,
            ApiKey.revoked_at,
        )
        .where(ApiKey.user_id == user_id, _is_active_api_key())
        .order_by(ApiKey.id)
    )
    return [ApiKeyOut(**row._mapping) for row in rows]


def revoke_api_key(connection: Connection, user_id: int, key_id: int) -> None:
    """Revoke an owned key; use the same 404 for missing and foreign keys.

    One UPDATE checks and revokes together. If two arrive at once, PostgreSQL makes
    the second wait and check again, so it finds nothing to revoke and gets the 404.
    """
    row = connection.execute(
        update(ApiKey)
        .where(
            ApiKey.id == key_id,
            ApiKey.user_id == user_id,
            ApiKey.revoked_at.is_(None),
        )
        .values(revoked_at=datetime.now(UTC))
        .returning(ApiKey.id)
    ).first()
    if row is None:
        raise ApiError(
            status.HTTP_404_NOT_FOUND,
            "API_KEY_NOT_FOUND",
            "No active API key has this ID.",
        )


def find_active_api_key(connection: Connection, raw_key: str) -> int | None:
    """Return the key's ID if it exists and is neither revoked nor expired."""
    return connection.scalar(
        select(ApiKey.id).where(
            ApiKey.key_hash == hash_token(raw_key), _is_active_api_key()
        )
    )
