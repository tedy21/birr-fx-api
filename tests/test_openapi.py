"""OpenAPI schema, /docs, and /redoc checks."""

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_docs_and_redoc_render():
    assert client.get("/docs").status_code == 200
    assert client.get("/redoc").status_code == 200


def test_openapi_includes_disclaimer_tags_and_examples():
    response = client.get("/openapi.json")
    assert response.status_code == 200
    spec = response.json()

    description = spec["info"]["description"]
    assert "reference rates" in description.lower()
    assert "bank" in description.lower()

    tag_names = [tag["name"] for tag in spec["tags"]]
    assert tag_names == ["health", "auth", "catalog", "rates"]

    schemas = spec["components"]["schemas"]
    for name in (
        "RegisterIn",
        "LoginIn",
        "ApiKeyIn",
        "RefreshIn",
        "UserOut",
        "TokenPairOut",
        "ApiKeyOut",
        "CreatedApiKeyOut",
        "CurrencyOut",
        "SourceOut",
        "SourceStatus",
        "RateOut",
        "ConversionOut",
        "HealthData",
        "LivenessData",
    ):
        assert schemas[name].get("examples"), f"{name} is missing OpenAPI examples"
