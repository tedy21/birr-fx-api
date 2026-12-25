import os
import socket
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import BinaryIO
from urllib.parse import unquote, urlsplit

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, delete, insert, text

from app.models import RateObservation, User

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
    from app.config import Settings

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
def rate_limit_calls(monkeypatch) -> list[str]:
    """Replace only the Redis counter, never the checks around it.

    Each call is recorded, so tests can see whether a request was counted.
    Tests about rate limits use real Redis instead (see real_redis_client).
    """
    calls: list[str] = []

    def count(redis_url: str, key: str, window_seconds: int) -> tuple[int, int]:
        calls.append(key)
        return 1, window_seconds

    monkeypatch.setattr("app.rate_limit.increment_window_counter", count)
    return calls


@pytest.fixture
def client_with_db(db_connection, test_settings, api_key, rate_limit_calls):
    """Routes use the test connection, so every change is undone afterwards."""
    from fastapi.testclient import TestClient

    from app.config import get_settings
    from app.db import get_connection, get_transaction
    from app.main import app

    def _test_transaction():
        with db_connection.begin_nested():
            yield db_connection

    app.dependency_overrides[get_connection] = lambda: db_connection
    app.dependency_overrides[get_transaction] = _test_transaction
    app.dependency_overrides[get_settings] = lambda: test_settings
    # Every request sends a real key, so the production key check still runs.
    yield TestClient(app, headers={"X-API-Key": api_key})
    app.dependency_overrides.clear()


@pytest.fixture
def real_redis_client(client_with_db, redis_url, test_settings, monkeypatch):
    """The usual client, but with the real counter and the test Redis."""
    from app.config import get_settings
    from app.main import app
    from app.redis_rate_limit import increment_window_counter

    monkeypatch.setattr(
        "app.rate_limit.increment_window_counter", increment_window_counter
    )
    settings = test_settings.model_copy(update={"redis_url": SecretStr(redis_url)})
    app.dependency_overrides[get_settings] = lambda: settings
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
    from app.redis_rate_limit import _command

    with _open_test_redis(redis_url) as stream:
        yield lambda *parts: _command(stream, *parts)


def _flush_test_redis(url: str) -> None:
    from app.redis_rate_limit import _command

    with _open_test_redis(url) as stream:
        _command(stream, "FLUSHDB")


@contextmanager
def _open_test_redis(url: str) -> Iterator[BinaryIO]:
    from app.redis_rate_limit import _command

    parsed = urlsplit(url)
    database = int(parsed.path.lstrip("/") or "0")
    # Refuse database 0, the default most apps use, so a wrong URL cannot wipe it.
    if database == 0:
        pytest.fail("TEST_REDIS_URL must name a separate database, such as /15")
    with (
        socket.create_connection(
            (parsed.hostname, parsed.port or 6379), timeout=2
        ) as raw,
        raw.makefile("rwb") as stream,
    ):
        if parsed.password is not None:
            username = unquote(parsed.username) if parsed.username else "default"
            _command(stream, "AUTH", username, unquote(parsed.password))
        _command(stream, "SELECT", str(database))
        yield stream
