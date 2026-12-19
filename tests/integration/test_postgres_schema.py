"""Integration tests against a real PostgreSQL database.

These verify what SQLite-backed unit tests cannot: that the Alembic
migrations produce the schema the ORM models describe, that PostgreSQL
enforces the constraints, and that row locking serializes attempt numbers.
"""

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Engine, func, insert, select, text
from sqlalchemy.exc import IntegrityError

from app.database_job_store import DatabaseJobStore
from app.database_models import Base, JobAttemptRecord
from app.models import AttemptOutcome, Job, JobStatus
from tests.conftest import alembic_config

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
# The revision before DEAD_LETTERED was added to the jobs status constraint.
PRE_DEAD_LETTER_REVISION = "a5d46d7ec49d"


def saved_job(engine: Engine) -> Job:
    job = Job(input_key="uploads/input.png")
    DatabaseJobStore(engine).add_job(job)
    return job


def test_migrated_schema_matches_orm_models(postgres_engine: Engine) -> None:
    with postgres_engine.connect() as connection:
        differences = compare_metadata(
            MigrationContext.configure(connection), Base.metadata
        )

    assert differences == []


def test_every_migration_downgrades_and_reapplies(postgres_engine: Engine) -> None:
    config = alembic_config()

    command.downgrade(config, "base")
    with postgres_engine.connect() as connection:
        remaining = connection.scalar(
            text(
                "SELECT count(*) FROM information_schema.tables "
                "WHERE table_schema = 'public' AND table_name <> 'alembic_version'"
            )
        )
    command.upgrade(config, "head")

    assert remaining == 0


def insert_attempt(engine: Engine, **overrides: object) -> None:
    values = {
        "job_id": overrides.pop("job_id", None) or saved_job(engine).id,
        "attempt_number": 1,
        "worker": "worker-a",
        "started_at": NOW,
    }
    values.update(overrides)
    with engine.begin() as connection:
        connection.execute(insert(JobAttemptRecord), values)


@pytest.mark.parametrize(
    "overrides",
    [
        {"outcome": "EXPLODED"},
        {"attempt_number": 0},
        {"job_id": uuid4()},
    ],
    ids=["unknown-outcome", "attempt-number-zero", "missing-job"],
)
def test_database_rejects_invalid_attempts(
    clean_postgres: Engine, overrides: dict[str, object]
) -> None:
    with pytest.raises(IntegrityError):
        insert_attempt(clean_postgres, **overrides)


def test_deleting_job_deletes_its_attempts(clean_postgres: Engine) -> None:
    job = saved_job(clean_postgres)
    DatabaseJobStore(clean_postgres).start_attempt(job.id, "worker-a", NOW)

    with clean_postgres.begin() as connection:
        connection.execute(text("DELETE FROM jobs WHERE id = :id"), {"id": job.id})
        remaining = connection.scalar(select(func.count()).select_from(JobAttemptRecord))

    assert remaining == 0


def test_concurrent_attempt_starts_get_distinct_numbers(clean_postgres: Engine) -> None:
    store = DatabaseJobStore(clean_postgres)
    job = saved_job(clean_postgres)
    workers = 8
    starts_per_worker = 5
    barrier = threading.Barrier(workers)

    def start_many(worker_index: int) -> list[int]:
        barrier.wait()
        return [
            store.start_attempt(job.id, f"worker-{worker_index}", NOW).attempt_number
            for _ in range(starts_per_worker)
        ]

    with ThreadPoolExecutor(workers) as pool:
        numbers = [n for batch in pool.map(start_many, range(workers)) for n in batch]

    total = workers * starts_per_worker
    attempts = store.list_attempts(job.id)
    assert sorted(numbers) == list(range(1, total + 1))
    assert [a.outcome for a in attempts].count(None) == 1
    assert [a.outcome for a in attempts].count(AttemptOutcome.ABANDONED) == total - 1


