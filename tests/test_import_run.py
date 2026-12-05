from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.frankfurter import FeedError, FetchedRate
from app.importer import FIRST_DATE, import_start_date, run_import
from app.models import ImportRun, RateObservation

TODAY = date(2026, 1, 20)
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
    assert import_start_date(latest_saved, TODAY) == expected_start


def test_never_starts_before_the_feed_does():
    assert import_start_date(date(2024, 10, 2), date(2024, 10, 5)) == FIRST_DATE


# Running imports


class FakeFeed:
    """Returns one made-up rate per currency, and remembers each request."""

    def __init__(self, problems=None):
        self.problems = problems or {}
        self.requests = []

    def __call__(self, base_currency, start, end):
        self.requests.append((base_currency, start, end))
        problem = self.problems.get(base_currency)
        if isinstance(problem, Exception):
            raise problem
        if problem == "no rates":
            return []
        return [FetchedRate(base_currency, date(2026, 1, 19), Decimal("10.5"))]


def runs(engine):
    with engine.connect() as connection:
        return connection.execute(select(ImportRun).order_by(ImportRun.id)).all()


def rate_count(engine):
    with engine.connect() as connection:
        return connection.scalar(select(func.count()).select_from(RateObservation))


def test_records_a_successful_import(db_engine):
    feed = FakeFeed()

    outcome = run_import(db_engine, feed, "nbe", TODAY)

    assert outcome.status == "success"
    assert outcome.inserted_count == FOREIGN_CURRENCIES
    assert {start for _, start, _ in feed.requests} == {FIRST_DATE}
    [run] = runs(db_engine)
    assert run.status == "success"
    assert run.inserted_count == FOREIGN_CURRENCIES
    assert run.finished_at is not None
    assert run.error_code is None


def test_running_again_adds_nothing(db_engine):
    run_import(db_engine, FakeFeed(), "nbe", TODAY)
    feed = FakeFeed()

    outcome = run_import(db_engine, feed, "nbe", TODAY)

    assert (outcome.status, outcome.inserted_count) == ("success", 0)
    assert rate_count(db_engine) == FOREIGN_CURRENCIES
    assert len(runs(db_engine)) == 2
    # The second import checks only the last 14 days.
    assert {start for _, start, _ in feed.requests} == {date(2026, 1, 7)}


@pytest.mark.parametrize(
    ("problem", "error_code"),
    [
        (FeedError("feed_timeout"), "feed_timeout"),
        ("no rates", "feed_missing_rates"),
    ],
)
def test_a_problem_with_one_currency_saves_nothing(db_engine, problem, error_code):
    # USD is near the end of the list, so other currencies were fetched first.
    outcome = run_import(db_engine, FakeFeed({"USD": problem}), "nbe", TODAY)

    assert (outcome.status, outcome.error_code) == ("failed", error_code)
    assert rate_count(db_engine) == 0
    [run] = runs(db_engine)
    assert (run.status, run.error_code, run.inserted_count) == ("failed", error_code, 0)
    assert run.finished_at is not None
