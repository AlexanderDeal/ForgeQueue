from dataclasses import replace
from datetime import datetime
from typing import Protocol
from uuid import UUID

from app.models import AttemptOutcome, Job, JobAttempt

ABANDONED_ATTEMPT_ERROR = "Worker stopped before recording an outcome"


class StaleAttemptError(Exception):
    """A write came from an attempt that is no longer open.

    Another worker presumed this attempt's worker dead, closed the attempt as
    ABANDONED and took the job over. The attempt number works as a fencing
    token: once the attempt is closed, its worker may no longer write.
    """

    def __init__(self, job_id: UUID, attempt_number: int, outcome: AttemptOutcome) -> None:
        super().__init__(f"attempt {attempt_number} of job {job_id} is already {outcome.value}")
        self.job_id = job_id
        self.attempt_number = attempt_number
        self.outcome = outcome


class JobStoreProtocol(Protocol):
    def add_job(self, job: Job) -> None:
        ...

    def get(self, job_id: UUID) -> Job | None:
        ...

    def update_job(self, job: Job) -> None:
        ...

    def start_attempt(self, job_id: UUID, worker: str, started_at: datetime) -> JobAttempt:
        """Record a new attempt numbered after the job's previous ones.

        Any attempt for the job that is still open is first closed as
        ABANDONED, since only one attempt should be running at a time.
        Raises KeyError if the job does not exist.
        """
        ...

    def finish_attempt(
        self,
        job_id: UUID,
        attempt_number: int,
        outcome: AttemptOutcome,
        finished_at: datetime,
        error: str | None = None,
    ) -> None:
        """Record an attempt's outcome. Raises KeyError if it does not exist."""
        ...

    def update_job_and_finish_attempt(
        self,
        job: Job,
        attempt_number: int,
        outcome: AttemptOutcome,
        finished_at: datetime,
        error: str | None = None,
    ) -> None:
        """Save the job and record its attempt's outcome together.

        Both happen or neither does, so a crash can never leave a finished
        job with its attempt still open. Raises KeyError, changing nothing,
        if either does not exist, and StaleAttemptError, changing nothing,
        if the attempt is no longer open.
        """
        ...

    def update_job_for_attempt(self, job: Job, attempt_number: int) -> None:
        """Save the job only while the given attempt is still open.

        Raises StaleAttemptError, changing nothing, if it is not.
        """
        ...

    def close_attempt_if_open(
        self,
        job_id: UUID,
        attempt_number: int,
        outcome: AttemptOutcome,
        finished_at: datetime,
        error: str | None = None,
    ) -> AttemptOutcome:
        """Record the outcome unless one is recorded already; return the outcome now stored."""
        ...

    def list_attempts(self, job_id: UUID) -> list[JobAttempt]:
        """Return the job's attempts ordered by attempt number."""
        ...

    def abandon_open_attempts(self, job_id: UUID, abandoned_at: datetime) -> int:
        """Close the job's open attempts as ABANDONED and return how many."""
        ...


class JobStore:
    def __init__(self) -> None:
        self._jobs: dict[UUID, Job] = {}
        self._attempts: dict[UUID, list[JobAttempt]] = {}

    def add_job(self, job: Job) -> None:
        self._jobs[job.id] = job

    def get(self, job_id: UUID) -> Job | None:
        return self._jobs.get(job_id)

    def update_job(self, job: Job) -> None:
        if job.id in self._jobs:
            self._jobs[job.id] = job
        else:
            raise KeyError(job.id)

    def start_attempt(self, job_id: UUID, worker: str, started_at: datetime) -> JobAttempt:
        if job_id not in self._jobs:
            raise KeyError(job_id)
        self.abandon_open_attempts(job_id, started_at)
        attempts = self._attempts.setdefault(job_id, [])
        attempt = JobAttempt(
            job_id=job_id,
            attempt_number=len(attempts) + 1,
            worker=worker,
            started_at=started_at,
        )
        attempts.append(attempt)
        return replace(attempt)

    def finish_attempt(
        self,
        job_id: UUID,
        attempt_number: int,
        outcome: AttemptOutcome,
        finished_at: datetime,
        error: str | None = None,
    ) -> None:
        attempts = self._attempts.get(job_id, [])
        for index, attempt in enumerate(attempts):
            if attempt.attempt_number == attempt_number:
                attempts[index] = replace(
                    attempt, outcome=outcome, finished_at=finished_at, error=error
                )
                return
        raise KeyError((job_id, attempt_number))

    def update_job_and_finish_attempt(
        self,
        job: Job,
        attempt_number: int,
        outcome: AttemptOutcome,
        finished_at: datetime,
        error: str | None = None,
    ) -> None:
        # Check everything first, so a failure changes nothing.
        if job.id not in self._jobs:
            raise KeyError(job.id)
        self._require_open(job.id, attempt_number)
        self.update_job(job)
        self.finish_attempt(job.id, attempt_number, outcome, finished_at, error)

    def update_job_for_attempt(self, job: Job, attempt_number: int) -> None:
        if job.id not in self._jobs:
            raise KeyError(job.id)
        self._require_open(job.id, attempt_number)
        self.update_job(job)

    def close_attempt_if_open(
        self,
        job_id: UUID,
        attempt_number: int,
        outcome: AttemptOutcome,
        finished_at: datetime,
        error: str | None = None,
    ) -> AttemptOutcome:
        current = self._find_attempt(job_id, attempt_number).outcome
        if current is not None:
            return current
        self.finish_attempt(job_id, attempt_number, outcome, finished_at, error)
        return outcome

    def _find_attempt(self, job_id: UUID, attempt_number: int) -> JobAttempt:
        for attempt in self._attempts.get(job_id, []):
            if attempt.attempt_number == attempt_number:
                return attempt
        raise KeyError((job_id, attempt_number))

    def _require_open(self, job_id: UUID, attempt_number: int) -> None:
        outcome = self._find_attempt(job_id, attempt_number).outcome
        if outcome is not None:
            raise StaleAttemptError(job_id, attempt_number, outcome)

    def list_attempts(self, job_id: UUID) -> list[JobAttempt]:
        return [replace(attempt) for attempt in self._attempts.get(job_id, [])]

    def abandon_open_attempts(self, job_id: UUID, abandoned_at: datetime) -> int:
        attempts = self._attempts.get(job_id, [])
        abandoned = 0
        for index, attempt in enumerate(attempts):
            if attempt.outcome is None:
                attempts[index] = replace(
                    attempt,
                    outcome=AttemptOutcome.ABANDONED,
                    finished_at=abandoned_at,
                    error=ABANDONED_ATTEMPT_ERROR,
                )
                abandoned += 1
        return abandoned
