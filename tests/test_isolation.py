"""The app chooses its transaction isolation level. The server does not."""

import threading

import pytest
from pydantic import SecretStr
from sqlalchemy import delete, insert, text
from sqlalchemy.engine import make_url

from app import db
from app.auth import create_api_key, list_api_keys
from app.errors import ApiError
from app.models import User
from tests.conftest import _test_database_url


@pytest.fixture(params=["read committed", "repeatable read", "serializable"])
def app_engine(request, monkeypatch, test_settings):
    """The app's real get_engine(), with each default a server could have."""
    # PostgreSQL needs a backslash before a space inside an option's value.
    level = request.param.replace(" ", "\\ ")
    option = f"-c default_transaction_isolation={level}"
    url = make_url(_test_database_url()).update_query_dict({"options": option})
    settings = test_settings.model_copy(
        update={"database_url": SecretStr(url.render_as_string(hide_password=False))}
    )
    monkeypatch.setattr(db, "get_settings", lambda: settings)
    db.get_engine.cache_clear()
    engine = db.get_engine()
    with engine.connect() as connection:
        # Prove that the unwanted default really reached PostgreSQL.
        default = connection.scalar(text("SHOW default_transaction_isolation"))
        assert default == request.param
    yield engine
    engine.dispose()
    db.get_engine.cache_clear()


def test_every_request_uses_read_committed(app_engine):
    for dependency in (db.get_connector, db.get_transactor):
        connect = dependency()
        with connect() as connection:
            level = connection.scalar(text("SHOW transaction_isolation"))
        assert level == "read committed"


def test_the_key_limit_holds_whatever_the_servers_default(app_engine):
    with app_engine.begin() as connection:
        user_id = connection.scalar(
            insert(User)
            .values(email="isolation@example.com", password_hash="$argon2id$stub")
            .returning(User.id)
        )
        for number in range(2):
            create_api_key(connection, user_id, f"existing {number}")
    second_result: list[int] = []

    def second_create() -> None:
        try:
            with app_engine.begin() as connection:
                create_api_key(connection, user_id, "second")
                second_result.append(201)
        except ApiError as error:
            second_result.append(error.status_code)

    try:
        waiting = threading.Thread(target=second_create)
        with app_engine.begin() as first:
            create_api_key(first, user_id, "first")
            waiting.start()
            waiting.join(timeout=0.5)
            assert waiting.is_alive()
        waiting.join(timeout=10)

        assert second_result == [409]
        with app_engine.connect() as connection:
            assert len(list_api_keys(connection, user_id)) == 3
    finally:
        with app_engine.begin() as connection:
            connection.execute(delete(User).where(User.id == user_id))
