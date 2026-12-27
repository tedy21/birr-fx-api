"""Which credentials each route needs, and when an API key stops working."""

import time
import uuid
from datetime import UTC, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, insert, select, update

from app.auth import create_access_token, hash_token, revoke_api_key
from app.config import get_settings
from app.db import (
    build_engine,
    check_database,
    get_connection,
    get_connector,
    get_transaction,
)
from app.main import app
from app.models import ApiKey, User
from app.redis_client import check_redis
from tests.conftest import _test_database_url

KEYS_URL = "/api/v1/auth/api-keys"
DATA_URL = "/api/v1/currencies"

# Every route and the credential it needs. A new route must be added here, so
# nobody can forget to decide who may call it.
API_KEY_ROUTES = [
    ("GET", "/api/v1/currencies"),
    ("GET", "/api/v1/sources"),
    ("GET", "/api/v1/sources/{source_id}/status"),
    ("GET", "/api/v1/rates/latest"),
    ("GET", "/api/v1/rates/historical"),
    ("GET", "/api/v1/convert"),
]
ACCESS_TOKEN_ROUTES = [
    ("POST", "/api/v1/auth/api-keys"),
    ("GET", "/api/v1/auth/api-keys"),
    ("DELETE", "/api/v1/auth/api-keys/{key_id}"),
]
OPEN_ROUTES = [
    ("GET", "/api/v1/health"),
    ("POST", "/api/v1/auth/register"),
    ("POST", "/api/v1/auth/login"),
    ("POST", "/api/v1/auth/refresh"),
    ("POST", "/api/v1/auth/logout"),
]


@pytest.fixture
def bearer(test_settings):
    """Headers that sign in as a user."""

    def headers(user_id: int) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {create_access_token(user_id, test_settings)}"
        }

    return headers


@pytest.fixture
def no_credentials(client_with_db):
    """The same app and test database, without the default X-API-Key header."""
    return TestClient(app)


def fill_path(path: str) -> str:
    return path.replace("{source_id}", "nbe").replace("{key_id}", "1")


def assert_error(response, status_code: int, code: str) -> None:
    assert response.status_code == status_code
    error = response.json()["error"]
    assert set(error) == {"code", "message", "details", "request_id"}
    assert error["code"] == code
    assert error["request_id"] == response.headers["X-Request-ID"]


# Which routes need which credential


def test_every_route_has_a_decided_credential():
    routes = {
        (method.upper(), path)
        for path, methods in app.openapi()["paths"].items()
        for method in methods
    }

    assert routes == {*API_KEY_ROUTES, *ACCESS_TOKEN_ROUTES, *OPEN_ROUTES}


@pytest.mark.parametrize(("method", "path"), API_KEY_ROUTES)
def test_data_routes_accept_only_an_api_key(
    no_credentials, make_api_key, bearer, rate_limit_calls, method, path
):
    user_id, _, key = make_api_key()
    url = fill_path(path)

    # No query is sent, so this also proves that the key is checked before input.
    for headers in (
        {},
        bearer(user_id),
        {"Authorization": f"Bearer {key}"},
        {"Authorization": f"ApiKey {key}"},
    ):
        response = no_credentials.request(method, url, headers=headers)
        assert_error(response, 401, "INVALID_API_KEY")
        assert response.headers["WWW-Authenticate"] == "ApiKey"
        assert key not in response.text
    # A key in the address could end up in logs, so it is not accepted there.
    in_address = no_credentials.request(method, url, params={"X-API-Key": key})
    assert_error(in_address, 401, "INVALID_API_KEY")
    assert rate_limit_calls == []

    accepted = no_credentials.request(method, url, headers={"X-API-Key": key})
    assert accepted.status_code in {200, 422}  # 422: past the key check, no query.
    assert len(rate_limit_calls) == 1


@pytest.mark.parametrize(("method", "path"), ACCESS_TOKEN_ROUTES)
def test_key_management_never_accepts_an_api_key(
    no_credentials, db_connection, make_api_key, method, path
):
    user_id, key_id, key = make_api_key()
    url = path.replace("{key_id}", str(key_id))
    body = {"json": {"name": "stolen"}} if method == "POST" else {}

    for headers in ({"X-API-Key": key}, {"Authorization": f"Bearer {key}"}):
        response = no_credentials.request(method, url, headers=headers, **body)
        assert_error(response, 401, "INVALID_TOKEN")
        assert response.headers["WWW-Authenticate"] == "Bearer"

    keys = db_connection.execute(
        select(ApiKey.id, ApiKey.revoked_at).where(ApiKey.user_id == user_id)
    ).all()
    assert keys == [(key_id, None)]  # Nothing was created or revoked.


