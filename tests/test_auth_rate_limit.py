"""Login and registration limits for each client IP address, with real Redis."""

import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import delete, func, select
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.config import get_settings
from app.db import build_engine, get_transactor
from app.main import app
from app.models import User
from app.redis_client import get_redis
from tests.conftest import _test_database_url, redis_for_one_request

LOGIN_URL = "/api/v1/auth/login"
REGISTER_URL = "/api/v1/auth/register"
PASSWORD = "correct-horse-battery-staple"

# Addresses reserved for documentation, so they belong to nobody.
CLIENT = "203.0.113.7"
OTHER_CLIENT = "203.0.113.8"
PROXY = "10.0.0.5"
TRUSTED_PROXIES = "10.0.0.0/8"


def from_ip(address: str) -> TestClient:
    """A client that connects directly from this address."""
    return TestClient(app, client=(address, 50000))


def through_proxy(peer: str, forwarded_for: str, **other_headers: str) -> TestClient:
    """A client behind Uvicorn's real proxy handling, as in production."""
    return TestClient(
        ProxyHeadersMiddleware(app, trusted_hosts=TRUSTED_PROXIES),
        client=(peer, 50000),
        headers={"X-Forwarded-For": forwarded_for, **other_headers},
    )


def log_in(client: TestClient, email: str = "nobody@example.com", password=PASSWORD):
    return client.post(LOGIN_URL, json={"email": email, "password": password})


def register(client: TestClient, email: str | None = None):
    email = email or f"{uuid.uuid4().hex}@example.com"
    return client.post(REGISTER_URL, json={"email": email, "password": PASSWORD})


def attempt_login(client: TestClient):
    """An invalid attempt. It counts like any other, but skips the slow hashing."""
    return client.post(LOGIN_URL, json={})


def remaining(response) -> int:
    return int(response.headers["X-RateLimit-Remaining"])


def assert_refused(response, limit: int, window_seconds: int) -> None:
    assert response.status_code == 429
    assert response.headers["X-RateLimit-Limit"] == str(limit)
    assert response.headers["X-RateLimit-Remaining"] == "0"
    retry_after = int(response.headers["Retry-After"])
    assert window_seconds - 30 <= retry_after <= window_seconds
    error = response.json()["error"]
    assert set(error) == {"code", "message", "details", "request_id"}
    assert error["code"] == "RATE_LIMIT_EXCEEDED"
    assert error["request_id"] == response.headers["X-Request-ID"]
    assert CLIENT not in response.text


@pytest.fixture
def counters(real_redis_client, redis_command):
    """The names of the counters in Redis. Using this also turns on real counting."""
    return lambda: {name.decode() for name in redis_command("KEYS", "*")}


# The limits


def test_the_11th_login_in_a_minute_is_refused(counters):
    client = from_ip(CLIENT)
    assert register(client, "owner@example.com").status_code == 201

    for number in range(1, 11):
        response = log_in(client, "owner@example.com", "wrong-password")
        assert response.status_code == 401
        assert response.headers["X-RateLimit-Limit"] == "10"
        assert remaining(response) == 10 - number

    # Even the right password is refused now, so guessing cannot continue.
    assert_refused(log_in(client, "owner@example.com"), limit=10, window_seconds=60)


def test_the_6th_registration_in_an_hour_is_refused(counters, db_connection):
    client = from_ip(CLIENT)

    for number in range(1, 6):
        response = register(client)
        assert response.status_code == 201
        assert response.headers["X-RateLimit-Limit"] == "5"
        assert remaining(response) == 5 - number

    refused = register(client, "sixth@example.com")

    assert_refused(refused, limit=5, window_seconds=3600)
    assert not db_connection.scalar(
        select(User.id).where(User.email == "sixth@example.com")
    )


