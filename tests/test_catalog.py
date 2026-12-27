from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete
from sqlalchemy.exc import OperationalError

from app.config import get_settings
from app.db import get_connector
from app.main import app
from app.models import Currency, ImportRun, RateObservation, Source

NBE_CREDIT = (
    "Rates: National Bank of Ethiopia (NBE), via Frankfurter (frankfurter.dev). "
    'NBE\'s website shows "Copyright © 2025 NBE". '
    "Birr FX API is independent and is not endorsed by NBE."
)


def test_lists_currencies_sorted_by_code(client_with_db):
    response = client_with_db.get("/api/v1/currencies")

    assert response.status_code == 200
    currencies = response.json()["data"]
    codes = [currency["code"] for currency in currencies]
    assert codes == sorted(codes)
    assert len(codes) == 20  # 19 foreign currencies and ETB.
    assert {"code": "JPY", "name": "Japanese Yen", "minor_units": 0} in currencies


def test_lists_the_nbe_source_with_its_credit(client_with_db):
    response = client_with_db.get("/api/v1/sources")

    assert response.status_code == 200
    assert response.json()["data"] == [
        {
            "id": "nbe",
            "name": "National Bank of Ethiopia",
            "url": "https://nbe.gov.et/exchange/indicatives-rates/",
            "attribution": NBE_CREDIT,
        }
    ]


@pytest.mark.parametrize(
    ("path", "fields"),
    [
        ("/api/v1/currencies", {"code", "name", "minor_units"}),
        ("/api/v1/sources", {"id", "name", "url", "attribution"}),
    ],
)
def test_lists_use_the_standard_envelope(client_with_db, path, fields):
    response = client_with_db.get(path)

    body = response.json()
    assert set(body) == {"data", "meta"}
    assert set(body["meta"]) == {"timestamp"}
    assert datetime.fromisoformat(body["meta"]["timestamp"]).utcoffset().seconds == 0
    assert body["data"]
    assert all(set(item) == fields for item in body["data"])
    assert response.headers["X-Request-ID"].startswith("req_")


def test_every_currency_has_valid_minor_units(client_with_db):
    currencies = client_with_db.get("/api/v1/currencies").json()["data"]

    assert all(len(currency["code"]) == 3 for currency in currencies)
    assert all(currency["code"].isupper() for currency in currencies)
    assert all(currency["minor_units"] in {0, 2, 3} for currency in currencies)
    assert {"code": "ETB", "name": "Ethiopian Birr", "minor_units": 2} in currencies


@pytest.mark.parametrize("path", ["/api/v1/currencies", "/api/v1/sources"])
def test_empty_tables_return_an_empty_list(client_with_db, db_connection, path):
    # Rates and imports point at currencies and sources, so remove them first.
    # The test transaction undoes all of this afterwards.
    for model in (RateObservation, ImportRun, Currency, Source):
        db_connection.execute(delete(model))

    response = client_with_db.get(path)

    assert response.status_code == 200
    assert response.json()["data"] == []


@pytest.mark.parametrize("path", ["/api/v1/currencies", "/api/v1/sources"])
@pytest.mark.parametrize("key", [None, "birr_not-a-real-key"], ids=["missing", "wrong"])
def test_lists_require_a_valid_api_key(client_with_db, rate_limit_calls, path, key):
    headers = {} if key is None else {"X-API-Key": key}
    # A new client, so the default valid key is not sent.
    response = TestClient(app).get(path, headers=headers)

    assert response.status_code == 401
    error = response.json()["error"]
    assert error["code"] == "INVALID_API_KEY"
    assert error["request_id"] == response.headers["X-Request-ID"]
    assert "data" not in response.json()
    assert rate_limit_calls == []


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/currencies",
        "/api/v1/sources",
        "/api/v1/sources/nbe/status",
        "/api/v1/rates/latest",
        "/api/v1/rates/historical?base=USD",
        "/api/v1/convert?from=USD&to=ETB&amount=1",
    ],
)
def test_returns_503_when_the_database_is_down(path, test_settings):
    def database_down():
        raise OperationalError("SELECT 1", {}, Exception("host=secret-db-host"))

    app.dependency_overrides[get_connector] = lambda: database_down
    app.dependency_overrides[get_settings] = lambda: test_settings
    try:
        response = TestClient(app).get(path, headers={"X-API-Key": "birr_any"})
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert "secret-db-host" not in response.text
