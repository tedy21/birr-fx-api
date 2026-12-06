import os
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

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
def client_with_db(db_connection):
    """Routes use the test connection, so every change is undone afterwards."""
    from fastapi.testclient import TestClient

    from app.db import get_connection
    from app.main import app

    app.dependency_overrides[get_connection] = lambda: db_connection
    yield TestClient(app)
    app.dependency_overrides.clear()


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
