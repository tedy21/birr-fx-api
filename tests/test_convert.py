from datetime import UTC, date, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert

from app.main import app
from app.models import RateObservation, Source

URL = "/api/v1/convert"

# Every rate in this file is made up. 123.4567 is not a real NBE rate.


def convert(client, **params):
    return client.get(URL, params={"from": params.pop("from_"), **params})


def test_converts_a_foreign_currency_to_etb(client_with_db, save_rates):
    [observation_id] = save_rates(("USD", "160", date(2026, 1, 6)))

    response = convert(client_with_db, from_="USD", to="ETB", amount="100.00")

    assert response.status_code == 200
    assert response.json()["data"] == {
        "from": "USD",
        "to": "ETB",
        "amount": "100.00",
        "result": "16000.00",
        "observation_id": observation_id,
        "source": "nbe",
        "base_currency": "USD",
        "quote_currency": "ETB",
        "rate_type": "REFERENCE",
        "side": "MID",
        "rate": "160.000000",
        "effective_date": "2026-01-06",
        "fetched_at": "2026-01-07T08:00:00Z",
    }
    assert response.json()["meta"]["attribution"].startswith("Rates: National Bank")


def test_converts_etb_to_a_foreign_currency(client_with_db, save_rates):
    save_rates(("USD", "123.4567", date(2026, 1, 6)))

    data = convert(client_with_db, from_="ETB", to="USD", amount="100").json()["data"]

    # 100 ÷ 123.4567 = 0.8100... The rate is still the USD/ETB rate.
    assert (data["result"], data["base_currency"]) == ("0.81", "USD")


def test_uses_the_newest_reference_rate_only(client_with_db, save_rates):
    save_rates(("USD", "150", date(2026, 1, 5)), ("USD", "160", date(2026, 1, 6)))
    # Newer, but a bank's selling rate, which /convert must never use.
    save_rates(("USD", "170", date(2026, 1, 7)), rate_type="CASH", side="SELLING")

    data = convert(client_with_db, from_="USD", to="ETB", amount="1").json()["data"]

    assert (data["rate"], data["effective_date"]) == ("160.000000", "2026-01-06")


def test_rounds_to_the_target_currencys_decimal_places(client_with_db, save_rates):
    save_rates(("JPY", "1.023456", date(2026, 1, 6)))

    data = convert(client_with_db, from_="ETB", to="JPY", amount="1000").json()["data"]

    assert data["result"] == "977"  # JPY has no decimal places.


def test_a_very_small_amount_can_round_to_zero(client_with_db, save_rates):
    save_rates(("USD", "123.4567", date(2026, 1, 6)))

    data = convert(client_with_db, from_="ETB", to="USD", amount="0.01").json()["data"]

    assert data["result"] == "0.00"


def test_writes_amounts_without_scientific_notation(client_with_db, save_rates):
    save_rates(("USD", "160", date(2026, 1, 6)))

    data = convert(client_with_db, from_="USD", to="ETB", amount="1e2").json()["data"]

    assert (data["amount"], data["result"]) == ("100", "16000.00")


def test_returns_404_when_there_is_no_rate(client_with_db, save_rates):
    save_rates(("USD", "160", date(2026, 1, 6)))

    response = convert(client_with_db, from_="EUR", to="ETB", amount="1")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "RATE_NOT_AVAILABLE"


def test_returns_404_from_etb_when_there_is_no_rate(client_with_db, save_rates):
    save_rates(("USD", "160", date(2026, 1, 6)))

    response = convert(client_with_db, from_="ETB", to="EUR", amount="1")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "RATE_NOT_AVAILABLE"


def test_returns_404_when_only_bank_rates_exist(client_with_db, save_rates):
    # A bank's buying rate is not a reference rate, so it must not be used.
    save_rates(("USD", "159", date(2026, 1, 6)), rate_type="CASH", side="BUYING")

    response = convert(client_with_db, from_="USD", to="ETB", amount="1")

    assert response.status_code == 404


def test_an_old_rate_is_still_used_and_shows_its_date(client_with_db, save_rates):
    # /convert does not refuse old rates. It shows their date, and
    # /sources/nbe/status says whether the source is stale.
    save_rates(("USD", "150", date(2025, 6, 1)))

    data = convert(client_with_db, from_="USD", to="ETB", amount="1").json()["data"]

    assert (data["result"], data["effective_date"]) == ("150.00", "2025-06-01")


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"from": "ETB", "to": "ETB", "amount": "1"}, "query.to"),
        ({"from": "USD", "to": "EUR", "amount": "1"}, "query.to"),
        ({"from": "XYZ", "to": "ETB", "amount": "1"}, "query.from"),
        ({"from": "ETB", "to": "XYZ", "amount": "1"}, "query.to"),
        ({"from": "usd", "to": "ETB", "amount": "1"}, "query.from"),
        ({"to": "ETB", "amount": "1"}, "query.from"),
        ({"from": "USD", "to": "ETB"}, "query.amount"),
        ({"from": "USD", "to": "ETB", "amount": "ten"}, "query.amount"),
        ({"from": "USD", "to": "ETB", "amount": "0"}, "query.amount"),
        ({"from": "USD", "to": "ETB", "amount": "-5"}, "query.amount"),
        ({"from": "USD", "to": "ETB", "amount": "1000000000.01"}, "query.amount"),
        ({"from": "USD", "to": "ETB", "amount": "1.001"}, "query.amount"),
        ({"from": "JPY", "to": "ETB", "amount": "1.5"}, "query.amount"),
        ({"from": "USD", "to": "ETB", "amount": "NaN"}, "query.amount"),
    ],
)
def test_invalid_requests_return_422(client_with_db, save_rates, params, field):
    save_rates(("USD", "160", date(2026, 1, 6)), ("JPY", "1.023456", date(2026, 1, 6)))

    response = client_with_db.get(URL, params=params)

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert [item["field"] for item in error["details"]["fields"]] == [field]


