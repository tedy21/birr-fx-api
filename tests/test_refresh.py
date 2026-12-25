import threading
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, delete, select, update

from app.auth import hash_token, refresh_user, revoke_refresh_family
from app.config import get_settings
from app.db import build_engine, get_transaction
from app.main import app
from app.models import RefreshToken, User
from tests.conftest import _test_database_url

REGISTER_URL = "/api/v1/auth/register"
LOGIN_URL = "/api/v1/auth/login"
REFRESH_URL = "/api/v1/auth/refresh"
LOGOUT_URL = "/api/v1/auth/logout"
PASSWORD = "correct-horse-battery-staple"


@pytest.fixture
def committing_client(test_settings, rate_limit_calls):
    """Each request runs in a real transaction that commits, like production.

    Reuse revocation must survive the commit, so the rollback-only fixture
    would not prove anything here. The test user is deleted afterwards.
    """
    engine = build_engine(_test_database_url())
    email = f"refresh-{uuid.uuid4().hex}@example.com"

    def real_transaction() -> Iterator[Connection]:
        with engine.begin() as connection:
            yield connection

    app.dependency_overrides[get_transaction] = real_transaction
    app.dependency_overrides[get_settings] = lambda: test_settings
    try:
        yield TestClient(app), engine, email
    finally:
        app.dependency_overrides.clear()
        with engine.begin() as connection:
            user_ids = select(User.id).where(User.email == email)
            connection.execute(
                delete(RefreshToken).where(RefreshToken.user_id.in_(user_ids))
            )
            connection.execute(delete(User).where(User.email == email))
        engine.dispose()


def test_reusing_a_rotated_token_revokes_the_whole_family(committing_client):
    client, engine, email = committing_client
    client.post(REGISTER_URL, json={"email": email, "password": PASSWORD})
    first = client.post(LOGIN_URL, json={"email": email, "password": PASSWORD})
    original = first.json()["data"]["refresh_token"]

    rotated = client.post(REFRESH_URL, json={"refresh_token": original})
    assert rotated.status_code == 200
    assert set(rotated.json()) == {"data", "meta"}
    replacement = rotated.json()["data"]["refresh_token"]
    assert replacement != original

    reused = client.post(REFRESH_URL, json={"refresh_token": original})
    assert reused.status_code == 401
    assert reused.json()["error"]["request_id"] == reused.headers["X-Request-ID"]
    assert original not in reused.text

    # A new connection sees only committed data, so this proves the revocation
    # was committed rather than rolled back with the 401.
    with engine.connect() as connection:
        family_id = connection.execute(
            select(RefreshToken.family_id).where(
                RefreshToken.token_hash == hash_token(original)
            )
        ).scalar_one()
        family = connection.execute(
            select(RefreshToken.revoked_at).where(RefreshToken.family_id == family_id)
        ).all()
    assert len(family) == 2
    assert all(row.revoked_at is not None for row in family)

    after = client.post(REFRESH_URL, json={"refresh_token": replacement})
    assert after.status_code == 401


def test_concurrent_refreshes_cannot_rotate_the_same_token_twice(
    committing_client, test_settings
):
    client, engine, email = committing_client
    client.post(REGISTER_URL, json={"email": email, "password": PASSWORD})
    login = client.post(LOGIN_URL, json={"email": email, "password": PASSWORD})
    token = login.json()["data"]["refresh_token"]

    second_result: list[object] = []

    def second_refresh() -> None:
        with engine.begin() as connection:
            second_result.append(refresh_user(connection, test_settings, token))

    with engine.begin() as first:
        first_pair = refresh_user(first, test_settings, token)
        assert first_pair is not None

        # The first transaction holds the row lock, so the second must wait.
        waiting = threading.Thread(target=second_refresh)
        waiting.start()
        waiting.join(timeout=1)
        assert waiting.is_alive()
    # Leaving the block commits the first rotation and releases the lock.
    waiting.join(timeout=10)
    assert not waiting.is_alive()

    # The second caller then sees a used token: a replay, so no new tokens.
    assert second_result == [None]
    with engine.connect() as connection:
        family_id = connection.execute(
            select(RefreshToken.family_id).where(
                RefreshToken.token_hash == hash_token(token)
            )
        ).scalar_one()
        rows = connection.execute(
            select(RefreshToken.revoked_at).where(RefreshToken.family_id == family_id)
        ).all()
    assert len(rows) == 2  # Only one rotation happened.
    assert all(row.revoked_at is not None for row in rows)
    reused = client.post(REFRESH_URL, json={"refresh_token": first_pair.refresh_token})
    assert reused.status_code == 401


