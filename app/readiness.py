"""Checks that say whether the API can reach PostgreSQL and Redis.

Each check opens its own short-lived connection with tight time limits, so a
frozen or unreachable service makes it fail in about CHECK_TIMEOUT_SECONDS
instead of hanging. Errors are logged here and never returned to callers,
because /ready is public and a message can name hosts or users.
"""

import logging

from redis import Redis
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL
from sqlalchemy.pool import NullPool

logger = logging.getLogger("forgequeue.readiness")

# psycopg accepts whole seconds only, and treats 1 as 2.
CHECK_TIMEOUT_SECONDS = 2
# Labels the check's connections in pg_stat_activity.
APPLICATION_NAME = "forgequeue-ready"
# A server that freezes after accepting a PostgreSQL connection is not
# covered: psycopg has no read time limit. /ready still answers on time,
# because read_ready stops waiting, but that check's thread waits until the
# operating system gives up on the connection.


class PostgresCheck:
    def __init__(self, url: URL) -> None:
        # NullPool: every check makes a new connection and closes it, so it
        # proves that new connections work, and holds none open in between.
        self._engine = create_engine(
            url,
            poolclass=NullPool,
            connect_args={
                "connect_timeout": CHECK_TIMEOUT_SECONDS,
                "application_name": APPLICATION_NAME,
            },
        )

    def __call__(self) -> bool:
        try:
            with self._engine.connect() as connection:
                connection.execute(text("SELECT 1"))
        except Exception as exc:
            logger.warning("postgres_unavailable error=%s", type(exc).__name__)
            return False
        return True


class RedisCheck:
    def __init__(self, url: str) -> None:
        # redis-py also uses this limit for connecting when no separate
        # connect limit is given.
        self._client = Redis.from_url(url, socket_timeout=CHECK_TIMEOUT_SECONDS)

    def __call__(self) -> bool:
        try:
            self._client.ping()
        except Exception as exc:
            logger.warning("redis_unavailable error=%s", type(exc).__name__)
            return False
        return True
