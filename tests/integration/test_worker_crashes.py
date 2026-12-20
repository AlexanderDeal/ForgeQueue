"""Kill a real worker process at each step of a job, then check the outcome.

A queue cannot promise that work runs once: a worker can die after doing the
work and before reporting it. What it can promise is an exactly-once outcome.
After recovery, every job must have:

- one final state: COMPLETED, or DEAD_LETTERED once retries are used up
- its thumbnail at its one fixed key, and no other copies
- exactly one SUCCEEDED attempt if it completed, and no attempt left open
- no more attempts than the retry limit
- nothing waiting, in progress, or unexpectedly dead-lettered in Redis

Each test starts the worker in its own process (tests/integration/
crash_worker.py), which dies at the chosen step. A worker in this process
then takes over, as a live worker would in production.
"""

import io
import os
import subprocess
import sys
import time
from pathlib import Path
from uuid import UUID

import pytest
from PIL import Image
from redis import Redis
from sqlalchemy import Engine

from app.database_job_store import DatabaseJobStore
from app.job_queue import RedisJobQueue
from app.job_service import JobService
from app.media_storage import LocalMediaStorage
from app.models import JobStatus
from app.worker import handle_message, output_key_for, poll_once
from tests.conftest import TEST_REDIS_URL_ENV
from tests.integration.crash_worker import CRASH_EXIT_CODE

ROOT = Path(__file__).resolve().parents[2]
RECLAIM_AFTER_MS = 300


@pytest.fixture
def redis_url() -> str:
    # A database of its own, because the worker uses the production key
    # names. The fixture empties only those keys.
    base = os.environ.get(TEST_REDIS_URL_ENV)
    if not base:
        pytest.skip(f"{TEST_REDIS_URL_ENV} is not set")
    return base.rsplit("/", 1)[0] + "/15"


@pytest.fixture
def redis(redis_url: str):
    client = Redis.from_url(redis_url, decode_responses=True)

    def clear() -> None:
        keys = list(client.scan_iter(match="forgequeue:*"))
        if keys:
            client.delete(*keys)

    clear()
    yield client
    clear()
    client.close()


class Harness:
    def __init__(self, engine: Engine, redis: Redis, redis_url: str, media: Path) -> None:
        self.service = JobService(DatabaseJobStore(engine))
        self.queue = RedisJobQueue(redis)
        self.storage = LocalMediaStorage(media)
        self.media = media
        self.env = {
            **os.environ,
            "FORGEQUEUE_REDIS_URL": redis_url,
            "FORGEQUEUE_STORAGE_BACKEND": "local",
            "FORGEQUEUE_MEDIA_ROOT": str(media),
            "FORGEQUEUE_RECLAIM_AFTER_MS": str(RECLAIM_AFTER_MS),
            "FORGEQUEUE_LOG_LEVEL": "WARNING",
        }

    def submit(self) -> UUID:
        image = io.BytesIO()
        Image.new("RGB", (64, 48), (30, 90, 160)).save(image, "PNG")
        job = self.service.create_job("uploads/input.png")
        self.storage.put_bytes(job.input_key, image.getvalue(), "image/png")
        self.service.queue_job(job.id)
        self.queue.enqueue(job.id)
        return job.id

    def crash(self, point: str, max_attempts: int = 3, name: str = "crasher") -> None:
        result = subprocess.run(
            [sys.executable, "-m", "tests.integration.crash_worker", point],
            cwd=ROOT,
            env={
                **self.env,
                "FORGEQUEUE_WORKER_NAME": name,
                "FORGEQUEUE_MAX_ATTEMPTS": str(max_attempts),
            },
            capture_output=True,
            text=True,
            timeout=60,
        )
        # Anything else means the worker died some other way, or never
        # reached the step.
        assert result.returncode == CRASH_EXIT_CODE, result.stderr[-2000:]

    def recover(self, job_id: UUID, max_attempts: int = 3) -> None:
        """Run a healthy worker until the job is settled and the queue is empty."""

        def handle(message) -> None:
            handle_message(
                message,
                self.service,
                self.queue,
                max_attempts,
                self.storage,
                "recovery",
                sleep=lambda seconds: None,
            )

        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            poll_once(
                self.queue, "recovery", handle, block_ms=100, reclaim_after_ms=RECLAIM_AFTER_MS
            )
            stats = self.queue.stats()
            settled = self.service.get_job(job_id).status in {
                JobStatus.COMPLETED,
                JobStatus.DEAD_LETTERED,
            }
            if settled and stats.waiting == 0 and stats.in_progress == 0:
                return
        raise AssertionError("the job was not settled within 30 seconds")

    def outcomes(self, job_id: UUID) -> list[str | None]:
        return [
            a.outcome.value if a.outcome else None for a in self.service.get_attempts(job_id)
        ]

    def assert_completed_once(self, job_id: UUID, outcomes: list[str]) -> None:
        job = self.service.get_job(job_id)
        assert job.status is JobStatus.COMPLETED
        assert job.output_key == output_key_for(job.input_key, job.id)
        assert job.error is None
        # One thumbnail, at its fixed key, and no partial copies beside it.
        assert sorted(p.name for p in (self.media / "results").iterdir()) == [
            Path(job.output_key).name
        ]
        # Exactly one success, and no attempt left open (None).
        assert self.outcomes(job_id) == outcomes
        stats = self.queue.stats()
        assert (stats.waiting, stats.in_progress, stats.dead_letters) == (0, 0, 0)


