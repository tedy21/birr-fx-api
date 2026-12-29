import ipaddress
import re
from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, HttpUrl, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Used only inside a computer or a host's own network, never by a public caller.
PRIVATE_NETWORKS = [
    ipaddress.ip_network(network)
    for network in (
        "127.0.0.0/8",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "::1/128",
        "fc00::/7",
    )
]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        hide_input_in_errors=True,
    )

    database_url: SecretStr = Field(min_length=1)
    # How long to wait for a free connection, and how long one SQL statement may run,
    # in seconds. Neither can be 0, which PostgreSQL reads as "no limit".
    database_pool_timeout_seconds: float = Field(default=5.0, ge=0.1, le=30)
    database_statement_timeout_seconds: float = Field(default=5.0, ge=0.1, le=30)
    redis_url: SecretStr = Field(min_length=1)
    # How long to wait for Redis, in seconds. The upper limits are there so that a
    # typing mistake cannot make requests wait for minutes.
    redis_connect_timeout_seconds: float = Field(default=1.5, gt=0, le=10)
    redis_command_timeout_seconds: float = Field(default=1.0, gt=0, le=10)
    redis_max_connections: int = Field(default=20, ge=1, le=1000)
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
    # How many passwords one running app hashes at the same moment. Each one needs
    # 64 MiB, so without a limit a few logins could use up all the memory.
    password_hashes_at_once: int = Field(default=4, ge=1, le=32)
    # Uvicorn reads this variable itself, to decide which proxies may tell it the
    # client's IP address. It is here only so that an unsafe value stops startup.
    forwarded_allow_ips: str = "127.0.0.1,::1"
    # Set this only where every public request passes through Cloudflare, which puts
    # the caller's address in this header. Anywhere else, callers could fake it. The app
    # cannot check this by itself.
    client_ip_header: Literal["CF-Connecting-IP"] | None = None

    @property
    def redis_deadline_seconds(self) -> float:
        """The longest that one request may spend on Redis, whatever goes wrong."""
        return self.redis_connect_timeout_seconds + self.redis_command_timeout_seconds

    @field_validator("redis_url")
    @classmethod
    def _require_a_plain_redis_url(cls, value: SecretStr) -> SecretStr:
        """Stop startup if the Redis client would misread the address.

        Options after a "?" are refused, because they silently replace the
        timeouts above and can turn off TLS certificate checks.
        """
        try:
            url = urlsplit(value.get_secret_value())
            is_plain = (
                url.scheme in {"redis", "rediss"}
                and bool(url.hostname)
                and url.port != 0  # Reading an invalid port raises ValueError.
                and re.fullmatch(r"(/[0-9]*)?", url.path) is not None
                and not url.query
                and not url.fragment
            )
        except ValueError:
            is_plain = False
        if not is_plain:
            # Never repeat any part of the address: it can hold a password.
            raise ValueError(
                "Must look like redis://user:password@host:6379/0, or rediss:// for"
                " TLS, with no ?options. Percent-encode special characters in the"
                " password"
            )
        return value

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

    @model_validator(mode="after")
    def _use_only_one_way_to_find_the_caller(self) -> "Settings":
        """With Cloudflare's header, refuse to trust X-Forwarded-For as well.

        Callers can write X-Forwarded-For. If Uvicorn believed it, a caller without
        Cloudflare's header would be counted under any address they like.
        """
        if self.client_ip_header is None:
            return self
        for item in self.forwarded_allow_ips.split(","):
            trusted = ipaddress.ip_network(item.strip())
            if any(
                trusted.version == private.version and trusted.overlaps(private)
                for private in PRIVATE_NETWORKS
            ):
                raise ValueError(
                    "With CLIENT_IP_HEADER, FORWARDED_ALLOW_IPS must not include a"
                    " private address. Use 192.0.2.1, which no proxy can have"
                )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
