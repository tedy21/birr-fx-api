"""The shape every successful JSON response uses: {"data": ..., "meta": {...}}."""

from datetime import UTC, datetime

from pydantic import BaseModel


class Meta(BaseModel):
    timestamp: datetime  # When the response was created, in UTC.


class Envelope[T](BaseModel):
    data: T
    meta: Meta


def envelope[T](data: T) -> Envelope[T]:
    """Wrap a route's result in the standard success format."""
    now = datetime.now(UTC).replace(microsecond=0)
    return Envelope(data=data, meta=Meta(timestamp=now))
