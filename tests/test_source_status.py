from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, insert

from app.main import app
from app.models import ImportRun, RateObservation, Source
from app.source_status import addis_ababa_date, is_stale, today_in_addis_ababa

URL = "/api/v1/sources/nbe/status"
TODAY = date(2026, 1, 12)


# Working out staleness, without a database


@pytest.mark.parametrize(
    ("latest", "expected"),
    [
        (None, True),  # No rates at all.
        (TODAY, False),
        (TODAY - timedelta(days=4), False),  # Exactly at the limit.
        (TODAY - timedelta(days=5), True),  # One day past it.
    ],
)
def test_is_stale_after_more_than_the_limit(latest, expected):
    assert is_stale(latest, TODAY, after_days=4) is expected


def test_the_date_comes_from_addis_ababa_not_utc():
    # 22:00 UTC on 6 January is 01:00 on 7 January in Addis Ababa.
    assert addis_ababa_date(datetime(2026, 1, 6, 22, 0, tzinfo=UTC)) == date(2026, 1, 7)


# The route


@pytest.fixture
def status_of(client_with_db, save_rates, db_connection):
    """Start with no rates or imports, and fix today's date.

    Asking for save_rates is enough to clear the rates.
    """
    db_connection.execute(delete(ImportRun))
    app.dependency_overrides[today_in_addis_ababa] = lambda: TODAY

    def get(url: str = URL):
        return client_with_db.get(url)

    return get


@pytest.fixture
def save_run(db_connection):
    def save(status: str, started_at: datetime) -> None:
        finished = None if status == "running" else started_at + timedelta(minutes=1)
        db_connection.execute(
            insert(ImportRun).values(
                source_id="nbe",
                status=status,
                started_at=started_at,
                finished_at=finished,
                error_code="feed_timeout" if status == "failed" else None,
            )
        )

    return save


def at(day: int, hour: int = 8) -> datetime:
    return datetime(2026, 1, day, hour, 0, tzinfo=UTC)


def test_a_source_never_imported_is_stale(status_of):
    response = status_of()

    assert response.status_code == 200
    assert response.json()["data"] == {
        "source_id": "nbe",
        "last_attempt_at": None,
        "last_success_at": None,
        "last_status": None,
        "latest_effective_date": None,
        "is_stale": True,
    }


def test_shows_the_newest_attempt_and_the_newest_success(status_of, save_run):
    save_run("success", at(10))
    save_run("failed", at(11))

    data = status_of().json()["data"]

    assert data["last_status"] == "failed"
    assert data["last_attempt_at"] == "2026-01-11T08:00:00Z"
    assert data["last_success_at"] == "2026-01-10T08:01:00Z"  # When it finished.


def test_an_import_with_conflicts_counts_as_a_success(status_of, save_run):
    save_run("success_with_conflicts", at(11))

    data = status_of().json()["data"]

    assert data["last_success_at"] == "2026-01-11T08:01:00Z"


def test_shows_an_import_that_is_still_running(status_of, save_run):
    save_run("success", at(11))
    save_run("running", at(12))

    data = status_of().json()["data"]

    assert (data["last_status"], data["last_attempt_at"]) == (
        "running",
        "2026-01-12T08:00:00Z",
    )


@pytest.mark.parametrize(("days_old", "stale"), [(4, False), (5, True)])
def test_is_stale_when_the_newest_rate_is_too_old(
    status_of, save_rates, days_old, stale
):
    newest = TODAY - timedelta(days=days_old)
    save_rates(("USD", "160", newest - timedelta(days=1)), ("EUR", "180", newest))

    data = status_of().json()["data"]

    assert data["latest_effective_date"] == newest.isoformat()
    assert data["is_stale"] is stale


def test_failing_imports_leave_old_rates_stale(status_of, save_rates, save_run):
    # The usual way a source goes stale: the last good import was a while ago
    # and every import since has failed.
    save_rates(("USD", "160", date(2026, 1, 2)))
    save_run("success", at(3))
    save_run("failed", at(11))
    save_run("failed", at(12))

    data = status_of().json()["data"]

    assert data["last_status"] == "failed"
    assert data["last_success_at"] == "2026-01-03T08:01:00Z"
    assert data["latest_effective_date"] == "2026-01-02"
    assert data["is_stale"] is True


