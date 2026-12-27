from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from app.main import app

URL = "/api/v1/rates/historical"
DAY_1 = date(2026, 1, 1)
LARGEST_OFFSET = 2**63 - 1  # PostgreSQL's OFFSET is a BIGINT.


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


@pytest.mark.parametrize(
    ("limit", "offset"),
    [
        (1, 0),
        (2, 0),
        (2, 3),  # Not a multiple of the limit.
        (3, 4),  # Reaches past the end.
        (200, 0),
        (200, 1),
        (2, 5),  # Exactly at the end.
        (1, LARGEST_OFFSET),
        (200, LARGEST_OFFSET),  # Together, more than a BIGINT can hold.
    ],
)
def test_valid_limits_and_offsets_return_exactly_that_part(
    client_with_db, save_rates, query_plan, limit, offset
):
    newest_first = save_rates(*days(5))[::-1]

    response = client_with_db.get(
        URL, params={"base": "USD", "limit": limit, "offset": offset}
    )

    assert response.status_code == 200
    ids = [rate["observation_id"] for rate in response.json()["data"]]
    assert ids == newest_first[offset : offset + limit]
    assert response.json()["meta"]["pagination"] == {
        "total": 5,
        "limit": limit,
        "offset": offset,  # As sent, never lowered to a maximum.
        "has_more": offset + limit < 5,
    }


# Bad input


@pytest.mark.parametrize(
    "offset",
    ["-1", str(-(2**63) - 1), str(LARGEST_OFFSET + 1), "9" * 30, "9" * 5000],
    ids=["negative", "below-bigint", "one-too-large", "30-digits", "5000-digits"],
)
def test_an_offset_out_of_range_returns_422_without_reading_rates(
    client_with_db, save_rates, api_key, db_connection, offset
):
    save_rates(*days(3))
    # Without this, a database error would be raised here instead of sent as a 500.
    client = TestClient(
        app, headers={"X-API-Key": api_key}, raise_server_exceptions=False
    )
    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(db_connection, "before_cursor_execute", record)
    try:
        response = client.get(URL, params={"base": "USD", "offset": offset})
    finally:
        event.remove(db_connection, "before_cursor_execute", record)

    assert response.status_code == 422
    error = response.json()["error"]
    assert set(error) == {"code", "message", "details", "request_id"}
    assert error["code"] == "VALIDATION_ERROR"
    assert [item["field"] for item in error["details"]["fields"]] == ["query.offset"]
    if len(offset) > 2:  # "-1" is too short to search for.
        assert offset not in response.text
    # Only the API key was looked up. Nothing was read for the history itself.
    [key_check] = statements
    assert "FROM api_keys" in key_check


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


# Response format, filters and access


def test_uses_the_standard_envelope_with_pagination(client_with_db, save_rates):
    save_rates(*days(1))

    response = client_with_db.get(URL, params={"base": "USD"})

    body = response.json()
    assert set(body) == {"data", "meta"}
    assert set(body["meta"]) == {"timestamp", "attribution", "pagination"}
    assert datetime.fromisoformat(body["meta"]["timestamp"]).utcoffset().seconds == 0
    assert set(body["data"][0]) == {
        "observation_id",
        "source",
        "base_currency",
        "quote_currency",
        "rate_type",
        "side",
        "rate",
        "effective_date",
        "fetched_at",
    }
    assert body["data"][0]["rate"] == "100.000000"  # A string, never a float.
    assert response.headers["X-Request-ID"].startswith("req_")


def test_one_day_is_a_range_with_the_same_start_and_end(client_with_db, save_rates):
    save_rates(*days(3))

    response = client_with_db.get(
        URL,
        params={"base": "USD", "start_date": "2026-01-02", "end_date": "2026-01-02"},
    )

    assert dates_of(response) == ["2026-01-02"]


def test_a_range_with_no_rates_returns_an_empty_page(client_with_db, save_rates):
    save_rates(*days(3))

    response = client_with_db.get(
        URL,
        params={"base": "USD", "start_date": "2025-01-01", "end_date": "2025-12-31"},
    )

    assert response.status_code == 200
    assert response.json()["data"] == []
    assert response.json()["meta"]["pagination"]["total"] == 0


def test_a_source_filter_keeps_only_that_source(client_with_db, save_rates):
    save_rates(*days(2))

    response = client_with_db.get(URL, params={"base": "USD", "source": "nbe"})

    assert {rate["source"] for rate in response.json()["data"]} == {"nbe"}
    assert response.json()["meta"]["pagination"]["total"] == 2


@pytest.mark.parametrize("key", [None, "birr_not-a-real-key"], ids=["missing", "wrong"])
def test_requires_a_valid_api_key(client_with_db, save_rates, rate_limit_calls, key):
    save_rates(*days(1))
    headers = {} if key is None else {"X-API-Key": key}

    # A new client, so the default valid key is not sent.
    response = TestClient(app).get(URL, params={"base": "USD"}, headers=headers)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_API_KEY"
    assert "100.000000" not in response.text
    assert rate_limit_calls == []


# The index


def test_the_page_query_uses_the_pair_date_index(
    client_with_db, save_rates, db_connection
):
    # Realistic data: 19 foreign currencies with 2 years of daily rates each.
    # On a tiny table PostgreSQL rightly reads every row, which proves nothing.
    currencies = [
        "AED", "AUD", "CAD", "CHF", "CNY", "DJF", "DKK", "EUR", "GBP", "INR",
        "JPY", "KES", "KWD", "NOK", "SAR", "SEK", "USD", "XDR", "ZAR",
    ]  # fmt: skip
    for code in currencies:
        save_rates(*days(730, base=code))
    db_connection.execute(text("ANALYZE rate_observations"))

    # Record the SQL the route really runs, so the test cannot drift from it.
    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append((statement, parameters))

    event.listen(db_connection, "before_cursor_execute", record)
    try:
        client_with_db.get(URL, params={"base": "USD", "limit": 50})
    finally:
        event.remove(db_connection, "before_cursor_execute", record)

    [(page_sql, parameters)] = [
        (sql, params) for sql, params in statements if "LIMIT" in sql
    ]
    plan = "\n".join(
        db_connection.exec_driver_sql(f"EXPLAIN {page_sql}", parameters).scalars()
    )

    assert "ix_rate_observations_pair_date" in plan
    assert "Seq Scan" not in plan
