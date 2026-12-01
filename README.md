# Birr FX API

REST API for Ethiopian Birr exchange rates with JWT authentication, API key management, Redis rate limiting and OpenAPI docs.

> **Status: in development.** The project is in its planning stage, so there is nothing to run yet. The features below are planned.

## Planned for version 1

- Latest daily reference rates, each with its date and source
- Conversion between Birr and supported currencies
- Paginated rate history
- User accounts and revocable API keys
- A request limit for each API key
- A daily rate import

The API will not move money, trade currency or provide a bank's selling price. Bank transaction rates may differ from its reference rates.

## Planned stack

Python 3.12+, FastAPI, PostgreSQL, SQLAlchemy, Alembic, Redis, Docker Compose, pytest, Ruff and GitHub Actions.

## Data source

The planned source is the National Bank of Ethiopia feed on [Frankfurter](https://frankfurter.dev). Its license and the bank's terms will be checked before any rates are published.
