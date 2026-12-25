"""At most 3 active API keys per account, even when requests arrive together."""

import threading
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from psycopg.errors import SerializationFailure
from sqlalchemy import (
    Connection,
    delete,
    func,
    insert,
    select,
    text,
    update,
)
from sqlalchemy.exc import OperationalError

from app.auth import create_access_token, create_api_key, revoke_api_key
from app.config import get_settings
from app.db import build_engine, get_transaction
from app.errors import ApiError
from app.main import app
from app.models import ApiKey, RefreshToken, User
from tests.conftest import _test_database_url

URL = "/api/v1/auth/api-keys"


@pytest.fixture
def bearer(test_settings):
    """Headers that sign in as a user."""

    def headers(user_id: int) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {create_access_token(user_id, test_settings)}"
        }

    return headers


def add_user(connection: Connection) -> int:
    return connection.scalar(
        insert(User)
        .values(
            email=f"limit-{uuid.uuid4().hex}@example.com",
            password_hash="$argon2id$stub",
        )
        .returning(User.id)
    )


def saved_keys(connection: Connection, user_id: int) -> int:
    """Every saved key, active or not."""
    return connection.scalar(
        select(func.count()).select_from(ApiKey).where(ApiKey.user_id == user_id)
    )


def assert_limit_reached(response) -> None:
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "API_KEY_LIMIT_REACHED"
    assert error["request_id"] == response.headers["X-Request-ID"]
    assert "birr_" not in response.text


# One request at a time


def test_the_first_three_keys_work_and_the_fourth_is_refused(
    client_with_db, db_connection, bearer
):
    user_id = add_user(db_connection)

    for number in (1, 2, 3):
        response = client_with_db.post(
            URL, json={"name": f"key {number}"}, headers=bearer(user_id)
        )
        assert response.status_code == 201, number
        assert saved_keys(db_connection, user_id) == number

    fourth = client_with_db.post(URL, json={"name": "key 4"}, headers=bearer(user_id))

    assert_limit_reached(fourth)
    assert saved_keys(db_connection, user_id) == 3


def test_revoking_a_key_makes_room_for_one_more(client_with_db, db_connection, bearer):
    user_id = add_user(db_connection)
    keys = [create_api_key(db_connection, user_id, f"key {n}") for n in range(3)]

    client_with_db.delete(f"{URL}/{keys[0].id}", headers=bearer(user_id))

    replacement = client_with_db.post(URL, json={"name": "a"}, headers=bearer(user_id))
    assert replacement.status_code == 201
    one_too_many = client_with_db.post(URL, json={"name": "b"}, headers=bearer(user_id))
    assert_limit_reached(one_too_many)


@pytest.mark.parametrize(
    ("from_now", "has_room"),
    [(timedelta(microseconds=1), False), (timedelta(0), True)],
    ids=["just-before-expiry", "exactly-at-expiry"],
)
def test_an_expired_key_makes_room_for_one_more(
    client_with_db, db_connection, bearer, from_now, has_room
):
    user_id = add_user(db_connection)
    keys = [create_api_key(db_connection, user_id, f"key {n}") for n in range(3)]
    # now() is fixed during the test's transaction, so the boundary is exact.
    db_connection.execute(
        update(ApiKey)
        .where(ApiKey.id == keys[0].id)
        .values(
            created_at=func.now() - timedelta(days=30),
            expires_at=func.now() + from_now,
        )
    )

    response = client_with_db.post(URL, json={"name": "new"}, headers=bearer(user_id))

    if has_room:
        assert response.status_code == 201
    else:
        assert_limit_reached(response)


def test_an_account_already_over_the_limit_must_get_below_it(db_connection):
    # Accounts may have more than 3 keys from before the limit existed.
    user_id = add_user(db_connection)
    key_ids = db_connection.scalars(
        insert(ApiKey).returning(ApiKey.id),
        [
            {
                "user_id": user_id,
                "name": "old",
                "key_hash": uuid.uuid4().hex * 2,
                "key_prefix": "birr_old",
            }
            for _ in range(5)
        ],
    ).all()

    for key_id in key_ids[:2]:
        revoke_api_key(db_connection, user_id, key_id)
        with pytest.raises(ApiError) as refused:
            create_api_key(db_connection, user_id, "new")
        assert refused.value.status_code == 409

    revoke_api_key(db_connection, user_id, key_ids[2])
    assert create_api_key(db_connection, user_id, "new").name == "new"


def test_a_token_for_a_missing_user_returns_401(client_with_db, bearer):
    client = TestClient(app, raise_server_exceptions=False)

    response = client.post(URL, json={"name": "ghost"}, headers=bearer(2**62))

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_TOKEN"


# Real transactions that commit, like production


@pytest.fixture
def committed(test_settings):
    """The app's own kind of engine, and a way to add saved users.

    Everything is deleted afterwards.
    """
    engine = build_engine(_test_database_url())
    user_ids: list[int] = []

    def new_user(keys: int = 0) -> int:
        with engine.begin() as connection:
            user_id = add_user(connection)
            for number in range(keys):
                create_api_key(connection, user_id, f"existing {number}")
        user_ids.append(user_id)
        return user_id

    def real_transaction() -> Iterator[Connection]:
        with engine.begin() as connection:
            yield connection

    app.dependency_overrides[get_transaction] = real_transaction
    app.dependency_overrides[get_settings] = lambda: test_settings
    try:
        yield engine, new_user
    finally:
        app.dependency_overrides.clear()
        with engine.begin() as connection:
            # Deleting a user also deletes their keys and tokens.
            connection.execute(delete(User).where(User.id.in_(user_ids)))
        engine.dispose()


