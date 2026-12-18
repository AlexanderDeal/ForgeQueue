"""Integration tests for RedisJobQueue against a real Redis server.

Consumer groups, pending entries, and XAUTOCLAIM are the mechanisms that
crash recovery relies on, and an in-memory double cannot show that they
behave as the worker assumes.
"""

import threading
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from redis import Redis

from app.dead_letter import DeadLetter, DeadLetterReason
from app.job_queue import MalformedMessageError, RedisJobQueue


def pending_count(client: Redis, queue: RedisJobQueue) -> int:
    return client.xpending(queue.stream, queue.group)["pending"]


def test_enqueued_job_is_dequeued_with_its_attempt(redis_queue: RedisJobQueue) -> None:
    job_id = uuid4()
    message_id = redis_queue.enqueue(job_id, attempt=2)

    message = redis_queue.dequeue("consumer-a", timeout_ms=100)

    assert message is not None
    assert message.message_id == message_id
    assert message.job_id == job_id
    assert message.attempt == 2


def test_dequeue_returns_none_when_stream_is_empty(redis_queue: RedisJobQueue) -> None:
    assert redis_queue.dequeue("consumer-a", timeout_ms=10) is None


def test_each_message_is_delivered_to_one_consumer(redis_queue: RedisJobQueue) -> None:
    redis_queue.enqueue(uuid4())
    redis_queue.enqueue(uuid4())

    first = redis_queue.dequeue("consumer-a", timeout_ms=100)
    second = redis_queue.dequeue("consumer-b", timeout_ms=100)

    assert first is not None and second is not None
    assert first.message_id != second.message_id
    assert redis_queue.dequeue("consumer-c", timeout_ms=10) is None


def test_unacknowledged_message_stays_pending_and_is_reclaimed(
    redis_client: Redis, redis_queue: RedisJobQueue
) -> None:
    redis_queue.enqueue(uuid4())
    delivered = redis_queue.dequeue("crashed-consumer", timeout_ms=100)
    assert delivered is not None

    reclaimed = redis_queue.recover_stale("rescuer", min_idle_ms=0)

    assert reclaimed == delivered
    [entry] = redis_client.xpending_range(
        redis_queue.stream, redis_queue.group, min="-", max="+", count=10
    )
    assert entry["consumer"] == "rescuer"
    assert entry["times_delivered"] == 2


def test_message_is_not_reclaimed_before_idle_threshold(
    redis_queue: RedisJobQueue,
) -> None:
    redis_queue.enqueue(uuid4())
    redis_queue.dequeue("busy-consumer", timeout_ms=100)

    assert redis_queue.recover_stale("rescuer", min_idle_ms=60_000) is None


def test_acknowledged_message_is_neither_pending_nor_reclaimed(
    redis_client: Redis, redis_queue: RedisJobQueue
) -> None:
    redis_queue.enqueue(uuid4())
    message = redis_queue.dequeue("consumer-a", timeout_ms=100)
    assert message is not None

    redis_queue.acknowledge(message.message_id)

    assert pending_count(redis_client, redis_queue) == 0
    assert redis_queue.recover_stale("rescuer", min_idle_ms=0) is None


def test_malformed_entry_raises_with_its_id_and_can_be_acknowledged(
    redis_client: Redis, redis_queue: RedisJobQueue
) -> None:
    entry_id = redis_client.xadd(redis_queue.stream, {"job_id": "garbage"})

    with pytest.raises(MalformedMessageError) as exc_info:
        redis_queue.dequeue("consumer-a", timeout_ms=100)
    redis_queue.acknowledge(exc_info.value.message_id)

    assert exc_info.value.message_id == entry_id
    assert exc_info.value.fields == {"job_id": "garbage"}
    assert pending_count(redis_client, redis_queue) == 0


def test_reclaimed_malformed_entry_raises(
    redis_client: Redis, redis_queue: RedisJobQueue
) -> None:
    entry_id = redis_client.xadd(redis_queue.stream, {"attempt": "1"})
    with pytest.raises(MalformedMessageError):
        redis_queue.dequeue("crashed-consumer", timeout_ms=100)

    with pytest.raises(MalformedMessageError) as exc_info:
        redis_queue.recover_stale("rescuer", min_idle_ms=0)

    assert exc_info.value.message_id == entry_id


def test_constructing_queue_again_reuses_existing_group(
    redis_client: Redis, redis_queue: RedisJobQueue
) -> None:
    job_id = uuid4()
    redis_queue.enqueue(job_id)

    second = RedisJobQueue(redis_client, stream=redis_queue.stream, group=redis_queue.group)
    message = second.dequeue("consumer-a", timeout_ms=100)

    assert message is not None
    assert message.job_id == job_id


def test_concurrent_replays_of_one_entry_enqueue_the_job_once(
    redis_client: Redis, redis_queue: RedisJobQueue
) -> None:
    job_id = uuid4()
    redis_queue.enqueue(job_id)
    message = redis_queue.dequeue("consumer-a", timeout_ms=100)
    assert message is not None
    dead_letter_id = redis_queue.dead_letter(
        DeadLetter(message.message_id, DeadLetterReason.MAX_ATTEMPTS_EXCEEDED, job_id, "boom", {})
    )
    operators = 8
    barrier = threading.Barrier(operators)

    def replay(_: int) -> str | None:
        barrier.wait()
        return redis_queue.replay_dead_letter(dead_letter_id, job_id)

    with ThreadPoolExecutor(operators) as pool:
        results = list(pool.map(replay, range(operators)))

    assert len([r for r in results if r is not None]) == 1
    assert redis_queue.dequeue("consumer-a", timeout_ms=100) is not None
    assert redis_queue.dequeue("consumer-a", timeout_ms=10) is None
