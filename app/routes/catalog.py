"""HTTP routes for currencies and sources. The queries live in app.catalog."""

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import Connection

from app import catalog
from app.db import get_connection
from app.responses import Envelope, envelope

router = APIRouter(prefix="/api/v1")

DbConnection = Annotated[Connection, Depends(get_connection)]


@router.get("/currencies")
def get_currencies(connection: DbConnection) -> Envelope[list[catalog.CurrencyOut]]:
    """List the supported currencies, sorted by code."""
    return envelope(catalog.list_currencies(connection))


@router.get("/sources")
def get_sources(connection: DbConnection) -> Envelope[list[catalog.SourceOut]]:
    """List the rate sources, with their links and the credit to show."""
    return envelope(catalog.list_sources(connection))
