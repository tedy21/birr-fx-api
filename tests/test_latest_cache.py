"""/rates/latest is answered from Redis until 5 minutes pass or new rates arrive.

These tests start the real app with real PostgreSQL and Redis, and import with the
real importer. Only the feed is fake. Every rate is made up.
"""

import asyncio
import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import product

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from pydantic import SecretStr
from sqlalchemy import func, insert, update

from app import importer, rates, responses
from app.auth import hash_token
from app.latest_cache import (
    TIMEOUT_SECONDS,
    VERSION_KEY,
    LatestCache,
    cache_key,
    start_new_version,
)
from app.models import ApiKey, RateObservation
from app.rates import LatestFilters, LatestRates, RateOut
from app.redis_client import build_redis, close_redis
from tests.test_import_run import FakeFrankfurter

URL = "/api/v1/rates/latest"


@pytest.fixture
def save_rate(db_engine):
    """Save and commit a rate without telling the cache, unlike a real import."""

    def save(base: str, rate: str, day: date, **changes: str) -> None:
        with db_engine.begin() as connection:
            connection.execute(
                insert(RateObservation).values(
                    {
                        "source_id": "nbe",
                        "base_currency": base,
                        "quote_currency": "ETB",
                        "rate_type": "REFERENCE",
                        "side": "MID",
                        "rate": Decimal(rate),
                        "effective_date": day,
                        "fetched_at": datetime(2026, 1, 7, 8, 0, tzinfo=UTC),
                        **changes,
                    }
                )
            )

    return save


@pytest.fixture
def run_importer(monkeypatch):
    """Run the import command, as the daily job does, with a fake feed."""

    def run(**feed: str) -> int:
        fake = FakeFrankfurter(**feed)
        monkeypatch.setattr(importer, "create_client", lambda: fake.client)
        return importer.main()

    return run


def get_latest(client: TestClient, key: str, **filters: str) -> Response:
    return client.get(URL, params=filters, headers={"X-API-Key": key})


def shown(response: Response) -> list[tuple[str, str]]:
    assert response.status_code == 200
    return [(rate["base_currency"], rate["rate"]) for rate in response.json()["data"]]


# Cache keys


def test_every_combination_of_filters_has_its_own_key():
    combinations = [
        LatestFilters(base=base, source=source, rate_type=rate_type, side=side)
        for base, source, rate_type, side in product(
            [None, "USD", "EUR"],
            [None, "nbe", "usd"],
            [None, "REFERENCE", "CASH"],
            [None, "MID", "BUYING"],
        )
    ]

    keys = {cache_key(version, f) for version in (1, 2, 12) for f in combinations}

    assert len(keys) == 3 * len(combinations)


def test_a_default_filter_shares_the_key_of_the_same_filter_sent_explicitly():
    assert cache_key(1, LatestFilters()) == cache_key(1, LatestFilters(quote="ETB"))


# Answers from the cache


def test_a_repeated_request_is_answered_from_the_cache(
    start_app, keys, save_rate, redis_command, monkeypatch
):
    save_rate("USD", "123.4567", date(2026, 1, 5))
    with start_app() as client:
        first = get_latest(client, keys[0])
        save_rate("USD", "160.5", date(2026, 1, 6))  # The cache does not know.
        later = datetime(2030, 1, 1, tzinfo=UTC)
        monkeypatch.setattr(responses, "_now", lambda: later)
        second = get_latest(client, keys[1])  # Users share the same answers.

    assert shown(first) == [("USD", "123.456700")]
    # Exactly the same data and credit, but meta has the time of this response.
    assert second.json()["data"] == first.json()["data"]
    assert second.json()["meta"] == {
        "timestamp": "2030-01-01T00:00:00Z",
        "attribution": first.json()["meta"]["attribution"],
    }
    [entry] = redis_command("KEYS", "birr:latest:v*")
    assert 0 < redis_command("TTL", entry) <= 300


def test_an_expired_answer_is_read_from_the_database_again(
    start_app, keys, save_rate, redis_command
):
    save_rate("USD", "123.4567", date(2026, 1, 5))
    with start_app() as client:
        get_latest(client, keys[0])
        save_rate("USD", "160.5", date(2026, 1, 6))
        [entry] = redis_command("KEYS", "birr:latest:v*")
        redis_command("PEXPIRE", entry, 0)  # Instead of waiting 5 minutes.

        assert shown(get_latest(client, keys[0])) == [("USD", "160.500000")]


