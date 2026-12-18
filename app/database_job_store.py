from datetime import datetime
from pathlib import Path
from uuid import UUID

from sqlalchemy import Engine, func, select, update
from sqlalchemy.orm import Session

from app.database_models import JobAttemptRecord, JobRecord
from app.job_store import ABANDONED_ATTEMPT_ERROR
from app.models import AttemptOutcome, Job, JobAttempt, JobStatus


def job_to_record(job: Job) -> JobRecord:
    return JobRecord(
        id=job.id,
        status=job.status.value,
        input_path=str(job.input_path),
        output_path=str(job.output_path) if job.output_path is not None else None,
        error=job.error,
        created_at=job.created_at,
        updated_at=job.updated_at,
    )


def record_to_job(record: JobRecord) -> Job:
    return Job(
        id=record.id,
        status=JobStatus(record.status),
        input_path=Path(record.input_path),
        output_path=Path(record.output_path) if record.output_path is not None else None,
        error=record.error,
        created_at=record.created_at,
        updated_at=record.updated_at,
    )


def record_to_attempt(record: JobAttemptRecord) -> JobAttempt:
    return JobAttempt(
        job_id=record.job_id,
        attempt_number=record.attempt_number,
        worker=record.worker,
        started_at=record.started_at,
        finished_at=record.finished_at,
        outcome=AttemptOutcome(record.outcome) if record.outcome is not None else None,
        error=record.error,
    )


def _abandon_open_attempts(job_id: UUID, abandoned_at: datetime):
    return (
        update(JobAttemptRecord)
        .where(
            JobAttemptRecord.job_id == job_id,
            JobAttemptRecord.outcome.is_(None),
        )
        .values(
            outcome=AttemptOutcome.ABANDONED.value,
            finished_at=abandoned_at,
            error=ABANDONED_ATTEMPT_ERROR,
        )
        .execution_options(synchronize_session=False)
    )


class DatabaseJobStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def add_job(self, job: Job) -> None:
        record = job_to_record(job)

        with Session(self._engine) as session:
            with session.begin():
                session.add(record)

    def get(self, job_id: UUID) -> Job | None:
        with Session(self._engine) as session:
            record = session.get(JobRecord, job_id)
            if record is None:
                return None
            return record_to_job(record)

    def update_job(self, job: Job) -> None:
        record = job_to_record(job)

        with Session(self._engine) as session:
            with session.begin():
                existing = session.get(JobRecord, job.id)
                if existing is None:
                    raise KeyError(job.id)

                existing.status = record.status
                existing.input_path = record.input_path
                existing.output_path = record.output_path
                existing.error = record.error
                existing.created_at = record.created_at
                existing.updated_at = record.updated_at

    def start_attempt(self, job_id: UUID, worker: str, started_at: datetime) -> JobAttempt:
        with Session(self._engine) as session:
            with session.begin():
                # Lock the job row so concurrent starts for the same job are
                # serialized and cannot both choose the same attempt number.
                # SQLite has no row locks and ignores FOR UPDATE.
                job = session.scalar(
                    select(JobRecord).where(JobRecord.id == job_id).with_for_update()
                )
                if job is None:
                    raise KeyError(job_id)

                session.execute(_abandon_open_attempts(job_id, started_at))

                last_number = session.scalar(
                    select(func.max(JobAttemptRecord.attempt_number)).where(
                        JobAttemptRecord.job_id == job_id
                    )
                )
                record = JobAttemptRecord(
                    job_id=job_id,
                    attempt_number=(last_number or 0) + 1,
                    worker=worker,
                    started_at=started_at,
                )
                session.add(record)
                session.flush()
                return record_to_attempt(record)

    def finish_attempt(
        self,
        job_id: UUID,
        attempt_number: int,
        outcome: AttemptOutcome,
        finished_at: datetime,
        error: str | None = None,
    ) -> None:
        with Session(self._engine) as session:
            with session.begin():
                record = session.get(JobAttemptRecord, (job_id, attempt_number))
                if record is None:
                    raise KeyError((job_id, attempt_number))
                record.outcome = outcome.value
                record.finished_at = finished_at
                record.error = error

    def list_attempts(self, job_id: UUID) -> list[JobAttempt]:
        with Session(self._engine) as session:
            records = session.scalars(
                select(JobAttemptRecord)
                .where(JobAttemptRecord.job_id == job_id)
                .order_by(JobAttemptRecord.attempt_number)
            )
            return [record_to_attempt(record) for record in records]

    def abandon_open_attempts(self, job_id: UUID, abandoned_at: datetime) -> int:
        with Session(self._engine) as session:
            with session.begin():
                result = session.execute(_abandon_open_attempts(job_id, abandoned_at))
                return result.rowcount
