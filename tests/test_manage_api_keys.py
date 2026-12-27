"""Listing and revoking API keys: only your own, and never their secrets."""

import threading
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, delete, func, insert, select, update

from app.auth import create_access_token, create_api_key, hash_token, revoke_api_key
from app.config import get_settings
from app.db import build_engine, get_connection, get_connector, get_transaction
from app.errors import ApiError
from app.main import app
from app.models import ApiKey, User
from tests.conftest import _test_database_url

URL = "/api/v1/auth/api-keys"
DATA_URL = "/api/v1/currencies"
SAFE_FIELDS = {"id", "name", "key_prefix", "created_at", "expires_at", "revoked_at"}


@pytest.fixture
def bearer(test_settings):
    """Headers that sign in as a user."""

    def headers(user_id: int) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {create_access_token(user_id, test_settings)}"
        }

    return headers


def set_expiry(connection: Connection, key_id: int, from_now: timedelta) -> None:
    """Move a key's expiry. now() is fixed during a test's transaction."""
    connection.execute(
        update(ApiKey)
        .where(ApiKey.id == key_id)
        .values(
            created_at=func.now() - timedelta(days=30),
            expires_at=func.now() + from_now,
        )
    )


def listed_ids(client: TestClient, headers: dict[str, str]) -> list[int]:
    response = client.get(URL, headers=headers)
    assert response.status_code == 200
    return [key["id"] for key in response.json()["data"]]


def revoked_at(connection: Connection, key_id: int) -> datetime | None:
    return connection.scalar(select(ApiKey.revoked_at).where(ApiKey.id == key_id))


def assert_not_found(response) -> None:
    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "API_KEY_NOT_FOUND"
    assert error["message"] == "No active API key has this ID."
    assert error["details"] == {}


# Listing


def test_the_list_shows_only_safe_fields(client_with_db, make_api_key, bearer):
    user_id, key_id, key = make_api_key()

    response = client_with_db.get(URL, headers=bearer(user_id))

    assert set(response.json()) == {"data", "meta"}
    [listed] = response.json()["data"]
    assert set(listed) == SAFE_FIELDS
    assert listed["id"] == key_id
    assert listed["name"] == "test key"
    assert listed["key_prefix"] == key[:12]
    assert listed["expires_at"] is None
    assert listed["revoked_at"] is None
    assert key not in response.text
    assert hash_token(key) not in response.text


def test_the_list_is_empty_without_keys(client_with_db, db_connection, bearer):
    user_id = db_connection.scalar(
        insert(User)
        .values(email="no-keys@example.com", password_hash="$argon2id$stub")
        .returning(User.id)
    )

    assert listed_ids(client_with_db, bearer(user_id)) == []


def test_revoked_keys_are_not_listed(
    client_with_db, db_connection, make_api_key, bearer
):
    user_id, first_id, _ = make_api_key()
    second = create_api_key(db_connection, user_id, "second")
    third = create_api_key(db_connection, user_id, "third")
    assert listed_ids(client_with_db, bearer(user_id)) == [
        first_id,
        second.id,
        third.id,
    ]

    client_with_db.delete(f"{URL}/{second.id}", headers=bearer(user_id))

    assert listed_ids(client_with_db, bearer(user_id)) == [first_id, third.id]


@pytest.mark.parametrize(
    ("from_now", "is_listed"),
    [
        (timedelta(microseconds=1), True),
        (timedelta(0), False),
        (timedelta(microseconds=-1), False),
    ],
    ids=["just-before-expiry", "exactly-at-expiry", "just-after-expiry"],
)
def test_a_key_is_listed_only_until_it_expires(
    client_with_db, db_connection, make_api_key, bearer, from_now, is_listed
):
    user_id, key_id, _ = make_api_key()
    set_expiry(db_connection, key_id, from_now)

    expected = [key_id] if is_listed else []
    assert listed_ids(client_with_db, bearer(user_id)) == expected


