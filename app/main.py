from fastapi import FastAPI

app = FastAPI(title="Birr FX API", version="0.1.0")


@app.get("/api/v1/health")
def get_health() -> dict[str, str]:
    """Check that the API is running."""
    return {"status": "ok"}
