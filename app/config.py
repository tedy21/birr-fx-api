from functools import lru_cache

from pydantic import Field, HttpUrl, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        hide_input_in_errors=True,
    )

    database_url: SecretStr = Field(min_length=1)
    redis_url: SecretStr = Field(min_length=1)
    jwt_secret: SecretStr = Field(min_length=32)
    rates_source_url: HttpUrl
    # A source is stale if its newest rate is more than this many days old.
    # 4 allows for weekends and some holidays, when NBE publishes no rates.
    source_stale_after_days: int = Field(default=4, ge=1)
    access_token_ttl_minutes: int = Field(default=15, ge=1)
    refresh_token_ttl_days: int = Field(default=7, ge=1)
    api_key_requests_per_minute: int = Field(default=60, ge=1)


@lru_cache
def get_settings() -> Settings:
    return Settings()
