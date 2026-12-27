"""Many requests at once: none may stall, and every connection must come back.

A server has 40 worker threads, and SQLAlchemy lends at most 15 connections. Every
burst here is larger than both. The real app, PostgreSQL and Redis are used.
"""

import asyncio
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import httpx2
import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy import text

from app import catalog
from app.auth import create_access_token
from app.config import get_settings
from app.db import build_engine, get_engine
from app.main import app
from tests.conftest import _test_database_url

HEALTH_URL = "/api/v1/health"
LIVE_URL = "/api/v1/health/live"
DATA_URL = "/api/v1/currencies"
BURST = 100
# Far less than the 30 seconds that a stalled request waits for a connection.
QUICKLY = 10

type Send = Callable[[TestClient, str], Response]


def get(path: str, **params: str) -> Send:
    return lambda client, key: client.get(
        f"/api/v1{path}", params=params, headers={"X-API-Key": key}
    )


def post(path: str, body: dict[str, str]) -> Send:
    return lambda client, key: client.post(f"/api/v1{path}", json=body)


def manage_keys(method: str, path: str = "", **options) -> Send:
    def send(client: TestClient, key: str) -> Response:
        # Nobody has this ID, so nothing is listed, created or revoked.
        token = create_access_token(2**62, get_settings())
        headers = {"Authorization": f"Bearer {token}"}
        url = f"/api/v1/auth/api-keys{path}"
        return client.request(method, url, headers=headers, **options)

    return send


NO_SESSION = {"refresh_token": "made-up"}
NO_ACCOUNT = {"email": "nobody@example.com", "password": "wrong-password"}
# Routes that use the database, with their normal answer to this request. Only
# registration is missing, because it would save accounts. It opens its connection in
# the same way as login.
ROUTES: dict[str, tuple[Send, int]] = {
    "currencies": (get("/currencies"), 200),
    "sources": (get("/sources"), 200),
    "status": (get("/sources/nbe/status"), 200),
    "latest": (get("/rates/latest"), 200),
    "history": (get("/rates/historical", base="USD"), 200),
    "convert": (get("/convert", **{"from": "USD", "to": "ETB", "amount": "1"}), 404),
    "login": (post("/auth/login", NO_ACCOUNT), 401),
    "refresh": (post("/auth/refresh", NO_SESSION), 401),
    "logout": (post("/auth/logout", NO_SESSION), 401),
    "list-keys": (manage_keys("GET"), 200),
    "create-key": (manage_keys("POST", json={"name": "x"}), 401),
    "revoke-key": (manage_keys("DELETE", "/1"), 404),
    "health": (lambda client, key: client.get(HEALTH_URL), 200),
}


@pytest.fixture
def start_busy_app(start_app, db_engine):
    """The real app, with limits high enough for a burst from one client."""

    def start(**environment: str):
        limits = {
            "API_KEY_REQUESTS_PER_MINUTE": "100000",
            "LOGIN_ATTEMPTS_PER_MINUTE": "100000",
        }
        return start_app(**limits, **environment)

    return start


def assert_nothing_is_held() -> None:
    """Every connection is back in its pool."""
    deadline = time.monotonic() + 2
    redis_pool = app.state.redis.connection_pool
    while time.monotonic() < deadline:
        held = get_engine().pool.checkedout(), len(redis_pool._in_use_connections)
        if held == (0, 0):
            return
        time.sleep(0.01)
    pytest.fail(f"Still held (PostgreSQL, Redis): {held}")


# Bursts


@pytest.mark.parametrize("name", ["currencies", "history", "refresh", "list-keys"])
def test_a_burst_to_one_route_never_stalls(start_busy_app, keys, name):
    send, expected = ROUTES[name]
    with start_busy_app() as client:
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=BURST) as pool:
            responses = list(pool.map(lambda _: send(client, keys[0]), range(BURST)))
        seconds = time.monotonic() - started

        assert Counter(r.status_code for r in responses) == {expected: BURST}
        assert seconds < QUICKLY
        assert_nothing_is_held()


def test_a_burst_to_every_route_at_once_never_stalls(start_busy_app, keys):
    """One route that holds a connection while it waits could block all the others."""
    names = list(ROUTES) * 8
    with start_busy_app() as client:
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=len(names)) as pool:
            statuses = list(
                pool.map(lambda n: ROUTES[n][0](client, keys[0]).status_code, names)
            )
        seconds = time.monotonic() - started

        wrong = [
            (name, status)
            for name, status in zip(names, statuses, strict=True)
            if status != ROUTES[name][1]
        ]
        assert wrong == []
        assert seconds < QUICKLY
        assert_nothing_is_held()


def test_requests_waiting_for_redis_all_succeed_when_it_comes_back(
    start_busy_app, redis_proxy, keys
):
    """They all continue at the same moment, which is a burst of its own."""
    with start_busy_app(
        REDIS_CONNECT_TIMEOUT_SECONDS="10", REDIS_COMMAND_TIMEOUT_SECONDS="10"
    ) as client:
        send, _ = ROUTES["currencies"]
        assert send(client, keys[0]).status_code == 200
        redis_proxy.freeze()
        with ThreadPoolExecutor(max_workers=BURST) as pool:
            waiting = [pool.submit(send, client, keys[0]) for _ in range(BURST)]
            time.sleep(1.5)  # Every key has been checked by now.
            assert not any(request.done() for request in waiting)
            assert get_engine().pool.checkedout() == 0

            thawed = time.monotonic()
            redis_proxy.thaw()
            statuses = Counter(request.result().status_code for request in waiting)
            seconds = time.monotonic() - thawed

        assert statuses == {200: BURST}
        assert seconds < QUICKLY
        assert_nothing_is_held()


