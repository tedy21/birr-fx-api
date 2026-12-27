"""Import NBE rates and record each import. Saved rates never change.

Run it with: uv run python -m app.importer
"""

import logging
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import Connection, Engine, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError

from app.config import get_settings
from app.db import get_engine
from app.frankfurter import (
    QUOTE_CURRENCY,
    FeedError,
    FetchedRate,
    create_client,
    fetch_rates,
)
from app.latest_cache import start_new_version
from app.models import Currency, ImportRun, RateObservation

logger = logging.getLogger(__name__)

SOURCE_ID = "nbe"
# Frankfurter's NBE rates start on this day.
FIRST_DATE = date(2024, 10, 1)
# Each import checks this many days again, so it can fill gaps.
DAYS_TO_RECHECK = 14
# Ethiopia uses UTC+3 all year, with no daylight saving time.
ADDIS_ABABA = timezone(timedelta(hours=3))

# fetch(base_currency, start, end) returns checked rates or raises FeedError.
Fetch = Callable[[str, date, date], list[FetchedRate]]

# Every NBE rate from Frankfurter is a reference rate, not a buying or selling price.
RATE_TYPE = "REFERENCE"
SIDE = "MID"


@dataclass(frozen=True)
class SaveResult:
    inserted_count: int
    conflict_count: int


def save_rates(
    connection: Connection,
    source_id: str,
    rates: Sequence[FetchedRate],
    fetched_at: datetime,
) -> SaveResult:
    """Save rates that are new, skip identical ones and count changed ones.

    The caller owns the transaction, so every rate is saved or none is:

        with engine.begin() as connection:
            save_rates(connection, "nbe", rates, fetched_at)
    """
    if fetched_at.tzinfo is None:
        raise ValueError("fetched_at must include a time zone")
    if not rates:
        return SaveResult(inserted_count=0, conflict_count=0)

    # Step 1: insert every rate. The unique rule decides which ones are new:
    # PostgreSQL skips a row if that source, pair, type, side and date already
    # exist, and RETURNING gives back only the rows it really inserted.
    insert_new = (
        pg_insert(RateObservation)
        .on_conflict_do_nothing(constraint="uq_rate_observations_one_per_day")
        .returning(RateObservation.base_currency, RateObservation.effective_date)
    )
    rows = [
        {
            "source_id": source_id,
            "base_currency": rate.base_currency,
            "quote_currency": QUOTE_CURRENCY,
            "rate_type": RATE_TYPE,
            "side": SIDE,
            "rate": rate.rate,
            "effective_date": rate.effective_date,
            "fetched_at": fetched_at,
        }
        for rate in rates
    ]
    inserted = {(base, day) for base, day in connection.execute(insert_new, rows)}

    # Step 2: a skipped rate was saved before. Compare it with the saved one.
    skipped = [r for r in rates if (r.base_currency, r.effective_date) not in inserted]
    saved = _saved_rates(connection, source_id, skipped)
    conflict_count = 0
    for rate in skipped:
        saved_rate = saved[(rate.base_currency, rate.effective_date)]
        # Decimal compares values, so 150.1234 equals the saved 150.123400.
        if rate.rate != saved_rate:
            conflict_count += 1
            logger.warning(
                "Rate conflict: %s %s/%s on %s is saved as %s, feed now says %s",
                source_id,
                rate.base_currency,
                QUOTE_CURRENCY,
                rate.effective_date,
                saved_rate,
                rate.rate,
            )

    return SaveResult(inserted_count=len(inserted), conflict_count=conflict_count)


def _saved_rates(
    connection: Connection, source_id: str, rates: Sequence[FetchedRate]
) -> dict[tuple[str, date], Decimal]:
    """Return the saved rate for each (base currency, date) in `rates`."""
    if not rates:
        return {}
    # Ask for the whole date range at once instead of one query per rate.
    dates = [rate.effective_date for rate in rates]
    query = select(
        RateObservation.base_currency,
        RateObservation.effective_date,
        RateObservation.rate,
    ).where(
        RateObservation.source_id == source_id,
        RateObservation.quote_currency == QUOTE_CURRENCY,
        RateObservation.rate_type == RATE_TYPE,
        RateObservation.side == SIDE,
        RateObservation.base_currency.in_({rate.base_currency for rate in rates}),
        RateObservation.effective_date.between(min(dates), max(dates)),
    )
    return {(base, day): rate for base, day, rate in connection.execute(query)}


@dataclass(frozen=True)
class ImportOutcome:
    status: str
    inserted_count: int = 0
    conflict_count: int = 0
    error_code: str | None = None