def test_different_filters_never_get_each_others_answers(start_app, keys, save_rate):
    save_rate("USD", "123.4567", date(2026, 1, 5))
    save_rate("EUR", "180.25", date(2026, 1, 5))
    save_rate("USD", "161", date(2026, 1, 5), rate_type="CASH", side="BUYING")
    save_rate("USD", "165", date(2026, 1, 5), rate_type="CASH", side="SELLING")
    reference = [("EUR", "180.250000"), ("USD", "123.456700")]
    buying, selling = ("USD", "161.000000"), ("USD", "165.000000")
    expected = [
        ({}, [reference[0], buying, selling, reference[1]]),
        ({"base": "EUR"}, [("EUR", "180.250000")]),
        ({"base": "USD"}, [buying, selling, ("USD", "123.456700")]),
        ({"rate_type": "REFERENCE"}, reference),
        ({"side": "MID"}, reference),
        ({"side": "BUYING"}, [buying]),
        ({"side": "SELLING", "source": "nbe"}, [selling]),
        ({"base": "EUR", "side": "BUYING"}, []),  # An empty answer is cached too.
    ]
    with start_app() as client:
        for _ in range(2):  # First from the database, then from the cache.
            for filters, answer in expected:
                assert shown(get_latest(client, keys[0], **filters)) == answer


def test_a_cached_answer_still_needs_a_key_and_counts_towards_its_limit(
    start_app, keys, save_rate
):
    save_rate("USD", "123.4567", date(2026, 1, 5))
    with start_app() as client:
        left = [
            get_latest(client, keys[0]).headers["X-RateLimit-Remaining"]
            for _ in range(3)
        ]
        refused = get_latest(client, "birr_not-a-real-key")

    assert left == ["59", "58", "57"]
    assert refused.status_code == 401
    assert "123.456700" not in refused.text


@pytest.mark.parametrize("change", ["revoked", "expired"])
def test_a_key_that_stops_working_gets_no_cached_answer(
    start_app, keys, save_rate, db_engine, change
):
    stopped, working = keys
    now = func.now()
    values = {
        "revoked": {"revoked_at": now},
        "expired": {"created_at": now - timedelta(days=1), "expires_at": now},
    }[change]
    save_rate("USD", "123.4567", date(2026, 1, 5))
    with start_app() as client:
        assert shown(get_latest(client, stopped)) == [("USD", "123.456700")]
        save_rate("USD", "160.5", date(2026, 1, 6))  # The cache does not know.
        with db_engine.begin() as connection:
            connection.execute(
                update(ApiKey)
                .where(ApiKey.key_hash == hash_token(stopped))
                .values(values)
            )

        refused = get_latest(client, stopped)
        # The old rate shows that the answer is still in the cache.
        assert shown(get_latest(client, working)) == [("USD", "123.456700")]

    assert refused.status_code == 401
    assert refused.json()["error"]["code"] == "INVALID_API_KEY"
    assert "123.456700" not in refused.text


@pytest.mark.parametrize("failure", ["stopped", "hanging"])
def test_a_redis_outage_refuses_requests_even_if_the_answer_was_cached(
    start_app, keys, save_rate, redis_proxy, failure
):
    """The request cannot be counted, so PostgreSQL must not answer it either."""
    save_rate("USD", "123.4567", date(2026, 1, 5))
    with start_app() as client:
        assert shown(get_latest(client, keys[0])) == [("USD", "123.456700")]

        redis_proxy.stop() if failure == "stopped" else redis_proxy.freeze()
        refused = get_latest(client, keys[0])
        redis_proxy.start() if failure == "stopped" else redis_proxy.thaw()

        assert shown(get_latest(client, keys[0])) == [("USD", "123.456700")]

    assert refused.status_code == 503
    assert refused.json()["error"]["code"] == "RATE_LIMITER_UNAVAILABLE"
    assert "123.456700" not in refused.text


def test_a_refused_request_is_never_cached(start_app, keys, db_engine, redis_command):
    with start_app() as client:
        for filters in ({"base": "XYZ"}, {"source": "some_bank"}, {"base": "usd"}):
            for _ in range(2):
                assert get_latest(client, keys[0], **filters).status_code == 422

    assert redis_command("KEYS", "birr:latest:*") == []


def test_an_entry_with_an_unexpected_form_is_replaced(
    start_app, keys, save_rate, redis_command, caplog
):
    """Such as one that an older release wrote just before a deployment."""
    save_rate("USD", "123.4567", date(2026, 1, 5))
    entry = cache_key(0, LatestFilters())
    redis_command("SET", entry, '{"rates": [{"rate": "1"}], "attribution": "x"}')
    with start_app() as client:
        assert shown(get_latest(client, keys[0])) == [("USD", "123.456700")]
        assert "unexpected form" in caplog.text
        caplog.clear()
        assert shown(get_latest(client, keys[0])) == [("USD", "123.456700")]
        assert caplog.text == ""


# Imports


