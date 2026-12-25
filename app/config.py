import ipaddress
from functools import lru_cache

from pydantic import Field, HttpUrl, SecretStr, field_validator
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
    # Both are counted for each client IP address.
    login_attempts_per_minute: int = Field(default=10, ge=1)
    registration_attempts_per_hour: int = Field(default=5, ge=1)
    # Uvicorn reads this variable itself, to decide which proxies may tell it the
    # client's IP address. It is here only so that an unsafe value stops startup.
    forwarded_allow_ips: str = "127.0.0.1,::1"

    @field_validator("forwarded_allow_ips")
    @classmethod
    def _trust_only_named_proxies(cls, value: str) -> str:
        """Refuse "*", which lets anyone fake an address and avoid the IP limits.

        Some hosts set it by default, such as Render for its Python runtime.
        """
        for item in value.split(","):
            try:
                network = ipaddress.ip_network(item.strip())
            except ValueError:
                network = None
            if network is None or network.prefixlen == 0:
                raise ValueError(
                    "Must list the proxies' IP addresses or networks, separated by"
                    " commas. It cannot trust every address"
                )
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
