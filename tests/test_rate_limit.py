"""Each API key may send 60 requests a minute. These tests use real Redis."""

import asyncio
import logging
import math
import socket
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import delete, func, insert, update

from app.auth import create_access_token, create_api_key, revoke_api_key
from app.config import get_settings
from app.db import build_engine, check_database, get_connection, get_connector
from app.main import app
from app.models import ApiKey, User
from app.redis_client import build_redis, close_redis, get_redis
from app.redis_rate_limit import increment_window_counter
from tests.conftest import _test_database_url, redis_for_one_request

DATA_URL = "/api/v1/currencies"


def counter(key_id: int) -> str:
    return f"birr:rate:{key_id}"


def limit_headers(response) -> dict[str, str]:
    """Every rate-limit header, whatever its name, so extra ones are noticed."""
    return {
        name: value
        for name, value in response.headers.items()
        if name.startswith("x-ratelimit") or name == "retry-after"
    }


def shows_remaining(remaining: int) -> dict[str, str]:
    return {"x-ratelimit-limit": "60", "x-ratelimit-remaining": str(remaining)}


# The limit and its headers


def test_60_requests_succeed_and_the_61st_returns_429(real_redis_client):
    for number in range(1, 61):
        response = real_redis_client.get(DATA_URL)
        assert response.status_code == 200, number
        assert limit_headers(response) == shows_remaining(60 - number)

    response = real_redis_client.get(DATA_URL)

    assert response.status_code == 429
    headers = limit_headers(response)
    assert 1 <= int(headers.pop("retry-after")) <= 60
    assert headers == shows_remaining(0)
    # Still the standard error format, with the same request ID in both places.
    error = response.json()["error"]
    assert set(error) == {"code", "message", "details", "request_id"}
    assert error["code"] == "RATE_LIMIT_EXCEEDED"
    assert error["request_id"] == response.headers["X-Request-ID"]


def test_a_counted_request_shows_the_limit_even_if_it_fails(
    real_redis_client, api_key, monkeypatch
):
    client = TestClient(
        app, headers={"X-API-Key": api_key}, raise_server_exceptions=False
    )

    invalid = client.get("/api/v1/convert")
    missing = client.get("/api/v1/sources/unknown/status")

    def broken(connection):
        raise RuntimeError("bug")

    monkeypatch.setattr("app.catalog.list_currencies", broken)
    crashed = client.get(DATA_URL)

    statuses = [r.status_code for r in (invalid, missing, crashed)]
    assert statuses == [422, 404, 500]
    assert limit_headers(invalid) == shows_remaining(59)
    assert limit_headers(missing) == shows_remaining(58)
    assert limit_headers(crashed) == shows_remaining(57)


def test_each_key_has_its_own_limit(real_redis_client, make_api_key):
    for _ in range(61):
        last = real_redis_client.get(DATA_URL)
    assert last.status_code == 429
    _, _, other_key = make_api_key()

    response = real_redis_client.get(DATA_URL, headers={"X-API-Key": other_key})

    assert response.status_code == 200
    assert limit_headers(response) == shows_remaining(59)


def test_refused_keys_are_never_counted(
    real_redis_client, db_connection, make_api_key, redis_command
):
    revoked_user, revoked_id, revoked = make_api_key()
    revoke_api_key(db_connection, revoked_user, revoked_id)
    _, expired_id, expired = make_api_key()
    db_connection.execute(
        update(ApiKey)
        .where(ApiKey.id == expired_id)
        .values(created_at=func.now() - timedelta(days=1), expires_at=func.now())
    )

    for key in ("", "birr_unknown", "x" * 129, revoked, expired):
        response = real_redis_client.get(DATA_URL, headers={"X-API-Key": key})
        assert response.status_code == 401
        assert limit_headers(response) == {}

    assert redis_command("DBSIZE") == 0


def test_revoking_a_key_stops_its_counting(
    real_redis_client, db_connection, make_api_key, redis_command
):
    user_id, key_id, key = make_api_key()
    real_redis_client.get(DATA_URL, headers={"X-API-Key": key})
    revoke_api_key(db_connection, user_id, key_id)

    for _ in range(3):
        refused = real_redis_client.get(DATA_URL, headers={"X-API-Key": key})
        assert refused.status_code == 401

    assert redis_command("GET", counter(key_id)) == b"1"