@pytest.fixture
def harness(clean_postgres: Engine, redis: Redis, redis_url: str, tmp_path: Path) -> Harness:
    return Harness(clean_postgres, redis, redis_url, tmp_path / "media")


@pytest.mark.parametrize(
    ("point", "outcomes"),
    [
        ("after_dequeue", ["SUCCEEDED"]),
        ("mid_work", ["ABANDONED", "SUCCEEDED"]),
        ("after_upload", ["ABANDONED", "SUCCEEDED"]),
        # The crashed worker did all the work and marked the job COMPLETED.
        # Its attempt should say so.
        pytest.param(
            "after_complete",
            ["SUCCEEDED"],
            marks=pytest.mark.xfail(
                strict=True,
                reason="Known bug: the job is completed and its attempt closed in "
                "separate transactions, so the attempt stays open forever",
            ),
        ),
        ("before_ack", ["SUCCEEDED"]),
        ("during_backoff", ["FAILED", "SUCCEEDED"]),
        ("after_retry_enqueue", ["FAILED", "SUCCEEDED"]),
    ],
)
def test_a_crash_at_any_step_still_completes_the_job_once(
    harness: Harness, point: str, outcomes: list[str]
) -> None:
    job_id = harness.submit()

    harness.crash(point)
    harness.recover(job_id)

    harness.assert_completed_once(job_id, outcomes)


@pytest.mark.xfail(
    strict=True,
    reason="Known bug: the retry count lives in the Redis message, so a crash "
    "before the retry is enqueued loses it",
)
def test_crashes_during_retry_back_off_cannot_exceed_the_retry_limit(
    harness: Harness,
) -> None:
    # Two attempts allowed. Each crashing worker fails an attempt and dies
    # before it can enqueue the retry.
    job_id = harness.submit()
    harness.crash("during_backoff", max_attempts=2, name="crasher-1")
    harness.crash("during_backoff", max_attempts=2, name="crasher-2")

    harness.recover(job_id, max_attempts=2)

    # Both allowed attempts failed, so the job must be dead-lettered rather
    # than given a third.
    assert harness.outcomes(job_id) == ["FAILED", "FAILED"]
    assert harness.service.get_job(job_id).status is JobStatus.DEAD_LETTERED
    stats = harness.queue.stats()
    assert (stats.waiting, stats.in_progress, stats.dead_letters) == (0, 0, 1)
