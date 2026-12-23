"""The api_keys table's optional expiry date."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.models import ApiKey


def test_a_key_has_no_expiry_date_by_default(db_connection, make_api_key):
    _, key_id, _ = make_api_key()

    expires_at = db_connection.scalar(
        select(ApiKey.expires_at).where(ApiKey.id == key_id)
    )

    assert expires_at is None


def test_a_key_can_have_an_expiry_date(db_connection, make_api_key):
    _, key_id, _ = make_api_key()
    expires_at = datetime.now(UTC) + timedelta(days=30)

    saved = db_connection.scalar(
        update(ApiKey)
        .where(ApiKey.id == key_id)
        .values(expires_at=expires_at)
        .returning(ApiKey.expires_at)
    )

    assert saved == expires_at


@pytest.mark.parametrize("gap", [timedelta(0), timedelta(days=1)])
def test_a_key_cannot_expire_at_or_before_its_creation(
    db_connection, make_api_key, gap
):
    _, key_id, _ = make_api_key()

    with pytest.raises(IntegrityError, match="ck_api_keys_expires_after_creation"):
        db_connection.execute(
            update(ApiKey)
            .where(ApiKey.id == key_id)
            .values(expires_at=ApiKey.created_at - gap)
        )
