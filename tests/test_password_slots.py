"""Only a few passwords may be hashed at once, and waiting must cost almost nothing."""

import asyncio
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import OperationalError

from app.config import Settings
from app.db import get_engine
from app.errors import ApiError
from app.password_slots import run_in_password_slot

LOGIN_URL = "/api/v1/auth/login"
REGISTER_URL = "/api/v1/auth/register"
MANY = {
    "LOGIN_ATTEMPTS_PER_MINUTE": "100000",
    "REGISTRATION_ATTEMPTS_PER_HOUR": "100000",
}
ACCOUNT = {"email": "nobody@example.com", "password": "wrong-password"}


class SlowHashing:
    """Stands in for Argon2: it records how many hashes run at once, and can block."""

    def __init__(self) -> None:
        self.running = self.most_at_once = 0
        self.may_finish = threading.Event()
        self._lock = threading.Lock()

    def __call__(self, *args) -> bool:
        with self._lock:
            self.running += 1
            self.most_at_once = max(self.most_at_once, self.running)
        self.may_finish.wait(timeout=10)
        with self._lock:
            self.running -= 1
        return False

    def wait_until_running(self, number: int) -> None:
        deadline = time.monotonic() + 5
        while self.running < number:
            assert time.monotonic() < deadline, f"Only {self.running} hashes started"
            time.sleep(0.01)


@pytest.fixture
def hashing(monkeypatch) -> SlowHashing:
    slow = SlowHashing()
    monkeypatch.setattr("app.auth.verify_password", slow)
    return slow


@pytest.mark.parametrize("limit", [1, 4])
def test_a_burst_of_logins_never_hashes_more_than_the_limit(start_app, hashing, limit):
    with start_app(**MANY, PASSWORD_HASHES_AT_ONCE=str(limit)) as client:
        with ThreadPoolExecutor(max_workers=30) as pool:
            sent = [
                pool.submit(client.post, LOGIN_URL, json=ACCOUNT) for _ in range(30)
            ]
            hashing.wait_until_running(limit)
            time.sleep(0.3)  # Enough for a wrong extra one to start too.
            hashing.may_finish.set()
            statuses = Counter(s.result().status_code for s in sent)

    assert hashing.most_at_once == limit
    assert statuses == {401: 30}  # The others waited, and none was lost.


def test_registration_and_login_share_the_limit(start_app, monkeypatch, hashing):
    def refuse_to_save(*args):
        hashing()
        raise ApiError(409, "EMAIL_ALREADY_REGISTERED", "Not saved by this test.")

    monkeypatch.setattr("app.auth.hash_password", refuse_to_save)
    with start_app(**MANY, PASSWORD_HASHES_AT_ONCE="2") as client:
        with ThreadPoolExecutor(max_workers=12) as pool:
            sent = [
                pool.submit(client.post, url, json=ACCOUNT)
                for url in [LOGIN_URL, REGISTER_URL] * 6
            ]
            hashing.wait_until_running(2)
            time.sleep(0.3)
            hashing.may_finish.set()
            statuses = Counter(s.result().status_code for s in sent)

    assert hashing.most_at_once == 2
    assert statuses == {401: 6, 409: 6}


def test_waiting_logins_do_not_slow_down_other_routes(start_app, hashing, keys):
    """60 is more than the 40 worker threads and the 15 database connections."""
    with start_app(**MANY) as client:
        with ThreadPoolExecutor(max_workers=60) as pool:
            sent = [
                pool.submit(client.post, LOGIN_URL, json=ACCOUNT) for _ in range(60)
            ]
            hashing.wait_until_running(4)
            time.sleep(0.3)

            assert get_engine().pool.checkedout() == 4
            started = time.monotonic()
            response = client.get("/api/v1/currencies", headers={"X-API-Key": keys[0]})
            assert response.status_code == 200
            assert time.monotonic() - started < 1

            hashing.may_finish.set()
            assert {s.result().status_code for s in sent} == {401}


def test_waiting_too_long_returns_503_and_later_logins_work(
    start_app, hashing, monkeypatch
):
    monkeypatch.setattr("app.password_slots.WAIT_SECONDS", 0.3)
    with start_app(**MANY, PASSWORD_HASHES_AT_ONCE="1") as client:
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(client.post, LOGIN_URL, json=ACCOUNT)
            hashing.wait_until_running(1)

            refused = client.post(LOGIN_URL, json=ACCOUNT)

            assert refused.status_code == 503
            assert refused.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
            assert ACCOUNT["email"] not in refused.text
            hashing.may_finish.set()
            assert first.result().status_code == 401
        assert client.post(LOGIN_URL, json=ACCOUNT).status_code == 401


def test_failed_logins_give_their_slot_back(start_app, monkeypatch):
    def fail(*args):
        raise OperationalError("SELECT 1", {}, Exception("made up"))

    with start_app(**MANY, PASSWORD_HASHES_AT_ONCE="1") as client:
        with monkeypatch.context() as patch:
            patch.setattr("app.auth.verify_password", fail)
            for _ in range(3):
                assert client.post(LOGIN_URL, json=ACCOUNT).status_code == 503
        assert client.post(LOGIN_URL, json=ACCOUNT).status_code == 401


def test_invalid_input_needs_no_slot(start_app, hashing):
    with start_app(**MANY, PASSWORD_HASHES_AT_ONCE="1") as client:
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(client.post, LOGIN_URL, json=ACCOUNT)
            hashing.wait_until_running(1)
            started = time.monotonic()

            assert client.post(LOGIN_URL, json={}).status_code == 422

            assert time.monotonic() - started < 1
            hashing.may_finish.set()
            first.result()


def test_a_cancelled_request_keeps_its_slot_until_its_hash_ends(test_settings):
    settings = test_settings.model_copy(update={"password_hashes_at_once": 1})
    slow = SlowHashing()

    async def scenario() -> None:
        first = asyncio.create_task(run_in_password_slot(settings, slow))
        await asyncio.to_thread(slow.wait_until_running, 1)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        # A thread cannot be stopped, so its memory is still in use.
        second = asyncio.create_task(run_in_password_slot(settings, slow))
        await asyncio.sleep(0.2)
        assert slow.running == 1
        assert not second.done()

        slow.may_finish.set()
        async with asyncio.timeout(2):
            await second
        assert slow.most_at_once == 1

    asyncio.run(scenario())


def test_a_request_cancelled_while_waiting_takes_no_slot(test_settings):
    settings = test_settings.model_copy(update={"password_hashes_at_once": 1})
    slow = SlowHashing()

    async def scenario() -> None:
        first = asyncio.create_task(run_in_password_slot(settings, slow))
        await asyncio.to_thread(slow.wait_until_running, 1)
        waiting = asyncio.create_task(
            run_in_password_slot(settings, lambda: pytest.fail("It was cancelled"))
        )
        await asyncio.sleep(0.05)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting

        slow.may_finish.set()
        async with asyncio.timeout(2):
            await first
            await run_in_password_slot(settings, lambda: None)

    asyncio.run(scenario())


@pytest.mark.parametrize("value", ["0", "-1", "33", "many"])
def test_the_limit_cannot_be_turned_off(monkeypatch, test_settings, value):
    monkeypatch.setenv("PASSWORD_HASHES_AT_ONCE", value)
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            database_url="postgresql://unused",
            redis_url="redis://unused",
            jwt_secret="test-only-secret-that-is-long-enough",
            rates_source_url="https://feed.example/rates",
        )
