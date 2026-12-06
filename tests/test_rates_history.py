from datetime import date, timedelta

import pytest
from sqlalchemy import text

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


@pytest.fixture(params=["index", "sort"])
def query_plan(request, db_connection):
    """Run a test twice: once as usual, once with PostgreSQL made to sort.

    Read backwards, the pair/date index already returns rates newest id
    first, so a missing tie-break would go unnoticed. Without index scans,
    PostgreSQL must sort, and only ORDER BY decides the order of equal dates.
    SET LOCAL lasts only until the test's transaction is rolled back.
    """
    if request.param == "sort":
        db_connection.execute(text("SET LOCAL enable_indexscan = off"))
        db_connection.execute(text("SET LOCAL enable_bitmapscan = off"))
        db_connection.execute(text("SET LOCAL enable_indexonlyscan = off"))
    return request.param


def test_breaks_a_date_tie_by_highest_id(client_with_db, save_rates, query_plan):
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


def test_pages_with_shared_dates_still_cover_every_rate_once(
    client_with_db, save_rates, query_plan
):
    # 3 days with 2 rates each, so every page boundary falls between rates
    # that share a date. Only the id tie-break keeps their order fixed.
    save_rates(*days(3))
    save_rates(*days(3), rate_type="CASH", side="BUYING")
    everything = client_with_db.get(URL, params={"base": "USD"}).json()["data"]

    paged = []
    for offset in (0, 2, 4):
        response = client_with_db.get(
            URL, params={"base": "USD", "limit": 2, "offset": offset}
        )
        paged += response.json()["data"]

    ids = [rate["observation_id"] for rate in paged]
    assert ids == [rate["observation_id"] for rate in everything]
    assert len(set(ids)) == 6  # No rate twice, none missing.


def test_a_full_last_page_says_there_is_no_more(client_with_db, save_rates):
    save_rates(*days(4))

    response = client_with_db.get(URL, params={"base": "USD", "limit": 2, "offset": 2})

    assert len(response.json()["data"]) == 2
    assert response.json()["meta"]["pagination"]["has_more"] is False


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
        ({"base": "USD", "limit": "ten"}, "query.limit"),
        ({"base": "USD", "quote": "USD"}, "query.quote"),
        ({"base": "USD", "source": "NBE"}, "query.source"),
        ({"base": "USD", "source": "some_bank"}, "query.source"),
        ({"base": "USD", "rate_type": "SPOT"}, "query.rate_type"),
        ({"base": "USD", "side": "mid"}, "query.side"),
        ({"base": "USD", "start_date": "2026-13-01"}, "query.start_date"),
        ({"base": "USD", "end_date": "yesterday"}, "query.end_date"),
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


def test_a_refused_value_is_never_repeated(client_with_db, save_rates):
    response = client_with_db.get(
        URL, params={"base": "USD", "end_date": "not-a-date-777"}
    )

    assert response.status_code == 422
    assert "not-a-date-777" not in response.text


def test_accepts_the_largest_page(client_with_db, save_rates):
    response = client_with_db.get(URL, params={"base": "USD", "limit": 200})

    assert response.status_code == 200