@pytest.mark.parametrize("amount", ["12345.6789", "not-a-number-777"])
def test_a_refused_amount_is_never_repeated(client_with_db, save_rates, amount):
    save_rates(("USD", "160", date(2026, 1, 6)))

    response = convert(client_with_db, from_="USD", to="ETB", amount=amount)

    assert response.status_code == 422
    assert amount not in response.text


def test_uses_the_standard_envelope_with_the_nbe_credit(client_with_db, save_rates):
    save_rates(("USD", "160", date(2026, 1, 6)))

    response = convert(client_with_db, from_="USD", to="ETB", amount="1")

    body = response.json()
    assert set(body) == {"data", "meta"}
    assert set(body["meta"]) == {"timestamp", "attribution"}
    assert datetime.fromisoformat(body["meta"]["timestamp"]).utcoffset().seconds == 0
    assert response.headers["X-Request-ID"].startswith("req_")


def test_a_missing_rate_uses_the_error_format(client_with_db, save_rates):
    response = convert(client_with_db, from_="USD", to="ETB", amount="1")

    assert response.status_code == 404
    error = response.json()["error"]
    assert set(error) == {"code", "message", "details", "request_id"}
    assert error["request_id"] == response.headers["X-Request-ID"]


def test_ignores_reference_rates_from_other_sources(
    client_with_db, save_rates, db_connection
):
    save_rates(("USD", "160", date(2026, 1, 6)))
    # A newer reference rate from another made-up source. Only NBE is used.
    db_connection.execute(
        insert(Source).values(
            id="test_bank",
            name="Test Bank",
            url="https://bank.example/rates",
            attribution="Rates: Test Bank. Made up for automated tests only.",
        )
    )
    db_connection.execute(
        insert(RateObservation).values(
            source_id="test_bank",
            base_currency="USD",
            quote_currency="ETB",
            rate_type="REFERENCE",
            side="MID",
            rate="999",
            effective_date=date(2026, 1, 7),
            fetched_at=datetime(2026, 1, 7, 9, 0, tzinfo=UTC),
        )
    )

    response = convert(client_with_db, from_="USD", to="ETB", amount="1")

    assert response.json()["data"]["source"] == "nbe"
    assert response.json()["data"]["rate"] == "160.000000"
    assert "Test Bank" not in response.json()["meta"]["attribution"]


def test_accepts_the_largest_amount(client_with_db, save_rates):
    save_rates(("USD", "123.4567", date(2026, 1, 6)))

    data = convert(
        client_with_db, from_="USD", to="ETB", amount="1000000000.00"
    ).json()["data"]

    # 1,000,000,000 × 123.4567, exact to the cent.
    assert (data["amount"], data["result"]) == ("1000000000.00", "123456700000.00")


def test_only_get_is_allowed(client_with_db, save_rates):
    response = client_with_db.post(
        URL, json={"from": "USD", "to": "ETB", "amount": "1"}
    )

    assert response.status_code == 405
    assert response.json()["error"]["code"] == "METHOD_NOT_ALLOWED"
    assert response.headers["Allow"] == "GET"


@pytest.mark.parametrize("key", [None, "birr_not-a-real-key"], ids=["missing", "wrong"])
def test_requires_a_valid_api_key(client_with_db, save_rates, rate_limit_calls, key):
    save_rates(("USD", "160", date(2026, 1, 6)))
    headers = {} if key is None else {"X-API-Key": key}

    # A new client, so the default valid key is not sent.
    response = TestClient(app).get(
        URL, params={"from": "USD", "to": "ETB", "amount": "1"}, headers=headers
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_API_KEY"
    assert "160.000000" not in response.text
    assert rate_limit_calls == []


def test_a_valid_request_is_counted_by_the_rate_limit(
    client_with_db, save_rates, rate_limit_calls
):
    save_rates(("USD", "160", date(2026, 1, 6)))

    convert(client_with_db, from_="USD", to="ETB", amount="1")

    assert len(rate_limit_calls) == 1