def test_new_rates_are_shown_right_after_an_import(
    start_app, keys, save_rate, run_importer, redis_command
):
    save_rate("USD", "123.4567", date(2026, 1, 5))
    with start_app() as client:
        assert shown(get_latest(client, keys[0], base="USD"))[0][1] == "123.456700"

        assert run_importer() == 0

        # The feed's newest USD rate. Its rate for 5 January conflicts.
        assert shown(get_latest(client, keys[0], base="USD"))[0][1] == "150.567800"
        assert redis_command("GET", VERSION_KEY) == b"1"


def test_an_import_without_new_rates_keeps_the_cache(
    start_app, keys, db_engine, run_importer, redis_command
):
    with start_app() as client:
        assert run_importer() == 0
        assert run_importer() == 0  # Nothing new.
        assert run_importer(usd_status=500) == 1  # Failed, so nothing saved.

        assert redis_command("GET", VERSION_KEY) == b"1"
        assert len(shown(get_latest(client, keys[0]))) == 19


def test_an_import_succeeds_even_if_the_cache_cannot_be_renewed(
    start_app, keys, db_engine, redis_proxy, run_importer, caplog
):
    with start_app() as client:
        redis_proxy.stop()
        assert run_importer() == 0
        redis_proxy.start()
        assert len(shown(get_latest(client, keys[0]))) == 19

    assert "Rate cache not renewed" in caplog.text
    assert "127.0.0.1" not in caplog.text


def test_an_import_during_a_slow_request_cannot_leave_old_rates_in_the_cache(
    start_app, keys, save_rate, run_importer, monkeypatch
):
    save_rate("USD", "123.4567", date(2026, 1, 5))
    read_rates = rates.load_latest

    def read_then_import(connection, filters):
        old = read_rates(connection, filters)
        monkeypatch.setattr(rates, "load_latest", read_rates)
        assert run_importer() == 0  # Finishes before the old answer is cached.
        return old

    monkeypatch.setattr(rates, "load_latest", read_then_import)
    with start_app() as client:
        slow = get_latest(client, keys[0], base="USD")
        next_one = get_latest(client, keys[0], base="USD")

    assert shown(slow)[0][1] == "123.456700"  # It had already read the old rate.
    assert shown(next_one)[0][1] == "150.567800"


# When Redis fails after the request was counted


@pytest.fixture
def proxy_settings(redis_proxy, test_settings):
    return test_settings.model_copy(
        update={"redis_url": SecretStr(redis_proxy.url), "redis_max_connections": 1}
    )


def answer(base: str) -> LatestRates:
    rate = RateOut(
        observation_id=1,
        source="nbe",
        base_currency=base,
        quote_currency="ETB",
        rate_type="REFERENCE",
        side="MID",
        rate=Decimal("123.456700"),
        effective_date=date(2026, 1, 5),
        fetched_at=datetime(2026, 1, 7, 8, 0, tzinfo=UTC),
    )
    return LatestRates(rates=[rate], attribution="Made up")


@pytest.mark.parametrize("failure", ["stopped", "hanging"])
@pytest.mark.parametrize("moment", ["reading", "writing"])
def test_the_database_answers_when_the_cache_fails(
    redis_proxy, proxy_settings, caplog, failure, moment
):
    def break_redis() -> None:
        redis_proxy.stop() if failure == "stopped" else redis_proxy.freeze()

    async def scenario() -> tuple[LatestRates, float, LatestRates]:
        redis = build_redis(proxy_settings)
        cache = LatestCache(redis, proxy_settings)
        loop = asyncio.get_running_loop()

        async def load_usd() -> LatestRates:
            if moment == "writing":
                break_redis()
            return answer("USD")

        async def load_eur() -> LatestRates:
            return answer("EUR")

        try:
            await redis.ping()  # Opens the pool's only connection.
            if moment == "reading":
                break_redis()
            started = loop.time()
            during = await cache.get_or_load(LatestFilters(base="USD"), load_usd)
            seconds = loop.time() - started
            redis_proxy.start() if failure == "stopped" else redis_proxy.thaw()
            # A late reply about USD must not be read as the answer for EUR.
            await cache.get_or_load(LatestFilters(base="EUR"), load_eur)
            after = await cache.get_or_load(LatestFilters(base="EUR"), load_usd)
        finally:
            await close_redis(redis)
        return during, seconds, after

    with caplog.at_level(logging.WARNING):
        during, seconds, after = asyncio.run(scenario())

    assert during == answer("USD")
    assert seconds < TIMEOUT_SECONDS + 0.3
    assert after == answer("EUR")
    assert caplog.text.count("Rate cache not") == 1
    assert "127.0.0.1" not in caplog.text


def test_renewing_the_cache_reports_whether_it_worked(redis_proxy, proxy_settings):
    assert start_new_version(proxy_settings) is True
    redis_proxy.stop()
    assert start_new_version(proxy_settings) is False
