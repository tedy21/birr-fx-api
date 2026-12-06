import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.config import get_settings
from app.db import get_connection
from app.main import app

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

    app.dependency_overrides[get_connection] = database_down
    app.dependency_overrides[get_settings] = lambda: test_settings
    try:
        response = TestClient(app).get(path)
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert "secret-db-host" not in response.text
