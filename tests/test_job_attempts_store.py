"""Contract tests run against every JobStoreProtocol implementation.

Running the same assertions against the in-memory double and the database
store keeps the double honest: worker tests that rely on it are only
meaningful if it behaves like the real store.
"""

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine

from app.database_job_store import DatabaseJobStore
from app.database_models import Base
from app.job_store import ABANDONED_ATTEMPT_ERROR, JobStore, JobStoreProtocol
from app.models import AttemptOutcome, Job

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def as_utc(value: datetime | None) -> datetime | None:
    # SQLite drops timezone information; every stored value is UTC.
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=timezone.utc)


@pytest.fixture(params=["memory", "sqlite", "postgres"])
def store(request: pytest.FixtureRequest) -> Iterator[JobStoreProtocol]:
    if request.param == "memory":
        yield JobStore()
        return
    if request.param == "postgres":
        # Skipped unless FORGEQUEUE_TEST_DATABASE_URL is set; see conftest.py.
        yield DatabaseJobStore(request.getfixturevalue("clean_postgres"))
        return
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    yield DatabaseJobStore(engine)
    engine.dispose()


def saved_job(store: JobStoreProtocol) -> Job:
    job = Job(input_key="uploads/input.png")
    store.add_job(job)
    return job


def test_first_attempt_is_numbered_one_and_open(store: JobStoreProtocol) -> None:
    job = saved_job(store)

    attempt = store.start_attempt(job.id, "worker-a", T0)

    assert attempt.job_id == job.id
    assert attempt.attempt_number == 1
    assert attempt.worker == "worker-a"
    assert as_utc(attempt.started_at) == T0
    assert attempt.outcome is None
    assert attempt.finished_at is None


def test_start_attempt_for_unknown_job_raises_key_error(store: JobStoreProtocol) -> None:
    with pytest.raises(KeyError):
        store.start_attempt(uuid4(), "worker-a", T0)


def test_finish_attempt_records_outcome_and_error(store: JobStoreProtocol) -> None:
    job = saved_job(store)
    store.start_attempt(job.id, "worker-a", T0)

    store.finish_attempt(
        job.id, 1, AttemptOutcome.FAILED, T0 + timedelta(seconds=2), "decoder error"
    )

    [attempt] = store.list_attempts(job.id)
    assert attempt.outcome is AttemptOutcome.FAILED
    assert attempt.error == "decoder error"
    assert as_utc(attempt.finished_at) == T0 + timedelta(seconds=2)


def test_new_attempt_abandons_open_attempt(store: JobStoreProtocol) -> None:
    job = saved_job(store)
    store.start_attempt(job.id, "worker-a", T0)
    restarted_at = T0 + timedelta(minutes=1)

    second = store.start_attempt(job.id, "worker-b", restarted_at)

    first, listed_second = store.list_attempts(job.id)
    assert first.outcome is AttemptOutcome.ABANDONED
    assert first.error == ABANDONED_ATTEMPT_ERROR
    assert as_utc(first.finished_at) == restarted_at
    assert second.attempt_number == 2
    assert listed_second.worker == "worker-b"
    assert listed_second.outcome is None


def test_new_attempt_leaves_finished_attempts_unchanged(store: JobStoreProtocol) -> None:
    job = saved_job(store)
    store.start_attempt(job.id, "worker-a", T0)
    store.finish_attempt(job.id, 1, AttemptOutcome.FAILED, T0, "first error")

    store.start_attempt(job.id, "worker-a", T0 + timedelta(seconds=5))

    first, second = store.list_attempts(job.id)
    assert first.outcome is AttemptOutcome.FAILED
    assert first.error == "first error"
    assert second.attempt_number == 2