def test_the_list_shows_the_expiry_date_in_utc(
    client_with_db, db_connection, make_api_key, bearer
):
    user_id, key_id, _ = make_api_key()
    set_expiry(db_connection, key_id, timedelta(days=30))
    saved = db_connection.scalar(select(ApiKey.expires_at).where(ApiKey.id == key_id))
    # The database session's own time zone must not reach the response.
    db_connection.exec_driver_sql("SET LOCAL TIME ZONE 'Africa/Addis_Ababa'")

    [listed] = client_with_db.get(URL, headers=bearer(user_id)).json()["data"]

    assert listed["expires_at"].endswith("Z")
    assert datetime.fromisoformat(listed["expires_at"]) == saved


# Revoking


def test_revoking_stops_the_key_and_has_no_body(
    client_with_db, db_connection, make_api_key, bearer
):
    user_id, key_id, key = make_api_key()

    response = client_with_db.delete(f"{URL}/{key_id}", headers=bearer(user_id))

    assert response.status_code == 204
    assert response.content == b""
    assert revoked_at(db_connection, key_id) is not None
    used = client_with_db.get(DATA_URL, headers={"X-API-Key": key})
    assert used.status_code == 401


def test_revoking_one_key_leaves_the_others_working(
    client_with_db, db_connection, make_api_key, bearer
):
    user_id, key_id, _ = make_api_key()
    other = create_api_key(db_connection, user_id, "other")

    client_with_db.delete(f"{URL}/{key_id}", headers=bearer(user_id))

    used = client_with_db.get(DATA_URL, headers={"X-API-Key": other.key})
    assert used.status_code == 200


def test_revoking_again_returns_404_and_keeps_the_first_time(
    client_with_db, db_connection, make_api_key, bearer
):
    user_id, key_id, _ = make_api_key()
    client_with_db.delete(f"{URL}/{key_id}", headers=bearer(user_id))
    first_time = revoked_at(db_connection, key_id)

    response = client_with_db.delete(f"{URL}/{key_id}", headers=bearer(user_id))

    assert_not_found(response)
    assert revoked_at(db_connection, key_id) == first_time


def test_another_users_key_looks_the_same_as_a_missing_one(
    client_with_db, db_connection, make_api_key, bearer
):
    _, key_id, key = make_api_key()
    attacker_id, _, _ = make_api_key()

    foreign = client_with_db.delete(f"{URL}/{key_id}", headers=bearer(attacker_id))
    missing = client_with_db.delete(f"{URL}/{10**15}", headers=bearer(attacker_id))

    assert_not_found(foreign)
    assert_not_found(missing)
    assert revoked_at(db_connection, key_id) is None
    used = client_with_db.get(DATA_URL, headers={"X-API-Key": key})
    assert used.status_code == 200


def test_an_expired_key_can_still_be_revoked(
    client_with_db, db_connection, make_api_key, bearer
):
    user_id, key_id, _ = make_api_key()
    set_expiry(db_connection, key_id, timedelta(days=-1))

    response = client_with_db.delete(f"{URL}/{key_id}", headers=bearer(user_id))

    assert response.status_code == 204
    assert revoked_at(db_connection, key_id) is not None


@pytest.mark.parametrize(
    ("key_id", "status_code"),
    [("0", 422), ("-1", 422), ("abc", 422), (str(2**63 - 1), 404), (str(2**63), 422)],
    ids=["zero", "negative", "text", "largest-id", "too-large-for-postgresql"],
)
def test_unusual_key_ids_never_cause_a_500(
    client_with_db, make_api_key, bearer, key_id, status_code
):
    user_id, _, _ = make_api_key()
    client = TestClient(app, raise_server_exceptions=False)

    response = client.delete(f"{URL}/{key_id}", headers=bearer(user_id))

    assert response.status_code == status_code


# Who may call these routes


