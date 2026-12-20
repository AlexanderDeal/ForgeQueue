"""Job numbers and timings for /metrics, read from a real PostgreSQL."""

import threading
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.database_models import JobAttemptRecord, JobRecord
from app.job_stats import DURATION_BUCKETS, read_job_stats

START = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def at(seconds: float) -> datetime:
    return START + timedelta(seconds=seconds)


def add_job(session: Session, status: str, created: float = 0, updated: float = 0):
    job = JobRecord(
        id=uuid4(),
        status=status,
        input_key="uploads/x.png",
        created_at=at(created),
        updated_at=at(updated),
    )
    session.add(job)
    session.flush()
    return job


def add_attempt(session, job, number, started, finished=None, outcome=None) -> None:
    session.add(
        JobAttemptRecord(
            job_id=job.id,
            attempt_number=number,
            worker="worker-a",
            started_at=at(started),
            finished_at=at(finished) if finished is not None else None,
            outcome=outcome,
        )
    )


def cumulative(values: list[float]) -> tuple[int, ...]:
    return tuple(sum(1 for v in values if v <= bound) for bound in DURATION_BUCKETS)


def test_empty_database(clean_postgres: Engine) -> None:
    stats = read_job_stats(clean_postgres)
    assert set(stats.jobs_by_status.values()) == {0}
    assert "DEAD_LETTERED" in stats.jobs_by_status
    assert stats.attempts_by_outcome == {"SUCCEEDED": 0, "FAILED": 0, "ABANDONED": 0}
    assert stats.retries == 0
    assert stats.wait.count == 0 and stats.wait.sum == 0
    assert stats.end_to_end.count == 0


def test_counts(clean_postgres: Engine) -> None:
    with Session(clean_postgres) as session, session.begin():
        done = add_job(session, "COMPLETED", 0, 5)
        add_attempt(session, done, 1, 1, 2, "FAILED")
        add_attempt(session, done, 2, 3, 4, "SUCCEEDED")
        crashed = add_job(session, "PROCESSING")
        add_attempt(session, crashed, 1, 1, 9, "ABANDONED")
        add_attempt(session, crashed, 2, 10)  # still running
        add_job(session, "QUEUED")
        add_job(session, "DEAD_LETTERED")

    stats = read_job_stats(clean_postgres)

    assert stats.jobs_by_status["COMPLETED"] == 1
    assert stats.jobs_by_status["PROCESSING"] == 1
    assert stats.jobs_by_status["QUEUED"] == 1
    assert stats.jobs_by_status["DEAD_LETTERED"] == 1
    assert stats.jobs_by_status["FAILED"] == 0
    # A running attempt has no outcome yet, so it is not counted.
    assert stats.attempts_by_outcome == {"SUCCEEDED": 1, "FAILED": 1, "ABANDONED": 1}
    # Every attempt after a job's first is a retry, the running one included.
    assert stats.retries == 2


def test_timings(clean_postgres: Engine) -> None:
    with Session(clean_postgres) as session, session.begin():
        fast = add_job(session, "COMPLETED", 0, 0.5)
        add_attempt(session, fast, 1, 0.2, 0.27, "SUCCEEDED")
        slow = add_job(session, "COMPLETED", 0, 400)
        add_attempt(session, slow, 1, 3, 5, "FAILED")
        add_attempt(session, slow, 2, 9, 399, "SUCCEEDED")
        waiting = add_job(session, "PROCESSING", 0, 0)
        add_attempt(session, waiting, 1, 40)

    stats = read_job_stats(clean_postgres)

    # Waiting: from creation to the start of the first attempt only.
    assert stats.wait.buckets == cumulative([0.2, 3, 40])
    assert stats.wait.count == 3
    assert stats.wait.sum == pytest.approx(43.2)
    # Attempt time, split by outcome. Unfinished attempts are left out, and so
    # are abandoned ones, whose finish time is when the crash was noticed.
    assert set(stats.attempt) == {"SUCCEEDED", "FAILED"}
    assert stats.attempt["SUCCEEDED"].buckets == cumulative([0.07, 390])
    assert stats.attempt["SUCCEEDED"].sum == pytest.approx(390.07)
    assert stats.attempt["FAILED"].buckets == cumulative([2])
    # End to end: from creation to completion, completed jobs only.
    assert stats.end_to_end.buckets == cumulative([0.5, 400])
    assert stats.end_to_end.count == 2


def test_gives_up_instead_of_waiting_behind_a_lock(clean_postgres: Engine) -> None:
    # A migration can lock the table. /metrics must fail fast, not hang.
    outcome: list[object] = []

    def read() -> None:
        try:
            read_job_stats(clean_postgres, timeout_ms=300)
            outcome.append("returned")
        except OperationalError as exc:
            outcome.append(exc)

    with clean_postgres.connect() as blocker:
        blocker.execute(text("LOCK TABLE jobs IN ACCESS EXCLUSIVE MODE"))
        # In a thread, so a missing time limit fails this test, not hangs it.
        reader = threading.Thread(target=read)
        reader.start()
        reader.join(2)
        gave_up_in_time = bool(outcome)
        blocker.rollback()
    reader.join()

    assert gave_up_in_time
    assert isinstance(outcome[0], OperationalError)