@pytest.mark.parametrize(("method", "path"), OPEN_ROUTES)
def test_open_routes_need_no_credentials(no_credentials, method, path):
    app.dependency_overrides[check_database] = lambda: True
    app.dependency_overrides[check_redis] = lambda: True

    response = no_credentials.request(method, path)

    # The POST routes get as far as asking for their missing body.
    assert response.status_code == (200 if method == "GET" else 422)


# When a key stops working


def test_every_refused_key_gets_the_same_answer(
    client_with_db, db_connection, make_api_key, rate_limit_calls
):
    revoked_user, revoked_id, revoked = make_api_key()
    revoke_api_key(db_connection, revoked_user, revoked_id)
    _, expired_id, expired = make_api_key()
    expire(db_connection, expired_id, timedelta(days=-1))

    bodies = []
    for key in (revoked, expired, "birr_unknown", ""):
        response = client_with_db.get(DATA_URL, headers={"X-API-Key": key})
        assert_error(response, 401, "INVALID_API_KEY")
        assert response.headers["WWW-Authenticate"] == "ApiKey"
        if key:
            assert key not in response.text
            assert hash_token(key) not in response.text
        error = response.json()["error"]
        bodies.append((error["message"], error["details"]))

    # The caller cannot tell a key that once worked from one that never did.
    assert len({str(body) for body in bodies}) == 1
    assert rate_limit_calls == []


def expire(connection, key_id: int, from_now: timedelta) -> None:
    """Move a key's expiry. now() is fixed during a test's transaction."""
    connection.execute(
        update(ApiKey)
        .where(ApiKey.id == key_id)
        .values(
            created_at=func.now() - timedelta(days=30),
            expires_at=func.now() + from_now,
        )
    )


@pytest.mark.parametrize(
    ("from_now", "status_code"),
    [
        (timedelta(microseconds=1), 200),
        (timedelta(0), 401),
        (timedelta(microseconds=-1), 401),
    ],
    ids=["just-before-expiry", "exactly-at-expiry", "just-after-expiry"],
)
@pytest.mark.parametrize("time_zone", ["UTC", "Africa/Addis_Ababa"])
def test_a_key_works_only_until_it_expires(
    client_with_db, db_connection, make_api_key, from_now, status_code, time_zone
):
    # The moment is the same whatever time zone the database session uses.
    db_connection.exec_driver_sql(f"SET LOCAL TIME ZONE '{time_zone}'")
    _, key_id, key = make_api_key()
    expire(db_connection, key_id, from_now)

    response = client_with_db.get(DATA_URL, headers={"X-API-Key": key})

    assert response.status_code == status_code


# Setting an expiry date when creating a key


def create(client, headers, **body):
    return client.post(KEYS_URL, json={"name": "laptop", **body}, headers=headers)


@pytest.fixture
def owner(db_connection) -> int:
    """A user who has no API keys yet."""
    return db_connection.scalar(
        insert(User)
        .values(email="expiry-owner@example.com", password_hash="$argon2id$stub")
        .returning(User.id)
    )


def test_the_expiry_date_is_saved_returned_and_listed_in_utc(
    client_with_db, db_connection, owner, bearer
):
    addis_ababa = timezone(timedelta(hours=3))
    chosen = datetime.now(addis_ababa) + timedelta(days=30)

    response = create(client_with_db, bearer(owner), expires_at=chosen.isoformat())

    assert response.status_code == 201
    data = response.json()["data"]
    assert data["expires_at"].endswith("Z")
    assert datetime.fromisoformat(data["expires_at"]) == chosen
    saved = db_connection.scalar(
        select(ApiKey.expires_at).where(ApiKey.id == data["id"])
    )
    assert saved == chosen
    [listed] = client_with_db.get(KEYS_URL, headers=bearer(owner)).json()["data"]
    assert listed["expires_at"] == data["expires_at"]


