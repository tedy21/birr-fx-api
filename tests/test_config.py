import pytest
from pydantic import ValidationError

from app.config import Settings

# Made-up values, used only in tests.
VALID_SETTINGS = {
    "DATABASE_URL": "postgresql+psycopg://user:test-password@localhost/test",
    "REDIS_URL": "redis://localhost:6379/0",
    "JWT_SECRET": "test-only-secret-that-is-long-enough",
    "RATES_SOURCE_URL": "https://example.com/rates",
}


@pytest.fixture(autouse=True)
def valid_environment(monkeypatch):
    for name, value in VALID_SETTINGS.items():
        monkeypatch.setenv(name, value)


def load_settings():
    return Settings(_env_file=None)  # Ignore the developer's own .env file.


def test_loads_settings_from_environment():
    settings = load_settings()

    assert settings.jwt_secret.get_secret_value() == VALID_SETTINGS["JWT_SECRET"]
    assert str(settings.rates_source_url) == VALID_SETTINGS["RATES_SOURCE_URL"]


@pytest.mark.parametrize("name", VALID_SETTINGS)
def test_missing_setting_is_rejected_without_showing_secrets(monkeypatch, name):
    monkeypatch.delenv(name)

    with pytest.raises(ValidationError) as error:
        load_settings()

    assert error.value.errors()[0]["loc"] == (name.lower(),)
    assert VALID_SETTINGS["JWT_SECRET"] not in str(error.value)
    assert "test-password" not in str(error.value)


def test_short_jwt_secret_is_rejected_without_showing_it(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "too-short-secret")

    with pytest.raises(ValidationError) as error:
        load_settings()

    assert "too-short-secret" not in str(error.value)


def test_secrets_are_hidden_when_settings_are_printed():
    text = repr(load_settings())

    assert VALID_SETTINGS["JWT_SECRET"] not in text
    assert "test-password" not in text


def test_login_and_registration_limits_have_safe_defaults(monkeypatch):
    settings = load_settings()
    assert settings.login_attempts_per_minute == 10
    assert settings.registration_attempts_per_hour == 5

    monkeypatch.setenv("LOGIN_ATTEMPTS_PER_MINUTE", "0")
    with pytest.raises(ValidationError):
        load_settings()


def test_database_time_limits_have_safe_defaults():
    settings = load_settings()

    assert settings.database_pool_timeout_seconds == 5
    assert settings.database_statement_timeout_seconds == 5


@pytest.mark.parametrize(
    "name", ["DATABASE_POOL_TIMEOUT_SECONDS", "DATABASE_STATEMENT_TIMEOUT_SECONDS"]
)
# 0.0001 would be rounded to 0 milliseconds, which means "no limit".
@pytest.mark.parametrize("value", ["0", "0.0001", "-1", "31", "inf", "nan", "", "no"])
def test_waiting_for_the_database_can_never_be_unlimited(monkeypatch, name, value):
    monkeypatch.setenv(name, value)

    with pytest.raises(ValidationError):
        load_settings()


def test_redis_time_limits_have_safe_defaults():
    settings = load_settings()

    assert settings.redis_connect_timeout_seconds == 1.5
    assert settings.redis_command_timeout_seconds == 1.0
    assert settings.redis_deadline_seconds == 2.5
    assert settings.redis_max_connections == 20


@pytest.mark.parametrize(
    "name", ["REDIS_CONNECT_TIMEOUT_SECONDS", "REDIS_COMMAND_TIMEOUT_SECONDS"]
)
@pytest.mark.parametrize("value", ["0", "-1", "11", "inf", "nan", "", "none"])
def test_waiting_for_redis_can_never_be_unlimited(monkeypatch, name, value):
    monkeypatch.setenv(name, value)

    with pytest.raises(ValidationError):
        load_settings()


@pytest.mark.parametrize(
    "url",
    [
        "redis://localhost",
        "redis://localhost:6379/15",
        "rediss://default:p%40ss%2Fword@redis.example:6380/0",
        "redis://[::1]:6379/0",
    ],
)
def test_redis_addresses_that_are_accepted(monkeypatch, url):
    monkeypatch.setenv("REDIS_URL", url)

    assert load_settings().redis_url.get_secret_value() == url


@pytest.mark.parametrize(
    "url",
    [
        "http://:hidden-word@localhost:6379/0",
        "unix://:hidden-word@/run/redis.sock",
        "redis://:hidden-word@:6379/0",
        "redis://:hidden-word@localhost:not-a-port/0",
        "redis://:hidden-word@localhost:6379/cache",
        # These would switch off the time limit and the TLS certificate check.
        "redis://:hidden-word@localhost:6379/0?socket_timeout=9999",
        "rediss://:hidden-word@localhost:6379/0?ssl_cert_reqs=none",
        # Unencoded characters that end the host name too early.
        "redis://:hidden-word#x@localhost:6379/0",
        "redis://:hidden-word/x@localhost:6379/0",
    ],
)
def test_an_unclear_redis_address_stops_startup_without_showing_it(monkeypatch, url):
    monkeypatch.setenv("REDIS_URL", url)

    with pytest.raises(ValidationError) as error:
        load_settings()

    assert error.value.errors()[0]["loc"] == ("redis_url",)
    assert "hidden-word" not in str(error.value)


@pytest.mark.parametrize(
    "value", ["127.0.0.1", "10.0.0.0/8", "10.0.0.5, 172.16.0.0/12,2001:db8::/32"]
)
def test_named_proxies_can_be_trusted(monkeypatch, value):
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", value)

    assert load_settings().forwarded_allow_ips == value


@pytest.mark.parametrize(
    "value",
    ["*", "10.0.0.5,*", "0.0.0.0/0", "::/0", "", "my-proxy", "10.0.0.1/8", "10.0.0.5,"],
)
def test_trusting_every_or_an_unclear_proxy_stops_startup(monkeypatch, value):
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", value)

    with pytest.raises(ValidationError) as error:
        load_settings()

    assert error.value.errors()[0]["loc"] == ("forwarded_allow_ips",)


@pytest.mark.parametrize(
    "value",
    [None, "127.0.0.1", "::1", "192.0.2.1,10.0.0.0/8", "128.0.0.0/1", "8.0.0.0/5"],
)
def test_cloudflares_header_and_a_trusted_private_proxy_stop_startup(
    monkeypatch, value
):
    monkeypatch.setenv("CLIENT_IP_HEADER", "CF-Connecting-IP")
    if value is not None:  # The default also trusts this computer.
        monkeypatch.setenv("FORWARDED_ALLOW_IPS", value)

    with pytest.raises(ValidationError, match="FORWARDED_ALLOW_IPS"):
        load_settings()


def test_cloudflares_header_is_accepted_without_a_trusted_private_proxy(monkeypatch):
    monkeypatch.setenv("CLIENT_IP_HEADER", "CF-Connecting-IP")
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "192.0.2.1")

    assert load_settings().client_ip_header == "CF-Connecting-IP"


def test_no_client_address_header_is_trusted_by_default():
    assert Settings(_env_file=None).client_ip_header is None


@pytest.mark.parametrize("value", ["X-Forwarded-For", "X-Real-IP", "*", ""])
def test_only_cloudflares_address_header_can_be_trusted(monkeypatch, value):
    monkeypatch.setenv("CLIENT_IP_HEADER", value)

    with pytest.raises(ValidationError):
        Settings(_env_file=None)
