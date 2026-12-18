import logging
import os
import signal
import socket
import time
from collections.abc import Callable
from pathlib import Path

from app.database import create_database_engine
from app.database_job_store import DatabaseJobStore
from app.job_queue import JobQueueProtocol, QueueMessage, RedisJobQueue
from app.job_service import JobService
from app.models import JobStatus
from app.redis_client import create_redis_client


logging.basicConfig(
    level=os.getenv("FORGEQUEUE_LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("forgequeue.worker")


THUMBNAIL_SIZE = (200, 200)


def output_path_for(input_path: Path, job_id: object, result_dir: Path) -> Path:
    suffix = ".jpg" if input_path.suffix.lower() in {".jpg", ".jpeg"} else ".png"
    return result_dir / f"{job_id}{suffix}"


def retry_delay_seconds(attempt: int) -> int:
    return min(2**attempt, 30)


def handle_message(
    message: QueueMessage,
    service: JobService,
    queue: JobQueueProtocol,
    max_attempts: int,
    result_dir: Path,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Process one delivered message and settle it on the queue.

    Every path that returns normally acknowledges the message. A message is
    left unacknowledged only if this function raises, in which case it stays
    in the consumer group's pending list and is reclaimed later.
    """
    try:
        job = service.get_job(message.job_id)
        if job.status is JobStatus.COMPLETED:
            queue.acknowledge(message.message_id)
            logger.info("duplicate_job_ignored job_id=%s", job.id)
            return
        if job.status in {JobStatus.PROCESSING, JobStatus.FAILED}:
            job = service.retry_job(job.id)
        output_path = output_path_for(job.input_path, job.id, result_dir)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        service.process_job(job.id, output_path, THUMBNAIL_SIZE)
        queue.acknowledge(message.message_id)
        logger.info("job_completed job_id=%s", job.id)
    except Exception:
        logger.exception(
            "job_failed job_id=%s attempt=%s",
            message.job_id,
            message.attempt + 1,
        )
        if message.attempt + 1 < max_attempts:
            service.retry_job(message.job_id)
            sleep(retry_delay_seconds(message.attempt))
            queue.enqueue(message.job_id, message.attempt + 1)
        queue.acknowledge(message.message_id)


def run_worker() -> None:
    engine = create_database_engine()
    redis_client = create_redis_client()
    queue = RedisJobQueue(redis_client)
    service = JobService(DatabaseJobStore(engine))
    consumer = os.getenv("FORGEQUEUE_WORKER_NAME", socket.gethostname())
    max_attempts = int(os.getenv("FORGEQUEUE_MAX_ATTEMPTS", "3"))
    result_dir = Path(os.getenv("FORGEQUEUE_RESULT_DIR", "storage/results"))
    stopping = False

    def request_stop(signum: int, frame: object) -> None:
        nonlocal stopping
        del signum, frame
        stopping = True

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)

    logger.info("worker_started consumer=%s", consumer)
    try:
        while not stopping:
            message = queue.dequeue(consumer)
            if message is None:
                message = queue.recover_stale(consumer)
                if message is None:
                    continue
            handle_message(message, service, queue, max_attempts, result_dir)
    except KeyboardInterrupt:
        logger.info("worker_stopping")
    finally:
        redis_client.close()
        engine.dispose()


if __name__ == "__main__":
    run_worker()
