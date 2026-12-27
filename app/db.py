import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from functools import lru_cache
from typing import Annotated

from fastapi import Depends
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


type Connect = Callable[[], AbstractContextManager[Connection]]


# These lend a way to open a connection, never an open connection. FastAPI runs each
# sync dependency and route as a separate job in a worker thread. If a dependency
# opened the connection, the request would hold it while waiting for its next thread.
# With enough requests, every thread waits for a connection, and every connection
# belongs to a request that waits for a thread, so nothing moves.
def get_connector() -> Connect:
    """For reading: `with connect() as connection:`, all inside one function."""
    return get_engine().connect


def get_transactor() -> Connect:
    """For writing: `with begin() as connection:` commits, or rolls back on error.

    Leave the block before returning a response, so that a failed commit can never
    follow a success.
    """
    return get_engine().begin


Connector = Annotated[Connect, Depends(get_connector)]
Transactor = Annotated[Connect, Depends(get_transactor)]
