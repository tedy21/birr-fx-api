from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Response, status
from pydantic import BaseModel

from app.config import get_settings
from app.db import check_database, get_engine


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    get_settings()  # Stop startup if a setting is missing or invalid.
    yield
    get_engine().dispose()  # Close pooled database connections on shutdown.


app = FastAPI(title="Birr FX API", version="0.1.0", lifespan=lifespan)

CheckResult = Literal["ok", "unavailable"]


class HealthResponse(BaseModel):
    status: CheckResult
    checks: dict[str, CheckResult]


@app.get(
    "/api/v1/health",
    responses={503: {"model": HealthResponse, "description": "A service is down"}},
)
def get_health(
    response: Response,
    database_ok: Annotated[bool, Depends(check_database)],
) -> HealthResponse:
    """Check that the API is running and can reach PostgreSQL."""
    if not database_ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return HealthResponse(status="unavailable", checks={"database": "unavailable"})
    return HealthResponse(status="ok", checks={"database": "ok"})