def test_every_kind_of_attempt_counts(counters):
    client = from_ip(CLIENT)
    created = register(client, "owner@example.com")
    duplicate = register(client, "owner@example.com")
    too_short = client.post(
        REGISTER_URL, json={"email": "new@example.com", "password": "short"}
    )
    assert [r.status_code for r in (created, duplicate, too_short)] == [201, 409, 422]
    assert [remaining(r) for r in (created, duplicate, too_short)] == [4, 3, 2]

    right = log_in(client, "owner@example.com")
    wrong = log_in(client, "owner@example.com", "wrong-password")
    unknown = log_in(client, "unknown@example.com")
    invalid = client.post(LOGIN_URL, json={})
    assert [r.status_code for r in (right, wrong, unknown, invalid)] == [
        200,
        401,
        401,
        422,
    ]
    assert [remaining(r) for r in (right, wrong, unknown, invalid)] == [9, 8, 7, 6]


def test_each_address_and_each_route_has_its_own_counter(counters):
    log_in(from_ip(CLIENT))
    log_in(from_ip(OTHER_CLIENT))
    register(from_ip(CLIENT))

    assert counters() == {
        f"birr:login:{CLIENT}",
        f"birr:login:{OTHER_CLIENT}",
        f"birr:register:{CLIENT}",
    }


def test_refresh_and_logout_are_not_limited(counters):
    client = from_ip(CLIENT)

    for path in ("refresh", "logout"):
        response = client.post(
            f"/api/v1/auth/{path}", json={"refresh_token": "made-up"}
        )
        assert response.status_code == 401
        assert "X-RateLimit-Limit" not in response.headers

    assert counters() == set()


def test_the_limits_can_be_changed(counters):
    settings = app.dependency_overrides[get_settings]()
    changed = settings.model_copy(
        update={"login_attempts_per_minute": 1, "registration_attempts_per_hour": 2}
    )
    app.dependency_overrides[get_settings] = lambda: changed
    client = from_ip(CLIENT)

    assert [log_in(client).status_code for _ in range(2)] == [401, 429]
    assert [register(client).status_code for _ in range(3)] == [201, 201, 429]


@pytest.mark.parametrize(
    ("send", "counter", "limit"),
    [(log_in, "birr:login:", 10), (register, "birr:register:", 5)],
    ids=["login", "register"],
)
def test_attempts_are_allowed_again_after_retry_after(
    counters, redis_command, send, counter, limit
):
    # A used-up limit with 1.2 seconds left.
    redis_command("SET", counter + CLIENT, str(limit), "PX", "1200")
    client = from_ip(CLIENT)

    refused = send(client)
    assert refused.status_code == 429
    time.sleep(int(refused.headers["Retry-After"]))

    assert remaining(send(client)) == limit - 1


# A refused attempt must cost almost nothing


@pytest.mark.parametrize("reason", ["over-the-limit", "redis-down"])
@pytest.mark.parametrize(
    ("send", "counter"),
    [(log_in, "birr:login:"), (register, "birr:register:")],
    ids=["login", "register"],
)
def test_a_refused_attempt_uses_no_database_or_password_hashing(
    counters, redis_command, monkeypatch, test_settings, reason, send, counter
):
    used: list[str] = []

    def transaction():
        used.append("database")
        return nullcontext()

    app.dependency_overrides[get_transactor] = lambda: transaction
    monkeypatch.setattr("app.auth.verify_password", lambda *a: used.append("hash"))
    monkeypatch.setattr("app.auth.hash_password", lambda *a: used.append("hash"))
    if reason == "over-the-limit":
        redis_command("SET", counter + CLIENT, "100", "EX", "60")
    else:
        # Nothing listens at the address in test_settings.
        app.dependency_overrides[get_settings] = lambda: test_settings

    response = send(from_ip(CLIENT))

    assert response.status_code == (429 if reason == "over-the-limit" else 503)
    assert used == []


# Attempts that arrive together, with real commits


@pytest.fixture
def committing(redis_url, test_settings):
    """Each request has its own database transaction and Redis connection."""
    engine = build_engine(_test_database_url())
    settings = test_settings.model_copy(update={"redis_url": SecretStr(redis_url)})
    domain = f"{uuid.uuid4().hex}.example.com"

    app.dependency_overrides[get_transactor] = lambda: engine.begin
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_redis] = redis_for_one_request
    try:
        yield engine, domain
    finally:
        app.dependency_overrides.clear()
        with engine.begin() as connection:
            connection.execute(delete(User).where(User.email.endswith(f"@{domain}")))
        engine.dispose()


