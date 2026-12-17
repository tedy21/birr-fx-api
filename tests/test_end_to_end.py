"""From the feed to the API: the real importer saves rates, the routes read them.

Route tests usually save rates directly. Here the importer writes them through
its own committed transactions, so this checks that every Week 3 route agrees
with what an import really stores. The feed is the fake Frankfurter from
test_import_run (real JSON fixtures, no network). Requests send a real API key.
"""

from datetime import date, timedelta

import pytest

from app.importer import run_import
from app.main import app
from app.source_status import today_in_addis_ababa
from tests.test_import_run import TODAY, FakeFrankfurter

NBE_CREDIT_START = "Rates: National Bank of Ethiopia (NBE)"


@pytest.fixture
def api(db_engine, client_with_db):
    """db_engine is listed first, so it empties the rate tables before the
    test's own transaction starts, and again only after it has ended."""
    app.dependency_overrides[today_in_addis_ababa] = lambda: TODAY
    return client_with_db


def test_before_any_import(api):
    assert api.get("/api/v1/rates/latest").json()["data"] == []
    convert = api.get(
        "/api/v1/convert", params={"from": "USD", "to": "ETB", "amount": "1"}
    )
    assert convert.status_code == 404
    status = api.get("/api/v1/sources/nbe/status").json()["data"]
    assert (status["last_status"], status["is_stale"]) == (None, True)


def test_imported_rates_reach_every_route(api, db_engine):
    outcome = run_import(db_engine, FakeFrankfurter().fetch, "nbe", TODAY)
    assert (outcome.status, outcome.inserted_count) == ("success", 20)

    # Latest: USD's newest of its two days, with the credit.
    latest = api.get("/api/v1/rates/latest", params={"base": "USD"}).json()
    [usd] = latest["data"]
    assert (usd["rate"], usd["effective_date"]) == ("150.567800", "2026-01-06")
    assert (usd["rate_type"], usd["side"]) == ("REFERENCE", "MID")
    assert latest["meta"]["attribution"].startswith(NBE_CREDIT_START)
    all_latest = api.get("/api/v1/rates/latest").json()["data"]
    assert len(all_latest) == 19  # One for every foreign currency.

    # Convert: uses exactly that saved rate, in both directions.
    to_etb = api.get(
        "/api/v1/convert", params={"from": "USD", "to": "ETB", "amount": "100.00"}
    ).json()["data"]
    assert to_etb["result"] == "15056.78"  # 100 × 150.5678, exact.
    assert to_etb["observation_id"] == usd["observation_id"]
    from_etb = api.get(
        "/api/v1/convert", params={"from": "ETB", "to": "USD", "amount": "1000"}
    ).json()["data"]
    assert from_etb["result"] == "6.64"  # 1000 ÷ 150.5678 = 6.6415...
    to_jpy = api.get(
        "/api/v1/convert", params={"from": "ETB", "to": "JPY", "amount": "1000"}
    ).json()["data"]
    assert to_jpy["result"] == "95"  # 1000 ÷ 10.5 = 95.24, and JPY has no decimals.

    # History: both USD days, newest first, split over first and last pages.
    history = api.get("/api/v1/rates/historical", params={"base": "USD"}).json()
    assert [rate["effective_date"] for rate in history["data"]] == [
        "2026-01-06",
        "2026-01-05",
    ]
    assert history["data"][1]["rate"] == "150.123400"
    pages = [
        api.get(
            "/api/v1/rates/historical",
            params={"base": "USD", "limit": 1, "offset": offset},
        ).json()
        for offset in (0, 1)
    ]
    assert [page["meta"]["pagination"]["has_more"] for page in pages] == [True, False]
    assert [page["data"][0]["observation_id"] for page in pages] == [
        rate["observation_id"] for rate in history["data"]
    ]

    # Status: a fresh, successful source.
    status = api.get("/api/v1/sources/nbe/status").json()["data"]
    assert status["last_status"] == "success"
    assert status["latest_effective_date"] == "2026-01-06"
    assert status["is_stale"] is False


def test_a_failed_import_keeps_serving_the_old_rates_and_shows_it(api, db_engine):
    run_import(db_engine, FakeFrankfurter().fetch, "nbe", TODAY)
    later = TODAY + timedelta(days=5)
    outcome = run_import(db_engine, FakeFrankfurter(usd_status=500).fetch, "nbe", later)
    assert outcome.status == "failed"
    app.dependency_overrides[today_in_addis_ababa] = lambda: later

    # The saved rates are still served, each with its own date...
    convert = api.get(
        "/api/v1/convert", params={"from": "USD", "to": "ETB", "amount": "1"}
    ).json()["data"]
    assert (convert["result"], convert["effective_date"]) == ("150.57", "2026-01-06")

    # ...and the status shows the failure and that the data is now old.
    status = api.get("/api/v1/sources/nbe/status").json()["data"]
    assert status["last_status"] == "failed"
    assert status["last_success_at"] is not None
    assert status["latest_effective_date"] == date(2026, 1, 6).isoformat()
    assert status["is_stale"] is True  # 11 January is 5 days later.
