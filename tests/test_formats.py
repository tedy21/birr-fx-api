from datetime import datetime

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.db import check_database
from app.errors import ApiError, install_error_handling
from app.main import app
from app.redis_client import check_redis


class Login(BaseModel):
    email: str
    password: str


def make_test_app() -> FastAPI:
    """A tiny app with the real error handling, to cause each kind of error."""
    test_app = FastAPI()
    install_error_handling(test_app)

    @test_app.get("/numbers")
    def numbers(amount: int) -> dict[str, int]:
        return {"amount": amount}

    @test_app.post("/login")
    def login(body: Login) -> dict[str, str]:
        return {"email": body.email}

    @test_app.get("/missing")
    def missing() -> None:
        raise ApiError(404, "RATE_NOT_AVAILABLE", "No exchange rate is available.")

    @test_app.get("/crash")
    def crash() -> None:
        raise RuntimeError("secret database password in this message")

    return test_app


# Return the 500 response instead of raising the error inside the test.
test_client = TestClient(make_test_app(), raise_server_exceptions=False)


def test_success_uses_data_and_meta_with_a_utc_timestamp():
    app.dependency_overrides[check_database] = lambda: True
    app.dependency_overrides[check_redis] = lambda: True
    try:
        response = TestClient(app).get("/api/v1/health")
    finally:
        app.dependency_overrides.clear()

    body = response.json()
    assert set(body) == {"data", "meta"}
    timestamp = datetime.fromisoformat(body["meta"]["timestamp"])
    assert timestamp.utcoffset().total_seconds() == 0


def test_every_response_has_a_new_request_id():
    first = test_client.get("/numbers", params={"amount": 1})
    second = test_client.get("/numbers", params={"amount": 1})

    assert first.headers["X-Request-ID"].startswith("req_")
    assert first.headers["X-Request-ID"] != second.headers["X-Request-ID"]


def test_error_body_and_header_share_the_request_id():
    response = test_client.get("/missing")

    assert response.status_code == 404
    assert response.json() == {
        "error": {
            "code": "RATE_NOT_AVAILABLE",
            "message": "No exchange rate is available.",
            "details": {},
            "request_id": response.headers["X-Request-ID"],
        }
    }


def test_unknown_path_uses_the_error_format():
    response = TestClient(app).get("/api/v1/nothing-here")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


def test_validation_error_names_the_field_but_not_the_value():
    response = test_client.get("/numbers", params={"amount": "not-a-number"})

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert error["details"]["fields"][0]["field"] == "query.amount"
    assert "not-a-number" not in response.text


def test_validation_error_never_echoes_a_password():
    response = test_client.post("/login", json={"password": "hunter2-secret"})

    assert response.status_code == 422
    assert response.json()["error"]["details"]["fields"] == [
        {"field": "body.email", "reason": "Field required"}
    ]
    assert "hunter2-secret" not in response.text


def test_invalid_json_returns_422_in_the_error_format():
    response = test_client.post(
        "/login",
        content='{"password": "hunter2-secret"',
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "hunter2-secret" not in response.text


def test_unexpected_error_hides_internal_details():
    response = test_client.get("/crash")

    assert response.status_code == 500
    error = response.json()["error"]
    assert error["code"] == "INTERNAL_ERROR"
    assert error["request_id"] == response.headers["X-Request-ID"]
    assert "password" not in response.text
