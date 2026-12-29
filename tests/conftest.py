import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated

import pytest
import redis.asyncio
from fastapi import Depends
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, delete, insert, text

from app.config import Settings, get_settings
from app.latest_cache import get_latest_cache
from app.models import RateObservation, User
from app.rates import LatestFilters, LatestRates
from app.redis_client import build_redis, close_redis, get_redis
from tests.redis_proxy import RedisProxy

type StartApp = Callable[..., AbstractContextManager[TestClient]]

FRANKFURTER_FIXTURES = Path(__file__).parent / "fixtures" / "frankfurter"


@pytest.fixture
def frankfurter_response():
    """Return a made-up Frankfurter reply as raw text, like the real feed sends it."""

    def load(name: str) -> str:
        return (FRANKFURTER_FIXTURES / f"{name}.json").read_text()

    return load


@pytest.fixture
def db_connection():
    """A connection to a migrated test database. Every change is undone afterwards."""
    engine = create_engine(_test_database_url())
    with engine.connect() as connection:
        transaction = connection.begin()
        try:
            yield connection
        finally:
            transaction.rollback()
    engine.dispose()


@pytest.fixture
def db_engine():
    """An engine for code that commits its own transactions. Tables start empty."""
    engine = create_engine(_test_database_url())
    _empty_import_tables(engine)
    try:
        yield engine
    finally:
        _empty_import_tables(engine)
        engine.dispose()


@pytest.fixture
def test_settings():
    """Made-up settings, so tests never depend on the developer's .env file."""
    return Settings(
        _env_file=None,
        database_url="postgresql+psycopg://unused@localhost/unused",
        # Nothing listens here, so a test can never count in a developer's Redis.
        redis_url="redis://127.0.0.1:1/0",
        jwt_secret="test-only-secret-that-is-long-enough",
        rates_source_url="https://feed.example/rates",
    )


@pytest.fixture
def make_api_key(db_connection):
    """Create a user and a real API key with the app's own key code.

    Returns (user_id, key_id, plaintext key). Undone with the test transaction.
    """
    from app.auth import create_api_key

    def make() -> tuple[int, int, str]:
        user_id = db_connection.scalar(
            insert(User)
            .values(
                email=f"key-owner-{uuid.uuid4().hex}@example.com",
                password_hash="$argon2id$stub",
            )
            .returning(User.id)
        )
        created = create_api_key(db_connection, user_id, "test key")
        return user_id, created.id, created.key

    return make


@pytest.fixture
def api_key(make_api_key) -> str:
    """A valid plaintext API key for a new user."""
    return make_api_key()[2]


@pytest.fixture
def rate_limit_calls(monkeypatch) -> Iterator[list[str]]:
    """Replace only the Redis counter, never the checks around it.

    Each call is recorded, so tests can see whether a request was counted.
    Tests about rate limits use real Redis instead (see real_redis_client).
    """
    from app.main import app

    calls: list[str] = []

    async def count(redis, settings, key: str, window_seconds: int) -> tuple[int, int]:
        assert redis is None  # Only the fake counter, never a real Redis.
        calls.append(key)
        return 1, window_seconds

    monkeypatch.setattr("app.rate_limit.increment_window_counter", count)
    app.dependency_overrides[get_redis] = lambda: None
    yield calls
    app.dependency_overrides.pop(get_redis, None)


class NoCache:
    """Always reads the database, so tests about rates see every change at once.

    Tests about the cache itself are in test_latest_cache.py.
    """

    async def get_or_load(
        self, filters: LatestFilters, load: Callable[[], Awaitable[LatestRates]]
    ) -> LatestRates:
        return await load()


@pytest.fixture
def client_with_db(db_connection, test_settings, api_key, rate_limit_calls):
    """Routes use the test connection, so every change is undone afterwards."""
    from fastapi.testclient import TestClient

    from app.db import get_connector, get_transactor
    from app.main import app

    @contextmanager
    def _test_transaction():
        with db_connection.begin_nested():
            yield db_connection

    app.dependency_overrides[get_connector] = lambda: lambda: nullcontext(db_connection)
    app.dependency_overrides[get_transactor] = lambda: _test_transaction
    app.dependency_overrides[get_latest_cache] = NoCache
    app.dependency_overrides[get_settings] = lambda: test_settings
    # Every request sends a real key, so the production key check still runs.
    yield TestClient(app, headers={"X-API-Key": api_key})
    app.dependency_overrides.clear()


async def redis_for_one_request(
    settings: Annotated[Settings, Depends(get_settings)],
) -> AsyncIterator[redis.asyncio.Redis]:
    """A Redis client for one request, instead of the app's shared one.

    Unless it starts the app, TestClient gives every request its own event loop,
    and a pooled connection works only in the loop that opened it. The tests in
    test_redis_reliability.py start the app, so they use the shared client.
    """
    client = build_redis(settings)
    try:
        yield client
    finally:
        await close_redis(client)


@pytest.fixture
def real_redis_client(client_with_db, redis_url, test_settings, monkeypatch):
    """The usual client, but with the real counter and the test Redis."""
    from app.main import app
    from app.redis_rate_limit import increment_window_counter

    monkeypatch.setattr(
        "app.rate_limit.increment_window_counter", increment_window_counter
    )
    settings = test_settings.model_copy(update={"redis_url": SecretStr(redis_url)})
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_redis] = redis_for_one_request
    return client_with_db