@pytest.mark.parametrize("body", [{}, {"expires_at": None}], ids=["missing", "null"])
def test_a_key_without_an_expiry_date_never_expires(
    client_with_db, db_connection, owner, bearer, body
):
    response = create(client_with_db, bearer(owner), **body)

    assert response.status_code == 201
    data = response.json()["data"]
    assert data["expires_at"] is None
    saved = db_connection.scalar(
        select(ApiKey.expires_at).where(ApiKey.id == data["id"])
    )
    assert saved is None


@pytest.mark.parametrize(
    "value",
    [
        "2099-01-31T00:00:00",  # No time zone.
        "2099-01-31",
        "2099-01-31T00:00Z",  # No seconds.
        "2099-02-30T00:00:00Z",  # Not a real date.
        "2099-01-31T00:00:00+99:00",
        "2099-01-31T00:00:00 Africa/Addis_Ababa",
        "tomorrow",
        "",
        4073500800,  # Unix time, as a number and as text.
        "4073500800",
        True,
        ["2099-01-31T00:00:00Z"],
        # Real, but outside the years Python can hold once changed to UTC.
        "9999-12-31T23:59:59-01:00",
        "0001-01-01T00:00:00+01:00",
    ],
)
def test_an_invalid_expiry_date_returns_422_and_creates_nothing(
    client_with_db, db_connection, owner, bearer, value
):
    client = TestClient(app, raise_server_exceptions=False)

    response = create(client, bearer(owner), expires_at=value)

    assert_error(response, 422, "VALIDATION_ERROR")
    [problem] = response.json()["error"]["details"]["fields"]
    assert problem["field"] == "body.expires_at"
    if isinstance(value, str) and value:
        assert value not in response.text
    assert count_keys(db_connection, owner) == 0


@pytest.mark.parametrize(
    ("from_now", "status_code"),
    [
        (timedelta(days=-1), 422),
        (timedelta(0), 422),
        (timedelta(microseconds=1), 201),
    ],
    ids=["past", "now", "just-after-now"],
)
def test_the_expiry_date_must_be_in_the_future(
    client_with_db, db_connection, owner, bearer, from_now, status_code
):
    # PostgreSQL's clock decides, and it stands still during the test.
    now = db_connection.scalar(select(func.now()))
    client = TestClient(app, raise_server_exceptions=False)

    response = create(client, bearer(owner), expires_at=(now + from_now).isoformat())

    assert response.status_code == status_code
    assert count_keys(db_connection, owner) == (1 if status_code == 201 else 0)
    if status_code == 422:
        assert response.json()["error"]["details"]["fields"] == [
            {"field": "body.expires_at", "reason": "Must be in the future"}
        ]


def count_keys(connection, user_id: int) -> int:
    return connection.scalar(
        select(func.count()).select_from(ApiKey).where(ApiKey.user_id == user_id)
    )


def test_a_key_created_with_an_expiry_date_really_stops_working(
    test_settings, bearer, rate_limit_calls
):
    """The whole journey with real commits and the real clock."""
    engine = build_engine(_test_database_url())

    def real_transaction():
        with engine.begin() as connection:
            yield connection

    def real_connection():
        with engine.connect() as connection:
            yield connection

    app.dependency_overrides[get_transaction] = real_transaction
    app.dependency_overrides[get_connection] = real_connection
    app.dependency_overrides[get_connector] = lambda: engine.connect
    app.dependency_overrides[get_settings] = lambda: test_settings
    with engine.begin() as connection:
        user_id = connection.scalar(
            insert(User)
            .values(email=f"{uuid.uuid4().hex}@example.com", password_hash="stub")
            .returning(User.id)
        )
    try:
        client = TestClient(app)
        expires_at = datetime.now(UTC) + timedelta(seconds=2)
        created = create(client, bearer(user_id), expires_at=expires_at.isoformat())
        headers = {"X-API-Key": created.json()["data"]["key"]}

        assert client.get(DATA_URL, headers=headers).status_code == 200
        time.sleep(2.1)
        assert client.get(DATA_URL, headers=headers).status_code == 401
        assert client.get(KEYS_URL, headers=bearer(user_id)).json()["data"] == []
    finally:
        app.dependency_overrides.clear()
        with engine.begin() as connection:
            connection.execute(delete(User).where(User.id == user_id))
        engine.dispose()
