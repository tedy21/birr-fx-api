"""HTTP routes for currencies and sources. The queries live in app.catalog."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Path
from sqlalchemy import Connection

from app import catalog, source_status
from app.api_access import require_api_access
from app.config import Settings, get_settings
from app.db import get_connection
from app.responses import Envelope, envelope

# The check runs before each route opens its own database connection, so a request
# that waits for Redis holds none.
router = APIRouter(prefix="/api/v1", dependencies=[Depends(require_api_access)])

DbConnection = Annotated[Connection, Depends(get_connection)]


@router.get("/currencies")
def get_currencies(connection: DbConnection) -> Envelope[list[catalog.CurrencyOut]]:
    """List the supported currencies, sorted by code."""
    return envelope(catalog.list_currencies(connection))


@router.get("/sources")
def get_sources(connection: DbConnection) -> Envelope[list[catalog.SourceOut]]:
    """List the rate sources, with their links and the credit to show."""
    return envelope(catalog.list_sources(connection))


@router.get("/sources/{source_id}/status")
def get_source_status(
    source_id: Annotated[str, Path(pattern=r"^[a-z][a-z0-9_]*$", max_length=32)],
    connection: DbConnection,
    settings: Annotated[Settings, Depends(get_settings)],
    # A dependency, so tests can choose the date instead of using the clock.
    today: Annotated[date, Depends(source_status.today_in_addis_ababa)],
) -> Envelope[source_status.SourceStatus]:
    """When the source was last imported, and whether its rates are out of date.

    A source is stale if it has no rates, or its newest rate is more than
    SOURCE_STALE_AFTER_DAYS (4 by default) before today's date in Addis Ababa.
    """
    return envelope(
        source_status.source_status(
            connection, source_id, today, settings.source_stale_after_days
        )
    )