@pytest.fixture
def save_rates(db_connection):
    """Start with no rates, then save made-up ones. All undone after the test.

    save_rates(("USD", "160.5", date(2026, 1, 5)), ...)
    """
    db_connection.execute(delete(RateObservation))

    def save(
        *rates: tuple[str, str, date],
        rate_type: str = "REFERENCE",
        side: str = "MID",
    ) -> list[int]:
        rows = [
            {
                "source_id": "nbe",
                "base_currency": base,
                "quote_currency": "ETB",
                "rate_type": rate_type,
                "side": side,
                "rate": Decimal(rate),
                "effective_date": day,
                "fetched_at": datetime(2026, 1, 7, 8, 0, tzinfo=UTC),
            }
            for base, rate, day in rates
        ]
        query = insert(RateObservation).returning(RateObservation.id)
        return list(db_connection.scalars(query, rows))

    return save


def _test_database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        return url
    # GitHub Actions sets CI. There, a missing database must not pass quietly.
    if os.environ.get("CI"):
        pytest.fail("TEST_DATABASE_URL is not set in CI")
    pytest.skip("Set TEST_DATABASE_URL to run tests that need PostgreSQL")


def _empty_import_tables(engine) -> None:
    with engine.begin() as connection:
        connection.execute(text("TRUNCATE rate_observations, import_runs"))


@pytest.fixture
def redis_url() -> Iterator[str]:
    """A separate test Redis database, emptied before and after each test."""
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        if os.environ.get("CI"):
            pytest.fail("TEST_REDIS_URL is not set in CI")
        pytest.skip("Set TEST_REDIS_URL to run tests that need Redis")
    _flush_test_redis(url)
    yield url
    _flush_test_redis(url)


@pytest.fixture
def redis_command(redis_url):
    """Send a command to the test Redis, to set up or check a counter."""
    with _open_test_redis(redis_url) as client:
        yield client.execute_command


@pytest.fixture
def redis_proxy(redis_url) -> Iterator[RedisProxy]:
    """The test Redis at an address where it can be stopped or made to hang."""
    proxy = RedisProxy(redis_url)
    yield proxy
    proxy.close()


def _flush_test_redis(url: str) -> None:
    with _open_test_redis(url) as client:
        client.flushdb()


def _open_test_redis(url: str) -> redis.Redis:
    client = redis.Redis.from_url(url, socket_timeout=2)
    # Refuse database 0, the default most apps use, so a wrong URL cannot wipe it.
    if client.get_connection_kwargs().get("db", 0) == 0:
        pytest.fail("TEST_REDIS_URL must name a separate database, such as /15")
    return client


@pytest.fixture
def start_app(redis_proxy, monkeypatch) -> Iterator[StartApp]:
    """Start and stop the app as a server does, with settings from the environment."""
    from app.db import get_engine
    from app.main import app

    for name, value in {
        "DATABASE_URL": _test_database_url(),
        "DATABASE_POOL_TIMEOUT_SECONDS": "5",
        "DATABASE_STATEMENT_TIMEOUT_SECONDS": "5",
        "REDIS_URL": redis_proxy.url,
        "JWT_SECRET": "test-only-secret-that-is-long-enough",
        "RATES_SOURCE_URL": "https://feed.example/rates",
        "API_KEY_REQUESTS_PER_MINUTE": "60",
        "LOGIN_ATTEMPTS_PER_MINUTE": "10",
        "REGISTRATION_ATTEMPTS_PER_HOUR": "5",
        "PASSWORD_HASHES_AT_ONCE": "4",
        "REDIS_CONNECT_TIMEOUT_SECONDS": "1.5",
        "REDIS_COMMAND_TIMEOUT_SECONDS": "1.0",
        "REDIS_MAX_CONNECTIONS": "20",
    }.items():
        monkeypatch.setenv(name, value)

    @contextmanager
    def start(**environment: str) -> Iterator[TestClient]:
        for name, value in environment.items():
            monkeypatch.setenv(name, value)
        get_settings.cache_clear()
        get_engine.cache_clear()
        assert not app.dependency_overrides
        # Inside "with", every request uses one event loop, as in a real server.
        with TestClient(app, client=("203.0.113.7", 50000)) as client:
            yield client

    yield start
    get_settings.cache_clear()
    get_engine.cache_clear()


@pytest.fixture
def keys(redis_url) -> Iterator[list[str]]:
    """Two saved API keys. Deleted afterwards."""
    from app.auth import create_api_key
    from app.db import build_engine

    engine = build_engine(_test_database_url())
    with engine.begin() as connection:
        user_id = connection.scalar(
            insert(User)
            .values(email=f"{uuid.uuid4().hex}@example.com", password_hash="stub")
            .returning(User.id)
        )
        saved = [create_api_key(connection, user_id, name).key for name in "ab"]
    yield saved
    with engine.begin() as connection:
        connection.execute(delete(User).where(User.id == user_id))
    engine.dispose()
