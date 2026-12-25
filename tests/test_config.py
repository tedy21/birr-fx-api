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
