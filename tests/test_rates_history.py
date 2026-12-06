from datetime import date, timedelta

import pytest

URL = "/api/v1/rates/historical"
DAY_1 = date(2026, 1, 1)


def days(count: int, base: str = "USD") -> list[tuple[str, str, date]]:
    """One made-up rate a day, starting on DAY_1. The rate shows its day: 100.N."""
    return [(base, f"100.{n}", DAY_1 + timedelta(days=n)) for n in range(count)]


def dates_of(response) -> list[str]:
    return [rate["effective_date"] for rate in response.json()["data"]]


def test_returns_rates_newest_first(client_with_db, save_rates):
    save_rates(*days(3))

    response = client_with_db.get(URL, params={"base": "USD"})

    assert response.status_code == 200
    assert dates_of(response) == ["2026-01-03", "2026-01-02", "2026-01-01"]
    assert response.json()["meta"]["attribution"].startswith("Rates: National Bank")


def test_breaks_a_date_tie_by_highest_id(client_with_db, save_rates):
    [reference_id] = save_rates(("USD", "160", DAY_1))
    [cash_id] = save_rates(("USD", "159", DAY_1), rate_type="CASH", side="BUYING")

    data = client_with_db.get(URL, params={"base": "USD"}).json()["data"]

    assert [rate["observation_id"] for rate in data] == [cash_id, reference_id]


def test_filters_by_currency_and_rate_type(client_with_db, save_rates):
    save_rates(*days(2), *days(2, base="EUR"))
    save_rates(("USD", "159", DAY_1), rate_type="CASH", side="BUYING")

    response = client_with_db.get(URL, params={"base": "USD", "rate_type": "REFERENCE"})

    assert {rate["base_currency"] for rate in response.json()["data"]} == {"USD"}
    assert {rate["rate_type"] for rate in response.json()["data"]} == {"REFERENCE"}
    assert response.json()["meta"]["pagination"]["total"] == 2


def test_includes_both_dates_in_the_range(client_with_db, save_rates):
    save_rates(*days(5))

    response = client_with_db.get(
        URL,
        params={"base": "USD", "start_date": "2026-01-02", "end_date": "2026-01-04"},
    )

    assert dates_of(response) == ["2026-01-04", "2026-01-03", "2026-01-02"]


def test_no_matching_rates_returns_an_empty_page(client_with_db, save_rates):
    save_rates(*days(2))

    response = client_with_db.get(URL, params={"base": "EUR"})

    assert response.status_code == 200
    assert response.json()["data"] == []
    assert response.json()["meta"]["pagination"] == {
        "total": 0,
        "limit": 50,
        "offset": 0,
        "has_more": False,
    }


# Pages


def test_returns_50_rates_by_default(client_with_db, save_rates):
    save_rates(*days(60))

    response = client_with_db.get(URL, params={"base": "USD"})

    assert len(response.json()["data"]) == 50
    assert response.json()["meta"]["pagination"] == {
        "total": 60,
        "limit": 50,
        "offset": 0,
        "has_more": True,
    }


@pytest.mark.parametrize(
    ("offset", "expected_dates", "has_more"),
    [
        (0, ["2026-01-05", "2026-01-04"], True),  # First page.
        (2, ["2026-01-03", "2026-01-02"], True),  # Middle page.
        (4, ["2026-01-01"], False),  # Last page, not full.
        (6, [], False),  # Past the end.
    ],
)
def test_pages_follow_on_without_gaps(
    client_with_db, save_rates, offset, expected_dates, has_more
):
    save_rates(*days(5))

    response = client_with_db.get(
        URL, params={"base": "USD", "limit": 2, "offset": offset}
    )

    assert dates_of(response) == expected_dates
    pagination = response.json()["meta"]["pagination"]
    assert (pagination["total"], pagination["has_more"]) == (5, has_more)


# Bad input


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({}, "query.base"),  # base is required here.
        ({"base": "ETB"}, "query.base"),
        ({"base": "XYZ"}, "query.base"),
        ({"base": "USD", "limit": 0}, "query.limit"),
        ({"base": "USD", "limit": 201}, "query.limit"),
        ({"base": "USD", "offset": -1}, "query.offset"),
        ({"base": "USD", "start_date": "2026-13-01"}, "query.start_date"),
        (
            {"base": "USD", "start_date": "2026-01-05", "end_date": "2026-01-04"},
            "query.start_date",
        ),
    ],
)
def test_invalid_requests_return_422(client_with_db, save_rates, params, field):
    response = client_with_db.get(URL, params=params)

    assert response.status_code == 422
    error = response.json()["error"]
    assert [item["field"] for item in error["details"]["fields"]] == [field]


def test_accepts_the_largest_page(client_with_db, save_rates):
    response = client_with_db.get(URL, params={"base": "USD", "limit": 200})

    assert response.status_code == 200
