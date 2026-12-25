from datetime import UTC, datetime, timedelta

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.auth import (
    JWT_ALGORITHM,
    create_access_token,
    hash_password,
    hash_token,
    verify_password,
)
from app.config import get_settings
from app.db import get_transaction
from app.main import app
from app.models import RefreshToken

REGISTER_URL = "/api/v1/auth/register"
LOGIN_URL = "/api/v1/auth/login"
VALID_PASSWORD = "correct-horse-battery-staple"


@pytest.fixture
def validation_client(test_settings, rate_limit_calls):
    """A client for input validation tests that never touch the database."""

    def unused_transaction():
        yield None

    app.dependency_overrides[get_transaction] = unused_transaction
    app.dependency_overrides[get_settings] = lambda: test_settings
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_verify_password_accepts_match_and_rejects_mismatch_or_bad_hash():
    digest = hash_password(VALID_PASSWORD)

    assert verify_password(digest, VALID_PASSWORD) is True
    assert verify_password(digest, "wrong-password") is False
    assert verify_password("not-an-argon2-hash", VALID_PASSWORD) is False


def test_create_access_token_has_15_minute_expiry_and_access_type(test_settings):
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    token = create_access_token(user_id=42, settings=test_settings, now=now)

    claims = jwt.decode(
        token,
        test_settings.jwt_secret.get_secret_value(),
        algorithms=[JWT_ALGORITHM],
        options={"verify_exp": False},
    )
    assert claims["sub"] == "42"
    assert claims["type"] == "access"
    assert claims["exp"] - claims["iat"] == 15 * 60


def test_hash_token_uses_sha256_without_storing_plaintext():
    raw_token = "sample-refresh-token-value"
    digest = hash_token(raw_token)

    assert len(digest) == 64
    assert digest == hash_token(raw_token)
    assert raw_token not in digest


@pytest.mark.parametrize(
    "payload",
    [
        {"email": "not-an-email", "password": VALID_PASSWORD},
        {"email": "alice@example.com", "password": ""},
        {"email": "alice@example.com"},
        {"password": VALID_PASSWORD},
    ],
)
def test_rejects_invalid_login_input_without_echoing_values(validation_client, payload):
    response = validation_client.post(LOGIN_URL, json=payload)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    for value in payload.values():
        if value:
            assert value not in response.text


def test_rejects_invalid_json_without_echoing_password(validation_client):
    response = validation_client.post(
        LOGIN_URL,
        content='{"email": "alice@example.com", "password": "secret-password-123"',
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "secret-password-123" not in response.text


def test_returns_503_when_database_is_down(test_settings, rate_limit_calls):
    def database_down():
        raise OperationalError("SELECT", {}, Exception("host=secret-db-host"))

    app.dependency_overrides[get_transaction] = database_down
    app.dependency_overrides[get_settings] = lambda: test_settings
    try:
        response = TestClient(app).post(
            LOGIN_URL,
            json={"email": "alice@example.com", "password": VALID_PASSWORD},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert "secret-db-host" not in response.text


def test_login_returns_tokens_and_stores_only_refresh_hash(
    client_with_db, db_connection, test_settings
):
    reg = client_with_db.post(
        REGISTER_URL,
        json={"email": "alice@example.com", "password": VALID_PASSWORD},
    )
    user_id = reg.json()["data"]["id"]

    before = datetime.now(UTC)
    response = client_with_db.post(
        LOGIN_URL,
        json={"email": "  ALICE@Example.com  ", "password": VALID_PASSWORD},
    )
    after = datetime.now(UTC)

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"data", "meta"}
    tokens = body["data"]
    assert set(tokens) == {
        "access_token",
        "refresh_token",
        "token_type",
        "expires_in",
    }
    assert tokens["token_type"] == "bearer"
    assert tokens["expires_in"] == 900

    claims = jwt.decode(
        tokens["access_token"],
        test_settings.jwt_secret.get_secret_value(),
        algorithms=[JWT_ALGORITHM],
    )
    assert claims["sub"] == str(user_id)
    assert claims["type"] == "access"
    assert claims["exp"] - claims["iat"] == 900

    stored = db_connection.execute(
        select(RefreshToken).where(RefreshToken.user_id == user_id)
    ).one()
    assert stored.token_hash == hash_token(tokens["refresh_token"])
    assert stored.token_hash != tokens["refresh_token"]
    assert stored.used_at is None
    assert stored.revoked_at is None
    assert (
        before + timedelta(days=7) - timedelta(seconds=5)
        <= stored.expires_at
        <= after + timedelta(days=7) + timedelta(seconds=5)
    )


def test_wrong_password_and_unknown_email_return_identical_401(
    client_with_db, db_connection
):
    client_with_db.post(
        REGISTER_URL,
        json={"email": "alice@example.com", "password": VALID_PASSWORD},
    )

    wrong_pw = client_with_db.post(
        LOGIN_URL,
        json={"email": "alice@example.com", "password": "wrong"},
    )
    unknown_email = client_with_db.post(
        LOGIN_URL,
        json={"email": "nobody@example.com", "password": VALID_PASSWORD},
    )

    assert wrong_pw.status_code == 401
    assert unknown_email.status_code == 401
    assert wrong_pw.json()["error"]["code"] == "INVALID_CREDENTIALS"
    assert (
        wrong_pw.json()["error"]["message"] == unknown_email.json()["error"]["message"]
    )
    assert db_connection.execute(select(RefreshToken)).all() == []