def create_together(user_ids: list[int], bearer) -> list[tuple[int, int]]:
    """Send one request per listed user ID, all at once: [(user ID, status)]."""
    start = threading.Barrier(len(user_ids))

    def send(user_id: int) -> tuple[int, int]:
        client = TestClient(app)
        headers = bearer(user_id)
        start.wait(timeout=10)
        response = client.post(URL, json={"name": "race"}, headers=headers)
        if response.status_code != 201:
            assert_limit_reached(response)
        return user_id, response.status_code

    with ThreadPoolExecutor(max_workers=len(user_ids)) as pool:
        return list(pool.map(send, user_ids))


@pytest.mark.parametrize("existing", [0, 2])
def test_simultaneous_requests_never_exceed_three_keys(committed, bearer, existing):
    engine, new_user = committed

    for _ in range(5):  # Several rounds, because one could be lucky.
        user_id = new_user(keys=existing)
        results = create_together([user_id] * 10, bearer)

        statuses = sorted(status for _, status in results)
        created = 3 - existing
        assert statuses == [201] * created + [409] * (10 - created)
        with engine.connect() as connection:
            assert saved_keys(connection, user_id) == 3


def test_simultaneous_requests_from_different_users_have_separate_limits(
    committed, bearer
):
    engine, new_user = committed
    users = [new_user() for _ in range(4)]

    results = create_together(users * 4, bearer)

    for user_id in users:
        statuses = sorted(status for owner, status in results if owner == user_id)
        assert statuses == [201, 201, 201, 409]
        with engine.connect() as connection:
            assert saved_keys(connection, user_id) == 3


def test_a_second_request_waits_and_then_counts_the_first_key(committed):
    engine, new_user = committed
    user_id = new_user(keys=2)
    second_result: list[int] = []

    def second_create() -> None:
        try:
            with engine.begin() as connection:
                create_api_key(connection, user_id, "second")
                second_result.append(201)
        except ApiError as error:
            second_result.append(error.status_code)

    waiting = threading.Thread(target=second_create)
    with engine.begin() as first:
        create_api_key(first, user_id, "first")
        waiting.start()
        waiting.join(timeout=0.5)
        assert waiting.is_alive()
    waiting.join(timeout=10)

    assert second_result == [409]


def test_a_creation_blocks_neither_other_users_nor_the_owners_login(committed):
    engine, new_user = committed
    owner_id, other_id = new_user(), new_user()

    with engine.begin() as first:
        create_api_key(first, owner_id, "holds the lock")

        with engine.begin() as second:
            # Fail quickly instead of hanging if either action has to wait.
            second.execute(text("SET LOCAL lock_timeout = '1s'"))
            create_api_key(second, other_id, "other user")
            # Logging in saves a refresh token, which refers to the user's row.
            second.execute(
                insert(RefreshToken).values(
                    user_id=owner_id,
                    token_hash=uuid.uuid4().hex,
                    family_id=uuid.uuid4(),
                    expires_at=datetime.now(UTC) + timedelta(days=7),
                )
            )


def test_a_failed_creation_saves_nothing_and_releases_the_lock(committed, bearer):
    engine, new_user = committed
    user_id = new_user(keys=2)
    working_transaction = app.dependency_overrides[get_transaction]

    def failing_transaction() -> Iterator[Connection]:
        with engine.begin() as connection:
            yield connection
            # The key is inserted by now, but not committed.
            assert saved_keys(connection, user_id) == 3
            raise OperationalError("COMMIT", {}, Exception("connection lost"))

    app.dependency_overrides[get_transaction] = failing_transaction
    failed = TestClient(app).post(URL, json={"name": "lost"}, headers=bearer(user_id))
    assert failed.status_code == 503
    with engine.connect() as connection:
        assert saved_keys(connection, user_id) == 2

    # The place is still free, and nothing is left waiting for the lock.
    app.dependency_overrides[get_transaction] = working_transaction
    retried = TestClient(app).post(URL, json={"name": "retry"}, headers=bearer(user_id))
    assert retried.status_code == 201


@pytest.mark.parametrize("level", ["REPEATABLE READ", "SERIALIZABLE"])
def test_stricter_isolation_refuses_a_key_instead_of_passing_the_limit(
    committed, level
):
    """The app never uses these levels. If that changed, the limit must still hold."""
    engine, new_user = committed
    strict = engine.execution_options(isolation_level=level)
    user_id = new_user(keys=2)
    errors: list[Exception] = []

    def second_create() -> None:
        try:
            with strict.begin() as connection:
                create_api_key(connection, user_id, "second")
        except OperationalError as error:
            errors.append(error)

    waiting = threading.Thread(target=second_create)
    with strict.begin() as first:
        create_api_key(first, user_id, "first")
        waiting.start()
        waiting.join(timeout=0.5)
        assert waiting.is_alive()
    waiting.join(timeout=10)

    # The API turns this error into a 503, and the caller can try again.
    assert [type(error.orig) for error in errors] == [SerializationFailure]
    with engine.connect() as connection:
        assert saved_keys(connection, user_id) == 3