def test_other_routes_are_not_counted(
    real_redis_client, make_api_key, test_settings, redis_command
):
    app.dependency_overrides[check_database] = lambda: True
    user_id, _, _ = make_api_key()
    token = create_access_token(user_id, test_settings)

    health = real_redis_client.get("/api/v1/health")
    keys = real_redis_client.get(
        "/api/v1/auth/api-keys", headers={"Authorization": f"Bearer {token}"}
    )

    assert (health.status_code, keys.status_code) == (200, 200)
    assert limit_headers(health) == limit_headers(keys) == {}
    assert redis_command("DBSIZE") == 0


# The 60-second window


def test_the_window_starts_with_the_first_request_and_never_moves(
    real_redis_client, make_api_key, redis_command
):
    _, key_id, key = make_api_key()
    headers = {"X-API-Key": key}

    real_redis_client.get(DATA_URL, headers=headers)
    assert 55_000 < redis_command("PTTL", counter(key_id)) <= 60_000

    # Pretend that 40 seconds have passed. More requests must not add time.
    redis_command("PEXPIRE", counter(key_id), "20000")
    real_redis_client.get(DATA_URL, headers=headers)
    assert redis_command("PTTL", counter(key_id)) <= 20_000


def test_waiting_for_retry_after_is_always_long_enough(
    real_redis_client, make_api_key, redis_command
):
    _, key_id, key = make_api_key()
    headers = {"X-API-Key": key}
    # A used-up limit with 1.4 seconds left. Rounding down to 1 would be too short.
    redis_command("SET", counter(key_id), "60", "PX", "1400")

    refused = real_redis_client.get(DATA_URL, headers=headers)
    assert refused.status_code == 429
    time.sleep(int(refused.headers["Retry-After"]))
    accepted = real_redis_client.get(DATA_URL, headers=headers)

    # Redis removed the old counter, so a new window has started.
    assert accepted.status_code == 200
    assert limit_headers(accepted) == shows_remaining(59)


@pytest.mark.parametrize("milliseconds_left", [59_400, 30_001, 2_600])
def test_retry_after_is_the_time_left_rounded_up(
    real_redis_client, make_api_key, redis_command, milliseconds_left
):
    _, key_id, key = make_api_key()
    redis_command("SET", counter(key_id), "60", "PX", str(milliseconds_left))

    before = redis_command("PTTL", counter(key_id))
    response = real_redis_client.get(DATA_URL, headers={"X-API-Key": key})
    after = redis_command("PTTL", counter(key_id))

    retry_after = int(response.headers["Retry-After"])
    assert math.ceil(after / 1000) <= retry_after <= math.ceil(before / 1000)


def test_a_counter_without_an_expiry_cannot_block_a_key_forever(
    real_redis_client, make_api_key, redis_command
):
    _, key_id, key = make_api_key()
    redis_command("SET", counter(key_id), "100")

    response = real_redis_client.get(DATA_URL, headers={"X-API-Key": key})

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "60"
    assert 0 < redis_command("PTTL", counter(key_id)) <= 60_000


# Requests that arrive together


def test_simultaneous_requests_get_exactly_60_successes_per_key(
    redis_url, test_settings
):
    """Two keys at once, with separate database and Redis connections."""
    engine = build_engine(_test_database_url())
    settings = test_settings.model_copy(update={"redis_url": SecretStr(redis_url)})

    def real_connection():
        with engine.connect() as connection:
            yield connection

    with engine.begin() as connection:
        user_id = connection.scalar(
            insert(User)
            .values(email=f"{uuid.uuid4().hex}@example.com", password_hash="stub")
            .returning(User.id)
        )
        keys = [create_api_key(connection, user_id, name).key for name in "ab"]
    app.dependency_overrides[get_connection] = real_connection
    app.dependency_overrides[get_connector] = lambda: engine.connect
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_redis] = redis_for_one_request

    def send(key: str) -> tuple[str, int, str]:
        response = TestClient(app).get(DATA_URL, headers={"X-API-Key": key})
        remaining = response.headers["X-RateLimit-Remaining"]
        return key, response.status_code, remaining

    try:
        with ThreadPoolExecutor(max_workers=20) as pool:
            results = list(pool.map(send, keys * 75))
    finally:
        app.dependency_overrides.clear()
        with engine.begin() as connection:
            connection.execute(delete(User).where(User.id == user_id))
        engine.dispose()

    for key in keys:
        accepted = [int(left) for k, code, left in results if (k, code) == (key, 200)]
        refused = [left for k, code, left in results if (k, code) == (key, 429)]
        # Every accepted request had its own place: 59, 58, ... 0.
        assert sorted(accepted) == list(range(60))
        assert refused == ["0"] * 15


