import pytest
from fastapi.testclient import TestClient

from app.db import check_database, get_connector
from app.main import app
from app.redis_client import check_redis, get_redis

client = TestClient(app)


@pytest.fixture
def services_are():
    """Replace the real checks with fixed answers for one test.

    test_redis_reliability.py uses the real checks.
    """

    def set_answers(*, database: bool, redis: bool) -> None:
        app.dependency_overrides[check_database] = lambda: database
        app.dependency_overrides[check_redis] = lambda: redis

    yield set_answers
    app.dependency_overrides.clear()


# /health/ready is the newer name of the same check.
BOTH_PATHS = pytest.mark.parametrize("path", ["/api/v1/health", "/api/v1/health/ready"])


@BOTH_PATHS
def test_health_returns_ok_when_every_service_is_available(services_are, path):
    services_are(database=True, redis=True)

    response = client.get(path)

    assert response.status_code == 200
    assert response.json()["data"] == {
        "status": "ok",
        "checks": {"database": "ok", "redis": "ok"},
    }


@BOTH_PATHS
@pytest.mark.parametrize(
    ("database", "redis"), [(False, True), (True, False), (False, False)]
)
def test_health_returns_503_and_names_the_service_that_is_down(
    services_are, database, redis, path
):
    services_are(database=database, redis=redis)

    response = client.get(path)

    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "SERVICE_UNAVAILABLE"
    assert error["details"] == {
        "checks": {
            "database": "ok" if database else "unavailable",
            "redis": "ok" if redis else "unavailable",
        }
    }


def test_liveness_never_uses_the_database_or_redis(monkeypatch):
    def must_not_be_used(*args, **kwargs):
        raise AssertionError("Liveness must not depend on another service")

    monkeypatch.setattr("app.db.get_engine", must_not_be_used)
    for dependency in (check_database, check_redis, get_redis, get_connector):
        app.dependency_overrides[dependency] = must_not_be_used
    try:
        response = client.get("/api/v1/health/live")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["data"] == {"status": "ok"}
