import os
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine, delete, insert, text

from app.models import RateObservation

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
        redis_url="redis://localhost:6379/0",
        jwt_secret="test-only-secret-that-is-long-enough",
        rates_source_url="https://feed.example/rates",
    )


@pytest.fixture
def client_with_db(db_connection, test_settings):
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
    yield TestClient(app)
    app.dependency_overrides.clear()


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
