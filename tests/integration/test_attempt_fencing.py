"""The fence on attempt writes holds under real PostgreSQL concurrency.

A fenced write checks that its attempt is still open, then writes. Another
worker taking the job over must not be able to close the attempt as
ABANDONED in between. The row lock taken by the check is what prevents it;
SQLite and the in-memory store cannot show this, so it is tested here.
"""

import threading
from datetime import datetime, timezone

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app.database_job_store import DatabaseJobStore, _finish_attempt, _lock_open_attempt
from app.models import AttemptOutcome, Job

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def test_a_takeover_waits_for_a_fenced_write_already_in_progress(
    clean_postgres: Engine,
) -> None:
    store = DatabaseJobStore(clean_postgres)
    job = Job(input_key="uploads/input.png")
    store.add_job(job)
    store.start_attempt(job.id, "worker-a", T0)
    abandoned: list[int] = []

    def take_over() -> None:
        abandoned.append(store.abandon_open_attempts(job.id, T0))

    with Session(clean_postgres) as session, session.begin():
        # Worker A has passed the fence check and holds its locks.
        _lock_open_attempt(session, job.id, 1)
        taker = threading.Thread(target=take_over)
        taker.start()
        taker.join(timeout=0.5)
        assert taker.is_alive(), "the takeover did not wait for the fenced write"
        _finish_attempt(session, job.id, 1, AttemptOutcome.SUCCEEDED, T0, None)

    taker.join(timeout=5)
    # Once A commits, the attempt is closed, so there is nothing to abandon.
    assert abandoned == [0]
    [attempt] = store.list_attempts(job.id)
    assert attempt.outcome is AttemptOutcome.SUCCEEDED
