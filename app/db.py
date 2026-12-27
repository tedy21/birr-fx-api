import logging
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from functools import lru_cache

from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from app.config import get_settings

logger = logging.getLogger(__name__)


def build_engine(database_url: str) -> Engine:
    """Create an engine with the settings that this app's queries rely on."""
    return create_engine(
        database_url,
        # The API key limit and refresh token rotation wait for a lock, then read
        # what the last transaction saved. Only this level lets them see it, so
        # never leave it to the server's or the URL's default.
        isolation_level="READ COMMITTED",
        pool_pre_ping=True,  # Replace a pooled connection the database has closed.
        connect_args={"connect_timeout": 3},  # Seconds. Fail fast if it's down.
    )


@lru_cache
def get_engine() -> Engine:
    """Create the app's one engine. It opens connections only when they are needed."""
    return build_engine(get_settings().database_url.get_secret_value())


def database_is_available(engine: Engine) -> bool:
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError as error:
        # Log only the error type: the message can include the database address.
        logger.warning("Database check failed: %s", type(error).__name__)
        return False
    return True


def check_database() -> bool:
    return database_is_available(get_engine())


def get_connector() -> Callable[[], AbstractContextManager[Connection]]:
    """Lend a way to open a connection, for code that must return it early.

    get_connection() keeps its connection until the request ends.
    """
    return get_engine().connect


def get_connection() -> Iterator[Connection]:
    """Lend one pooled connection to a request, and return it when the request ends."""
    with get_engine().connect() as connection:
        yield connection


def get_transaction() -> Iterator[Connection]:
    """Lend a connection inside a transaction; commit on success, roll back on error."""
    with get_engine().begin() as connection:
        yield connection
