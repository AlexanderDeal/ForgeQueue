"""Dead-letter entries: messages the worker gave up on, kept for inspection.

An entry is self-contained. It carries the original message's raw fields and
the job's attempt history at the time it was dead-lettered, so it can be
understood even if the message could not be parsed or the job row is gone.
"""

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any
from uuid import UUID

from app.models import AttemptOutcome, JobAttempt


class DeadLetterReason(Enum):
    # Processing failed on every attempt in the retry budget.
    MAX_ATTEMPTS_EXCEEDED = "max_attempts_exceeded"
    # Workers kept dying mid-attempt, so no failure was ever recorded.
    REPEATED_CRASHES = "repeated_crashes"
    # The message names a job with no database row; retrying cannot help.
    JOB_NOT_FOUND = "job_not_found"
    # The message could not be parsed at all.
    MALFORMED_MESSAGE = "malformed_message"


@dataclass(frozen=True)
class DeadLetter:
    original_message_id: str
    reason: DeadLetterReason
    job_id: UUID | None
    error: str | None
    original_fields: dict[str, str]
    attempts: tuple[JobAttempt, ...] = ()
    dead_lettered_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    # Assigned by the queue when the entry is stored.
    dead_letter_id: str | None = None


def _encode_time(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _decode_time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value is not None else None


def _encode_attempt(attempt: JobAttempt) -> dict[str, Any]:
    return {
        "attempt_number": attempt.attempt_number,
        "worker": attempt.worker,
        "started_at": _encode_time(attempt.started_at),
        "finished_at": _encode_time(attempt.finished_at),
        "outcome": attempt.outcome.value if attempt.outcome is not None else None,
        "error": attempt.error,
    }


def _decode_attempt(job_id: UUID, data: dict[str, Any]) -> JobAttempt:
    return JobAttempt(
        job_id=job_id,
        attempt_number=data["attempt_number"],
        worker=data["worker"],
        started_at=datetime.fromisoformat(data["started_at"]),
        finished_at=_decode_time(data["finished_at"]),
        outcome=AttemptOutcome(data["outcome"]) if data["outcome"] is not None else None,
        error=data["error"],
    )


def encode_dead_letter(entry: DeadLetter) -> dict[str, str]:
    """Flatten an entry into Redis stream fields.

    Scalars stay as separate fields so `redis-cli XRANGE` output is readable;
    nested data is JSON. Fields whose value is None are omitted.
    """
    fields = {
        "original_message_id": entry.original_message_id,
        "reason": entry.reason.value,
        "original_fields": json.dumps(entry.original_fields, sort_keys=True),
        "attempts": json.dumps([_encode_attempt(a) for a in entry.attempts]),
        "dead_lettered_at": entry.dead_lettered_at.isoformat(),
    }
    if entry.job_id is not None:
        fields["job_id"] = str(entry.job_id)
    if entry.error is not None:
        fields["error"] = entry.error
    return fields


def decode_dead_letter(dead_letter_id: str, fields: dict[str, str]) -> DeadLetter:
    job_id = UUID(fields["job_id"]) if "job_id" in fields else None
    raw_attempts = json.loads(fields["attempts"])
    if job_id is None and raw_attempts:
        raise ValueError(f"Dead letter {dead_letter_id} has attempts but no job_id")
    return DeadLetter(
        original_message_id=fields["original_message_id"],
        reason=DeadLetterReason(fields["reason"]),
        job_id=job_id,
        error=fields.get("error"),
        original_fields=json.loads(fields["original_fields"]),
        attempts=tuple(_decode_attempt(job_id, a) for a in raw_attempts) if job_id else (),
        dead_lettered_at=datetime.fromisoformat(fields["dead_lettered_at"]),
        dead_letter_id=dead_letter_id,
    )
