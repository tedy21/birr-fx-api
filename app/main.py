from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, status
from pydantic import BaseModel

from app.config import get_settings
from app.db import check_database, get_engine
from app.errors import ApiError, install_error_handling
from app.responses import Envelope, envelope
from app.routes import auth, catalog, rates


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    get_settings()  # Stop startup if a setting is missing or invalid.
    yield
    get_engine().dispose()  # Close pooled database connections on shutdown.


app = FastAPI(title="Birr FX API", version="0.1.0", lifespan=lifespan)
install_error_handling(app)
app.include_router(auth.router)
app.include_router(catalog.router)
app.include_router(rates.router)

CheckResult = Literal["ok", "unavailable"]


class HealthData(BaseModel):
    status: CheckResult
    checks: dict[str, CheckResult]


@app.get(
    "/api/v1/health",
    responses={503: {"description": "A required service is down"}},
)
def get_health(
    database_ok: Annotated[bool, Depends(check_database)],
) -> Envelope[HealthData]:
    """Check that the API is running and can reach PostgreSQL."""
    if not database_ok:
        raise ApiError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "SERVICE_UNAVAILABLE",
            "A required service is unavailable.",
            {"checks": {"database": "unavailable"}},
        )
    return envelope(HealthData(status="ok", checks={"database": "ok"}))
