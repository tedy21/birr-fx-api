"""HTTP routes for rates. The queries live in app.rates."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import Connection

from app import rates
from app.db import get_connection
from app.responses import RatesEnvelope, rates_envelope

router = APIRouter(prefix="/api/v1")

DbConnection = Annotated[Connection, Depends(get_connection)]


@router.get("/rates/latest")
def get_latest_rates(
    connection: DbConnection,
    filters: Annotated[rates.LatestFilters, Query()],
) -> RatesEnvelope[list[rates.RateOut]]:
    """The newest rate for each source, pair, rate type and side.

    Rates can have different dates, so check each rate's `effective_date`.
    These are NBE reference rates, not a bank's buying or selling prices.
    """
    rates.check_filters(connection, filters.base, filters.source)
    return rates_envelope(
        rates.latest_rates(connection, filters),
        rates.attribution(connection, filters.source),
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
