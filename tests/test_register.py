from concurrent.futures import ThreadPoolExecutor

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError

from app.auth import hash_password, register_user
from app.config import get_settings
from app.db import get_transaction
from app.errors import ApiError
from app.main import app
from app.models import User

URL = "/api/v1/auth/register"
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


def test_hash_password_uses_argon2id_with_unique_salts():
    first = hash_password(VALID_PASSWORD)
    second = hash_password(VALID_PASSWORD)

    assert first.startswith("$argon2id$")
    assert first != second
    assert VALID_PASSWORD not in first
    assert PasswordHasher().verify(first, VALID_PASSWORD) is True


@pytest.mark.parametrize(
    "payload",
    [
        {"email": "not-an-email", "password": VALID_PASSWORD},
        {"email": "alice@example.com", "password": "too-short"},
        {"email": "alice@example.com", "password": "x" * 129},
        {"email": "alice@example.com"},
        {"password": VALID_PASSWORD},
    ],
)
def test_rejects_invalid_registration_without_echoing_inputs(
    validation_client, payload
):
    response = validation_client.post(URL, json=payload)

    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "VALIDATION_ERROR"
    assert body["error"]["request_id"] == response.headers["X-Request-ID"]
    for value in payload.values():
        assert value not in response.text


def test_rejects_invalid_json_without_echoing_password(validation_client):
    response = validation_client.post(
        URL,
        content='{"email": "alice@example.com", "password": "secret-password-123"',
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "secret-password-123" not in response.text


def test_returns_503_when_database_is_down(test_settings, rate_limit_calls):
    def database_down():
        raise OperationalError("INSERT", {}, Exception("host=secret-db-host"))

    app.dependency_overrides[get_transaction] = database_down
    app.dependency_overrides[get_settings] = lambda: test_settings
    try:
        response = TestClient(app).post(
            URL,
            json={"email": "alice@example.com", "password": VALID_PASSWORD},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert "secret-db-host" not in response.text


def test_registers_user_and_hashes_password(client_with_db, db_connection):
    response = client_with_db.post(
        URL,
        json={"email": "  Alice@Example.COM  ", "password": VALID_PASSWORD},
    )

    assert response.status_code == 201
    body = response.json()
    assert set(body) == {"data", "meta"}
    user_data = body["data"]
    assert set(user_data) == {"id", "email", "created_at"}
    assert user_data["email"] == "alice@example.com"
    assert VALID_PASSWORD not in response.text

    stored = db_connection.execute(select(User).where(User.id == user_data["id"])).one()
    assert stored.email == "alice@example.com"
    assert stored.password_hash.startswith("$argon2id$")
    assert PasswordHasher().verify(stored.password_hash, VALID_PASSWORD) is True


def test_duplicate_email_returns_409_case_insensitively(client_with_db):
    first = client_with_db.post(
        URL,
        json={"email": "alice@example.com", "password": VALID_PASSWORD},
    )
    assert first.status_code == 201

    second = client_with_db.post(
        URL,
        json={"email": "Alice@EXAMPLE.com", "password": "another-valid-password"},
    )

    assert second.status_code == 409
    error = second.json()["error"]
    assert error["code"] == "EMAIL_ALREADY_REGISTERED"
    assert error["request_id"] == second.headers["X-Request-ID"]
    assert "Alice@EXAMPLE.com" not in second.text
    assert "another-valid-password" not in second.text


def test_concurrent_registrations_allow_only_one_account(db_engine):
    with db_engine.begin() as connection:
        connection.execute(text("TRUNCATE users CASCADE"))

    def attempt():
        with db_engine.begin() as connection:
            try:
                return register_user(connection, "race@example.com", VALID_PASSWORD)
            except ApiError as exc:
                return exc.status_code

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: attempt(), range(2)))
    finally:
        with db_engine.begin() as connection:
            connection.execute(text("TRUNCATE users CASCADE"))

    created = [r for r in results if not isinstance(r, int)]
    conflicts = [r for r in results if r == 409]
    assert len(created) == 1
    assert len(conflicts) == 1
