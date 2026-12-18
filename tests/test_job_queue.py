from uuid import uuid4

import pytest

from app.job_queue import (
    InMemoryJobQueue,
    MalformedMessageError,
    QueueMessage,
    parse_message,
)


def test_in_memory_queue_preserves_job_and_attempt() -> None:
    queue = InMemoryJobQueue()
    job_id = uuid4()

    message_id = queue.enqueue(job_id, attempt=2)
    message = queue.dequeue("worker-1")

    assert message is not None
    assert message.message_id == message_id
    assert message.job_id == job_id
    assert message.attempt == 2


def test_in_memory_queue_records_acknowledgements_and_unique_ids() -> None:
    queue = InMemoryJobQueue()
    first = queue.enqueue(uuid4())
    queue.dequeue("worker-1")
    second = queue.enqueue(uuid4())

    queue.acknowledge(first)

    assert first != second
    assert queue.acknowledged == [first]


def test_in_memory_queue_returns_none_when_empty() -> None:
    assert InMemoryJobQueue().dequeue("worker-1", timeout_ms=0) is None


def test_parse_message_reads_job_id_and_attempt() -> None:
    job_id = uuid4()

    message = parse_message("1-0", {"job_id": str(job_id), "attempt": "2"})

    assert message == QueueMessage("1-0", job_id, 2)


def test_parse_message_defaults_missing_attempt_to_zero() -> None:
    job_id = uuid4()

    assert parse_message("1-0", {"job_id": str(job_id)}).attempt == 0


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"job_id": "not-a-uuid"},
        {"job_id": str(uuid4()), "attempt": "two"},
        {"job_id": str(uuid4()), "attempt": "-1"},
        None,
    ],
    ids=["missing-job-id", "invalid-uuid", "non-integer-attempt", "negative-attempt", "no-fields"],
)
def test_parse_message_rejects_malformed_fields(fields: dict[str, str] | None) -> None:
    with pytest.raises(MalformedMessageError) as exc_info:
        parse_message("7-0", fields)

    assert exc_info.value.message_id == "7-0"


def test_in_memory_unacknowledged_message_is_reclaimable_once_idle() -> None:
    queue = InMemoryJobQueue()
    message_id = queue.enqueue(uuid4())
    delivered = queue.dequeue("crashed-worker")

    assert queue.recover_stale("rescuer", min_idle_ms=60_000) is None
    assert queue.recover_stale("rescuer", min_idle_ms=0) == delivered
    assert set(queue.pending) == {message_id}


def test_in_memory_acknowledged_message_is_not_reclaimable() -> None:
    queue = InMemoryJobQueue()
    message_id = queue.enqueue(uuid4())
    queue.dequeue("worker-1")

    queue.acknowledge(message_id)

    assert queue.pending == {}
    assert queue.recover_stale("rescuer", min_idle_ms=0) is None
