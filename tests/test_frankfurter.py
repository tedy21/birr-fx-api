from datetime import date
from decimal import Decimal

import httpx2
import pytest

from app.frankfurter import FeedError, FetchedRate, fetch_rates, parse_rates

URL = "https://feed.example/rates"
JAN_5 = date(2026, 1, 5)
JAN_6 = date(2026, 1, 6)


# Checking replies


def test_reads_rates_as_exact_decimals(frankfurter_response):
    rates = parse_rates(frankfurter_response("usd_rates"), "USD")

    assert rates == [
        FetchedRate("USD", JAN_5, Decimal("150.1234")),
        FetchedRate("USD", JAN_6, Decimal("150.5678")),
    ]


def test_keeps_every_digit_of_a_small_rate(frankfurter_response):
    rates = parse_rates(frankfurter_response("jpy_rates"), "JPY")

    assert rates[1].rate == Decimal("0.95125")
    assert str(rates[1].rate) == "0.95125"


def test_accepts_a_reply_with_no_rates(frankfurter_response):
    assert parse_rates(frankfurter_response("no_rates"), "USD") == []


def test_accepts_a_date_before_a_weekend_request(frankfurter_response):
    # Asking for only Saturday and Sunday returns Friday's rate.
    rates = parse_rates(frankfurter_response("weekend_request"), "USD")

    assert rates[0].effective_date == date(2026, 1, 9)


@pytest.mark.parametrize("name", ["too_many_decimals", "missing_rate"])
def test_refuses_a_bad_made_up_reply(frankfurter_response, name):
    with pytest.raises(FeedError) as error:
        parse_rates(frankfurter_response(name), "USD")

    assert error.value.code == "feed_invalid_response"


def row(**changes) -> str:
    """A one-row reply, with some fields changed or removed."""
    fields = {"date": '"2026-01-05"', "base": '"USD"', "quote": '"ETB"'}
    fields["rate"] = "150.1234"
    fields.update(changes)
    pairs = ",".join(f'"{name}":{value}' for name, value in fields.items() if value)
    return f"[{{{pairs}}}]"


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("not json", id="not JSON"),
        pytest.param('{"rate": 150.1234}', id="not a list"),
        pytest.param(row(base='"EUR"'), id="wrong base"),
        pytest.param(row(quote='"USD"'), id="wrong quote"),
        pytest.param(row(date='"2026-13-01"'), id="impossible date"),
        pytest.param(row(date="20260105"), id="date is a number"),
        pytest.param(row(rate='"150.1234"'), id="rate is text"),
        pytest.param(row(rate="true"), id="rate is true"),
        pytest.param(row(rate="NaN"), id="rate is NaN"),
        pytest.param(row(rate="0"), id="rate is zero"),
        pytest.param(row(rate="-1.5"), id="rate is negative"),
        pytest.param(row(rate="1000000000000"), id="rate is too large"),
        pytest.param(row(rate="0.0000001"), id="rate has 7 decimal places"),
        pytest.param(row().replace("]", "") + "," + row()[1:], id="same date twice"),
    ],
)
def test_refuses_an_invalid_reply(text):
    with pytest.raises(FeedError) as error:
        parse_rates(text, "USD")

    assert error.value.code == "feed_invalid_response"


def test_accepts_a_whole_number_rate():
    rates = parse_rates(row(rate="150"), "USD")

    assert rates[0].rate == Decimal("150")


def test_ignores_fields_it_does_not_need():
    rates = parse_rates(row(note='"extra"'), "USD")

    assert rates[0].rate == Decimal("150.1234")


# Making requests


def client_returning(*replies):
    """A client whose requests get these replies in order, with no network."""
    requests = []
    remaining = list(replies)

    def handle(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        reply = remaining.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    return httpx2.Client(transport=httpx2.MockTransport(handle)), requests


def fetch(client, sleep=lambda seconds: None):
    return fetch_rates(client, URL, "USD", JAN_5, JAN_6, sleep=sleep)


def test_requests_one_currency_in_birr_for_the_dates(frankfurter_response):
    client, requests = client_returning(
        httpx2.Response(200, text=frankfurter_response("usd_rates"))
    )

    rates = fetch(client)

    assert len(rates) == 2
    assert dict(requests[0].url.params) == {
        "base": "USD",
        "quotes": "ETB",
        "from": "2026-01-05",
        "to": "2026-01-06",
    }


def test_refuses_a_start_date_after_the_end_date():
    client, requests = client_returning()

    with pytest.raises(ValueError):
        fetch_rates(client, URL, "USD", JAN_6, JAN_5)
    assert requests == []


@pytest.mark.parametrize(
    ("problem", "code"),
    [
        (httpx2.ReadTimeout("too slow"), "feed_timeout"),
        (httpx2.ConnectTimeout("too slow"), "feed_timeout"),
        (httpx2.ConnectError("no route"), "feed_unreachable"),
    ],
)
def test_reports_a_failed_request(problem, code):
    client, _ = client_returning(problem)

    with pytest.raises(FeedError) as error:
        fetch(client)

    assert error.value.code == code


@pytest.mark.parametrize("status", [404, 422, 500, 503])
def test_reports_an_error_status(frankfurter_response, status):
    client, _ = client_returning(
        httpx2.Response(status, text=frankfurter_response("invalid_currency"))
    )

    with pytest.raises(FeedError) as error:
        fetch(client)

    assert error.value.code == "feed_http_error"


def test_waits_and_tries_again_after_429(frankfurter_response):
    waits = []
    client, requests = client_returning(
        httpx2.Response(429, headers={"Retry-After": "7"}),
        httpx2.Response(200, text=frankfurter_response("usd_rates")),
    )

    rates = fetch(client, sleep=waits.append)

    assert len(rates) == 2
    assert len(requests) == 2
    assert waits == [7]


def test_waits_longer_each_time_without_retry_after(frankfurter_response):
    waits = []
    client, _ = client_returning(
        httpx2.Response(429),
        httpx2.Response(429),
        httpx2.Response(200, text=frankfurter_response("usd_rates")),
    )

    fetch(client, sleep=waits.append)

    assert waits == [2, 4]


def test_never_waits_more_than_a_minute(frankfurter_response):
    waits = []
    client, _ = client_returning(
        httpx2.Response(429, headers={"Retry-After": "3600"}),
        httpx2.Response(200, text=frankfurter_response("usd_rates")),
    )

    fetch(client, sleep=waits.append)

    assert waits == [60]


def test_gives_up_after_three_429_replies():
    waits = []
    client, requests = client_returning(*[httpx2.Response(429)] * 3)

    with pytest.raises(FeedError) as error:
        fetch(client, sleep=waits.append)

    assert error.value.code == "feed_rate_limited"
    assert len(requests) == 3
    assert len(waits) == 2  # No point waiting after the last try.
