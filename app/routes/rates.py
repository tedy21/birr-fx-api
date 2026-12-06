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
