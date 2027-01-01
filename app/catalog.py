"""Read the supported currencies and rate sources. No HTTP code here."""

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Connection, select

from app.models import Currency, Source


class CurrencyOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [{"code": "USD", "name": "US Dollar", "minor_units": 2}]
        }
    )

    code: str
    name: str
    minor_units: int


class SourceOut(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "id": "nbe",
                    "name": "National Bank of Ethiopia",
                    "url": "https://nbe.gov.et/exchange/indicatives-rates/",
                    "attribution": (
                        "Rates: National Bank of Ethiopia (NBE), "
                        "via Frankfurter (frankfurter.dev)"
                    ),
                }
            ]
        }
    )

    id: str
    name: str
    url: str
    attribution: str


def list_currencies(connection: Connection) -> list[CurrencyOut]:
    query = select(Currency.code, Currency.name, Currency.minor_units).order_by(
        Currency.code
    )
    return [CurrencyOut(**row._mapping) for row in connection.execute(query)]


def list_sources(connection: Connection) -> list[SourceOut]:
    query = select(Source.id, Source.name, Source.url, Source.attribution).order_by(
        Source.id
    )
    return [SourceOut(**row._mapping) for row in connection.execute(query)]
