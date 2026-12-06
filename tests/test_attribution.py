"""Every response with rates credits their source, word for word."""

from datetime import date

import pytest
from sqlalchemy import select

from app.models import Source

ROUTES_WITH_RATES = [
    "/api/v1/rates/latest",
    "/api/v1/rates/latest?base=USD&source=nbe",
    "/api/v1/rates/historical?base=USD",
    "/api/v1/convert?from=USD&to=ETB&amount=1",
    "/api/v1/convert?from=ETB&to=USD&amount=1",
]


@pytest.fixture
def nbe_credit(db_connection) -> str:
    return db_connection.scalar(select(Source.attribution).where(Source.id == "nbe"))


@pytest.mark.parametrize("path", ROUTES_WITH_RATES)
def test_responses_with_rates_include_the_full_credit(
    client_with_db, save_rates, nbe_credit, path
):
    save_rates(("USD", "160", date(2026, 1, 6)))

    response = client_with_db.get(path)

    assert response.status_code == 200
    assert response.json()["meta"]["attribution"] == nbe_credit


@pytest.mark.parametrize(
    "path",
    ["/api/v1/rates/latest", "/api/v1/rates/historical?base=USD"],
)
def test_an_empty_list_still_includes_the_credit(
    client_with_db, save_rates, nbe_credit, path
):
    response = client_with_db.get(path)

    assert response.json()["data"] == []
    assert response.json()["meta"]["attribution"] == nbe_credit


def test_the_credit_matches_the_design(nbe_credit):
    # The exact wording from API_DESIGN.md section 2. If NBE's notice changes,
    # update the design, a new migration and this test together.
    assert nbe_credit == (
        "Rates: National Bank of Ethiopia (NBE), via Frankfurter (frankfurter.dev). "
        'NBE\'s website shows "Copyright © 2025 NBE". '
        "Birr FX API is independent and is not endorsed by NBE."
    )
