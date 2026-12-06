"""Read saved rates. No HTTP code here."""

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import status
from pydantic import BaseModel, Field
from sqlalchemy import Connection, select
from sqlalchemy.dialects.postgresql import distinct_on

from app import conversion
from app.errors import ApiError, invalid_field
from app.models import Currency, RateObservation, Source

ETB = "ETB"
# /convert always uses NBE's reference rate.
CONVERSION_SOURCE = "nbe"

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


class ConvertQuery(BaseModel):
    # "from" is a Python keyword, so the field is from_ and the alias is "from".
    from_: CurrencyCode = Field(alias="from")
    to: CurrencyCode
    amount: Decimal  # Read from the text as sent, so "0.1" stays exactly 0.1.


class ConversionOut(RateOut):
    """The converted amount, plus the exact saved rate used to work it out."""

    from_: str = Field(serialization_alias="from")
    to: str
    amount: Decimal
    result: Decimal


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


def convert_amount(connection: Connection, query: ConvertQuery) -> ConversionOut:
    """Check the request, find the rate and convert. Raises ApiError if it can't."""
    foreign, direction = _foreign_currency_and_direction(query.from_, query.to)

    minor_units = dict(
        connection.execute(
            select(Currency.code, Currency.minor_units).where(
                Currency.code.in_([query.from_, query.to])
            )
        ).all()
    )
    if foreign not in minor_units:
        field = "query.from" if foreign == query.from_ else "query.to"
        raise invalid_field(field, "Currency is not supported")

    try:
        conversion.check_amount(query.amount, minor_units[query.from_])
    except conversion.InvalidAmount as error:
        raise invalid_field("query.amount", str(error)) from None

    found = latest_rates(
        connection,
        LatestFilters(
            base=foreign, source=CONVERSION_SOURCE, rate_type="REFERENCE", side="MID"
        ),
    )
    if not found:
        raise ApiError(
            status.HTTP_404_NOT_FOUND,
            "RATE_NOT_AVAILABLE",
            "No exchange rate is available for this request.",
        )
    rate = found[0]

    result = conversion.convert(
        query.amount, rate.rate, direction, minor_units[query.to]
    )
    return ConversionOut(
        from_=query.from_,
        to=query.to,
        amount=_plain(query.amount),
        result=result,
        **rate.model_dump(),
    )


def _foreign_currency_and_direction(
    from_: str, to: str
) -> tuple[str, conversion.Direction]:
    """One side must be ETB and the other a foreign currency."""
    if from_ == ETB and to == ETB:
        raise invalid_field("query.to", "Must be a foreign currency when from is ETB")
    if from_ != ETB and to != ETB:
        raise invalid_field("query.to", "Must be ETB when from is a foreign currency")
    if from_ == ETB:
        return to, "from_etb"
    return from_, "to_etb"


def _plain(amount: Decimal) -> Decimal:
    """Write 1E+2 as 100, so the response never uses scientific notation."""
    if amount.as_tuple().exponent > 0:
        return amount.quantize(Decimal(1))
    return amount
