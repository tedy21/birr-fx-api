"""What happens when Redis stops, hangs, drops connections or comes back.

These tests start the real app, with real PostgreSQL and Redis and nothing replaced.
RedisProxy sits in front of Redis, so that a test can break the connection to it.
"""

import logging
import socket
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy import delete, insert

from app.auth import create_api_key
from app.config import get_settings
from app.db import build_engine, get_engine
from app.main import app
from app.models import User
from tests.conftest import _test_database_url

HEALTH_URL = "/api/v1/health"
DATA_URL = "/api/v1/currencies"

type StartApp = Callable[..., AbstractContextManager[TestClient]]


@pytest.fixture
def start_app(redis_proxy, monkeypatch) -> Iterator[StartApp]:
    """Start and stop the app as a server does, with settings from the environment."""
    for name, value in {
        "DATABASE_URL": _test_database_url(),
        "REDIS_URL": redis_proxy.url,
        "JWT_SECRET": "test-only-secret-that-is-long-enough",
        "RATES_SOURCE_URL": "https://feed.example/rates",
        "API_KEY_REQUESTS_PER_MINUTE": "60",
        "LOGIN_ATTEMPTS_PER_MINUTE": "10",
        "REGISTRATION_ATTEMPTS_PER_HOUR": "5",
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


def get_data(client: TestClient, key: str) -> Response:
    return client.get(DATA_URL, headers={"X-API-Key": key})


def log_in(client: TestClient, key: str = "") -> Response:
    """An invalid attempt. It counts like any other, but skips the slow hashing."""
    return client.post("/api/v1/auth/login", json={})


def register(client: TestClient, key: str = "") -> Response:
    return client.post("/api/v1/auth/register", json={})


# Every kind of limited route, its limit, and its answer while Redis works.
LIMITED = [(get_data, 60, 200), (log_in, 10, 422), (register, 5, 422)]


def assert_limiter_unavailable(response: Response) -> None:
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "RATE_LIMITER_UNAVAILABLE"


def remaining(response: Response) -> int:
    return int(response.headers["X-RateLimit-Remaining"])


def timed(send: Callable[[], Response]) -> tuple[Response, float]:
    started = time.monotonic()
    response = send()
    return response, time.monotonic() - started


# One shared pool


def test_every_route_reuses_one_connection(start_app, redis_proxy, keys):
    with start_app() as client:
        for _ in range(10):
            assert get_data(client, keys[0]).status_code == 200
            assert client.get(HEALTH_URL).status_code == 200
        for _ in range(5):
            assert log_in(client).status_code == 422
            assert register(client).status_code == 422

        # 30 requests, one after another, needed only one connection.
        assert redis_proxy.accepted == 1


def test_simultaneous_requests_share_the_pool_and_are_counted_exactly(
    start_app, redis_proxy, keys
):
    with start_app(REDIS_MAX_CONNECTIONS="4") as client:
        jobs = [(get_data, key) for key in keys * 75]
        jobs += [(log_in, "login")] * 25 + [(register, "register")] * 15
        with ThreadPoolExecutor(max_workers=40) as pool:
            responses = list(pool.map(lambda job: (job, job[0](client, job[1])), jobs))

        # All 190 shared at most 4 connections, and none failed while waiting.
        assert 1 <= redis_proxy.accepted <= 4

    for (send, limit, accepted_status), name in [
        (LIMITED[0], keys[0]),
        (LIMITED[0], keys[1]),
        (LIMITED[1], "login"),
        (LIMITED[2], "register"),
    ]:
        mine = [response for job, response in responses if job == (send, name)]
        accepted = [r for r in mine if r.status_code == accepted_status]
        # Every accepted request had its own place: 59, 58, ... 0.
        assert sorted(remaining(r) for r in accepted) == list(range(limit))
        assert {r.status_code for r in mine if r not in accepted} == {429}


# Time limits


@pytest.fixture
def unanswered_url() -> Iterator[str]:
    """An address where connecting neither works nor fails, like a lost network.

    The server's queue is full, so Linux ignores new connections.
    """
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(0)
        waiting = [socket.socket() for _ in range(8)]
        for connection in waiting:
            connection.setblocking(False)
            connection.connect_ex(server.getsockname())
        yield f"redis://127.0.0.1:{server.getsockname()[1]}/0"
        for connection in waiting:
            connection.close()


@pytest.mark.parametrize("limit", [0.3, 1.2])
def test_the_connection_timeout_is_enforced(start_app, unanswered_url, keys, limit):
    with start_app(
        REDIS_URL=unanswered_url,
        REDIS_CONNECT_TIMEOUT_SECONDS=str(limit),
        REDIS_COMMAND_TIMEOUT_SECONDS="5",
    ) as client:
        response, seconds = timed(lambda: get_data(client, keys[0]))

    assert_limiter_unavailable(response)
    assert limit <= seconds < limit + 0.5


@pytest.mark.parametrize("limit", [0.3, 1.2])
def test_the_command_timeout_is_enforced(start_app, redis_proxy, keys, limit):
    with start_app(
        REDIS_CONNECT_TIMEOUT_SECONDS="5", REDIS_COMMAND_TIMEOUT_SECONDS=str(limit)
    ) as client:
        assert get_data(client, keys[0]).status_code == 200  # Opens the connection.
        redis_proxy.freeze()
        response, seconds = timed(lambda: get_data(client, keys[0]))

    assert_limiter_unavailable(response)
    assert limit <= seconds < limit + 0.5


def test_many_slow_steps_cannot_add_up_to_a_long_wait(start_app, redis_proxy, keys):
    """Each reply is just in time, but the whole operation must have a limit too."""
    redis_proxy.reply_delay = 0.4
    with start_app(
        REDIS_CONNECT_TIMEOUT_SECONDS="0.1", REDIS_COMMAND_TIMEOUT_SECONDS="0.5"
    ) as client:
        response, seconds = timed(lambda: get_data(client, keys[0]))

    assert_limiter_unavailable(response)
    assert 0.6 <= seconds < 1.0


# Failure and recovery


@pytest.mark.parametrize(
    ("send", "limit", "normal_status"), LIMITED, ids=["api-key", "login", "register"]
)
@pytest.mark.parametrize("failure", ["stopped", "hanging"])
def test_requests_are_refused_during_an_outage_and_work_after_it(
    start_app, redis_proxy, keys, caplog, send, limit, normal_status, failure
):
    with start_app() as client, caplog.at_level(logging.WARNING):
        assert remaining(send(client, keys[0])) == limit - 1

        if failure == "stopped":
            redis_proxy.stop()
        else:
            redis_proxy.freeze()
        for _ in range(2):
            response, seconds = timed(lambda: send(client, keys[0]))
            assert_limiter_unavailable(response)
            assert "X-RateLimit-Remaining" not in response.headers
            # 1 second for a reply, with the default settings.
            assert seconds < (0.5 if failure == "stopped" else 1.5)

        if failure == "stopped":
            redis_proxy.start()
        else:
            redis_proxy.thaw()
        # The very next request works, in the same app with the same pool.
        response = send(client, keys[0])
        assert response.status_code == normal_status
        # Redis may still run a command whose reply came too late. That can only
        # make the limit stricter, by at most the two refused requests.
        assert limit - 4 <= remaining(response) <= limit - 2

    assert "Rate limiter unavailable" in caplog.text
    assert "127.0.0.1" not in caplog.text


def test_a_dropped_connection_is_replaced_without_an_error(
    start_app, redis_proxy, keys
):
    with start_app() as client:
        assert remaining(get_data(client, keys[0])) == 59
        redis_proxy.drop_connections()  # Such as a Redis restart between requests.

        assert remaining(get_data(client, keys[0])) == 58
        assert redis_proxy.accepted == 2


def test_a_late_reply_never_reaches_another_request(start_app, redis_proxy, keys):
    """A reply that arrives after the timeout must not be read as the next answer."""
    busy, quiet = keys
    with start_app(
        REDIS_MAX_CONNECTIONS="1", REDIS_COMMAND_TIMEOUT_SECONDS="0.2"
    ) as client:
        for _ in range(20):
            get_data(client, busy)
        redis_proxy.freeze()
        assert_limiter_unavailable(get_data(client, busy))
        redis_proxy.thaw()

        # With a mixed-up reply, this would show the busy key's count.
        assert [remaining(get_data(client, quiet)) for _ in range(3)] == [59, 58, 57]


# The rest of the API during an outage


def test_waiting_for_redis_holds_no_threads_or_database_connections(
    start_app, redis_proxy, keys
):
    with start_app(
        REDIS_CONNECT_TIMEOUT_SECONDS="1", REDIS_COMMAND_TIMEOUT_SECONDS="3"
    ) as client:
        assert get_data(client, keys[0]).status_code == 200
        redis_proxy.freeze()
        # More than the 40 worker threads and the 15 database connections.
        with ThreadPoolExecutor(max_workers=60) as pool:
            waiting = [pool.submit(get_data, client, keys[0]) for _ in range(60)]
            time.sleep(1)  # Every key has been checked by now.

            other, seconds = timed(
                lambda: client.post(
                    "/api/v1/auth/refresh", json={"refresh_token": "made-up"}
                )
            )
            held = get_engine().pool.checkedout()
            still_waiting = sum(not request.done() for request in waiting)

            assert still_waiting == 60
            assert held == 0
            # A route that needs a thread and the database, but not Redis.
            assert other.status_code == 401
            assert seconds < 0.5
            for request in waiting:
                assert_limiter_unavailable(request.result())


@pytest.mark.parametrize("failure", ["stopped", "hanging"])
def test_health_answers_in_time_during_an_outage(start_app, redis_proxy, keys, failure):
    with start_app() as client:
        assert client.get(HEALTH_URL).json()["data"]["status"] == "ok"
        if failure == "stopped":
            redis_proxy.stop()
        else:
            redis_proxy.freeze()

        # Many other requests are waiting for Redis at the same time.
        with ThreadPoolExecutor(max_workers=60) as pool:
            waiting = [pool.submit(get_data, client, keys[0]) for _ in range(60)]
            response, seconds = timed(lambda: client.get(HEALTH_URL))
            for request in waiting:
                assert_limiter_unavailable(request.result())

        assert response.status_code == 503
        assert response.json()["error"]["details"] == {
            "checks": {"database": "ok", "redis": "unavailable"}
        }
        # Never longer than the total limit for Redis, which is 2.5 seconds.
        assert seconds < 3

        if failure == "stopped":
            redis_proxy.start()
        else:
            redis_proxy.thaw()
        assert client.get(HEALTH_URL).json()["data"]["status"] == "ok"


# Startup and shutdown


def test_the_app_starts_without_redis_and_uses_it_once_it_is_there(
    start_app, redis_proxy, keys
):
    redis_proxy.stop()
    with start_app() as client:
        assert_limiter_unavailable(get_data(client, keys[0]))
        redis_proxy.start()
        assert get_data(client, keys[0]).status_code == 200


def test_connections_open_when_needed_and_close_at_shutdown(
    start_app, redis_proxy, keys
):
    for _ in range(2):  # A closed app can start again, with a new pool.
        accepted_before = redis_proxy.accepted
        with start_app() as client:
            assert redis_proxy.accepted == accepted_before  # None at startup.
            with ThreadPoolExecutor(max_workers=10) as pool:
                list(pool.map(lambda _: get_data(client, keys[0]), range(20)))
            assert redis_proxy.open_connections >= 1

        assert redis_proxy.wait_until_closed()


def test_shutdown_does_not_wait_for_a_hanging_redis(start_app, redis_proxy, keys):
    with start_app() as client:
        get_data(client, keys[0])
        redis_proxy.freeze()
        started = time.monotonic()

    assert time.monotonic() - started < 2
