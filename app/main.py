from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, status
from pydantic import BaseModel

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


app = FastAPI(title="Birr FX API", version="0.1.0", lifespan=lifespan)
install_error_handling(app)
app.include_router(auth.router)
app.include_router(catalog.router)
app.include_router(rates.router)

CheckResult = Literal["ok", "unavailable"]


class HealthData(BaseModel):
    status: CheckResult
    checks: dict[str, CheckResult]


class LivenessData(BaseModel):
    status: Literal["ok"]


@app.get("/api/v1/health/live")
async def get_liveness() -> Envelope[LivenessData]:
    """Check only that the API itself is running.

    It uses no worker thread, database or Redis, so it answers even while they are
    down or busy. Restarting the API would not repair them.
    """
    return envelope(LivenessData(status="ok"))


# Readiness and health are the same check. /health came first, so it stays.
@app.get(
    "/api/v1/health/ready",
    responses={503: {"description": "A required service is down"}},
)
@app.get(
    "/api/v1/health",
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
