import pytest
from fastapi.testclient import TestClient

from app.db import check_database
from app.main import app
from app.redis_client import check_redis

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


def test_health_returns_ok_when_every_service_is_available(services_are):
    services_are(database=True, redis=True)

    response = client.get("/api/v1/health")

    assert response.status_code == 200
    assert response.json()["data"] == {
        "status": "ok",
        "checks": {"database": "ok", "redis": "ok"},
    }


@pytest.mark.parametrize(
    ("database", "redis"), [(False, True), (True, False), (False, False)]
)
def test_health_returns_503_and_names_the_service_that_is_down(
    services_are, database, redis
):
    services_are(database=database, redis=redis)

    response = client.get("/api/v1/health")

    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "SERVICE_UNAVAILABLE"
    assert error["details"] == {
        "checks": {
            "database": "ok" if database else "unavailable",
            "redis": "ok" if redis else "unavailable",
        }
    }
