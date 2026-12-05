from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.frankfurter import FetchedRate, parse_rates
from app.importer import save_rates
from app.models import RateObservation

FIRST_FETCH = datetime(2026, 1, 7, 6, 0, tzinfo=UTC)
SECOND_FETCH = datetime(2026, 1, 8, 6, 0, tzinfo=UTC)


def saved_usd_rates(connection) -> dict[date, Decimal]:
    query = select(RateObservation.effective_date, RateObservation.rate).where(
        RateObservation.base_currency == "USD"
    )
    return {day: rate for day, rate in connection.execute(query)}


def test_saves_new_rates_exactly(db_connection, frankfurter_response):
    rates = parse_rates(frankfurter_response("usd_rates"), "USD")

    result = save_rates(db_connection, "nbe", rates, FIRST_FETCH)

    assert (result.inserted_count, result.conflict_count) == (2, 0)
    assert saved_usd_rates(db_connection) == {
        date(2026, 1, 5): Decimal("150.1234"),
        date(2026, 1, 6): Decimal("150.5678"),
    }


def test_saving_the_same_rates_again_changes_nothing(
    db_connection, frankfurter_response
):
    rates = parse_rates(frankfurter_response("usd_rates"), "USD")
    save_rates(db_connection, "nbe", rates, FIRST_FETCH)

    result = save_rates(db_connection, "nbe", rates, SECOND_FETCH)

    assert (result.inserted_count, result.conflict_count) == (0, 0)
    assert len(saved_usd_rates(db_connection)) == 2
    # fetched_at stays the time the rate was first fetched.
    fetched = db_connection.scalars(
        select(RateObservation.fetched_at).where(RateObservation.base_currency == "USD")
    ).all()
    assert set(fetched) == {FIRST_FETCH}


def test_keeps_the_saved_rate_when_the_feed_changes_it(
    db_connection, frankfurter_response, caplog
):
    first = parse_rates(frankfurter_response("usd_rates"), "USD")
    save_rates(db_connection, "nbe", first, FIRST_FETCH)
    changed = parse_rates(frankfurter_response("usd_rates_changed"), "USD")
    new_day = FetchedRate("USD", date(2026, 1, 7), Decimal("151.0000"))

    result = save_rates(db_connection, "nbe", [*changed, new_day], SECOND_FETCH)

    assert (result.inserted_count, result.conflict_count) == (1, 1)
    saved = saved_usd_rates(db_connection)
    assert saved[date(2026, 1, 6)] == Decimal("150.5678")
    assert saved[date(2026, 1, 7)] == Decimal("151.0000")
    assert "Rate conflict" in caplog.text


def test_saves_nothing_if_one_rate_is_refused(db_connection):
    good = FetchedRate("USD", date(2026, 1, 5), Decimal("150.1234"))
    unknown_currency = FetchedRate("XXX", date(2026, 1, 5), Decimal("1.0"))

    # A savepoint stands in for the import's own transaction.
    with pytest.raises(IntegrityError):
        with db_connection.begin_nested():
            save_rates(db_connection, "nbe", [good, unknown_currency], FIRST_FETCH)

    assert saved_usd_rates(db_connection) == {}


def test_refuses_a_fetch_time_without_a_time_zone(db_connection):
    with pytest.raises(ValueError):
        save_rates(db_connection, "nbe", [], datetime(2026, 1, 7, 6, 0))