@pytest.mark.parametrize("token", ["none", "expired"])
@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_a_valid_access_token_is_required(
    client_with_db, db_connection, make_api_key, test_settings, method, token
):
    user_id, key_id, _ = make_api_key()
    headers = {}
    if token == "expired":
        an_hour_ago = datetime.now(UTC) - timedelta(hours=1)
        old = create_access_token(user_id, test_settings, now=an_hour_ago)
        headers = {"Authorization": f"Bearer {old}"}
    url = URL if method == "GET" else f"{URL}/{key_id}"

    # client_with_db also sends a valid X-API-Key, which must not be enough.
    response = client_with_db.request(method, url, headers=headers)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_TOKEN"
    assert revoked_at(db_connection, key_id) is None


# Real transactions that commit, like production


@pytest.fixture
def committed_key(test_settings, rate_limit_calls):
    """A saved key and a client whose requests commit. Deleted afterwards."""
    engine = build_engine(_test_database_url())

    def real_transaction() -> Iterator[Connection]:
        with engine.begin() as connection:
            yield connection

    def real_connection() -> Iterator[Connection]:
        with engine.connect() as connection:
            yield connection

    app.dependency_overrides[get_transaction] = real_transaction
    app.dependency_overrides[get_connection] = real_connection
    app.dependency_overrides[get_connector] = lambda: engine.connect
    app.dependency_overrides[get_settings] = lambda: test_settings
    email = f"revoke-{uuid.uuid4().hex}@example.com"
    try:
        with engine.begin() as connection:
            user_id = connection.scalar(
                insert(User)
                .values(email=email, password_hash="$argon2id$stub")
                .returning(User.id)
            )
            created = create_api_key(connection, user_id, "race")
        yield TestClient(app), engine, user_id, created
    finally:
        app.dependency_overrides.clear()
        with engine.begin() as connection:
            # Deleting a user also deletes their keys.
            connection.execute(delete(User).where(User.email == email))
        engine.dispose()


def test_two_revocations_at_once_revoke_only_once(committed_key):
    _, engine, user_id, key = committed_key
    second_result: list[int] = []

    def second_revoke() -> None:
        try:
            with engine.begin() as connection:
                revoke_api_key(connection, user_id, key.id)
                second_result.append(204)
        except ApiError as error:
            second_result.append(error.status_code)

    waiting = threading.Thread(target=second_revoke)
    with engine.begin() as first:
        revoke_api_key(first, user_id, key.id)
        first_time = revoked_at(first, key.id)

        # The first transaction holds the row lock, so the second must wait.
        waiting.start()
        waiting.join(timeout=0.5)
        assert waiting.is_alive()
    waiting.join(timeout=10)
    assert not waiting.is_alive()

    assert second_result == [404]
    with engine.connect() as connection:
        assert revoked_at(connection, key.id) == first_time


def test_a_waiting_revocation_still_works_if_the_first_rolls_back(committed_key):
    _, engine, user_id, key = committed_key

    def second_revoke() -> None:
        with engine.begin() as connection:
            revoke_api_key(connection, user_id, key.id)

    waiting = threading.Thread(target=second_revoke)
    with engine.connect() as first:
        revoke_api_key(first, user_id, key.id)
        waiting.start()
        waiting.join(timeout=0.5)
        assert waiting.is_alive()
        first.rollback()
    waiting.join(timeout=10)
    assert not waiting.is_alive()

    with engine.connect() as connection:
        assert revoked_at(connection, key.id) is not None


def test_the_key_is_already_refused_when_the_204_is_sent(committed_key, bearer):
    client, _, user_id, key = committed_key
    statuses: list[int] = []

    async def watched_app(scope, receive, send):
        async def watched_send(message):
            if message["type"] == "http.response.start" and message["status"] == 204:
                # A separate connection, at the moment the caller hears "done".
                used = TestClient(app).get(DATA_URL, headers={"X-API-Key": key.key})
                statuses.append(used.status_code)
            await send(message)

        await app(scope, receive, watched_send)

    assert client.get(DATA_URL, headers={"X-API-Key": key.key}).status_code == 200

    TestClient(watched_app).delete(f"{URL}/{key.id}", headers=bearer(user_id))

    assert statuses == [401]
