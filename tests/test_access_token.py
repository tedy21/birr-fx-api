from datetime import UTC, datetime, timedelta

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth import JWT_ALGORITHM, create_access_token, verify_access_token
from app.config import get_settings
from app.errors import ApiError, install_error_handling
from app.routes.auth import CurrentUserId


def _protected_client(test_settings) -> TestClient:
    test_app = FastAPI()
    install_error_handling(test_app)
    test_app.dependency_overrides[get_settings] = lambda: test_settings

    @test_app.get("/protected")
    def protected(user_id: CurrentUserId) -> dict[str, int]:
        return {"user_id": user_id}

    return TestClient(test_app)


def test_accepts_valid_access_token(test_settings):
    token = create_access_token(user_id=7, settings=test_settings)

    assert verify_access_token(token, test_settings) == 7


def test_rejects_token_signed_with_wrong_secret(test_settings):
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "sub": "7",
            "type": "access",
            "iat": now,
            "exp": now + timedelta(minutes=15),
        },
        "a-completely-different-secret-that-is-long-enough",
        algorithm=JWT_ALGORITHM,
    )

    with pytest.raises(ApiError) as exc_info:
        verify_access_token(token, test_settings)

    assert exc_info.value.status_code == 401
    assert exc_info.value.code == "INVALID_TOKEN"


@pytest.mark.filterwarnings("ignore::jwt.InsecureKeyLengthWarning")
def test_rejects_wrong_algorithm(test_settings):
    now = datetime.now(UTC)
    secret = test_settings.jwt_secret.get_secret_value()
    hs512_token = jwt.encode(
        {
            "sub": "7",
            "type": "access",
            "iat": now,
            "exp": now + timedelta(minutes=15),
        },
        secret,
        algorithm="HS512",
    )
    none_alg_token = jwt.encode(
        {
            "sub": "7",
            "type": "access",
            "iat": now,
            "exp": now + timedelta(minutes=15),
        },
        "",
        algorithm="none",
    )

    for bad_token in (hs512_token, none_alg_token):
        with pytest.raises(ApiError) as exc_info:
            verify_access_token(bad_token, test_settings)
        assert exc_info.value.status_code == 401


def test_rejects_expired_access_token(test_settings):
    expired_at = datetime.now(UTC) - timedelta(minutes=16)
    token = create_access_token(user_id=7, settings=test_settings, now=expired_at)

    with pytest.raises(ApiError) as exc_info:
        verify_access_token(token, test_settings)

    assert exc_info.value.status_code == 401


def test_rejects_wrong_token_type(test_settings):
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "sub": "7",
            "type": "refresh",
            "iat": now,
            "exp": now + timedelta(minutes=15),
        },
        test_settings.jwt_secret.get_secret_value(),
        algorithm=JWT_ALGORITHM,
    )

    with pytest.raises(ApiError) as exc_info:
        verify_access_token(token, test_settings)

    assert exc_info.value.status_code == 401


@pytest.mark.parametrize(
    "claims",
    [
        {"sub": "7", "type": "access", "iat": 1700000000},  # Missing exp.
        {"sub": "7", "type": "access", "exp": 4102444800},  # Missing iat.
        {"type": "access", "iat": 1700000000, "exp": 4102444800},  # Missing sub.
        {"sub": "7", "iat": 1700000000, "exp": 4102444800},  # Missing type.
        {"sub": "abc", "type": "access", "iat": 1700000000, "exp": 4102444800},
        {"sub": "0", "type": "access", "iat": 1700000000, "exp": 4102444800},
        {"sub": "-1", "type": "access", "iat": 1700000000, "exp": 4102444800},
        {"sub": "²", "type": "access", "iat": 1700000000, "exp": 4102444800},
    ],
)
def test_rejects_missing_claims_or_invalid_subject(test_settings, claims):
    token = jwt.encode(
        claims,
        test_settings.jwt_secret.get_secret_value(),
        algorithm=JWT_ALGORITHM,
    )

    with pytest.raises(ApiError) as exc_info:
        verify_access_token(token, test_settings)

    assert exc_info.value.status_code == 401


def test_dependency_accepts_bearer_access_token(test_settings):
    client = _protected_client(test_settings)
    token = create_access_token(user_id=99, settings=test_settings)

    response = client.get("/protected", headers={"Authorization": f"Bearer {token}"})
    lowercase = client.get("/protected", headers={"Authorization": f"bearer {token}"})

    assert response.status_code == 200
    assert response.json() == {"user_id": 99}
    assert lowercase.status_code == 200
    assert lowercase.json() == {"user_id": 99}


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Token some-secret-token"},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer   "},
        {"Authorization": "Bearer not-a-valid-jwt"},
    ],
)
def test_dependency_rejects_missing_or_invalid_bearer_header(test_settings, headers):
    client = _protected_client(test_settings)

    response = client.get("/protected", headers=headers)

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    error = response.json()["error"]
    assert error["code"] == "INVALID_TOKEN"
    assert error["request_id"] == response.headers["X-Request-ID"]
    assert "some-secret-token" not in response.text
    assert "not-a-valid-jwt" not in response.text
