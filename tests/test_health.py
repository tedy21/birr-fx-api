import pytest
from fastapi.testclient import TestClient

from app.db import check_database
from app.main import app

client = TestClient(app)


@pytest.fixture
def database_is(request):
    """Replace the real database check with a fixed answer for one test."""

    def set_answer(available: bool) -> None:
        app.dependency_overrides[check_database] = lambda: available

    yield set_answer
    app.dependency_overrides.clear()


def test_health_returns_ok_when_database_is_available(database_is):
    database_is(True)

    response = client.get("/api/v1/health")

    assert response.status_code == 200
    assert response.json()["data"] == {"status": "ok", "checks": {"database": "ok"}}


def test_health_returns_503_when_database_is_down(database_is):
    database_is(False)

    response = client.get("/api/v1/health")

    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "SERVICE_UNAVAILABLE"
    assert error["details"] == {"checks": {"database": "unavailable"}}
