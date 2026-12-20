"""Queue numbers for /metrics, read from a real Redis.

The stream's length is the obvious measure of a backlog and the wrong one:
acknowledged entries stay in the stream, so it never goes down. These tests
pin the numbers to the consumer group's own counts instead.
"""

import time
from uuid import uuid4

from redis import Redis

from app.dead_letter import DeadLetter, DeadLetterReason
from app.job_queue import RedisJobQueue


def test_empty_queue(redis_queue: RedisJobQueue) -> None:
    stats = redis_queue.stats()
    assert stats.waiting == 0
    assert stats.in_progress == 0
    assert stats.oldest_waiting_seconds == 0
    assert stats.dead_letters == 0
    assert stats.active_workers == 0


def test_counts_follow_the_group_not_the_stream_length(
    redis_client: Redis, redis_queue: RedisJobQueue
) -> None:
    for _ in range(5):
        redis_queue.enqueue(uuid4())
    finished = redis_queue.dequeue("worker-a", timeout_ms=100)
    redis_queue.dequeue("worker-b", timeout_ms=100)
    redis_queue.acknowledge(finished.message_id)

    stats = redis_queue.stats()

    assert redis_client.xlen(redis_queue.stream) == 5
    assert stats.waiting == 3
    assert stats.in_progress == 1
    assert stats.active_workers == 2


def test_oldest_waiting_age(redis_queue: RedisJobQueue) -> None:
    redis_queue.enqueue(uuid4())
    time.sleep(1.2)
    redis_queue.enqueue(uuid4())

    assert 1.1 <= redis_queue.stats().oldest_waiting_seconds < 5

    # Once the older job is taken, the age is the newer job's.
    redis_queue.dequeue("worker-a", timeout_ms=100)
    assert redis_queue.stats().oldest_waiting_seconds < 1

    redis_queue.dequeue("worker-a", timeout_ms=100)
    assert redis_queue.stats().oldest_waiting_seconds == 0


def test_dead_letters_are_counted(redis_queue: RedisJobQueue) -> None:
    job_id = uuid4()
    redis_queue.enqueue(job_id)
    message = redis_queue.dequeue("worker-a", timeout_ms=100)
    redis_queue.dead_letter(
        DeadLetter(message.message_id, DeadLetterReason.MAX_ATTEMPTS_EXCEEDED, job_id, "boom", {})
    )

    stats = redis_queue.stats()

    assert stats.dead_letters == 1
    assert stats.in_progress == 0


def test_quiet_workers_are_not_active(redis_queue: RedisJobQueue) -> None:
    redis_queue.dequeue("worker-a", timeout_ms=10)
    assert redis_queue.stats(active_within_ms=5_000).active_workers == 1
    time.sleep(0.5)
    assert redis_queue.stats(active_within_ms=300).active_workers == 0
