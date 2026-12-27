"""HTTP routes for rates. The queries live in app.rates."""

from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import Connection

from app import rates
from app.api_access import require_api_access
from app.db import get_connection, get_connector
from app.latest_cache import LatestCache, get_latest_cache
from app.responses import (
    PagedRatesEnvelope,
    RatesEnvelope,
    paged_rates_envelope,
    rates_envelope,
)

# The check runs first, as in app.routes.catalog.
router = APIRouter(prefix="/api/v1", dependencies=[Depends(require_api_access)])

DbConnection = Annotated[Connection, Depends(get_connection)]


@router.get("/rates/latest")
async def get_latest_rates(
    filters: Annotated[rates.LatestFilters, Query()],
    cache: Annotated[LatestCache, Depends(get_latest_cache)],
    connect: Annotated[
        Callable[[], AbstractContextManager[Connection]], Depends(get_connector)
    ],
) -> RatesEnvelope[list[rates.RateOut]]:
    """The newest rate for each source, pair, rate type and side.

    Rates can have different dates, so check each rate's `effective_date`.
    These are NBE reference rates, not a bank's buying or selling prices.
    Newly imported rates can take up to 5 minutes to appear here.
    """

    def load() -> rates.LatestRates:
        # Opened only when the cache has no answer, and returned to the pool before
        # the answer is cached, so a request that waits for Redis holds none.
        with connect() as connection:
            return rates.load_latest(connection, filters)

    # The database code is not async, so it runs in a worker thread.
    latest = await cache.get_or_load(filters, lambda: run_in_threadpool(load))
    return rates_envelope(latest.rates, latest.attribution)


@router.get("/rates/historical")
def get_rate_history(
    connection: DbConnection,
    filters: Annotated[rates.HistoryFilters, Query()],
) -> PagedRatesEnvelope[rates.RateOut]:
    """Past rates for one currency, newest first, one page at a time.

    Both dates are included. `limit` is 50 by default and 200 at most.
    """
    rates.check_filters(connection, filters.base, filters.source)
    rates.check_dates(filters)
    items, total = rates.rate_history(connection, filters)
    return paged_rates_envelope(
        items,
        rates.attribution(connection, filters.source),
        total,
        filters.limit,
        filters.offset,
    )


@router.get("/convert")
def get_conversion(
    connection: DbConnection,
    query: Annotated[rates.ConvertQuery, Query()],
) -> RatesEnvelope[rates.ConversionOut]:
    """Convert an amount between ETB and a foreign currency.

    Uses the newest NBE reference rate and returns that exact rate, so the
    result can be checked. Only the result is rounded, half up, to the target
    currency's decimal places. Very small amounts may round to zero.
    """
    return rates_envelope(
        rates.convert_amount(connection, query),
        rates.attribution(connection, rates.CONVERSION_SOURCE),
    )
