import tempfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from uuid import UUID

from app.image_processor import create_thumbnail
from app.job_store import JobStoreProtocol
from app.media_storage import MediaStorage, content_type_for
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

    def close_attempt_if_open(
        self, attempt: JobAttempt, outcome: AttemptOutcome, error: str | None = None
    ) -> AttemptOutcome:
        """Record the outcome unless one is recorded already; return the outcome now stored."""
        return self._store.close_attempt_if_open(
            attempt.job_id,
            attempt.attempt_number,
            outcome,
            datetime.now(timezone.utc),
            error,
        )

    def get_attempts(self, job_id: UUID) -> list[JobAttempt]:
        return self._store.list_attempts(job_id)

    def attempts_used(self, job_id: UUID) -> int:
        """Attempts that count toward the retry limit: all since the last replay.

        This, not the attempt number carried in a queue message, decides
        whether a job may be retried. The message is lost if a worker dies
        before enqueueing a retry; the attempt rows are not.
        """
        job = self.get_job(job_id)
        return sum(
            1
            for attempt in self._store.list_attempts(job_id)
            if attempt.attempt_number > job.replayed_after_attempt
        )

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
        # A fresh set of attempts: earlier ones no longer count.
        job.replayed_after_attempt = max(
            (a.attempt_number for a in self._store.list_attempts(job_id)), default=0
        )
        self._store.update_job(job)
        return job

    def process_job(
        self,
        job_id: UUID,
        storage: MediaStorage,
        output_key: str,
        max_size: tuple[int, int],
        attempt: JobAttempt | None = None,
    ) -> Job:
        """Download the input, make the thumbnail, and upload the result.

        If attempt is given, the job's final state and the attempt's outcome
        are saved in one transaction, so a crash cannot leave a COMPLETED
        job with its attempt still open. Every write is also fenced by the
        attempt: if another worker has taken the job over meanwhile,
        StaleAttemptError is raised and nothing is written.

        Each attempt works in its own temporary directory, removed afterwards
        whether or not it succeeds. The result is uploaded before the job is
        marked COMPLETED, so a COMPLETED job always has its thumbnail in
        storage; a crash in between leaves at most an orphaned object, which
        the retry overwrites because the result key is fixed per job.
        """
        job = self.get_job(job_id)
        job.transition_to(new_status=JobStatus.PROCESSING)
        if attempt is None:
            self._store.update_job(job)
        else:
            self._store.update_job_for_attempt(job, attempt.attempt_number)

        try:
            with tempfile.TemporaryDirectory(prefix="forgequeue-") as work_dir:
                work = Path(work_dir)
                # Pillow picks the output format from the file extension.
                input_path = work / f"input{PurePosixPath(job.input_key).suffix}"
                output_path = work / f"output{PurePosixPath(output_key).suffix}"
                storage.download_file(job.input_key, input_path)
                create_thumbnail(
                    input_path=input_path, output_path=output_path, max_size=max_size
                )
                storage.upload_file(output_path, output_key, content_type_for(output_key))
            job.output_key = output_key
            # The error describes the latest failure, which a success
            # supersedes; every failure is still in the attempt history.
            job.error = None
            job.transition_to(new_status=JobStatus.COMPLETED)
            self._save_result(job, attempt, AttemptOutcome.SUCCEEDED)

        except Exception as exc:
            job.error = str(exc)
            job.transition_to(new_status=JobStatus.FAILED)
            self._save_result(job, attempt, AttemptOutcome.FAILED)
            raise

        return job

    def _save_result(
        self, job: Job, attempt: JobAttempt | None, outcome: AttemptOutcome
    ) -> None:
        if attempt is None:
            self._store.update_job(job)
            return
        self._store.update_job_and_finish_attempt(
            job,
            attempt.attempt_number,
            outcome,
            datetime.now(timezone.utc),
            job.error if outcome is AttemptOutcome.FAILED else None,
        )
