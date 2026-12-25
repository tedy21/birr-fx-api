"""The X-API-Key check on data routes. See test_rate_limit.py for the limit."""

import pytest
from fastapi.testclient import TestClient

from app.auth import create_access_token, revoke_api_key
from app.main import app

DATA_URL = "/api/v1/currencies"


def assert_invalid_key(response, sent_key: str | None = None) -> None:
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_API_KEY"
    assert response.headers["WWW-Authenticate"] == "ApiKey"
    if sent_key:
        assert sent_key not in response.text


def test_a_valid_key_is_accepted_and_counted(client_with_db, rate_limit_calls):
    response = client_with_db.get(DATA_URL)

    assert response.status_code == 200
    assert len(rate_limit_calls) == 1
    assert rate_limit_calls[0].startswith("birr:rate:")


def test_a_missing_key_returns_401_and_is_not_counted(client_with_db, rate_limit_calls):
    # A new client without the default header, but with the same test database.
    response = TestClient(app).get(DATA_URL)

    assert_invalid_key(response)
    assert rate_limit_calls == []


@pytest.mark.parametrize(
    "bad_key",
    ["", "birr_not-a-real-key", "x" * 129],
    ids=["empty", "unknown", "too-long"],
)
def test_an_invalid_key_returns_401_and_is_not_counted(
    client_with_db, rate_limit_calls, bad_key
):
    response = client_with_db.get(DATA_URL, headers={"X-API-Key": bad_key})

    assert_invalid_key(response, bad_key)
    assert rate_limit_calls == []


def test_a_revoked_key_returns_401(
    client_with_db, db_connection, make_api_key, rate_limit_calls
):
    user_id, key_id, key = make_api_key()
    assert client_with_db.get(DATA_URL, headers={"X-API-Key": key}).status_code == 200

    revoke_api_key(db_connection, user_id, key_id)

    response = client_with_db.get(DATA_URL, headers={"X-API-Key": key})
    assert_invalid_key(response, key)
    assert len(rate_limit_calls) == 1  # Only the request before revoking.


def test_a_user_cannot_revoke_another_users_key(
    client_with_db, make_api_key, test_settings
):
    _, key_id, key = make_api_key()
    other_user_id, _, _ = make_api_key()
    other_token = create_access_token(other_user_id, test_settings)

    response = client_with_db.delete(
        f"/api/v1/auth/api-keys/{key_id}",
        headers={"Authorization": f"Bearer {other_token}"},
    )

    # The same 404 as a missing key, so other users' key IDs are not revealed.
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "API_KEY_NOT_FOUND"
    assert client_with_db.get(DATA_URL, headers={"X-API-Key": key}).status_code == 200


def test_a_user_lists_only_their_own_keys(client_with_db, make_api_key, test_settings):
    make_api_key()  # Someone else's key.
    my_user_id, my_key_id, _ = make_api_key()
    token = create_access_token(my_user_id, test_settings)

    response = client_with_db.get(
        "/api/v1/auth/api-keys", headers={"Authorization": f"Bearer {token}"}
    )

    assert response.status_code == 200
    assert [key["id"] for key in response.json()["data"]] == [my_key_id]
    assert "key_hash" not in response.text
