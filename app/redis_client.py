import os

from redis import Redis


def redis_url() -> str:
    return os.getenv("FORGEQUEUE_REDIS_URL", "redis://localhost:6379/0")


def create_redis_client() -> Redis:
    return Redis.from_url(redis_url(), decode_responses=True)
