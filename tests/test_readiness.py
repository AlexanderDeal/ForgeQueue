"""Checks on /ready, which says whether the API can reach what it needs.

/health only says the process is running. /ready is what deploys wait for,
so a version that cannot reach PostgreSQL or Redis is rolled back.
"""

import socket
import threading
import time
from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.engine import URL

from app.main import app, get_readiness_checks
from app.readiness import CHECK_TIMEOUT_SECONDS, PostgresCheck, RedisCheck

client = TestClient(app)


@pytest.fixture
def checks() -> Iterator[dict[str, Callable[[], bool]]]:
    installed: dict[str, Callable[[], bool]] = {}
    app.dependency_overrides[get_readiness_checks] = lambda: installed
    yield installed
    app.dependency_overrides.clear()


def test_ready_when_every_dependency_answers(checks: dict) -> None:
    checks.update(postgres=lambda: True, redis=lambda: True)
    response = client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "checks": {"postgres": "ok", "redis": "ok"},
    }


@pytest.mark.parametrize("down", ["postgres", "redis"])
def test_not_ready_names_the_dependency_that_is_down(checks: dict, down: str) -> None:
    checks.update(postgres=lambda: True, redis=lambda: True)
    checks[down] = lambda: False
    response = client.get("/ready")
    assert response.status_code == 503
    assert response.json()["status"] == "not ready"
    assert response.json()["checks"][down] == "unavailable"


def test_a_check_that_raises_counts_as_down_and_stays_private(checks: dict) -> None:
    def broken() -> bool:
        raise RuntimeError("password authentication failed for user secret-name")

    checks.update(postgres=broken, redis=lambda: True)
    response = client.get("/ready")
    assert response.status_code == 503
    # The details go to the log. The response is public.
    assert "secret-name" not in response.text
    assert response.json()["checks"] == {"postgres": "unavailable", "redis": "ok"}


def test_checks_run_at_the_same_time(checks: dict) -> None:
    def slow() -> bool:
        time.sleep(0.5)
        return True

    checks.update(postgres=slow, redis=slow)
    started = time.monotonic()
    client.get("/ready")
    assert time.monotonic() - started < 0.9


def test_answers_within_a_deadline_whatever_a_check_does(checks: dict) -> None:
    # A stopped container's name takes Docker 4 seconds to reject, before any
    # connection time limit starts. Nothing a check does may hold /ready up.
    stuck = threading.Event()
    checks.update(postgres=lambda: stuck.wait(30), redis=lambda: True)
    started = time.monotonic()
    response = client.get("/ready")
    stuck.set()
    assert time.monotonic() - started < CHECK_TIMEOUT_SECONDS + 1
    assert response.status_code == 503
    assert response.json()["checks"] == {"postgres": "unavailable", "redis": "ok"}


def test_health_does_not_depend_on_other_services(checks: dict) -> None:
    # A dependency outage must not look like a dead process, or something
    # might restart a healthy API and make the outage worse.
    checks.update(postgres=lambda: False, redis=lambda: False)
    assert client.get("/health").status_code == 200


@pytest.fixture
def closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def silent_port() -> Iterator[int]:
    """A server that accepts connections and never answers, like a frozen one."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    accepted: list[socket.socket] = []
    stop = threading.Event()

    def accept() -> None:
        server.settimeout(0.2)
        while not stop.is_set():
            try:
                accepted.append(server.accept()[0])
            except OSError:
                continue

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    yield server.getsockname()[1]
    stop.set()
    thread.join()
    for connection in accepted:
        connection.close()
    server.close()


def postgres_at(port: int) -> PostgresCheck:
    return PostgresCheck(
        URL.create(
            "postgresql+psycopg",
            username="nobody",
            password="unused",
            host="127.0.0.1",
            port=port,
            database="nothing",
        )
    )


def redis_at(port: int) -> RedisCheck:
    return RedisCheck(f"redis://127.0.0.1:{port}/0")


def timed(check: Callable[[], bool]) -> tuple[bool | None, float]:
    """Run check in a thread, so a missing time limit fails the test, not hangs it."""
    results: list[bool] = []
    thread = threading.Thread(target=lambda: results.append(check()), daemon=True)
    started = time.monotonic()
    thread.start()
    thread.join(CHECK_TIMEOUT_SECONDS + 3)
    return (results[0] if results else None), time.monotonic() - started


@pytest.mark.parametrize("make", [postgres_at, redis_at])
def test_unreachable_dependency_is_reported_down(closed_port: int, make) -> None:
    result, seconds = timed(make(closed_port))
    assert result is False
    assert seconds < CHECK_TIMEOUT_SECONDS + 1


@pytest.mark.parametrize("make", [postgres_at, redis_at])
def test_frozen_dependency_cannot_hang_the_check(silent_port: int, make) -> None:
    result, seconds = timed(make(silent_port))
    assert result is False
    # Without its own time limits, a check would wait for the OS, often minutes.
    assert seconds < CHECK_TIMEOUT_SECONDS + 1
