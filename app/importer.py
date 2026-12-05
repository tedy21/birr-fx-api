"""Save checked rates. Saved rates never change."""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Connection, select
from sqlalchemy.dialects.postgresql import insert

from app.frankfurter import QUOTE_CURRENCY, FetchedRate
from app.models import RateObservation

logger = logging.getLogger(__name__)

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
        insert(RateObservation)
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