def test_simultaneous_registrations_create_only_5_accounts(committing):
    engine, domain = committing

    with ThreadPoolExecutor(max_workers=15) as pool:
        responses = list(
            pool.map(
                lambda n: register(from_ip(CLIENT), f"user{n}@{domain}"), range(15)
            )
        )

    assert sorted(r.status_code for r in responses) == [201] * 5 + [429] * 10
    with engine.connect() as connection:
        accounts = connection.scalar(
            select(func.count())
            .select_from(User)
            .where(User.email.endswith(f"@{domain}"))
        )
    assert accounts == 5


def test_simultaneous_logins_allow_only_10_guesses(committing):
    with ThreadPoolExecutor(max_workers=25) as pool:
        responses = list(pool.map(lambda _: log_in(from_ip(CLIENT)), range(25)))

    assert sorted(r.status_code for r in responses) == [401] * 10 + [429] * 15


# Whose address is counted


def test_an_untrusted_client_cannot_choose_its_address(counters):
    for number in range(10):
        fake = f"198.51.100.{number}"
        attempt_login(through_proxy(CLIENT, fake))

    assert counters() == {f"birr:login:{CLIENT}"}
    assert attempt_login(through_proxy(CLIENT, "198.51.100.99")).status_code == 429


def test_a_client_behind_the_proxy_cannot_choose_its_address(counters):
    # The proxy adds the real address on the right of whatever the client sent.
    for number in range(10):
        attempt_login(through_proxy(PROXY, f"198.51.100.{number}, {CLIENT}"))

    assert counters() == {f"birr:login:{CLIENT}"}
    refused = attempt_login(through_proxy(PROXY, f"198.51.100.99, {CLIENT}"))
    assert refused.status_code == 429


def test_clients_behind_the_same_proxy_are_counted_separately(counters):
    attempt_login(through_proxy(PROXY, CLIENT))
    attempt_login(
        through_proxy(PROXY, f"{OTHER_CLIENT}, 10.0.0.9")
    )  # Two trusted proxies.

    assert counters() == {f"birr:login:{CLIENT}", f"birr:login:{OTHER_CLIENT}"}


def test_other_address_headers_are_ignored(counters):
    fake = "198.51.100.1"
    client = from_ip(CLIENT)
    client.headers.update(
        {
            "CF-Connecting-IP": fake,
            "True-Client-IP": fake,
            "X-Real-IP": fake,
            "Forwarded": f"for={fake}",
        }
    )

    attempt_login(client)

    assert counters() == {f"birr:login:{CLIENT}"}


@pytest.mark.parametrize(
    ("address", "counted_as"),
    [
        ("2001:db8:1:2::1", "2001:db8:1:2::/64"),
        ("2001:db8:1:2:ffff:ffff:ffff:ffff", "2001:db8:1:2::/64"),
        ("2001:db8:1:3::1", "2001:db8:1:3::/64"),
        (f"::ffff:{CLIENT}", CLIENT),
        ("fe80::1%eth0", "fe80::/64"),
        ("not-an-address", "unknown"),
        ("x" * 5000, "unknown"),  # Never a huge name in Redis.
        ("", "unknown"),
    ],
)
def test_how_an_address_is_counted(counters, address, counted_as):
    # Anyone with an IPv6 /64 network can use a new address for every attempt.
    attempt_login(from_ip(address))

    assert counters() == {f"birr:login:{counted_as}"}


# Behind Cloudflare, which puts the caller's address in CF-Connecting-IP

HEADER = "CF-Connecting-IP"
FAKE = "198.51.100.1"


@pytest.fixture
def behind_cloudflare(counters):
    settings = app.dependency_overrides[get_settings]()
    changed = settings.model_copy(update={"client_ip_header": HEADER})
    app.dependency_overrides[get_settings] = lambda: changed
    return counters


