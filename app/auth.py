"""Account registration and password hashing. No HTTP code here."""

from datetime import datetime

from argon2 import PasswordHasher
from fastapi import status
from pydantic import BaseModel
from sqlalchemy import Connection
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.errors import ApiError
from app.models import User

# Argon2id with argon2-cffi's recommended defaults (64 MiB, 3 passes, 4 lanes).
_password_hasher = PasswordHasher()


class UserOut(BaseModel):
    """Public account fields. Never includes the password or its hash."""

    id: int
    email: str
    created_at: datetime


def hash_password(password: str) -> str:
    """Hash a password with Argon2id and a fresh random salt."""
    return _password_hasher.hash(password)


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
