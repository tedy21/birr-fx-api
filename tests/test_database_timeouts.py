"""A slow or stuck query must end in time, and leave nothing behind.

These tests use real PostgreSQL. A table lock makes a normal request hang, as a long
migration or a forgotten transaction would.
"""

import asyncio
import logging
import time
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager

import httpx2
import pytest
from fastapi.testclient import TestClient
from psycopg.errors import QueryCanceled
from sqlalchemy import Engine, func, insert, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError

from app.auth import create_access_token
from app.config import get_settings
from app.db import build_engine, get_engine
from app.main import app
from app.models import ApiKey, User
from tests.conftest import _test_database_url

DATA_URL = "/api/v1/currencies"
KEYS_URL = "/api/v1/auth/api-keys"
LIMIT = 0.5

type LockTable = Callable[[str], AbstractContextManager[None]]


@pytest.fixture
def one_connection() -> Iterator[Engine]:
    """The app's own kind of engine, reduced to a single pooled connection.

    Whatever a failed request leaves on it, the next request would get.
    """
    engine = build_engine(_test_database_url(), statement_timeout_seconds=LIMIT)
    first = engine.connect()
    engine.pool._max_overflow = 1 - engine.pool.size()
    first.close()
    yield engine
    engine.dispose()


@pytest.fixture
def lock_table() -> Iterator[LockTable]:
    """Keep every other connection from using a table."""
    blocker = build_engine(_test_database_url())

    @contextmanager
    def lock(table: str) -> Iterator[None]:
        with blocker.connect() as connection:
            connection.execute(text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE"))
            yield

    yield lock
    blocker.dispose()


@pytest.fixture
def start_impatient_app(start_app):
    def start(**environment: str):
        settings = {
            "DATABASE_STATEMENT_TIMEOUT_SECONDS": str(LIMIT),
            "API_KEY_REQUESTS_PER_MINUTE": "100000",
        }
        return start_app(**settings | environment)

    return start


def get_data(client: TestClient, key: str):
    return client.get(DATA_URL, headers={"X-API-Key": key})


def assert_database_unavailable(response) -> None:
    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "SERVICE_UNAVAILABLE"
    assert error["message"] == "A required service is unavailable."
    assert error["details"] == {}


def wait_until_nothing_is_held(seconds: float = 2) -> None:
    deadline = time.monotonic() + seconds
    while get_engine().pool.checkedout() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert get_engine().pool.checkedout() == 0


# One statement


@pytest.mark.parametrize("limit", [0.3, 1.2])
def test_a_statement_is_stopped_at_its_limit(limit):
    engine = build_engine(_test_database_url(), statement_timeout_seconds=limit)
    with engine.connect() as connection:
        connection.execute(text("SELECT pg_sleep(0.1)"))  # Quick enough.

        started = time.monotonic()
        with pytest.raises(OperationalError) as error:
            connection.execute(text("SELECT pg_sleep(10)"))
        seconds = time.monotonic() - started
    engine.dispose()

    assert isinstance(error.value.orig, QueryCanceled)
    assert limit <= seconds < limit + 0.5


def test_options_in_the_address_are_kept_but_cannot_remove_the_limit():
    options = "-c statement_timeout=0 -c application_name=kept"
    url = make_url(_test_database_url()).update_query_dict({"options": options})
    engine = build_engine(
        url.render_as_string(hide_password=False), statement_timeout_seconds=1.5
    )
    with engine.connect() as connection:
        assert connection.scalar(text("SHOW statement_timeout")) == "1500ms"
        assert connection.scalar(text("SHOW application_name")) == "kept"
    engine.dispose()


def test_a_lost_network_is_noticed_without_the_help_of_postgresql(one_connection):
    """A real network failure cannot be made here, so this checks the settings."""
    with one_connection.connect() as connection:
        used = connection.connection.driver_connection.info.get_parameters()

    assert used["keepalives"] == "1"
    silence = int(used["keepalives_idle"])
    silence += int(used["keepalives_interval"]) * int(used["keepalives_count"])
    assert silence <= 15
    assert 0 < int(used["tcp_user_timeout"]) <= 15_000


# The transaction and its connection


def test_a_timeout_rolls_back_everything_and_the_connection_works_again(
    one_connection,
):
    email = "timeout-rollback@example.com"

    def connection_id(connection) -> int:
        return connection.scalar(text("SELECT pg_backend_pid()"))

    with pytest.raises(OperationalError):
        with one_connection.begin() as connection:
            first_id = connection_id(connection)
            connection.execute(insert(User).values(email=email, password_hash="stub"))
            connection.execute(text("SELECT pg_sleep(10)"))
    assert one_connection.pool.checkedout() == 0

    with one_connection.begin() as connection:
        assert connection_id(connection) == first_id  # The very same connection.
        saved = select(func.count()).select_from(User).where(User.email == email)
        assert connection.scalar(saved) == 0
        assert connection.scalar(text("SHOW statement_timeout")) == "500ms"


def test_a_timeout_while_creating_a_key_saves_nothing_and_releases_its_lock(
    start_impatient_app, keys, lock_table, db_engine
):
    """Creating a key first locks its owner, then uses the api_keys table."""
    with db_engine.connect() as connection:
        owner = connection.scalar(select(func.max(ApiKey.user_id)))

    with start_impatient_app() as client:
        token = create_access_token(owner, get_settings())
        headers = {"Authorization": f"Bearer {token}"}
        with lock_table("api_keys"):
            response = client.post(KEYS_URL, json={"name": "slow"}, headers=headers)
            assert_database_unavailable(response)
            assert "birr_" not in response.text
            with db_engine.begin() as connection:  # The owner is free again.
                connection.execute(text("SET LOCAL lock_timeout = '200ms'"))
                connection.execute(
                    update(User)
                    .where(User.id == owner)
                    .values(password_hash=User.password_hash)
                )

        names = [
            key["name"] for key in client.get(KEYS_URL, headers=headers).json()["data"]
        ]
        assert names == ["a", "b"]
        # Trying again works.
        again = client.post(KEYS_URL, json={"name": "slow"}, headers=headers)
        assert again.status_code == 201


# Requests


def test_a_stuck_request_gets_a_503_in_time_without_any_details(
    start_impatient_app, keys, lock_table, caplog
):
    with start_impatient_app() as client, caplog.at_level(logging.WARNING):
        with lock_table("currencies"):
            started = time.monotonic()
            response = get_data(client, keys[0])
            seconds = time.monotonic() - started

        assert_database_unavailable(response)
        assert LIMIT <= seconds < LIMIT + 0.7
        # It was counted, so its limit is shown like in any other response.
        assert "X-RateLimit-Remaining" in response.headers
        for secret in ("SELECT", "currencies", "statement timeout", keys[0]):
            assert secret not in response.text
            assert secret not in caplog.text
        assert "Database unavailable: QueryCanceled" in caplog.text
        wait_until_nothing_is_held()
        assert get_data(client, keys[0]).status_code == 200


def test_many_stuck_requests_never_use_up_the_pool_for_good(
    start_impatient_app, keys, lock_table
):
    """100 requests need the locked table, with only 15 connections for them all."""
    with (
        start_impatient_app(DATABASE_POOL_TIMEOUT_SECONDS="1") as client,
        ThreadPoolExecutor(max_workers=100) as pool,
    ):
        started = time.monotonic()
        with lock_table("currencies"):
            stuck = [pool.submit(get_data, client, keys[0]) for _ in range(100)]
            statuses = Counter(request.result().status_code for request in stuck)
            seconds = time.monotonic() - started
            # The table is still locked, but nothing else suffers any more.
            other = client.get("/api/v1/sources", headers={"X-API-Key": keys[0]})
            health = client.get("/api/v1/health")

        assert statuses == {503: 100}
        assert seconds < 10
        assert (other.status_code, health.status_code) == (200, 200)
        wait_until_nothing_is_held()

        # Another burst, now that the table is free, succeeds completely.
        burst = pool.map(lambda _: get_data(client, keys[0]).status_code, range(100))
        assert Counter(burst) == {200: 100}


def test_health_reports_the_database_when_no_connection_comes_free(
    start_impatient_app, keys
):
    with start_impatient_app(DATABASE_POOL_TIMEOUT_SECONDS="0.3") as client:
        held = [get_engine().connect() for _ in range(15)]
        try:
            started = time.monotonic()
            health = client.get("/api/v1/health")
            seconds = time.monotonic() - started
            live = client.get("/api/v1/health/live")
        finally:
            for connection in held:
                connection.close()

        assert health.status_code == 503
        assert health.json()["error"]["details"] == {
            "checks": {"database": "unavailable", "redis": "ok"}
        }
        assert seconds < 1
        assert live.status_code == 200
        assert client.get("/api/v1/health").status_code == 200


def test_disconnected_callers_give_their_connections_back(
    start_impatient_app, keys, lock_table
):
    """A running statement is not stopped at once, but its limit still ends it."""

    async def scenario() -> int:
        transport = httpx2.ASGITransport(app=app)
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(transport=transport, base_url="http://test") as client,
        ):
            headers = {"X-API-Key": keys[0]}
            with lock_table("currencies"):
                requests = [
                    asyncio.create_task(client.get(DATA_URL, headers=headers))
                    for _ in range(10)
                ]
                await asyncio.sleep(LIMIT / 2)
                assert get_engine().pool.checkedout() == 10
                for request in requests:
                    request.cancel()
                await asyncio.gather(*requests, return_exceptions=True)
                await asyncio.to_thread(wait_until_nothing_is_held, LIMIT + 1)
            return (await client.get(DATA_URL, headers=headers)).status_code

    with start_impatient_app():  # Only for its settings. The scenario runs its own app.
        pass
    get_settings.cache_clear()
    assert asyncio.run(scenario()) == 200
