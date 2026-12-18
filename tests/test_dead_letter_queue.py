"""Dead-letter contract tests run against every JobQueueProtocol implementation."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from app.dead_letter import DeadLetter, DeadLetterReason
from app.job_queue import InMemoryJobQueue, JobQueueProtocol, QueueMessage, RedisJobQueue

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


@dataclass
class QueueHarness:
    queue: JobQueueProtocol
    pending_ids: Callable[[], set[str]]


@pytest.fixture(params=["memory", "redis"])
def harness(request: pytest.FixtureRequest) -> Iterator[QueueHarness]:
    if request.param == "memory":
        queue = InMemoryJobQueue()
        yield QueueHarness(queue, lambda: set(queue.pending))
        return
    # Skipped unless FORGEQUEUE_TEST_REDIS_URL is set; see conftest.py.
    redis_queue: RedisJobQueue = request.getfixturevalue("redis_queue")
    client = request.getfixturevalue("redis_client")

    def redis_pending() -> set[str]:
        entries = client.xpending_range(
            redis_queue.stream, redis_queue.group, min="-", max="+", count=100
        )
        return {entry["message_id"] for entry in entries}

    yield QueueHarness(redis_queue, redis_pending)


def delivered(harness: QueueHarness) -> QueueMessage:
    harness.queue.enqueue(uuid4(), attempt=2)
    message = harness.queue.dequeue("consumer-a", timeout_ms=100)
    assert message is not None
    return message


def entry_for(message: QueueMessage, **overrides: object) -> DeadLetter:
    values: dict[str, object] = {
        "original_message_id": message.message_id,
        "reason": DeadLetterReason.MAX_ATTEMPTS_EXCEEDED,
        "job_id": message.job_id,
        "error": "boom",
        "original_fields": {"job_id": str(message.job_id), "attempt": str(message.attempt)},
        "dead_lettered_at": T0,
    }
    values.update(overrides)
    return DeadLetter(**values)


def test_dead_letter_removes_message_from_pending(harness: QueueHarness) -> None:
    message = delivered(harness)
    assert harness.pending_ids() == {message.message_id}

    harness.queue.dead_letter(entry_for(message))

    assert harness.pending_ids() == set()
    assert harness.queue.recover_stale("rescuer", min_idle_ms=0) is None


def test_dead_letter_entry_can_be_listed_and_fetched(harness: QueueHarness) -> None:
    message = delivered(harness)
    entry = entry_for(message)

    dead_letter_id = harness.queue.dead_letter(entry)

    stored = replace(entry, dead_letter_id=dead_letter_id)
    assert harness.queue.list_dead_letters() == [stored]
    assert harness.queue.get_dead_letter(dead_letter_id) == stored


def test_malformed_message_can_be_dead_lettered_without_job(
    harness: QueueHarness,
) -> None:
    message = delivered(harness)
    entry = entry_for(
        message,
        reason=DeadLetterReason.MALFORMED_MESSAGE,
        job_id=None,
        error=None,
        original_fields={"job_id": "garbage"},
    )

    dead_letter_id = harness.queue.dead_letter(entry)

    assert harness.queue.get_dead_letter(dead_letter_id) == replace(
        entry, dead_letter_id=dead_letter_id
    )
    assert harness.pending_ids() == set()


def test_dead_letters_are_listed_oldest_first_with_paging(harness: QueueHarness) -> None:
    ids = [harness.queue.dead_letter(entry_for(delivered(harness))) for _ in range(3)]

    first_page = harness.queue.list_dead_letters(count=2)
    second_page = harness.queue.list_dead_letters(count=2, after=first_page[-1].dead_letter_id)

    assert [e.dead_letter_id for e in first_page] == ids[:2]
    assert [e.dead_letter_id for e in second_page] == ids[2:]


def test_unknown_dead_letter_is_none(harness: QueueHarness) -> None:
    assert harness.queue.get_dead_letter("999999999-0") is None


def test_dead_letter_of_already_settled_message_still_records_entry(
    harness: QueueHarness,
) -> None:
    # A retried dead-letter call may find the original already acknowledged;
    # the entry must still be recorded rather than lost.
    message = delivered(harness)
    harness.queue.acknowledge(message.message_id)

    dead_letter_id = harness.queue.dead_letter(entry_for(message))

    assert harness.queue.get_dead_letter(dead_letter_id) is not None


def test_dead_letters_are_counted(harness: QueueHarness) -> None:
    assert harness.queue.count_dead_letters() == 0

    for _ in range(2):
        harness.queue.dead_letter(entry_for(delivered(harness)))

    assert harness.queue.count_dead_letters() == 2


def test_replay_removes_entry_and_enqueues_fresh_message(harness: QueueHarness) -> None:
    message = delivered(harness)
    dead_letter_id = harness.queue.dead_letter(entry_for(message))

    new_message_id = harness.queue.replay_dead_letter(dead_letter_id, message.job_id)

    assert new_message_id is not None
    assert harness.queue.get_dead_letter(dead_letter_id) is None
    replayed = harness.queue.dequeue("consumer-a", timeout_ms=100)
    assert replayed is not None
    assert replayed.message_id == new_message_id
    assert replayed.job_id == message.job_id
    assert replayed.attempt == 0


def test_replay_of_already_removed_entry_enqueues_nothing(harness: QueueHarness) -> None:
    # Two operators replaying the same entry must not enqueue the job twice.
    message = delivered(harness)
    dead_letter_id = harness.queue.dead_letter(entry_for(message))
    assert harness.queue.replay_dead_letter(dead_letter_id, message.job_id) is not None
    harness.queue.dequeue("consumer-a", timeout_ms=100)

    assert harness.queue.replay_dead_letter(dead_letter_id, message.job_id) is None
    assert harness.queue.dequeue("consumer-a", timeout_ms=10) is None


def test_discard_removes_entry_once(harness: QueueHarness) -> None:
    dead_letter_id = harness.queue.dead_letter(entry_for(delivered(harness)))

    assert harness.queue.discard_dead_letter(dead_letter_id) is True
    assert harness.queue.discard_dead_letter(dead_letter_id) is False
    assert harness.queue.get_dead_letter(dead_letter_id) is None
    assert harness.queue.count_dead_letters() == 0


def test_dead_letter_ids_are_not_reused_after_removal(harness: QueueHarness) -> None:
    first = harness.queue.dead_letter(entry_for(delivered(harness)))
    harness.queue.discard_dead_letter(first)

    second = harness.queue.dead_letter(entry_for(delivered(harness)))

    assert second != first
