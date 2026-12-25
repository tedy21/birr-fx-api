from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert

from app.main import app
from app.models import RateObservation, Source

URL = "/api/v1/rates/latest"

# Every rate in this file is made up. 123.4567 is not a real NBE rate.


def bases_and_rates(response) -> list[tuple[str, str, str]]:
    return [
        (rate["base_currency"], rate["rate"], rate["effective_date"])
        for rate in response.json()["data"]
    ]


def test_returns_the_newest_rate_for_each_currency(client_with_db, save_rates):
    save_rates(
        ("USD", "160.5", date(2026, 1, 5)),
        ("USD", "123.4567", date(2026, 1, 6)),
        ("EUR", "180.25", date(2026, 1, 2)),  # Older, but EUR's newest.
    )

    response = client_with_db.get(URL)

    assert response.status_code == 200
    assert bases_and_rates(response) == [
        ("EUR", "180.250000", "2026-01-02"),
        ("USD", "123.456700", "2026-01-06"),
    ]


def test_each_rate_shows_where_and_when_it_came_from(client_with_db, save_rates):
    save_rates(("USD", "123.4567", date(2026, 1, 6)))

    rate = client_with_db.get(URL).json()["data"][0]

    assert isinstance(rate.pop("observation_id"), int)
    assert rate == {
        "source": "nbe",
        "base_currency": "USD",
        "quote_currency": "ETB",
        "rate_type": "REFERENCE",
        "side": "MID",
        "rate": "123.456700",  # A string, so no digits are lost.
        "effective_date": "2026-01-06",
        "fetched_at": "2026-01-07T08:00:00Z",
    }


def test_includes_the_source_credit(client_with_db, save_rates):
    save_rates(("USD", "123.4567", date(2026, 1, 6)))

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
    save_rates(("USD", "123.4567", date(2026, 1, 6)))
    if "base" in params:
        save_rates(("EUR", "180.25", date(2026, 1, 6)))

    response = client_with_db.get(URL, params=params)

    assert bases_and_rates(response) == [("USD", "123.456700", "2026-01-06")]


def test_no_matching_rates_returns_an_empty_list(client_with_db, save_rates):
    save_rates(("USD", "123.4567", date(2026, 1, 6)))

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


TEST_BANK_CREDIT = "Rates: Test Bank. Made up for automated tests only."


@pytest.fixture
def second_source(db_connection, save_rates):
    """A made-up bank with cash rates. Undone with the test transaction.

    save_rates is requested first so it can clear old rates before this runs.
    """
    db_connection.execute(
        insert(Source).values(
            id="test_bank",
            name="Test Bank",
            url="https://bank.example/rates",
            attribution=TEST_BANK_CREDIT,
        )
    )

    def save(rate: str, day: date, side: str = "BUYING") -> None:
        db_connection.execute(
            insert(RateObservation).values(
                source_id="test_bank",
                base_currency="USD",
                quote_currency="ETB",
                rate_type="CASH",
                side=side,
                rate=Decimal(rate),
                effective_date=day,
                fetched_at=datetime(2026, 1, 7, 9, 0, tzinfo=UTC),
            )
        )

    return save


def groups(response) -> list[tuple[str, str, str, str, str, str]]:
    return [
        (
            rate["source"],
            rate["base_currency"],
            rate["rate_type"],
            rate["side"],
            rate["rate"],
            rate["effective_date"],
        )
        for rate in response.json()["data"]
    ]


def test_uses_the_standard_envelope_with_the_credit(client_with_db, save_rates):
    save_rates(("USD", "123.4567", date(2026, 1, 6)))

    response = client_with_db.get(URL)

    body = response.json()
    assert set(body) == {"data", "meta"}
    assert set(body["meta"]) == {"timestamp", "attribution"}
    assert datetime.fromisoformat(body["meta"]["timestamp"]).utcoffset().seconds == 0
    assert response.headers["X-Request-ID"].startswith("req_")


def test_keeps_the_newest_rate_for_each_source_type_and_side(
    client_with_db, save_rates, second_source
):
    save_rates(
        ("USD", "160.5", date(2026, 1, 5)),
        ("USD", "123.4567", date(2026, 1, 6)),
    )
    second_source("162.00", date(2026, 1, 5))
    second_source("163.00", date(2026, 1, 6))  # Newest test_bank buying rate.
    second_source("165.50", date(2026, 1, 4), side="SELLING")  # Its only one.

    response = client_with_db.get(URL)

    assert response.status_code == 200
    assert groups(response) == [
        ("nbe", "USD", "REFERENCE", "MID", "123.456700", "2026-01-06"),
        ("test_bank", "USD", "CASH", "BUYING", "163.000000", "2026-01-06"),
        ("test_bank", "USD", "CASH", "SELLING", "165.500000", "2026-01-04"),
    ]


def test_without_a_source_filter_every_source_is_credited(
    client_with_db, save_rates, second_source, db_connection
):
    save_rates(("USD", "123.4567", date(2026, 1, 6)))
    second_source("163.00", date(2026, 1, 6))

    meta = client_with_db.get(URL).json()["meta"]

    assert meta["attribution"].startswith("Rates: National Bank of Ethiopia (NBE)")
    assert meta["attribution"].endswith(TEST_BANK_CREDIT)


def test_a_source_filter_returns_and_credits_only_that_source(
    client_with_db, save_rates, second_source
):
    save_rates(("USD", "123.4567", date(2026, 1, 6)))
    second_source("163.00", date(2026, 1, 6))

    response = client_with_db.get(URL, params={"source": "test_bank"})

    assert [rate["source"] for rate in response.json()["data"]] == ["test_bank"]
    assert response.json()["meta"]["attribution"] == TEST_BANK_CREDIT


def test_a_new_rate_replaces_the_old_one_as_latest(client_with_db, save_rates):
    save_rates(("USD", "160.5", date(2026, 1, 5)))
    first = client_with_db.get(URL)
    save_rates(("USD", "123.4567", date(2026, 1, 6)))
    second = client_with_db.get(URL)

    assert bases_and_rates(first) == [("USD", "160.500000", "2026-01-05")]
    assert bases_and_rates(second) == [("USD", "123.456700", "2026-01-06")]


def test_an_empty_database_returns_an_empty_list(client_with_db, save_rates):
    response = client_with_db.get(URL)

    assert response.status_code == 200
    assert response.json()["data"] == []


@pytest.mark.parametrize("key", [None, "birr_not-a-real-key"], ids=["missing", "wrong"])
def test_requires_a_valid_api_key(client_with_db, save_rates, rate_limit_calls, key):
    save_rates(("USD", "123.4567", date(2026, 1, 6)))
    headers = {} if key is None else {"X-API-Key": key}

    # A new client, so the default valid key is not sent.
    response = TestClient(app).get(URL, headers=headers)

    assert response.status_code == 401
    error = response.json()["error"]
    assert error["code"] == "INVALID_API_KEY"
    assert error["request_id"] == response.headers["X-Request-ID"]
    assert "123.456700" not in response.text
    assert rate_limit_calls == []


def test_a_valid_request_is_counted_by_the_rate_limit(
    client_with_db, save_rates, rate_limit_calls
):
    client_with_db.get(URL)

    assert len(rate_limit_calls) == 1
