import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from functools import lru_cache
from typing import Annotated

from fastapi import Depends
from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from app.config import get_settings

logger = logging.getLogger(__name__)


# PostgreSQL cannot report a timeout if the network to it is lost. With these, the
# operating system gives up on such a connection after about 10 seconds, instead of
# the 2 hours that are usual on Linux.
_LOST_NETWORK_CHECKS = {
    "keepalives": 1,
    "keepalives_idle": 5,  # Seconds of silence before the first check.
    "keepalives_interval": 2,  # Seconds between checks.
    "keepalives_count": 3,  # Unanswered checks before giving up.
    "tcp_user_timeout": 10_000,  # Milliseconds that sent data may go unanswered.
}


def build_engine(
    database_url: str,
    *,
    pool_timeout_seconds: float = 5.0,
    statement_timeout_seconds: float = 5.0,
) -> Engine:
    """Create an engine with the settings that this app's queries rely on.

    PostgreSQL itself stops a statement that takes too long, also while it waits for
    a lock. The limit is for each statement, not for a whole transaction. The
    transaction is then rolled back, and its connection can be used again.
    """
    url = make_url(database_url)
    # Keep the URL's own options, but put the limit last, because the last one wins.
    options = [
        *url.normalized_query.get("options", ()),
        f"-c statement_timeout={round(statement_timeout_seconds * 1000)}",
    ]
    return create_engine(
        url,
        # The API key limit and refresh token rotation wait for a lock, then read
        # what the last transaction saved. Only this level lets them see it, so
        # never leave it to the server's or the URL's default.
        isolation_level="READ COMMITTED",
        pool_pre_ping=True,  # Replace a pooled connection the database has closed.
        # How long a request waits when every connection is in use.
        pool_timeout=pool_timeout_seconds,
        connect_args={
            "connect_timeout": 3,  # Seconds. Fail fast if it's down.
            "options": " ".join(options),
            **_LOST_NETWORK_CHECKS,
        },
    )


@lru_cache
def get_engine() -> Engine:
    """Create the app's one engine. It opens connections only when they are needed."""
    settings = get_settings()
    return build_engine(
        settings.database_url.get_secret_value(),
        pool_timeout_seconds=settings.database_pool_timeout_seconds,
        statement_timeout_seconds=settings.database_statement_timeout_seconds,
    )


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
