import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx2
import pytest
from sqlalchemy import select

from app.frankfurter import fetch_rates
from app.importer import FIRST_DATE, import_start_date, run_import
from app.models import ImportRun, RateObservation

FIXTURES = Path(__file__).parent / "fixtures" / "frankfurter"
URL = "https://feed.example/rates"
# usd_rates.json has rates for 5 and 6 January. Imports run the next day.
TODAY = date(2026, 1, 7)
FOREIGN_CURRENCIES = 19


# Choosing the dates


@pytest.mark.parametrize(
    ("latest_saved", "expected_start"),
    [
        (None, FIRST_DATE),  # Nothing saved yet: import everything.
        (date(2026, 1, 19), date(2026, 1, 7)),  # Up to date: check 14 days again.
        (date(2025, 12, 1), date(2025, 12, 2)),  # Imports stopped: fill the gap.
    ],
)
def test_chooses_the_first_day_to_request(latest_saved, expected_start):
    assert import_start_date(latest_saved, date(2026, 1, 20)) == expected_start


def test_never_starts_before_the_feed_does():
    assert import_start_date(date(2024, 10, 2), date(2024, 10, 5)) == FIRST_DATE


# Running imports. Replies go through the real fetch_rates, with no network.


class FakeFrankfurter:
    """Answers each request like Frankfurter. USD's reply can be changed."""

    def __init__(self, usd_fixture="usd_rates", usd_status=200, usd_error=None):
        self.usd_fixture = usd_fixture
        self.usd_status = usd_status
        self.usd_error = usd_error
        self.requests = []
        self.client = httpx2.Client(transport=httpx2.MockTransport(self.handle))

    def handle(self, request):
        params = request.url.params
        self.requests.append(params)
        if params["base"] != "USD":
            row = {"date": "2026-01-06", "base": params["base"], "quote": "ETB"}
            return httpx2.Response(200, json=[{**row, "rate": 10.5}])
        if self.usd_error:
            raise self.usd_error
        if self.usd_status != 200:
            return httpx2.Response(self.usd_status)
        text = (FIXTURES / f"{self.usd_fixture}.json").read_text()
        return httpx2.Response(200, text=text)

    def fetch(self, base_currency, start, end):
        # Don't really wait after a 429.
        return fetch_rates(
            self.client, URL, base_currency, start, end, sleep=lambda seconds: None
        )

    def start_dates(self):
        return {date.fromisoformat(params["from"]) for params in self.requests}


def runs(engine):
    with engine.connect() as connection:
        return connection.execute(select(ImportRun).order_by(ImportRun.id)).all()


def saved_rates(engine):
    with engine.connect() as connection:
        query = select(
            RateObservation.base_currency,
            RateObservation.effective_date,
            RateObservation.rate,
        )
        return {(base, day): rate for base, day, rate in connection.execute(query)}


def test_records_a_successful_import(db_engine):
    feed = FakeFrankfurter()

    outcome = run_import(db_engine, feed.fetch, "nbe", TODAY)

    # Two USD rates, and one for each of the other 18 currencies.
    assert (outcome.status, outcome.inserted_count) == ("success", 20)
    assert feed.start_dates() == {FIRST_DATE}
    assert saved_rates(db_engine)[("USD", date(2026, 1, 6))] == Decimal("150.5678")
    [run] = runs(db_engine)
    assert (run.status, run.inserted_count, run.conflict_count) == ("success", 20, 0)
    assert run.finished_at is not None
    assert run.error_code is None


def test_importing_twice_adds_nothing(db_engine):
    run_import(db_engine, FakeFrankfurter().fetch, "nbe", TODAY)
    feed = FakeFrankfurter()

    outcome = run_import(db_engine, feed.fetch, "nbe", TODAY)

    assert (outcome.status, outcome.inserted_count) == ("success", 0)
    assert len(saved_rates(db_engine)) == 20
    assert len(runs(db_engine)) == 2
    # The second import checks only the last 14 days.
    assert feed.start_dates() == {date(2025, 12, 25)}


def test_keeps_the_saved_rate_when_the_feed_changes_it(db_engine, caplog):
    run_import(db_engine, FakeFrankfurter().fetch, "nbe", TODAY)
    changed = FakeFrankfurter(usd_fixture="usd_rates_changed")

    outcome = run_import(db_engine, changed.fetch, "nbe", TODAY)

    assert (outcome.status, outcome.conflict_count) == ("success_with_conflicts", 1)
    assert saved_rates(db_engine)[("USD", date(2026, 1, 6))] == Decimal("150.5678")
    assert "Rate conflict" in caplog.text
    last_run = runs(db_engine)[-1]
    assert (last_run.status, last_run.conflict_count) == ("success_with_conflicts", 1)
    assert last_run.error_code is None


@pytest.mark.parametrize(
    ("usd_reply", "error_code"),
    [
        ({"usd_error": httpx2.ConnectTimeout("too slow")}, "feed_timeout"),
        ({"usd_error": httpx2.ConnectError("refused")}, "feed_unreachable"),
        ({"usd_status": 500}, "feed_http_error"),
        ({"usd_status": 429}, "feed_rate_limited"),
        ({"usd_fixture": "too_many_decimals"}, "feed_invalid_response"),
        ({"usd_fixture": "no_rates"}, "feed_missing_rates"),
    ],
    ids=["timeout", "unreachable", "server error", "429", "bad reply", "no rates"],
)
def test_a_problem_with_one_currency_saves_nothing(db_engine, usd_reply, error_code):
    # USD is near the end of the list, so other currencies were fetched first.
    outcome = run_import(db_engine, FakeFrankfurter(**usd_reply).fetch, "nbe", TODAY)

    assert (outcome.status, outcome.error_code) == ("failed", error_code)
    assert saved_rates(db_engine) == {}
    [run] = runs(db_engine)
    assert (run.status, run.error_code, run.inserted_count) == ("failed", error_code, 0)
    assert run.finished_at is not None


def test_two_imports_at_the_same_moment_save_every_rate_once(db_engine):
    # Both have fetched everything before either saves, so they really compete.
    both_fetched = threading.Barrier(2, timeout=10)

    def import_once(_):
        feed = FakeFrankfurter()

        def fetch(base_currency, start, end):
            rates = feed.fetch(base_currency, start, end)
            if len(feed.requests) == FOREIGN_CURRENCIES:
                both_fetched.wait()
            return rates

        return run_import(db_engine, fetch, "nbe", TODAY)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(import_once, range(2)))

    assert [o.status for o in outcomes] == ["success", "success"]
    assert sorted(o.inserted_count for o in outcomes) == [0, 20]
    assert len(saved_rates(db_engine)) == 20
    assert [run.status for run in runs(db_engine)] == ["success", "success"]


def test_an_import_that_was_stopped_leaves_no_rates_and_can_run_again(db_engine):
    class Stopped(BaseException):
        """Like a stopped container: no code gets to record the end."""

    def stop(*args):
        raise Stopped

    with pytest.raises(Stopped):
        run_import(db_engine, stop, "nbe", TODAY)
    assert saved_rates(db_engine) == {}

    outcome = run_import(db_engine, FakeFrankfurter().fetch, "nbe", TODAY)

    assert (outcome.status, outcome.inserted_count) == ("success", 20)
    assert [run.status for run in runs(db_engine)] == ["running", "success"]
