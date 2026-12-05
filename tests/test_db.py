from sqlalchemy import create_engine

from app.db import database_is_available


def test_unreachable_database_is_reported_as_unavailable(caplog):
    # Nothing listens on port 1, so the connection is refused at once.
    engine = create_engine(
        "postgresql+psycopg://user:test-password@127.0.0.1:1/test",
        connect_args={"connect_timeout": 2},
    )

    assert database_is_available(engine) is False
    assert "test-password" not in caplog.text
