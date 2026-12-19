import os
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from moto import mock_aws
from redis import Redis
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url

from app.job_queue import RedisJobQueue
from app.media_storage import S3MediaStorage, create_s3_client

ROOT = Path(__file__).resolve().parents[1]

TEST_DATABASE_URL_ENV = "FORGEQUEUE_TEST_DATABASE_URL"
TEST_REDIS_URL_ENV = "FORGEQUEUE_TEST_REDIS_URL"
# CI sets this so a misconfigured service fails the build instead of
# silently skipping every integration test.
REQUIRE_INTEGRATION_ENV = "FORGEQUEUE_REQUIRE_INTEGRATION"


def alembic_config() -> Config:
    # Built without alembic.ini so env.py does not call logging.fileConfig,
    # which would disable the application's loggers for the rest of the run.
    config = Config()
    config.set_main_option("script_location", str(ROOT / "migrations"))
    return config


def skip_or_fail(reason: str) -> None:
    if os.getenv(REQUIRE_INTEGRATION_ENV) == "1":
        pytest.fail(reason)
    pytest.skip(reason)


@pytest.fixture(scope="session")
def postgres_migration_env() -> Iterator[None]:
    """Point the application's database settings at the test database.

    Alembic's env.py reads the same FORGEQUEUE_DB_* variables as the
    application, so migrations here run through the production code path.
    """
    raw_url = os.getenv(TEST_DATABASE_URL_ENV)
    if not raw_url:
        skip_or_fail(f"{TEST_DATABASE_URL_ENV} is not set")
    url = make_url(raw_url)
    if "test" not in (url.database or ""):
        # The fixture drops the public schema; refuse anything that does not
        # look like a disposable test database.
        pytest.fail(f"Refusing to reset non-test database {url.database!r}")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("FORGEQUEUE_DB_USER", url.username or "")
        patch.setenv("FORGEQUEUE_DB_PASSWORD", url.password or "")
        patch.setenv("FORGEQUEUE_DB_HOST", url.host or "localhost")
        patch.setenv("FORGEQUEUE_DB_PORT", str(url.port or 5432))
        patch.setenv("FORGEQUEUE_DB_NAME", url.database or "")
        yield


@pytest.fixture(scope="session")
def postgres_engine(postgres_migration_env: None) -> Iterator[Engine]:
    """An engine for a test database migrated from empty to the latest revision."""
    engine = create_engine(make_url(os.environ[TEST_DATABASE_URL_ENV]))
    with engine.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))
    command.upgrade(alembic_config(), "head")
    yield engine
    engine.dispose()


@pytest.fixture
def clean_postgres(postgres_engine: Engine) -> Iterator[Engine]:
    yield postgres_engine
    with postgres_engine.begin() as connection:
        connection.execute(text("TRUNCATE jobs CASCADE"))


@pytest.fixture(scope="session")
def redis_client() -> Iterator[Redis]:
    raw_url = os.getenv(TEST_REDIS_URL_ENV)
    if not raw_url:
        skip_or_fail(f"{TEST_REDIS_URL_ENV} is not set")
    client = Redis.from_url(raw_url, decode_responses=True)
    client.ping()
    yield client
    client.close()


@pytest.fixture
def redis_queue(redis_client: Redis) -> Iterator[RedisJobQueue]:
    """A queue on streams unique to this test, deleted afterward.

    Unique key names isolate tests without FLUSHDB, so pointing the suite at
    the wrong Redis cannot wipe unrelated data.
    """
    prefix = f"forgequeue-test:{uuid4().hex}"
    queue = RedisJobQueue(
        redis_client,
        stream=f"{prefix}:jobs",
        group="test-workers",
    )
    yield queue
    keys = list(redis_client.scan_iter(match=f"{prefix}:*"))
    if keys:
        redis_client.delete(*keys)


MEDIA_BUCKET = "forgequeue-media-test"
MEDIA_REGION = "us-east-2"


@pytest.fixture
def fake_aws_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    # moto intercepts every call, but fake credentials make sure that a bug in
    # the test setup can never sign a request with the developer's real ones.
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", MEDIA_REGION)


@pytest.fixture
def s3_storage(fake_aws_credentials: None) -> Iterator[S3MediaStorage]:
    """S3 media storage backed by moto's in-process fake of S3."""
    with mock_aws():
        client = create_s3_client(MEDIA_REGION)
        client.create_bucket(
            Bucket=MEDIA_BUCKET,
            CreateBucketConfiguration={"LocationConstraint": MEDIA_REGION},
        )
        yield S3MediaStorage(client, MEDIA_BUCKET)
