import os
from pathlib import Path

import pytest
from sqlalchemy import create_engine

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
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to run tests that need PostgreSQL")

    engine = create_engine(url)
    with engine.connect() as connection:
        transaction = connection.begin()
        try:
            yield connection
        finally:
            transaction.rollback()
    engine.dispose()