@pytest.fixture
def redis_settings(redis_url, test_settings):
    return test_settings.model_copy(update={"redis_url": SecretStr(redis_url)})


def test_simultaneous_counts_are_never_lost_or_repeated(redis_settings):
    async def count_200_times() -> list[tuple[int, int]]:
        client = build_redis(redis_settings)
        try:
            # Ten times more than the pool has connections, so most must wait.
            return await asyncio.gather(
                *(
                    increment_window_counter(
                        client, redis_settings, "birr:rate:same", 60
                    )
                    for _ in range(200)
                )
            )
        finally:
            await close_redis(client)

    results = asyncio.run(count_200_times())

    assert sorted(count for count, _ in results) == list(range(1, 201))
    assert all(1 <= seconds_left <= 60 for _, seconds_left in results)


def test_nobody_ever_sees_a_counter_without_an_expiry(redis_settings, redis_command):
    """Counting and setting the expiry are one step, even for another client.

    If they were two, a crash between them would leave a counter that never ends.
    """
    stop = threading.Event()

    async def keep_counting() -> None:
        client = build_redis(redis_settings)
        while not stop.is_set():
            await increment_window_counter(
                client, redis_settings, "birr:rate:watched", 60
            )
        await close_redis(client)

    with ThreadPoolExecutor(max_workers=4) as pool:
        workers = [pool.submit(asyncio.run, keep_counting()) for _ in range(4)]
        try:
            seen = set()
            for _ in range(500):
                seen.add(redis_command("PTTL", "birr:rate:watched"))
                # Start a new window every time, as if the old one had expired.
                redis_command("DEL", "birr:rate:watched")
        finally:
            stop.set()
    for worker in workers:
        worker.result()

    assert -1 not in seen  # -1 means "exists, but has no expiry".
    assert max(seen) > 0  # The watcher did see live counters.


# When Redis fails


@pytest.fixture
def silent_redis_url():
    """A server that accepts connections but never answers."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        yield f"redis://:secret-password@127.0.0.1:{server.getsockname()[1]}/0"


@pytest.mark.parametrize("failure", ["refused", "silent", "error", "login"])
def test_a_redis_failure_returns_503_and_never_lets_requests_through(
    real_redis_client, redis_url, silent_redis_url, test_settings, caplog, failure
):
    url = {
        # Port 1 on this machine refuses connections, like a Redis that is down.
        "refused": "redis://:secret-password@127.0.0.1:1/0",
        "silent": silent_redis_url,
        # The test Redis has no such database, so it replies with an error.
        "error": redis_url.rsplit("/", 1)[0] + "/999999",
        # The test Redis has no password, so it refuses the login.
        "login": redis_url.replace("://", "://:secret-password@", 1),
    }[failure]
    working = app.dependency_overrides[get_settings]
    app.dependency_overrides[get_settings] = lambda: test_settings.model_copy(
        update={"redis_url": SecretStr(url)}
    )

    started = time.monotonic()
    with caplog.at_level(logging.WARNING):
        response = real_redis_client.get(DATA_URL)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "RATE_LIMITER_UNAVAILABLE"
    assert limit_headers(response) == {}  # The count is unknown.
    assert time.monotonic() - started < 4  # It must not hang.
    # We can see the outage in the log, but no address or password anywhere.
    assert "Rate limiter unavailable" in caplog.text
    for private in ("127.0.0.1", "secret-password"):
        assert private not in response.text
        assert private not in caplog.text

    # Requests work again as soon as Redis does.
    app.dependency_overrides[get_settings] = working
    assert real_redis_client.get(DATA_URL).status_code == 200