def import_start_date(latest_saved: date | None, today: date) -> date:
    """Choose the first day to request.

    The first import starts at FIRST_DATE. Later ones check the last
    DAYS_TO_RECHECK days, or start earlier if imports stopped for longer.
    """
    if latest_saved is None:
        return FIRST_DATE
    recheck_from = today - timedelta(days=DAYS_TO_RECHECK - 1)
    return max(FIRST_DATE, min(latest_saved + timedelta(days=1), recheck_from))


def run_import(
    engine: Engine, fetch: Fetch, source_id: str, today: date
) -> ImportOutcome:
    """Fetch every currency, then save all new rates together. Record the result.

    Running it again is safe: rates that are already saved are skipped.
    """
    # Record the start in its own transaction, so it stays even if the import fails.
    with engine.begin() as connection:
        run_id = connection.scalar(
            insert(ImportRun).values(source_id=source_id).returning(ImportRun.id)
        )

    try:
        outcome = _import(engine, fetch, source_id, today, run_id)
    except FeedError as error:
        outcome = ImportOutcome("failed", error_code=error.code)
    except SQLAlchemyError as error:
        # Log only the error type: the message can include the database address.
        logger.error("Database error during import: %s", type(error).__name__)
        outcome = ImportOutcome("failed", error_code="database_error")
    except Exception:
        _record_finish(
            engine, run_id, ImportOutcome("failed", error_code="unexpected_error")
        )
        raise

    if outcome.status == "failed":
        _record_finish(engine, run_id, outcome)
    logger.info(
        "Import %s finished: %s, %s new, %s conflicts",
        run_id,
        outcome.status,
        outcome.inserted_count,
        outcome.conflict_count,
    )
    return outcome


def _import(
    engine: Engine, fetch: Fetch, source_id: str, today: date, run_id: int
) -> ImportOutcome:
    # A short read. The connection is returned before the slow requests start.
    with engine.connect() as connection:
        latest_saved = connection.scalar(
            select(func.max(RateObservation.effective_date)).where(
                RateObservation.source_id == source_id
            )
        )
        currencies = connection.scalars(
            select(Currency.code)
            .where(Currency.code != QUOTE_CURRENCY)
            .order_by(Currency.code)
        ).all()

    start = import_start_date(latest_saved, today)
    logger.info("Importing %s currencies from %s to %s", len(currencies), start, today)

    # Fetch and check everything first. One bad currency stops the whole import.
    fetched: list[tuple[list[FetchedRate], datetime]] = []
    for code in currencies:
        rates = fetch(code, start, today)
        if not rates:
            logger.warning("Feed has no %s rates from %s to %s", code, start, today)
            raise FeedError("feed_missing_rates")
        fetched.append((rates, datetime.now(UTC)))

    # Save every rate and the run's result in one transaction: all or nothing.
    inserted_count = conflict_count = 0
    with engine.begin() as connection:
        for rates, fetched_at in fetched:
            result = save_rates(connection, source_id, rates, fetched_at)
            inserted_count += result.inserted_count
            conflict_count += result.conflict_count
        status = "success_with_conflicts" if conflict_count else "success"
        outcome = ImportOutcome(status, inserted_count, conflict_count)
        _finish(connection, run_id, outcome)
    return outcome


def _record_finish(engine: Engine, run_id: int, outcome: ImportOutcome) -> None:
    """Record a failed run in a new transaction. Never hide the first error."""
    try:
        with engine.begin() as connection:
            _finish(connection, run_id, outcome)
    except SQLAlchemyError as error:
        logger.error("Could not record import %s: %s", run_id, type(error).__name__)


def _finish(connection: Connection, run_id: int, outcome: ImportOutcome) -> None:
    connection.execute(
        update(ImportRun)
        .where(ImportRun.id == run_id)
        .values(
            status=outcome.status,
            finished_at=func.now(),
            inserted_count=outcome.inserted_count,
            conflict_count=outcome.conflict_count,
            error_code=outcome.error_code,
        )
    )


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    settings = get_settings()
    url = str(settings.rates_source_url)
    today = datetime.now(ADDIS_ABABA).date()

    with create_client() as client:

        def fetch(base_currency: str, start: date, end: date) -> list[FetchedRate]:
            return fetch_rates(client, url, base_currency, start, end)

        outcome = run_import(get_engine(), fetch, SOURCE_ID, today)

    # The new rates are committed by now. If this fails, the import still succeeded:
    # the rates are saved, and cached answers expire within minutes.
    if outcome.inserted_count:
        start_new_version(settings)

    # A non-zero exit code lets a scheduled job show the failure.
    return 1 if outcome.status == "failed" else 0


if __name__ == "__main__":
    sys.exit(main())
