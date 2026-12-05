"""Fetch NBE rates from Frankfurter and check them. Nothing here saves them."""

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import httpx2

logger = logging.getLogger(__name__)

QUOTE_CURRENCY = "ETB"
# rate_observations.rate is NUMERIC(18, 6): 6 digits after the point, 12 before.
MAX_DECIMAL_PLACES = 6
MAX_RATE = Decimal(10) ** 12
# How many times to ask again after a 429, and the longest wait between tries.
MAX_ATTEMPTS = 3
MAX_WAIT_SECONDS = 60
REQUEST_TIMEOUT_SECONDS = 10


class FeedError(Exception):
    """The feed gave no usable rates. `code` is short and safe to save."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class FetchedRate:
    """A checked rate: Birr for one unit of `base_currency`."""

    base_currency: str
    effective_date: date
    rate: Decimal


def create_client() -> httpx2.Client:
    return httpx2.Client(
        timeout=REQUEST_TIMEOUT_SECONDS,
        headers={"User-Agent": "birr-fx-api"},
    )


def fetch_rates(
    client: httpx2.Client,
    url: str,
    base_currency: str,
    start: date,
    end: date,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> list[FetchedRate]:
    """Fetch and check one currency's rates from `start` to `end`, both included.

    Raises FeedError if the request fails or the reply can't be trusted.
    """
    if start > end:
        raise ValueError("start must not be after end")

    params = {
        "base": base_currency,
        "quotes": QUOTE_CURRENCY,
        "from": start.isoformat(),
        "to": end.isoformat(),
    }
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = client.get(url, params=params)
        # TimeoutException is a kind of TransportError, so it must come first.
        except httpx2.TimeoutException as error:
            raise FeedError("feed_timeout") from error
        except httpx2.TransportError as error:
            raise FeedError("feed_unreachable") from error

        if response.status_code == 429:
            if attempt < MAX_ATTEMPTS:
                sleep(_retry_delay(response, attempt))
            continue
        if response.status_code != 200:
            logger.warning("Feed returned HTTP %s", response.status_code)
            raise FeedError("feed_http_error")
        return parse_rates(response.text, base_currency)

    raise FeedError("feed_rate_limited")


def _retry_delay(response: httpx2.Response, attempt: int) -> float:
    """Wait as long as Retry-After asks, or longer after each try."""
    retry_after = response.headers.get("Retry-After", "")
    if retry_after.isdigit():
        return min(int(retry_after), MAX_WAIT_SECONDS)
    return min(2**attempt, MAX_WAIT_SECONDS)


def parse_rates(text: str, base_currency: str) -> list[FetchedRate]:
    """Check a reply's text and return its rates, without losing any digits."""
    try:
        # Read numbers as Decimal. Plain json.loads would turn them into floats.
        rows = json.loads(
            text,
            parse_float=Decimal,
            parse_int=Decimal,
            parse_constant=_refuse_constant,
        )
    except ValueError as error:
        raise _invalid("reply is not valid JSON") from error

    if not isinstance(rows, list):
        raise _invalid("reply is not a list")

    rates = [_parse_row(row, base_currency) for row in rows]

    dates = [rate.effective_date for rate in rates]
    if len(set(dates)) != len(dates):
        raise _invalid("reply has the same date twice")
    return rates


def _parse_row(row: object, base_currency: str) -> FetchedRate:
    if not isinstance(row, dict) or not {"date", "base", "quote", "rate"} <= row.keys():
        raise _invalid("row is missing a field")
    if row["base"] != base_currency:
        raise _invalid("row has the wrong base currency")
    if row["quote"] != QUOTE_CURRENCY:
        raise _invalid("row has the wrong quote currency")

    try:
        effective_date = date.fromisoformat(row["date"])
    except (TypeError, ValueError) as error:
        raise _invalid("row has an invalid date") from error

    rate = row["rate"]
    if not isinstance(rate, Decimal):
        raise _invalid("rate is not a number")
    if not 0 < rate < MAX_RATE:
        raise _invalid("rate is out of range")
    if -rate.as_tuple().exponent > MAX_DECIMAL_PLACES:
        # PostgreSQL would round it quietly, so refuse it here instead.
        raise _invalid("rate has too many decimal places")

    return FetchedRate(base_currency, effective_date, rate)


def _refuse_constant(name: str) -> None:
    # Python's json module accepts NaN and Infinity, which are not valid JSON.
    raise ValueError(f"{name} is not a number")


def _invalid(reason: str) -> FeedError:
    logger.warning("Feed reply refused: %s", reason)
    return FeedError("feed_invalid_response")