@pytest.mark.parametrize("second_action", ["replay", "logout"])
def test_revoking_during_a_refresh_also_revokes_the_new_token(
    committing_client, test_settings, second_action
):
    client, engine, email = committing_client
    original = _register_and_log_in(client, email)
    rotated = client.post(REFRESH_URL, json={"refresh_token": original})
    current = rotated.json()["data"]["refresh_token"]

    def revoke() -> None:
        with engine.begin() as connection:
            if second_action == "replay":
                refresh_user(connection, test_settings, original)
            else:
                revoke_refresh_family(connection, current)

    with engine.begin() as first:
        newest = refresh_user(first, test_settings, current)
        assert newest is not None

        # The newest token is not committed yet, so the revocation must wait for it.
        waiting = threading.Thread(target=revoke)
        waiting.start()
        waiting.join(timeout=1)
        assert waiting.is_alive()
    waiting.join(timeout=10)
    assert not waiting.is_alive()

    after = client.post(REFRESH_URL, json={"refresh_token": newest.refresh_token})
    assert after.status_code == 401


def test_an_expired_refresh_token_is_refused(client_with_db, db_connection):
    token = _register_and_log_in(client_with_db, "expired@example.com")
    db_connection.execute(
        update(RefreshToken)
        .where(RefreshToken.token_hash == hash_token(token))
        .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
    )

    response = client_with_db.post(REFRESH_URL, json={"refresh_token": token})

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_REFRESH_TOKEN"
    # No replacement was saved.
    assert len(db_connection.execute(select(RefreshToken.id)).all()) == 1


def test_logout_ends_only_that_login_session(client_with_db):
    phone = _register_and_log_in(client_with_db, "two-devices@example.com")
    laptop = _log_in(client_with_db, "two-devices@example.com")

    response = client_with_db.post(LOGOUT_URL, json={"refresh_token": phone})

    assert response.status_code == 204
    assert response.content == b""
    refused = client_with_db.post(REFRESH_URL, json={"refresh_token": phone})
    assert refused.status_code == 401
    still_works = client_with_db.post(REFRESH_URL, json={"refresh_token": laptop})
    assert still_works.status_code == 200


def test_logout_with_an_older_token_revokes_its_replacement(client_with_db):
    original = _register_and_log_in(client_with_db, "older-token@example.com")
    rotated = client_with_db.post(REFRESH_URL, json={"refresh_token": original})
    replacement = rotated.json()["data"]["refresh_token"]

    response = client_with_db.post(LOGOUT_URL, json={"refresh_token": original})

    assert response.status_code == 204
    after = client_with_db.post(REFRESH_URL, json={"refresh_token": replacement})
    assert after.status_code == 401


@pytest.mark.parametrize("url", [REFRESH_URL, LOGOUT_URL])
def test_an_unknown_refresh_token_returns_401_without_echoing_it(client_with_db, url):
    response = client_with_db.post(url, json={"refresh_token": "made-up-token"})

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_REFRESH_TOKEN"
    assert "made-up-token" not in response.text


def _register_and_log_in(client: TestClient, email: str) -> str:
    client.post(REGISTER_URL, json={"email": email, "password": PASSWORD})
    return _log_in(client, email)


def _log_in(client: TestClient, email: str) -> str:
    response = client.post(LOGIN_URL, json={"email": email, "password": PASSWORD})
    return response.json()["data"]["refresh_token"]
