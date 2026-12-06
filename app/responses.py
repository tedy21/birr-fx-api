"""The shape every successful JSON response uses: {"data": ..., "meta": {...}}."""

from datetime import UTC, datetime

from pydantic import BaseModel


class Meta(BaseModel):
    timestamp: datetime  # When the response was created, in UTC.


class RatesMeta(Meta):
    attribution: str  # The credit for the source of the rates.


class Pagination(BaseModel):
    total: int  # How many items match, on every page together.
    limit: int
    offset: int
    has_more: bool  # True if a later page has more items.


class PagedRatesMeta(RatesMeta):
    pagination: Pagination


class Envelope[T](BaseModel):
    data: T
    meta: Meta


class RatesEnvelope[T](BaseModel):
    """For responses that contain rates, which must always credit their source."""

    data: T
    meta: RatesMeta


class PagedRatesEnvelope[T](BaseModel):
    data: list[T]
    meta: PagedRatesMeta


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def envelope[T](data: T) -> Envelope[T]:
    """Wrap a route's result in the standard success format."""
    return Envelope(data=data, meta=Meta(timestamp=_now()))


def rates_envelope[T](data: T, attribution: str) -> RatesEnvelope[T]:
    """Like envelope(), with the source credit added to meta."""
    return RatesEnvelope(
        data=data, meta=RatesMeta(timestamp=_now(), attribution=attribution)
    )


def paged_rates_envelope[T](
    items: list[T], attribution: str, total: int, limit: int, offset: int
) -> PagedRatesEnvelope[T]:
    """Like rates_envelope(), for one page of a longer list."""
    pagination = Pagination(
        total=total,
        limit=limit,
        offset=offset,
        has_more=offset + len(items) < total,
    )
    return PagedRatesEnvelope(
        data=items,
        meta=PagedRatesMeta(
            timestamp=_now(), attribution=attribution, pagination=pagination
        ),
    )