def test_attempts_are_listed_in_order_and_isolated_per_job(store: JobStoreProtocol) -> None:
    job = saved_job(store)
    other = saved_job(store)
    for offset in range(3):
        store.start_attempt(job.id, "worker-a", T0 + timedelta(seconds=offset))
    store.start_attempt(other.id, "worker-a", T0)

    assert [a.attempt_number for a in store.list_attempts(job.id)] == [1, 2, 3]
    assert [a.attempt_number for a in store.list_attempts(other.id)] == [1]


def test_job_without_attempts_has_empty_history(store: JobStoreProtocol) -> None:
    assert store.list_attempts(saved_job(store).id) == []


def test_finish_unknown_attempt_raises_key_error(store: JobStoreProtocol) -> None:
    job = saved_job(store)

    with pytest.raises(KeyError):
        store.finish_attempt(job.id, 1, AttemptOutcome.SUCCEEDED, T0)


def test_returned_attempts_do_not_alias_stored_state(store: JobStoreProtocol) -> None:
    job = saved_job(store)
    attempt = store.start_attempt(job.id, "worker-a", T0)

    attempt.outcome = AttemptOutcome.SUCCEEDED
    store.list_attempts(job.id)[0].worker = "mutated"

    [stored] = store.list_attempts(job.id)
    assert stored.outcome is None
    assert stored.worker == "worker-a"


def test_abandon_open_attempts_closes_only_open_attempts(store: JobStoreProtocol) -> None:
    job = saved_job(store)
    store.start_attempt(job.id, "worker-a", T0)
    store.finish_attempt(job.id, 1, AttemptOutcome.FAILED, T0, "first error")
    store.start_attempt(job.id, "worker-b", T0 + timedelta(seconds=5))
    abandoned_at = T0 + timedelta(minutes=1)

    abandoned = store.abandon_open_attempts(job.id, abandoned_at)

    first, second = store.list_attempts(job.id)
    assert abandoned == 1
    assert first.outcome is AttemptOutcome.FAILED
    assert second.outcome is AttemptOutcome.ABANDONED
    assert second.error == ABANDONED_ATTEMPT_ERROR
    assert as_utc(second.finished_at) == abandoned_at


def test_abandon_open_attempts_without_open_attempts_is_a_no_op(
    store: JobStoreProtocol,
) -> None:
    job = saved_job(store)
    store.start_attempt(job.id, "worker-a", T0)
    store.finish_attempt(job.id, 1, AttemptOutcome.SUCCEEDED, T0)

    assert store.abandon_open_attempts(job.id, T0) == 0
    assert store.abandon_open_attempts(saved_job(store).id, T0) == 0
    assert store.list_attempts(job.id)[0].outcome is AttemptOutcome.SUCCEEDED


def test_update_job_and_finish_attempt_saves_both(store: JobStoreProtocol) -> None:
    job = saved_job(store)
    store.start_attempt(job.id, "worker-a", T0)
    job.output_key = "results/out.png"

    store.update_job_and_finish_attempt(
        job, 1, AttemptOutcome.SUCCEEDED, T0 + timedelta(seconds=1)
    )

    assert store.get(job.id).output_key == "results/out.png"
    [attempt] = store.list_attempts(job.id)
    assert attempt.outcome is AttemptOutcome.SUCCEEDED
    assert as_utc(attempt.finished_at) == T0 + timedelta(seconds=1)


def test_update_job_and_finish_attempt_changes_nothing_if_either_fails(
    store: JobStoreProtocol,
) -> None:
    # One transaction: a crash or error can never leave the job saved and
    # its attempt still open.
    job = saved_job(store)
    stored = Job(id=job.id, input_key=job.input_key, output_key="results/out.png")

    with pytest.raises(KeyError):
        store.update_job_and_finish_attempt(stored, 1, AttemptOutcome.SUCCEEDED, T0)

    assert store.get(job.id).output_key is None


def test_update_job_saves_where_the_current_retries_start(store: JobStoreProtocol) -> None:
    job = saved_job(store)
    job.replayed_after_attempt = 3

    store.update_job(job)

    assert store.get(job.id).replayed_after_attempt == 3
