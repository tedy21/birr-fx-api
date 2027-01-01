from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, status
from pydantic import BaseModel, ConfigDict

from app.config import get_settings
from app.db import check_database, get_engine
from app.errors import ApiError, install_error_handling
from app.redis_client import build_redis, check_redis, close_redis
from app.responses import Envelope, envelope
from app.routes import auth, catalog, rates


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()  # Stop startup if a setting is missing or invalid.
    # This opens no connection, so the app also starts while Redis is down.
    app.state.redis = build_redis(settings)
    try:
        yield
    finally:  # Close pooled connections on shutdown, after the last request.
        await close_redis(app.state.redis)
        get_engine().dispose()


API_DESCRIPTION = """\
REST API for Ethiopian Birr (ETB) exchange rates: latest reference rates,
currency conversion, and paginated rate history.

### Reference rates disclaimer
All rates are **National Bank of Ethiopia (NBE) reference rates** sourced via
[Frankfurter](https://frankfurter.dev). Reference rates are for informational use
only; individual banks' buying and selling rates may differ. Birr FX API is
independent and is not endorsed by NBE.

### Authentication & limits
- **Account & key management** (`/api/v1/auth/*`): register and log in to
  receive a 15-minute `access_token` (`Authorization: Bearer <token>`) and a
  7-day rotating `refresh_token`.
- **Data endpoints** (`/api/v1/currencies`, `/sources`, `/rates/*`, `/convert`):
  require an active `X-API-Key` header. Accounts may hold up to **3 active
  keys**, each limited to **60 requests per minute**.
"""

OPENAPI_TAGS = [
    {"name": "health", "description": "Liveness and readiness checks."},
    {
        "name": "auth",
        "description": "Account registration, login, token refresh, and API keys.",
    },
    {
        "name": "catalog",
        "description": "Supported currencies, rate sources, and import freshness.",
    },
    {
        "name": "rates",
        "description": "Latest rates, rate history, and currency conversion.",
    },
]

app = FastAPI(
    title="Birr FX API",
    version="0.1.0",
    description=API_DESCRIPTION,
    openapi_tags=OPENAPI_TAGS,
    lifespan=lifespan,
)
install_error_handling(app)
app.include_router(auth.router)
app.include_router(catalog.router)
app.include_router(rates.router)

CheckResult = Literal["ok", "unavailable"]


class HealthData(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "status": "ok",
                    "checks": {"database": "ok", "redis": "ok"},
                }
            ]
        }
    )

    status: CheckResult
    checks: dict[str, CheckResult]


class LivenessData(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"status": "ok"}]})

    status: Literal["ok"]


@app.get("/api/v1/health/live", tags=["health"])
async def get_liveness() -> Envelope[LivenessData]:
    """Check only that the API itself is running.

    It uses no worker thread, database or Redis, so it answers even while they are
    down or busy. Restarting the API would not repair them.
    """
    return envelope(LivenessData(status="ok"))


# Readiness and health are the same check. /health came first, so it stays.
@app.get(
    "/api/v1/health/ready",
    tags=["health"],
    responses={503: {"description": "A required service is down"}},
)
@app.get(
    "/api/v1/health",
    tags=["health"],
    responses={503: {"description": "A required service is down"}},
)
def get_health(
    database_ok: Annotated[bool, Depends(check_database)],
    redis_ok: Annotated[bool, Depends(check_redis)],
) -> Envelope[HealthData]:
    """Check that the API can do its work.

    PostgreSQL must have every migration, and Redis must be able to save.

    Never use it to decide whether to restart the API. See get_liveness.
    """
    checks: dict[str, CheckResult] = {
        "database": "ok" if database_ok else "unavailable",
        "redis": "ok" if redis_ok else "unavailable",
    }
    if not (database_ok and redis_ok):
        raise ApiError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "SERVICE_UNAVAILABLE",
            "A required service is unavailable.",
            {"checks": checks},
        )
    return envelope(HealthData(status="ok", checks=checks))
