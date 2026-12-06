"""Read saved rates. No HTTP code here."""

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Field
from sqlalchemy import Connection, select
from sqlalchemy.dialects.postgresql import distinct_on

from app.errors import invalid_field
from app.models import Currency, RateObservation, Source

RateType = Literal["REFERENCE", "CASH", "TRANSACTIONAL"]
Side = Literal["MID", "BUYING", "SELLING"]
CurrencyCode = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
SourceId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$", max_length=32)]


class LatestFilters(BaseModel):
    """Optional filters for /rates/latest. Leaving one out means "any"."""

    base: CurrencyCode | None = None
    quote: Literal["ETB"] = "ETB"  # The only quote currency in version 1.
    source: SourceId | None = None
    rate_type: RateType | None = None
    side: Side | None = None


class RateOut(BaseModel):
    observation_id: int
    source: str
    base_currency: str
    quote_currency: str
    rate_type: str
    side: str
    rate: Decimal  # Sent as a string, such as "161.463100", never as a float.
    effective_date: date  # The date the feed gave for this rate.
    fetched_at: datetime  # When the importer first fetched it.


def check_filters(connection: Connection, base: str | None, source: str | None) -> None:
    """Refuse values that look right but are not supported, with a 422."""
    if base == "ETB":
        raise invalid_field("query.base", "Must be a foreign currency")
    if base is not None and not connection.scalar(
        select(Currency.code).where(Currency.code == base)
    ):
        raise invalid_field("query.base", "Currency is not supported")
    if source is not None and not connection.scalar(
        select(Source.id).where(Source.id == source)
    ):
        raise invalid_field("query.source", "Source is not supported")


def latest_rates(connection: Connection, filters: LatestFilters) -> list[RateOut]:
    """The newest matching rate for each source, pair, rate type and side."""
    r = RateObservation
    group = (r.source_id, r.base_currency, r.quote_currency, r.rate_type, r.side)
    query = (
        select(
            r.id.label("observation_id"),
            r.source_id.label("source"),
            r.base_currency,
            r.quote_currency,
            r.rate_type,
            r.side,
            r.rate,
            r.effective_date,
            r.fetched_at,
        )
        .where(r.quote_currency == filters.quote)
        # PostgreSQL's DISTINCT ON keeps the first row of each group. The
        # ORDER BY makes that the newest date, and the highest id if two match.
        .ext(distinct_on(*group))
        .order_by(*group, r.effective_date.desc(), r.id.desc())
    )
    if filters.base is not None:
        query = query.where(r.base_currency == filters.base)
    if filters.source is not None:
        query = query.where(r.source_id == filters.source)
    if filters.rate_type is not None:
        query = query.where(r.rate_type == filters.rate_type)
    if filters.side is not None:
        query = query.where(r.side == filters.side)
    return [RateOut(**row._mapping) for row in connection.execute(query)]


def attribution(connection: Connection, source: str | None) -> str:
    """The credit for the chosen source, or for every source if none was chosen."""
    query = select(Source.attribution).order_by(Source.id)
    if source is not None:
        query = query.where(Source.id == source)
    return " ".join(connection.scalars(query))
