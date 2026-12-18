from datetime import datetime, timezone
from uuid import uuid4

from app.dead_letter import (
    DeadLetter,
    DeadLetterReason,
    decode_dead_letter,
    encode_dead_letter,
)
from app.models import AttemptOutcome, JobAttempt

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def exhausted_entry() -> DeadLetter:
    job_id = uuid4()
    return DeadLetter(
        original_message_id="1700000000000-0",
        reason=DeadLetterReason.MAX_ATTEMPTS_EXCEEDED,
        job_id=job_id,
        error="cannot identify image file",
        original_fields={"job_id": str(job_id), "attempt": "2"},
        attempts=(
            JobAttempt(job_id, 1, "worker-a", T0, T0, AttemptOutcome.FAILED, "boom"),
            JobAttempt(job_id, 2, "worker-b", T0, None, AttemptOutcome.ABANDONED, None),
            JobAttempt(job_id, 3, "worker-a", T0, T0, AttemptOutcome.FAILED, "boom"),
        ),
        dead_lettered_at=T0,
    )


def test_dead_letter_round_trips_through_stream_fields() -> None:
    entry = exhausted_entry()

    fields = encode_dead_letter(entry)
    decoded = decode_dead_letter("1700000000001-0", fields)

    assert all(isinstance(v, str) for v in fields.values())
    assert decoded == DeadLetter(
        **{**entry.__dict__, "dead_letter_id": "1700000000001-0"}
    )


def test_malformed_message_dead_letter_round_trips_without_job() -> None:
    entry = DeadLetter(
        original_message_id="1700000000000-0",
        reason=DeadLetterReason.MALFORMED_MESSAGE,
        job_id=None,
        error=None,
        original_fields={"job_id": "garbage"},
        dead_lettered_at=T0,
    )

    decoded = decode_dead_letter("9-0", encode_dead_letter(entry))

    assert decoded.job_id is None
    assert decoded.error is None
    assert decoded.attempts == ()
    assert decoded.original_fields == {"job_id": "garbage"}
    assert decoded.reason is DeadLetterReason.MALFORMED_MESSAGE


def test_scalar_fields_are_readable_with_redis_cli() -> None:
    fields = encode_dead_letter(exhausted_entry())

    assert fields["reason"] == "max_attempts_exceeded"
    assert fields["error"] == "cannot identify image file"
    assert fields["dead_lettered_at"] == "2026-12-01T12:00:00+00:00"
