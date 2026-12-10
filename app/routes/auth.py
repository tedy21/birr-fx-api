"""HTTP routes for accounts and authentication. The logic lives in app.auth."""

from typing import Annotated

from fastapi import APIRouter, Depends, status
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
from app.db import get_transaction
from app.responses import Envelope, envelope

router = APIRouter(prefix="/api/v1/auth")

DbTransaction = Annotated[Connection, Depends(get_transaction)]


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