@pytest.mark.parametrize("status", list(JobStatus))
def test_database_accepts_every_job_status(
    clean_postgres: Engine, status: JobStatus
) -> None:
    # compare_metadata does not compare CHECK constraint contents, so this is
    # what catches a JobStatus value missing from the migrated constraint.
    store = DatabaseJobStore(clean_postgres)
    job = Job(input_key="uploads/input.png", status=status)

    store.add_job(job)

    assert store.get(job.id).status is status


def test_status_downgrade_converts_dead_lettered_jobs_to_failed(
    clean_postgres: Engine,
) -> None:
    store = DatabaseJobStore(clean_postgres)
    job = Job(input_key="uploads/input.png", status=JobStatus.DEAD_LETTERED)
    store.add_job(job)
    config = alembic_config()

    command.downgrade(config, PRE_DEAD_LETTER_REVISION)
    try:
        with clean_postgres.connect() as connection:
            status = connection.scalar(
                text("SELECT status FROM jobs WHERE id = :id"), {"id": job.id}
            )
    finally:
        command.upgrade(config, "head")

    assert status == JobStatus.FAILED.value


# The revision before input_path/output_path became input_key/output_key.
PRE_MEDIA_KEY_REVISION = "8ab29cdfe7fc"

# (input_path, output_path) as earlier versions wrote them, then the keys the
# migration must produce. The API wrote relative paths; the worker wrote
# absolute ones in Compose (/app/storage/...); running natively on Windows
# writes backslashes. Values in no known form are left alone.
LEGACY_MEDIA_PATHS = [
    ("storage/uploads/a.png", "/app/storage/results/a.png", "uploads/a.png", "results/a.png"),
    ("storage\\uploads\\b.jpg", "storage\\results\\b.jpg", "uploads/b.jpg", "results/b.jpg"),
    ("storage/uploads/c.png", None, "uploads/c.png", None),
    ("elsewhere/d.png", None, "elsewhere/d.png", None),
]


def test_media_key_migration_converts_legacy_paths(clean_postgres: Engine) -> None:
    config = alembic_config()
    job_ids = [uuid4() for _ in LEGACY_MEDIA_PATHS]

    command.downgrade(config, PRE_MEDIA_KEY_REVISION)
    try:
        with clean_postgres.begin() as connection:
            for job_id, (input_path, output_path, *_) in zip(job_ids, LEGACY_MEDIA_PATHS):
                connection.execute(
                    text(
                        "INSERT INTO jobs (id, status, input_path, output_path, "
                        "created_at, updated_at) "
                        "VALUES (:id, 'COMPLETED', :input_path, :output_path, :now, :now)"
                    ),
                    {"id": job_id, "input_path": input_path,
                     "output_path": output_path, "now": NOW},
                )
    finally:
        command.upgrade(config, "head")

    store = DatabaseJobStore(clean_postgres)
    converted = [(store.get(i).input_key, store.get(i).output_key) for i in job_ids]
    assert converted == [(key_in, key_out) for *_, key_in, key_out in LEGACY_MEDIA_PATHS]


def test_media_key_downgrade_restores_relative_paths(clean_postgres: Engine) -> None:
    store = DatabaseJobStore(clean_postgres)
    job = Job(input_key="uploads/a.png", output_key="results/a.png")
    other = Job(input_key="elsewhere/d.png")
    store.add_job(job)
    store.add_job(other)
    config = alembic_config()

    command.downgrade(config, PRE_MEDIA_KEY_REVISION)
    try:
        with clean_postgres.connect() as connection:
            rows = dict(
                (row.id, (row.input_path, row.output_path))
                for row in connection.execute(
                    text("SELECT id, input_path, output_path FROM jobs")
                )
            )
    finally:
        command.upgrade(config, "head")

    # Relative paths resolve from the app's working directory (/app).
    assert rows[job.id] == ("storage/uploads/a.png", "storage/results/a.png")
    assert rows[other.id] == ("elsewhere/d.png", None)
