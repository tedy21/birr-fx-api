from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import delete, insert

from app.models import RateObservation

URL = "/api/v1/rates/latest"
FETCHED_AT = datetime(2026, 1, 7, 8, 0, tzinfo=UTC)


@pytest.fixture
def save_rates(db_connection):
    """Start with no rates, then save made-up ones. All undone after the test."""
    db_connection.execute(delete(RateObservation))

    def save(*rates: tuple[str, str, date]) -> None:
        db_connection.execute(
            insert(RateObservation),
            [
                {
                    "source_id": "nbe",
                    "base_currency": base,
                    "quote_currency": "ETB",
                    "rate_type": "REFERENCE",
                    "side": "MID",
                    "rate": Decimal(rate),
                    "effective_date": day,
                    "fetched_at": FETCHED_AT,
                }
                for base, rate, day in rates
            ],
        )

    return save


def bases_and_rates(response) -> list[tuple[str, str, str]]:
    return [
        (rate["base_currency"], rate["rate"], rate["effective_date"])
        for rate in response.json()["data"]
    ]


def test_returns_the_newest_rate_for_each_currency(client_with_db, save_rates):
    save_rates(
        ("USD", "160.5", date(2026, 1, 5)),
        ("USD", "161.4631", date(2026, 1, 6)),
        ("EUR", "180.25", date(2026, 1, 2)),  # Older, but EUR's newest.
    )

    response = client_with_db.get(URL)

    assert response.status_code == 200
    assert bases_and_rates(response) == [
        ("EUR", "180.250000", "2026-01-02"),
        ("USD", "161.463100", "2026-01-06"),
    ]


def test_each_rate_shows_where_and_when_it_came_from(client_with_db, save_rates):
    save_rates(("USD", "161.4631", date(2026, 1, 6)))

    rate = client_with_db.get(URL).json()["data"][0]

    assert isinstance(rate.pop("observation_id"), int)
    assert rate == {
        "source": "nbe",
        "base_currency": "USD",
        "quote_currency": "ETB",
        "rate_type": "REFERENCE",
        "side": "MID",
        "rate": "161.463100",  # A string, so no digits are lost.
        "effective_date": "2026-01-06",
        "fetched_at": "2026-01-07T08:00:00Z",
    }


def test_includes_the_source_credit(client_with_db, save_rates):
    save_rates(("USD", "161.4631", date(2026, 1, 6)))

    meta = client_with_db.get(URL).json()["meta"]

    assert meta["attribution"].startswith("Rates: National Bank of Ethiopia (NBE)")


@pytest.mark.parametrize(
    "params",
    [
        {"base": "USD"},
        {"base": "USD", "quote": "ETB", "source": "nbe"},
        {"rate_type": "REFERENCE", "side": "MID"},
    ],
)
def test_filters_choose_the_matching_rates(client_with_db, save_rates, params):
    save_rates(("USD", "161.4631", date(2026, 1, 6)))
    if "base" in params:
        save_rates(("EUR", "180.25", date(2026, 1, 6)))

    response = client_with_db.get(URL, params=params)

    assert bases_and_rates(response) == [("USD", "161.463100", "2026-01-06")]


def test_no_matching_rates_returns_an_empty_list(client_with_db, save_rates):
    save_rates(("USD", "161.4631", date(2026, 1, 6)))

    response = client_with_db.get(URL, params={"side": "BUYING"})

    assert response.status_code == 200
    assert response.json()["data"] == []
    assert "attribution" in response.json()["meta"]


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"base": "usd"}, "query.base"),  # Codes are uppercase.
        ({"base": "XYZ"}, "query.base"),  # Right form, not supported.
        ({"base": "ETB"}, "query.base"),  # ETB is always the quote.
        ({"quote": "USD"}, "query.quote"),
        ({"source": "NBE"}, "query.source"),  # Source IDs are lowercase.
        ({"source": "some_bank"}, "query.source"),
        ({"rate_type": "SPOT"}, "query.rate_type"),
        ({"side": "mid"}, "query.side"),
    ],
)
def test_invalid_or_unsupported_values_return_422(client_with_db, params, field):
    response = client_with_db.get(URL, params=params)

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert [item["field"] for item in error["details"]["fields"]] == [field]
    for value in params.values():
        assert f'"{value}"' not in response.text  # Never echo what was sent.
