# Birr FX API

REST API for Ethiopian Birr exchange rates with JWT authentication, API key management, Redis rate limiting and OpenAPI docs.

> **Status: in development.** The project is in its planning stage, so there is nothing to run yet. The features below are planned.

## Planned for version 1

- Latest daily reference rates from the National Bank of Ethiopia (NBE)
- Each rate's source, type, date and fetch time, with the source credited
- Conversion between Birr and supported foreign currencies
- Paginated rate history
- Import status and data freshness
- User accounts and revocable API keys
- A request limit for each API key
- A daily rate import

The API will not move money, trade currency or provide individual banks' rates. NBE rates are for reference, and bank transaction rates may differ.

## Planned stack

Python 3.12+, FastAPI, PostgreSQL, SQLAlchemy, Alembic, Redis, Docker Compose, pytest, Ruff and GitHub Actions.

## Data source

The API will use reference rates from the [National Bank of Ethiopia](https://nbe.gov.et/exchange/indicatives-rates/), through [Frankfurter](https://frankfurter.dev). This is a learning and portfolio project.

> Rates: National Bank of Ethiopia (NBE), via Frankfurter (frankfurter.dev). NBE's website shows "Copyright © 2025 NBE". Birr FX API is independent and is not endorsed by NBE.

Permission to republish NBE's rates has not been confirmed. The terms will be checked again before any rates are made public. This repository will not contain real rate data.
