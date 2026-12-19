from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from app.image_processor import create_thumbnail
from app.job_store import JobStoreProtocol
from app.models import (
    AttemptOutcome,
    InvalidJobTransitionError,
    Job,
    JobAttempt,
    JobStatus,
)


class JobNotFoundError(Exception):
    def __init__(self, job_id: UUID) -> None:
        self.job_id = job_id
        super().__init__(f"Job not found: {job_id}")


class JobService:
    def __init__(self, job_store: JobStoreProtocol) -> None:
        self._store = job_store

    def create_job(self, input_key: str) -> Job:
        job = Job(input_key=input_key)
        self._store.add_job(job)
        return job

    def get_job(self, job_id: UUID) -> Job:
        job = self._store.get(job_id)
        if job is None:
            raise JobNotFoundError(job_id)
        return job

    def queue_job(self, job_id: UUID) -> Job:
        job = self.get_job(job_id)
        job.transition_to(JobStatus.QUEUED)
        self._store.update_job(job)
        return job

    def fail_job(self, job_id: UUID, error: str) -> Job:
        job = self.get_job(job_id)
        job.error = error
        job.transition_to(JobStatus.FAILED)
        self._store.update_job(job)
        return job

    def reset_to_queued(self, job_id: UUID) -> Job:
        """Return an unfinished job to QUEUED so another attempt can start.

        A job can be found in any non-terminal state here: QUEUED if an
        attempt failed before processing began, PROCESSING or FAILED after a
        failed or crashed attempt, or RETRYING if a worker crashed halfway
        through a previous reset. QUEUED is left unchanged.

        Terminal states raise InvalidJobTransitionError. DEAD_LETTERED is
        rejected even though the state machine allows DEAD_LETTERED -> QUEUED,
        because that transition is reserved for an explicit operator replay.
        """
        job = self.get_job(job_id)
        if job.status is JobStatus.QUEUED:
            return job
        if job.status in {JobStatus.COMPLETED, JobStatus.DEAD_LETTERED}:
            raise InvalidJobTransitionError(job.status, JobStatus.QUEUED)
        if job.status in {JobStatus.PROCESSING, JobStatus.FAILED}:
            job.transition_to(JobStatus.RETRYING)
            self._store.update_job(job)
        job.transition_to(JobStatus.QUEUED)
        self._store.update_job(job)
        return job

    def start_attempt(self, job_id: UUID, worker: str) -> JobAttempt:
        return self._store.start_attempt(job_id, worker, datetime.now(timezone.utc))

    def finish_attempt(
        self,
        attempt: JobAttempt,
        outcome: AttemptOutcome,
        error: str | None = None,
    ) -> None:
        self._store.finish_attempt(
            attempt.job_id,
            attempt.attempt_number,
            outcome,
            datetime.now(timezone.utc),
            error,
        )

    def get_attempts(self, job_id: UUID) -> list[JobAttempt]:
        return self._store.list_attempts(job_id)

    def abandon_open_attempts(self, job_id: UUID) -> int:
        """Close attempts left open by a worker that died. Returns how many."""
        return self._store.abandon_open_attempts(job_id, datetime.now(timezone.utc))

    def dead_letter_job(self, job_id: UUID) -> Job:
        job = self.get_job(job_id)
        job.transition_to(JobStatus.DEAD_LETTERED)
        self._store.update_job(job)
        return job

    def replay_job(self, job_id: UUID) -> Job:
        """Return a dead-lettered job to QUEUED for an operator replay.

        The last error is cleared because the job is starting over; every
        earlier error remains in its attempt history.
        """
        job = self.get_job(job_id)
        # transition_to alone would also accept PENDING and RETRYING, which
        # are not replays.
        if job.status is not JobStatus.DEAD_LETTERED:
            raise InvalidJobTransitionError(job.status, JobStatus.QUEUED)
        job.transition_to(JobStatus.QUEUED)
        job.error = None
        self._store.update_job(job)
        return job

    def process_job(
        self,
        job_id: UUID,
        media_root: Path,
        output_key: str,
        max_size: tuple[int, int],
    ) -> Job:
        job = self.get_job(job_id)
        job.transition_to(new_status=JobStatus.PROCESSING)
        self._store.update_job(job)

        try:
            output_path = media_root / output_key
            output_path.parent.mkdir(parents=True, exist_ok=True)
            create_thumbnail(
                input_path=media_root / job.input_key,
                output_path=output_path,
                max_size=max_size,
            )
            job.output_key = output_key
            # The error describes the latest failure, which a success
            # supersedes; every failure is still in the attempt history.
            job.error = None
            job.transition_to(new_status=JobStatus.COMPLETED)
            self._store.update_job(job)

        except Exception as exc:
            job.error = str(exc)
            job.transition_to(new_status=JobStatus.FAILED)
            self._store.update_job(job)
            raise

        return job
