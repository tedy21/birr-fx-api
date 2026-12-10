import uuid
from datetime import UTC, datetime, timedelta

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import delete, insert, select
from sqlalchemy.exc import IntegrityError

from app.models import Base, RefreshToken, User


def test_users_and_refresh_tokens_are_registered_in_metadata():
    assert {"users", "refresh_tokens"} <= set(Base.metadata.tables)

    users = Base.metadata.tables["users"]
    assert set(users.c.keys()) == {"id", "email", "password_hash", "created_at"}
    assert "uq_users_email" in {c.name for c in users.constraints}

    tokens = Base.metadata.tables["refresh_tokens"]
    assert set(tokens.c.keys()) == {
        "id",
        "user_id",
        "token_hash",
        "family_id",
        "created_at",
        "expires_at",
        "used_at",
        "revoked_at",
    }
    assert "uq_refresh_tokens_token_hash" in {c.name for c in tokens.constraints}
    assert {"ix_refresh_tokens_user_id", "ix_refresh_tokens_family_id"} <= {
        idx.name for idx in tokens.indexes
    }


def test_migration_0004_follows_0003():
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    head = scripts.get_current_head()
    assert head == "0004"
    revision = scripts.get_revision("0004")
    assert revision is not None
    assert revision.down_revision == "0003"


def test_saves_user_and_refresh_token(db_connection):
    user_id = db_connection.scalar(
        insert(User)
        .values(email="alice@example.com", password_hash="$argon2id$stub")
        .returning(User.id)
    )
    family_id = uuid.uuid4()
    expires_at = datetime.now(UTC) + timedelta(days=7)

    token = db_connection.execute(
        insert(RefreshToken)
        .values(
            user_id=user_id,
            token_hash="a" * 64,
            family_id=family_id,
            expires_at=expires_at,
        )
        .returning(RefreshToken)
    ).scalar_one()

    assert token.user_id == user_id
    assert token.family_id == family_id
    assert token.created_at is not None
    assert token.used_at is None
    assert token.revoked_at is None


def test_refresh_token_can_record_both_used_and_revoked_times(db_connection):
    user_id = db_connection.scalar(
        insert(User)
        .values(email="bob@example.com", password_hash="$argon2id$stub")
        .returning(User.id)
    )
    now = datetime.now(UTC)

    token = db_connection.execute(
        insert(RefreshToken)
        .values(
            user_id=user_id,
            token_hash="b" * 64,
            family_id=uuid.uuid4(),
            expires_at=now + timedelta(days=7),
            used_at=now,
            revoked_at=now,
        )
        .returning(RefreshToken)
    ).scalar_one()

    assert token.used_at is not None
    assert token.revoked_at is not None


@pytest.mark.parametrize(
    ("email", "password_hash"),
    [
        ("Alice@example.com", "$argon2id$stub"),  # Uppercase is rejected.
        ("", "$argon2id$stub"),  # Empty email is rejected.
        ("  alice@example.com", "$argon2id$stub"),  # Untrimmed email is rejected.
        ("alice@example.com", ""),  # Empty password hash is rejected.
    ],
)
def test_users_table_enforces_checks(db_connection, email, password_hash):
    with pytest.raises(IntegrityError):
        db_connection.execute(
            insert(User).values(email=email, password_hash=password_hash)
        )


def test_users_table_rejects_duplicate_email(db_connection):
    db_connection.execute(
        insert(User).values(email="dup@example.com", password_hash="$argon2id$stub")
    )
    with pytest.raises(IntegrityError):
        db_connection.execute(
            insert(User).values(
                email="dup@example.com", password_hash="$argon2id$other"
            )
        )


def test_refresh_tokens_table_rejects_duplicate_hash(db_connection):
    user_id = db_connection.scalar(
        insert(User)
        .values(email="carol@example.com", password_hash="$argon2id$stub")
        .returning(User.id)
    )
    expires_at = datetime.now(UTC) + timedelta(days=7)
    db_connection.execute(
        insert(RefreshToken).values(
            user_id=user_id,
            token_hash="c" * 64,
            family_id=uuid.uuid4(),
            expires_at=expires_at,
        )
    )

    with pytest.raises(IntegrityError):
        db_connection.execute(
            insert(RefreshToken).values(
                user_id=user_id,
                token_hash="c" * 64,
                family_id=uuid.uuid4(),
                expires_at=expires_at,
            )
        )


def test_refresh_tokens_table_rejects_empty_hash_and_missing_user(db_connection):
    user_id = db_connection.scalar(
        insert(User)
        .values(email="dave@example.com", password_hash="$argon2id$stub")
        .returning(User.id)
    )
    expires_at = datetime.now(UTC) + timedelta(days=7)

    with db_connection.begin_nested(), pytest.raises(IntegrityError):
        db_connection.execute(
            insert(RefreshToken).values(
                user_id=user_id,
                token_hash="",
                family_id=uuid.uuid4(),
                expires_at=expires_at,
            )
        )

    with db_connection.begin_nested(), pytest.raises(IntegrityError):
        db_connection.execute(
            insert(RefreshToken).values(
                user_id=-1,
                token_hash="d" * 64,
                family_id=uuid.uuid4(),
                expires_at=expires_at,
            )
        )


def test_deleting_user_cascades_to_refresh_tokens(db_connection):
    user_id = db_connection.scalar(
        insert(User)
        .values(email="eve@example.com", password_hash="$argon2id$stub")
        .returning(User.id)
    )
    db_connection.execute(
        insert(RefreshToken).values(
            user_id=user_id,
            token_hash="e" * 64,
            family_id=uuid.uuid4(),
            expires_at=datetime.now(UTC) + timedelta(days=7),
        )
    )

    db_connection.execute(delete(User).where(User.id == user_id))

    remaining = db_connection.scalar(
        select(RefreshToken.id).where(RefreshToken.user_id == user_id)
    )
    assert remaining is None
