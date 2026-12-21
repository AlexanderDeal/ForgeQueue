from datetime import datetime
from uuid import UUID

from sqlalchemy import Engine, func, select, update
from sqlalchemy.orm import Session

from app.database_models import JobAttemptRecord, JobRecord
from app.job_store import ABANDONED_ATTEMPT_ERROR, StaleAttemptError
from app.models import AttemptOutcome, Job, JobAttempt, JobStatus


def job_to_record(job: Job) -> JobRecord:
    return JobRecord(
        id=job.id,
        status=job.status.value,
        input_key=job.input_key,
        output_key=job.output_key,
        error=job.error,
        created_at=job.created_at,
        updated_at=job.updated_at,
        replayed_after_attempt=job.replayed_after_attempt,
    )


def record_to_job(record: JobRecord) -> Job:
    return Job(
        id=record.id,
        status=JobStatus(record.status),
        input_key=record.input_key,
        output_key=record.output_key,
        error=record.error,
        created_at=record.created_at,
        updated_at=record.updated_at,
        replayed_after_attempt=record.replayed_after_attempt,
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


def _save_job(session: Session, job: Job) -> None:
    record = job_to_record(job)
    existing = session.get(JobRecord, job.id)
    if existing is None:
        raise KeyError(job.id)

    existing.status = record.status
    existing.input_key = record.input_key
    existing.output_key = record.output_key
    existing.error = record.error
    existing.created_at = record.created_at
    existing.updated_at = record.updated_at
    existing.replayed_after_attempt = record.replayed_after_attempt


def _lock_job(session: Session, job_id: UUID) -> None:
    # The job row first, then the attempt: start_attempt takes the same locks
    # in the same order, so the two can never deadlock. SQLite has no row
    # locks and ignores FOR UPDATE; it allows one writer at a time anyway.
    if session.scalar(select(JobRecord.id).where(JobRecord.id == job_id).with_for_update()) is None:
        raise KeyError(job_id)


def _lock_attempt(session: Session, job_id: UUID, attempt_number: int) -> JobAttemptRecord:
    record = session.scalar(
        select(JobAttemptRecord)
        .where(
            JobAttemptRecord.job_id == job_id,
            JobAttemptRecord.attempt_number == attempt_number,
        )
        .with_for_update()
    )
    if record is None:
        raise KeyError((job_id, attempt_number))
    return record


def _lock_open_attempt(session: Session, job_id: UUID, attempt_number: int) -> None:
    """Fence a write: go on only if the attempt is still open.

    The attempt row stays locked until the transaction ends, so another
    worker cannot close it as ABANDONED between this check and the write.
    """
    _lock_job(session, job_id)
    record = _lock_attempt(session, job_id, attempt_number)
    if record.outcome is not None:
        raise StaleAttemptError(job_id, attempt_number, AttemptOutcome(record.outcome))


def _finish_attempt(
    session: Session,
    job_id: UUID,
    attempt_number: int,
    outcome: AttemptOutcome,
    finished_at: datetime,
    error: str | None,
) -> None:
    record = session.get(JobAttemptRecord, (job_id, attempt_number))
    if record is None:
        raise KeyError((job_id, attempt_number))
    record.outcome = outcome.value
    record.finished_at = finished_at
    record.error = error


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
        with Session(self._engine) as session:
            with session.begin():
                _save_job(session, job)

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
                _finish_attempt(session, job_id, attempt_number, outcome, finished_at, error)

    def update_job_and_finish_attempt(
        self,
        job: Job,
        attempt_number: int,
        outcome: AttemptOutcome,
        finished_at: datetime,
        error: str | None = None,
    ) -> None:
        # One transaction: a KeyError, a stale attempt or a crash before
        # commit rolls back both.
        with Session(self._engine) as session:
            with session.begin():
                _lock_open_attempt(session, job.id, attempt_number)
                _save_job(session, job)
                _finish_attempt(session, job.id, attempt_number, outcome, finished_at, error)

    def update_job_for_attempt(self, job: Job, attempt_number: int) -> None:
        with Session(self._engine) as session:
            with session.begin():
                _lock_open_attempt(session, job.id, attempt_number)
                _save_job(session, job)

    def close_attempt_if_open(
        self,
        job_id: UUID,
        attempt_number: int,
        outcome: AttemptOutcome,
        finished_at: datetime,
        error: str | None = None,
    ) -> AttemptOutcome:
        with Session(self._engine) as session:
            with session.begin():
                _lock_job(session, job_id)
                record = _lock_attempt(session, job_id, attempt_number)
                if record.outcome is not None:
                    return AttemptOutcome(record.outcome)
                record.outcome = outcome.value
                record.finished_at = finished_at
                record.error = error
                return outcome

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
