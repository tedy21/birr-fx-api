"""The shape every successful JSON response uses: {"data": ..., "meta": {...}}."""

from datetime import UTC, datetime

from pydantic import BaseModel


class Meta(BaseModel):
    timestamp: datetime  # When the response was created, in UTC.


class RatesMeta(Meta):
    attribution: str  # The credit for the source of the rates.


class Envelope[T](BaseModel):
    data: T
    meta: Meta


class RatesEnvelope[T](BaseModel):
    """For responses that contain rates, which must always credit their source."""

    data: T
    meta: RatesMeta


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
