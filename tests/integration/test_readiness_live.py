"""The readiness checks against the real PostgreSQL and Redis used in CI."""

import os

from sqlalchemy import Engine, text

from app.readiness import APPLICATION_NAME, PostgresCheck, RedisCheck
from tests.conftest import TEST_REDIS_URL_ENV


def test_postgres_check_passes_against_a_real_database(postgres_engine: Engine) -> None:
    assert PostgresCheck(postgres_engine.url)() is True


def test_postgres_check_keeps_no_connection_open(postgres_engine: Engine) -> None:
    check = PostgresCheck(postgres_engine.url)
    assert check() and check()
    with postgres_engine.connect() as connection:
        open_connections = connection.execute(
            text("SELECT count(*) FROM pg_stat_activity WHERE application_name = :name"),
            {"name": APPLICATION_NAME},
        ).scalar_one()
    assert open_connections == 0


def test_postgres_check_fails_with_a_wrong_password(postgres_engine: Engine) -> None:
    assert PostgresCheck(postgres_engine.url.set(password="wrong"))() is False


def test_redis_check_passes_against_a_real_server(redis_queue) -> None:
    assert RedisCheck(os.environ[TEST_REDIS_URL_ENV])() is True
