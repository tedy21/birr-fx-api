from datetime import date

import pytest

URL = "/api/v1/convert"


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
    save_rates(("USD", "161.4631", date(2026, 1, 6)))

    data = convert(client_with_db, from_="ETB", to="USD", amount="100").json()["data"]

    # 100 ÷ 161.4631 = 0.6193... The rate is still the USD/ETB rate.
    assert (data["result"], data["base_currency"]) == ("0.62", "USD")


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
    save_rates(("USD", "161.4631", date(2026, 1, 6)))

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
