# Birr FX API

**REST API for Ethiopian Birr exchange rates: reference rates, currency conversion and rate history, with API-key access and per-key rate limits.**

[![CI](https://github.com/tedy21/birr-fx-api/actions/workflows/ci.yml/badge.svg)](https://github.com/tedy21/birr-fx-api/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![Docker](https://img.shields.io/badge/Docker%20Compose-2496ED?logo=docker&logoColor=white)
![Status](https://img.shields.io/badge/status-in%20development-orange)

> **Status: in development.** The API supports currency and source catalogs, NBE reference rate imports, latest and historical rates, conversion, import freshness, account sign-in, revocable API keys, and per-key Redis rate limits.

## What's built so far

- **FastAPI app** with versioned liveness and readiness endpoints and auto-generated OpenAPI docs at `/docs`
- **Fail-fast configuration**: the app refuses to start if a required setting is missing or invalid (for example, a JWT secret shorter than 32 characters)
- **Secrets that never leak**: settings are typed as `SecretStr`, and validation errors never echo secret values. Tests assert this.
- **Docker Compose stack** with PostgreSQL 17 and Redis 8, health checks, and startup ordering. All ports are bound to `127.0.0.1` only.
- **Production-minded image**: slim Python base, cached dependency layer, locked installs with `uv`, and a non-root user
- **CI on every push**: Ruff lint, Ruff format check and pytest, with GitHub Actions pinned to commit SHAs and credentials not persisted
- **Reference rate API**: PostgreSQL-backed rate history, import records, currency/source catalogs, conversion, and source freshness status
- **Account sign-in**: password registration and login, rotating refresh tokens with replay revocation, and session logout
- **API key access**: keys can be created and revoked by account holders; data endpoints require an active `X-API-Key` and enforce a shared Redis limit (60 requests per minute by default)
- **Safe when Redis fails**: limited routes return 503 within a fixed time instead of hanging or skipping the limit, and work again as soon as Redis does
- **Cached latest rates**: `/rates/latest` is cached in Redis for 5 minutes and renewed as soon as an import saves new rates; if the cache fails, PostgreSQL answers

## Roadmap

- [x] Project skeleton, settings validation, health check
- [x] Docker Compose stack (API, PostgreSQL, Redis)
- [x] CI: lint, format check, tests
- [x] Database schema and migrations (SQLAlchemy + Alembic)
- [x] NBE reference rate importer (safe to rerun; a daily job is prepared in `render.yaml`)
- [x] Latest rates, with source, rate type, date and fetch time
- [x] Conversion between Birr and supported foreign currencies
- [x] Paginated rate history
- [x] Import status and data-freshness endpoint
- [x] User accounts (JWT) and revocable API key management
- [x] Per-key rate limiting with Redis

**Out of scope:** moving money, trading currency, and individual banks' rates. NBE rates are for reference only, and bank transaction rates may differ.

## Tech stack

| Area | Tools |
|---|---|
| API | Python 3.12, FastAPI, Pydantic Settings, Uvicorn |
| Data | PostgreSQL, SQLAlchemy, Alembic, Redis |
| Tooling | uv, Ruff, pytest |
| Delivery | Docker, Docker Compose, GitHub Actions |

## Getting started

**Prerequisites:** Docker with Compose, or Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
cp .env.example .env
# Fill in POSTGRES_PASSWORD and JWT_SECRET (.env.example shows how to generate them)
```

### Run with Docker

```bash
docker compose up --build --detach
docker compose run --rm api /code/.venv/bin/alembic upgrade head   # create the tables
curl http://127.0.0.1:8000/api/v1/health   # "status":"ok" for the database and Redis
```

Interactive API docs: <http://127.0.0.1:8000/docs> (Swagger UI) and <http://127.0.0.1:8000/redoc> (ReDoc).

For a step-by-step walkthrough (register, log in, create an API key, and call `/api/v1/convert`), see [docs/QUICKSTART.md](docs/QUICKSTART.md).

### Run locally

```bash
uv sync
docker compose up -d db redis            # start the database and cache only
uv run uvicorn app.main:app --reload
```

### Test and lint

```bash
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

Without `TEST_DATABASE_URL` and `TEST_REDIS_URL`, `pytest` skips every test that needs PostgreSQL or Redis. [CI](.github/workflows/ci.yml) shows how to set them. Use a separate, migrated database, because the tests empty its rate tables.

## Architecture

- **API (`app/`)**: FastAPI application with liveness (`/api/v1/health/live`) and readiness (`/api/v1/health/ready`, `/api/v1/health`) probes, JWT account auth (`/api/v1/auth/*`), and `X-API-Key` protected rate/catalog endpoints.
- **PostgreSQL (`migrations/`)**: Stores currencies, sources, `rate_observations` (with uniqueness and decimal precision), `import_runs`, users, rotating refresh-token families, and SHA-256 hashed API keys.
- **Redis**: Enforces atomic fixed-window rate limits per API key and per client IP/network (failing closed with `503` during outages) and caches `/api/v1/rates/latest` for 5 minutes (bumping the cache version when an import saves new rates).
- **Daily importer (`app/importer.py`)**: Fetches NBE reference rates via Frankfurter in a single transaction, skips duplicates, records conflicts without overwriting saved rates, and updates `/api/v1/sources/nbe/status`.

## Limits

| Resource | Default limit | Notes |
|---|---|---|
| Data endpoints (`X-API-Key`) | 60 requests / minute per key | Returns `X-RateLimit-Limit`, `X-RateLimit-Remaining`, and `429` with `Retry-After` |
| Active API keys | 3 per account | Revoked and expired keys do not count |
| Login attempts | 10 / minute per IP (or `/64` IPv6) | Bounded by `4` concurrent Argon2id hashes |
| Registration attempts | 5 / hour per IP (or `/64` IPv6) | Bounded by `4` concurrent Argon2id hashes |
| Access / refresh tokens | 15 minutes / 7 days | Refresh tokens rotate on use; reuse revokes the family |
| `/api/v1/rates/historical` | 50 items default, 200 max | `offset` capped at PostgreSQL `BIGINT` max |
| `/api/v1/rates/latest` cache | 5 minutes | Renewed immediately after an import saves new rates |

## Deployment

The API is prepared for Render but **not deployed yet** (live link will be added after deployment). [render.yaml](render.yaml) describes the services, and [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) has the steps and the checks that must pass before launch.

## Project structure

```
app/
  main.py        FastAPI app, lifespan and routes
  config.py      typed, validated settings
tests/           pytest suite
compose.yaml     API + PostgreSQL + Redis
Dockerfile       non-root production image, also for migrations and the import
migrations/      database changes (Alembic)
render.yaml      services for deployment on Render
.github/workflows/ci.yml
```

## Data source

The importer fetches rates from the [National Bank of Ethiopia](https://nbe.gov.et/exchange/indicatives-rates/), via [Frankfurter](https://frankfurter.dev).

> **Reference rates disclaimer:** These are National Bank of Ethiopia (NBE) reference rates for informational use only. Individual banks' buying and selling rates may differ.
>
> Rates: National Bank of Ethiopia (NBE), via Frankfurter (frankfurter.dev). NBE's website shows "Copyright © 2025 NBE". Birr FX API is independent and is not endorsed by NBE.

Permission to republish NBE's rates has not been confirmed. The terms will be checked again before any rates are made public.

The current code, tests and docs contain no real NBE rates: every rate in them is made up. Earlier commits quoted one real USD/ETB rate and its reverse, and both are still in the Git history.

## Author

**Tewodros Genetu**: [GitHub](https://github.com/tedy21) · [LinkedIn](https://www.linkedin.com/in/tewodros-genetu)