def test_the_limit_comes_from_settings(status_of, save_rates, test_settings):
    test_settings.source_stale_after_days = 10
    save_rates(("USD", "160", TODAY - timedelta(days=7)))

    assert status_of().json()["data"]["is_stale"] is False


def test_an_unknown_source_returns_404(status_of):
    response = status_of("/api/v1/sources/some_bank/status")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "SOURCE_NOT_FOUND"


def test_a_badly_formed_source_id_returns_422(status_of):
    response = status_of("/api/v1/sources/NBE/status")

    assert response.status_code == 422
    assert response.json()["error"]["details"]["fields"][0]["field"] == "path.source_id"


def test_uses_the_standard_envelope_without_a_rates_credit(status_of):
    response = status_of()

    body = response.json()
    assert set(body) == {"data", "meta"}
    # No rates are returned, so there is no credit to show (design section 6).
    assert set(body["meta"]) == {"timestamp"}
    assert datetime.fromisoformat(body["meta"]["timestamp"]).utcoffset().seconds == 0
    assert response.headers["X-Request-ID"].startswith("req_")


def test_never_shows_import_error_details(status_of, save_run):
    save_run("failed", at(11))

    response = status_of()

    assert response.json()["data"]["last_status"] == "failed"
    assert "feed_timeout" not in response.text


def test_another_sources_imports_and_rates_are_not_counted(
    status_of, save_rates, save_run, db_connection
):
    save_rates(("USD", "160", date(2026, 1, 2)))
    save_run("success", at(3))
    # A made-up second source with newer rates and imports.
    db_connection.execute(
        insert(Source).values(
            id="test_bank",
            name="Test Bank",
            url="https://bank.example/rates",
            attribution="Rates: Test Bank. Made up for automated tests only.",
        )
    )
    db_connection.execute(
        insert(ImportRun).values(
            source_id="test_bank",
            status="failed",
            started_at=at(12),
            finished_at=at(12, hour=9),
            error_code="feed_timeout",
        )
    )
    db_connection.execute(
        insert(RateObservation).values(
            source_id="test_bank",
            base_currency="USD",
            quote_currency="ETB",
            rate_type="CASH",
            side="BUYING",
            rate="159",
            effective_date=TODAY,
            fetched_at=at(12),
        )
    )

    nbe = status_of().json()["data"]
    bank = status_of("/api/v1/sources/test_bank/status").json()["data"]

    assert (nbe["last_status"], nbe["latest_effective_date"]) == (
        "success",
        "2026-01-02",
    )
    assert nbe["is_stale"] is True
    assert (bank["last_status"], bank["last_success_at"]) == ("failed", None)
    assert (bank["latest_effective_date"], bank["is_stale"]) == ("2026-01-12", False)


def test_is_worked_out_again_on_every_request(status_of, save_rates):
    save_rates(("USD", "160", TODAY - timedelta(days=10)))
    before = status_of().json()["data"]

    save_rates(("USD", "161", TODAY))
    after = status_of().json()["data"]

    assert (before["is_stale"], after["is_stale"]) == (True, False)
    assert after["latest_effective_date"] == TODAY.isoformat()


def test_a_new_day_can_make_a_source_stale(status_of, save_rates):
    save_rates(("USD", "160", TODAY - timedelta(days=4)))
    assert status_of().json()["data"]["is_stale"] is False

    app.dependency_overrides[today_in_addis_ababa] = lambda: TODAY + timedelta(days=1)

    assert status_of().json()["data"]["is_stale"] is True


@pytest.mark.parametrize("key", [None, "birr_not-a-real-key"], ids=["missing", "wrong"])
def test_requires_a_valid_api_key(status_of, rate_limit_calls, key):
    headers = {} if key is None else {"X-API-Key": key}

    # A new client, so the default valid key is not sent.
    response = TestClient(app).get(URL, headers=headers)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_API_KEY"
    assert "is_stale" not in response.text
    assert rate_limit_calls == []
