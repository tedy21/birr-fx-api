"""Creating API keys: random, shown once, and stored only as a hash and prefix."""

import base64
import hashlib
import logging
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, insert, select
from sqlalchemy.exc import OperationalError

from app.auth import create_access_token
from app.db import get_transactor
from app.main import app
from app.models import ApiKey, User

URL = "/api/v1/auth/api-keys"
DATA_URL = "/api/v1/currencies"


@pytest.fixture
def owner_id(db_connection) -> int:
    """A user who has no API keys yet."""
    return db_connection.scalar(
        insert(User)
        .values(email="new-key-owner@example.com", password_hash="$argon2id$stub")
        .returning(User.id)
    )


@pytest.fixture
def owner_headers(owner_id, test_settings) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(owner_id, test_settings)}"}


def count_keys(connection, user_id: int) -> int:
    return connection.scalar(
        select(func.count()).select_from(ApiKey).where(ApiKey.user_id == user_id)
    )


def test_a_new_key_is_returned_and_works(client_with_db, owner_headers):
    response = client_with_db.post(URL, json={"name": "laptop"}, headers=owner_headers)

    assert response.status_code == 201
    assert set(response.json()) == {"data", "meta"}
    data = response.json()["data"]
    assert data["name"] == "laptop"
    assert data["revoked_at"] is None
    assert data["key"].startswith(data["key_prefix"])

    used = client_with_db.get(DATA_URL, headers={"X-API-Key": data["key"]})
    assert used.status_code == 200


def test_only_the_hash_and_a_short_prefix_are_stored(
    client_with_db, db_connection, owner_id, owner_headers
):
    response = client_with_db.post(URL, json={"name": "laptop"}, headers=owner_headers)
    key = response.json()["data"]["key"]

    # Check every column, so a new column holding the key would fail this test.
    row = db_connection.execute(
        select(ApiKey.__table__).where(ApiKey.user_id == owner_id)
    ).one()
    assert all(key not in str(value) for value in row)
    assert row.key_hash == hashlib.sha256(key.encode()).hexdigest()
    # The prefix helps a user recognise a key, but reveals little of its secret.
    assert row.key_prefix == key[:12]


def test_the_key_is_shown_only_once(client_with_db, owner_headers):
    created = client_with_db.post(URL, json={"name": "laptop"}, headers=owner_headers)
    data = created.json()["data"]

    listed = client_with_db.get(URL, headers=owner_headers)

    assert [item["id"] for item in listed.json()["data"]] == [data["id"]]
    assert "key" not in listed.json()["data"][0]
    assert data["key"] not in listed.text


def test_each_key_has_its_own_32_random_bytes(client_with_db, owner_headers):
    secrets_seen = set()
    for _ in range(3):
        response = client_with_db.post(
            URL, json={"name": "same"}, headers=owner_headers
        )
        assert response.status_code == 201
        encoded = response.json()["data"]["key"].removeprefix("birr_")
        secret = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        assert len(secret) >= 32
        secrets_seen.add(secret)

    assert len(secrets_seen) == 3


def test_the_key_is_never_logged(client_with_db, owner_headers, caplog):
    with caplog.at_level(logging.DEBUG):
        response = client_with_db.post(
            URL, json={"name": "laptop"}, headers=owner_headers
        )

    assert response.json()["data"]["key"] not in caplog.text


def test_a_key_cannot_be_created_for_someone_else(
    client_with_db, db_connection, make_api_key, owner_id, owner_headers
):
    victim_id, _, _ = make_api_key()

    response = client_with_db.post(
        URL, json={"name": "laptop", "user_id": victim_id}, headers=owner_headers
    )

    assert response.status_code == 422
    assert count_keys(db_connection, owner_id) == 0
    assert count_keys(db_connection, victim_id) == 1  # Only the one they had.


@pytest.mark.parametrize(
    "field", ["expiresAt", "expires", "EXPIRES_AT", "expires_at ", "key", "revoked_at"]
)
def test_an_unknown_field_returns_422_and_creates_nothing(
    client_with_db, db_connection, owner_id, owner_headers, field
):
    # Ignoring a misspelled expires_at would create a key that never expires.
    value = "2099-01-31T00:00:00Z"

    response = client_with_db.post(
        URL, json={"name": "laptop", field: value}, headers=owner_headers
    )

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert [problem["field"] for problem in error["details"]["fields"]] == [
        f"body.{field}"
    ]
    assert value not in response.text
    assert count_keys(db_connection, owner_id) == 0


@pytest.mark.parametrize(
    ("optional", "expires_at"),
    [
        ({}, None),
        ({"expires_at": None}, None),
        ({"expires_at": "2099-01-31T00:00:00Z"}, "2099-01-31T00:00:00Z"),
    ],
    ids=["left-out", "null", "set"],
)
def test_the_known_optional_field_is_still_accepted(
    client_with_db, owner_headers, optional, expires_at
):
    response = client_with_db.post(
        URL, json={"name": "laptop", **optional}, headers=owner_headers
    )

    assert response.status_code == 201
    assert response.json()["data"]["expires_at"] == expires_at


def test_an_api_key_cannot_create_more_keys(client_with_db):
    # client_with_db sends a valid X-API-Key, but no access token.
    response = client_with_db.post(URL, json={"name": "laptop"})

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_TOKEN"


@pytest.mark.parametrize(
    ("sent", "saved"),
    [("  laptop  ", "laptop"), ("x" * 100, "x" * 100), ("ስልክ 📱", "ስልክ 📱")],
    ids=["trimmed", "longest", "unicode"],
)
def test_a_valid_name_is_saved(client_with_db, owner_headers, sent, saved):
    response = client_with_db.post(URL, json={"name": sent}, headers=owner_headers)

    assert response.status_code == 201
    assert response.json()["data"]["name"] == saved


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"name": None},
        {"name": ""},
        {"name": "   "},
        {"name": "x" * 101},
        # PostgreSQL text cannot hold a NUL character.
        {"name": "bad\x00name"},
        {"name": "bad\nname"},
    ],
    ids=["missing", "null", "empty", "spaces", "too-long", "nul", "newline"],
)
def test_an_invalid_name_returns_422_and_creates_nothing(
    client_with_db, db_connection, owner_id, owner_headers, payload
):
    # Turn an unexpected exception into a 500 response, as the real server does.
    client = TestClient(app, raise_server_exceptions=False)

    response = client.post(URL, json=payload, headers=owner_headers)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    assert count_keys(db_connection, owner_id) == 0


def test_a_failed_commit_never_shows_a_key(
    client_with_db, db_connection, owner_headers
):
    """The key is shown once, so a success must mean that it was really saved."""

    @contextmanager
    def commit_fails():
        yield db_connection
        raise OperationalError("COMMIT", {}, Exception("connection lost"))

    app.dependency_overrides[get_transactor] = lambda: commit_fails
    client = TestClient(app, raise_server_exceptions=False)

    response = client.post(URL, json={"name": "laptop"}, headers=owner_headers)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert "birr_" not in response.text
