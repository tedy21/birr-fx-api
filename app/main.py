from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.config import get_settings


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    get_settings()  # Stop startup if a setting is missing or invalid.
    yield


app = FastAPI(title="Birr FX API", version="0.1.0", lifespan=lifespan)


@app.get("/api/v1/health")
def get_health() -> dict[str, str]:
    """Check that the API is running."""
    return {"status": "ok"}
