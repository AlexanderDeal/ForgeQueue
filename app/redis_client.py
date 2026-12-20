import os

from redis import Redis


def redis_url() -> str:
    return os.getenv("FORGEQUEUE_REDIS_URL", "redis://localhost:6379/0")


def create_redis_client(timeout_seconds: float | None = None) -> Redis:
    # No time limit by default: a worker's blocking read waits up to five
    # seconds by design.
    return Redis.from_url(
        redis_url(), decode_responses=True, socket_timeout=timeout_seconds
    )
