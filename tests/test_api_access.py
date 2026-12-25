"""The X-API-Key check on data routes, and its Redis request limit."""

import threading

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.api_access import increment_minute_counter as real_counter
from app.auth import create_access_token, revoke_api_key
from app.config import get_settings
from app.main import app

DATA_URL = "/api/v1/currencies"


def assert_invalid_key(response, sent_key: str | None = None) -> None:
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_API_KEY"
    assert response.headers["WWW-Authenticate"] == "ApiKey"
    if sent_key:
        assert sent_key not in response.text


def test_a_valid_key_is_accepted_and_counted(client_with_db, rate_limit_calls):
    response = client_with_db.get(DATA_URL)

    assert response.status_code == 200
    assert len(rate_limit_calls) == 1
    assert rate_limit_calls[0].startswith("birr:rate:")


def test_a_missing_key_returns_401_and_is_not_counted(client_with_db, rate_limit_calls):
    # A new client without the default header, but with the same test database.
    response = TestClient(app).get(DATA_URL)

    assert_invalid_key(response)
    assert rate_limit_calls == []


@pytest.mark.parametrize(
    "bad_key",
    ["", "birr_not-a-real-key", "x" * 129],
    ids=["empty", "unknown", "too-long"],
)
def test_an_invalid_key_returns_401_and_is_not_counted(
    client_with_db, rate_limit_calls, bad_key
):
    response = client_with_db.get(DATA_URL, headers={"X-API-Key": bad_key})

    assert_invalid_key(response, bad_key)
    assert rate_limit_calls == []


def test_a_revoked_key_returns_401(
    client_with_db, db_connection, make_api_key, rate_limit_calls
):
    user_id, key_id, key = make_api_key()
    assert client_with_db.get(DATA_URL, headers={"X-API-Key": key}).status_code == 200

    revoke_api_key(db_connection, user_id, key_id)

    response = client_with_db.get(DATA_URL, headers={"X-API-Key": key})
    assert_invalid_key(response, key)
    assert len(rate_limit_calls) == 1  # Only the request before revoking.


def test_a_user_cannot_revoke_another_users_key(
    client_with_db, make_api_key, test_settings
):
    _, key_id, key = make_api_key()
    other_user_id, _, _ = make_api_key()
    other_token = create_access_token(other_user_id, test_settings)

    response = client_with_db.delete(
        f"/api/v1/auth/api-keys/{key_id}",
        headers={"Authorization": f"Bearer {other_token}"},
    )

    # The same 404 as a missing key, so other users' key IDs are not revealed.
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "API_KEY_NOT_FOUND"
    assert client_with_db.get(DATA_URL, headers={"X-API-Key": key}).status_code == 200


def test_a_user_lists_only_their_own_keys(client_with_db, make_api_key, test_settings):
    make_api_key()  # Someone else's key.
    my_user_id, my_key_id, _ = make_api_key()
    token = create_access_token(my_user_id, test_settings)

    response = client_with_db.get(
        "/api/v1/auth/api-keys", headers={"Authorization": f"Bearer {token}"}
    )

    assert response.status_code == 200
    assert [key["id"] for key in response.json()["data"]] == [my_key_id]
    assert "key_hash" not in response.text


def test_redis_outage_returns_503(client_with_db, test_settings, monkeypatch):
    monkeypatch.setattr("app.api_access.increment_minute_counter", real_counter)
    # Port 1 on this machine refuses connections, like a Redis that is down.
    down = test_settings.model_copy(
        update={"redis_url": SecretStr("redis://127.0.0.1:1/0")}
    )
    app.dependency_overrides[get_settings] = lambda: down

    response = client_with_db.get(DATA_URL)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "RATE_LIMITER_UNAVAILABLE"
    assert "127.0.0.1" not in response.text


@pytest.fixture
def real_redis_client(client_with_db, redis_url, test_settings, monkeypatch):
    """The usual client, but with the real counter and the test Redis."""
    monkeypatch.setattr("app.api_access.increment_minute_counter", real_counter)
    settings = test_settings.model_copy(update={"redis_url": SecretStr(redis_url)})
    app.dependency_overrides[get_settings] = lambda: settings
    return client_with_db


def test_the_61st_request_in_a_minute_returns_429(real_redis_client):
    for number in range(1, 61):
        response = real_redis_client.get(DATA_URL)
        assert response.status_code == 200, number
        assert response.headers["X-RateLimit-Limit"] == "60"
        assert response.headers["X-RateLimit-Remaining"] == str(60 - number)

    response = real_redis_client.get(DATA_URL)

    assert response.status_code == 429
    assert 1 <= int(response.headers["Retry-After"]) <= 60
    assert response.headers["X-RateLimit-Limit"] == "60"
    assert response.headers["X-RateLimit-Remaining"] == "0"
    # Still the standard error format, with the same request ID in both places.
    error = response.json()["error"]
    assert set(error) == {"code", "message", "details", "request_id"}
    assert error["code"] == "RATE_LIMIT_EXCEEDED"
    assert error["request_id"] == response.headers["X-Request-ID"]


def test_each_key_has_its_own_limit(real_redis_client, make_api_key):
    for _ in range(61):
        real_redis_client.get(DATA_URL)
    _, _, other_key = make_api_key()

    response = real_redis_client.get(DATA_URL, headers={"X-API-Key": other_key})

    assert response.status_code == 200
    assert response.headers["X-RateLimit-Remaining"] == "59"


def test_concurrent_counts_are_atomic(redis_url):
    counts: list[int] = []
    lock = threading.Lock()

    def count_once() -> None:
        count, reset_after = real_counter(redis_url, "birr:rate:atomic-test")
        assert 1 <= reset_after <= 60
        with lock:
            counts.append(count)

    threads = [threading.Thread(target=count_once) for _ in range(100)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # Every request got its own number: none were lost or counted twice.
    assert sorted(counts) == list(range(1, 101))