def test_a_slow_database_delays_requests_but_loses_none(start_busy_app, keys):
    """While it is stuck, the API still reports that it is running."""
    blocker = build_engine(_test_database_url())
    with start_busy_app() as client, ThreadPoolExecutor(max_workers=BURST) as pool:
        send, _ = ROUTES["currencies"]
        with blocker.begin() as connection:
            connection.execute(text("LOCK TABLE currencies IN ACCESS EXCLUSIVE MODE"))
            waiting = [pool.submit(send, client, keys[0]) for _ in range(BURST)]
            time.sleep(1.5)
            assert get_engine().pool.checkedout() == 15  # Every connection is stuck.

            started = time.monotonic()
            live = client.get(LIVE_URL)
            seconds = time.monotonic() - started
            assert not any(request.done() for request in waiting)

        assert live.status_code == 200
        assert live.json()["data"] == {"status": "ok"}
        assert seconds < 0.5
        statuses = Counter(request.result().status_code for request in waiting)
        assert statuses == {200: BURST}
        assert_nothing_is_held()
    blocker.dispose()


@pytest.mark.parametrize("failure", ["stopped", "hanging"])
def test_liveness_never_waits_for_redis(start_busy_app, redis_proxy, keys, failure):
    with start_busy_app() as client, ThreadPoolExecutor(max_workers=BURST) as pool:
        redis_proxy.stop() if failure == "stopped" else redis_proxy.freeze()
        send, _ = ROUTES["currencies"]
        waiting = [pool.submit(send, client, keys[0]) for _ in range(BURST)]
        time.sleep(0.5)
        started = time.monotonic()
        live = client.get(LIVE_URL)
        seconds = time.monotonic() - started
        statuses = Counter(request.result().status_code for request in waiting)

        assert live.status_code == 200
        assert seconds < 0.5
        assert statuses == {503: BURST}  # Refused, never let through uncounted.
        assert client.get(HEALTH_URL).status_code == 503
        assert_nothing_is_held()


# Connections come back after every kind of failure


def test_failed_requests_return_their_connections(
    start_busy_app, redis_proxy, keys, monkeypatch
):
    """20 of each kind: one lost connection each would empty the pool of 15."""

    def broken(connection):
        connection.execute(text("SELECT 1"))
        raise RuntimeError("bug")

    with start_busy_app() as client:
        for _ in range(20):
            for name in ("convert", "refresh", "create-key", "revoke-key"):
                send, expected = ROUTES[name]
                assert send(client, keys[0]).status_code == expected
            assert get("/rates/historical", base="XYZ")(client, keys[0]).is_error
        monkeypatch.setattr(catalog, "list_sources", broken)
        for _ in range(20):
            with pytest.raises(RuntimeError):
                ROUTES["sources"][0](client, keys[0])
        redis_proxy.stop()
        for _ in range(20):
            assert ROUTES["currencies"][0](client, keys[0]).status_code == 503
        redis_proxy.start()

        assert_nothing_is_held()
        assert ROUTES["currencies"][0](client, keys[0]).status_code == 200


def test_cancelled_requests_return_their_connections(start_app, redis_proxy, keys):
    """Such as when clients disconnect while their requests wait for Redis."""

    async def scenario() -> int:
        transport = httpx2.ASGITransport(app=app)
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(transport=transport, base_url="http://test") as client,
        ):
            headers = {"X-API-Key": keys[0]}
            assert (await client.get(DATA_URL, headers=headers)).status_code == 200
            redis_proxy.freeze()
            requests = [
                asyncio.create_task(client.get(DATA_URL, headers=headers))
                for _ in range(50)
            ]
            await asyncio.sleep(0.5)  # Less than the 1 second that Redis has.
            for request in requests:
                request.cancel()
            results = await asyncio.gather(*requests, return_exceptions=True)
            assert {type(r) for r in results} == {asyncio.CancelledError}
            redis_proxy.thaw()

            await asyncio.to_thread(assert_nothing_is_held)
            return (await client.get(DATA_URL, headers=headers)).status_code

    with start_app():  # Only for its settings. The scenario runs its own app.
        pass
    get_settings.cache_clear()
    assert asyncio.run(scenario()) == 200


def test_waiting_too_long_for_a_connection_returns_503(start_busy_app, keys):
    with start_busy_app() as client:
        pool = get_engine().pool
        pool._timeout = 0.2  # Instead of 30 seconds.
        held = [get_engine().connect() for _ in range(15)]
        try:
            response = ROUTES["currencies"][0](client, keys[0])
        finally:
            for connection in held:
                connection.close()

        assert response.status_code == 503
        assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
        assert "QueuePool" not in response.text
        assert ROUTES["currencies"][0](client, keys[0]).status_code == 200


def test_shutdown_closes_every_connection(start_busy_app, redis_proxy, keys, db_engine):
    name = "birr-shutdown-test"
    url = f"{_test_database_url()}?application_name={name}"

    def open_in_postgresql() -> int:
        with db_engine.connect() as connection:
            return connection.scalar(
                text("SELECT count(*) FROM pg_stat_activity WHERE application_name=:n"),
                {"n": name},
            )

    with start_busy_app(DATABASE_URL=url) as client:
        send, _ = ROUTES["currencies"]
        with ThreadPoolExecutor(max_workers=BURST) as pool:
            list(pool.map(lambda _: send(client, keys[0]), range(BURST)))
        assert open_in_postgresql() >= 1  # Kept open, to be used again.
        assert redis_proxy.open_connections >= 1

    deadline = time.monotonic() + 2
    while open_in_postgresql() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert open_in_postgresql() == 0
    assert redis_proxy.wait_until_closed()
