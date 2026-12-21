from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from uuid import UUID, uuid4


class JobStatus(Enum):
    PENDING = "PENDING"
    QUEUED = "QUEUED"
    PROCESSING = "PROCESSING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    RETRYING = "RETRYING"
    # Retries are exhausted or the job can never succeed. Only an explicit
    # replay moves it back to QUEUED.
    DEAD_LETTERED = "DEAD_LETTERED"

    
@dataclass
class Job:
    # Media keys such as "uploads/<uuid>.png", not filesystem paths; see
    # app.media_storage.
    input_key: str
    id: UUID = field(default_factory=uuid4)
    status: JobStatus = JobStatus.PENDING
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    output_key: str | None = None
    error: str | None = None
    # Attempts numbered at or below this were made before the job's last
    # replay and do not count toward the retry limit.
    replayed_after_attempt: int = 0

    def transition_to(self, new_status: JobStatus) -> None:
        valid_transitions = {
            JobStatus.PENDING: {JobStatus.QUEUED, JobStatus.PROCESSING},
            JobStatus.QUEUED: {JobStatus.PROCESSING, JobStatus.FAILED},
            JobStatus.PROCESSING: {
                JobStatus.COMPLETED,
                JobStatus.FAILED,
                JobStatus.RETRYING,
            },
            JobStatus.RETRYING: {JobStatus.QUEUED, JobStatus.FAILED},
            JobStatus.COMPLETED: set(),
            JobStatus.FAILED: {JobStatus.RETRYING, JobStatus.DEAD_LETTERED},
            JobStatus.DEAD_LETTERED: {JobStatus.QUEUED},
        }

        if new_status not in valid_transitions[self.status]:
            raise InvalidJobTransitionError(self.status, new_status)

        self.status = new_status
        self.updated_at = datetime.now(timezone.utc)


class AttemptOutcome(Enum):
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    # The worker stopped before recording an outcome, usually a crash.
    ABANDONED = "ABANDONED"


@dataclass
class JobAttempt:
    """One processing attempt for a job.

    attempt_number counts every attempt over the job's lifetime, starting at
    1. An outcome of None means the attempt has not finished, or its worker
    died before it could record one.
    """

    job_id: UUID
    attempt_number: int
    worker: str
    started_at: datetime
    finished_at: datetime | None = None
    outcome: AttemptOutcome | None = None
    error: str | None = None


class InvalidJobTransitionError(Exception):
    def __init__(self, current_status: JobStatus, requested_status: JobStatus) -> None:
        self.current_status = current_status
        self.requested_status = requested_status
        super().__init__(
            f"Invalid status transition, current status: {self.current_status}, "
            f"requested_status: {self.requested_status}"
        )