def render_setting(name: str) -> str:
    """The value that render.yaml really uses, so these tests cannot differ from it."""
    blueprint = (Path(__file__).parent.parent / "render.yaml").read_text()
    [value] = re.findall(rf'- key: {name}\n +value: "?([^"\n]+)', blueprint)
    return value


def from_render(headers: list[tuple[str, str]], peer: str = "127.0.0.1") -> TestClient:
    """A request as Render's last proxy passes it on. Every such peer is private."""
    client = TestClient(
        ProxyHeadersMiddleware(
            app, trusted_hosts=render_setting("FORWARDED_ALLOW_IPS")
        ),
        client=(peer, 50000),
    )
    client.headers = [*client.headers.multi_items(), *headers]
    return client


def test_cloudflares_header_decides_and_a_forged_list_changes_nothing(
    behind_cloudflare,
):
    for number in range(10):
        chain = f"198.51.100.{number}, {CLIENT}, 172.70.1.2, 10.1.2.3"
        client = from_render([("X-Forwarded-For", chain), (HEADER, CLIENT)])
        assert remaining(attempt_login(client)) == 9 - number

    assert behind_cloudflare() == {f"birr:login:{CLIENT}"}
    client = from_render([("X-Forwarded-For", f"{FAKE}, 10.1.2.3"), (HEADER, CLIENT)])
    assert attempt_login(client).status_code == 429
    other = from_render([("X-Forwarded-For", "10.1.2.3"), (HEADER, OTHER_CLIENT)])
    assert remaining(attempt_login(other)) == 9


def test_a_caller_on_cloudflares_own_network_cannot_forge_an_address(
    behind_cloudflare,
):
    # Trusting Cloudflare's address ranges in X-Forwarded-For would believe FAKE.
    worker = "2a06:98c0:3600::103"
    chain = f"{FAKE}, {worker}, 172.70.1.2, 10.1.2.3"

    attempt_login(from_render([("X-Forwarded-For", chain), (HEADER, worker)]))

    assert behind_cloudflare() == {"birr:login:2a06:98c0:3600::/64"}


def test_a_direct_caller_cannot_use_cloudflares_header(behind_cloudflare):
    client = from_ip(CLIENT)
    client.headers[HEADER] = FAKE

    attempt_login(client)

    assert behind_cloudflare() == {f"birr:login:{CLIENT}"}


@pytest.mark.parametrize(
    ("headers", "counted_as"),
    [
        ([], "127.0.0.1"),
        ([(HEADER, CLIENT), (HEADER, FAKE)], "127.0.0.1"),
        ([(HEADER, f"{FAKE}, {CLIENT}")], "unknown"),
        ([(HEADER, "not-an-address")], "unknown"),
        ([(HEADER, "")], "unknown"),
    ],
    ids=["missing", "twice", "a list", "no address", "empty"],
)
def test_an_unexpected_header_means_a_shared_limit_not_a_missing_one(
    behind_cloudflare, headers, counted_as
):
    # The caller also tries X-Forwarded-For, which must never be used instead.
    attempt_login(from_render([("X-Forwarded-For", FAKE), *headers]))

    assert behind_cloudflare() == {f"birr:login:{counted_as}"}


@pytest.mark.parametrize("peer", ["127.0.0.1", "10.0.0.9"])
def test_known_limit_the_header_is_believed_from_every_private_address(
    behind_cloudflare, peer
):
    """Not wanted, but true: the app cannot see whether Cloudflare sent the header.

    Only Cloudflare, in front of the host, stops a fake one. If this test ever fails,
    the app has learned to tell them apart, so update docs/DEPLOYMENT.md.
    """
    attempt_login(
        from_render([("X-Forwarded-For", "10.9.9.9"), (HEADER, FAKE)], peer=peer)
    )

    assert behind_cloudflare() == {f"birr:login:{FAKE}"}


def test_registration_uses_the_same_address(behind_cloudflare):
    client = from_render([("X-Forwarded-For", f"{FAKE}, 10.1.2.3"), (HEADER, CLIENT)])

    client.post(REGISTER_URL, json={})

    assert behind_cloudflare() == {f"birr:register:{CLIENT}"}
