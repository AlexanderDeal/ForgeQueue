import logging
import os
import signal
import socket
import time
from collections.abc import Callable, Mapping
from enum import Enum

from app.database import create_database_engine
from app.database_job_store import DatabaseJobStore
from app.dead_letter import DeadLetter, DeadLetterReason
from app.job_queue import (
    JobQueueProtocol,
    MalformedMessageError,
    QueueMessage,
    RedisJobQueue,
)
from app.job_service import JobNotFoundError, JobService
from app.job_store import ABANDONED_ATTEMPT_ERROR, StaleAttemptError
from app.media_storage import MediaStorage, create_media_storage_from_env
from app.models import AttemptOutcome, JobAttempt, JobStatus
from app.redis_client import create_redis_client


logging.basicConfig(
    level=os.getenv("FORGEQUEUE_LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("forgequeue.worker")


THUMBNAIL_SIZE = (200, 200)
ERROR_PAUSE_SECONDS = 1
# How long a worker waits for a new message before checking for stale ones.
BLOCK_MS = 5000
# How long a delivered message may sit unacknowledged before another worker
# takes it over. Longer than any normal job, so a live worker keeps its job.
RECLAIM_AFTER_MS = 60_000


def reclaim_after_ms_from_env(environ: Mapping[str, str] = os.environ) -> int:
    """Read FORGEQUEUE_RECLAIM_AFTER_MS. Tests shorten it to recover quickly."""
    value = int(environ.get("FORGEQUEUE_RECLAIM_AFTER_MS", RECLAIM_AFTER_MS))
    if value <= 0:
        raise ValueError("FORGEQUEUE_RECLAIM_AFTER_MS must be positive")
    return value


def output_key_for(input_key: str, job_id: object) -> str:
    # One fixed key per job, so a retry overwrites the same result instead
    # of leaving copies behind.
    suffix = ".jpg" if input_key.lower().endswith((".jpg", ".jpeg")) else ".png"
    return f"results/{job_id}{suffix}"


def retry_delay_seconds(attempt: int) -> int:
    return min(2**attempt, 30)


def handle_message(
    message: QueueMessage,
    service: JobService,
    queue: JobQueueProtocol,
    max_attempts: int,
    storage: MediaStorage,
    worker_name: str,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Process one delivered message and settle it on the queue.

    Every path that returns normally settles the message: it is acknowledged,
    re-enqueued for a retry, or moved to the dead-letter stream. A message is
    left pending only if this function raises, which happens when PostgreSQL
    or Redis cannot be reached. It is then reclaimed later.

    Each processing attempt is recorded before work begins. An attempt still
    open when its job is delivered again means the previous worker died, and
    that crash uses up one attempt of the retry budget like a failure does.
    """
    try:
        job = service.get_job(message.job_id)
    except JobNotFoundError as exc:
        # Retrying cannot create the missing row, so this message can never
        # succeed.
        logger.error(
            "job_not_found job_id=%s message_id=%s", message.job_id, message.message_id
        )
        dead_letter(
            queue,
            message,
            DeadLetterReason.JOB_NOT_FOUND,
            error=str(exc),
            attempts=(),
        )
        return

    if job.status is JobStatus.COMPLETED:
        queue.acknowledge(message.message_id)
        logger.info("duplicate_job_ignored job_id=%s", job.id)
        return

    if job.status is JobStatus.DEAD_LETTERED:
        # PostgreSQL was updated but the Redis move never happened, usually
        # because the worker died in between. Finish the move. The last
        # attempt is the one that exhausted the budget, so it gives the reason.
        attempts = tuple(service.get_attempts(job.id))
        logger.warning("completing_dead_letter job_id=%s", job.id)
        dead_letter(
            queue, message, reason_for_final_attempt(attempts), job.error, attempts
        )
        return

    if service.abandon_open_attempts(job.id):
        logger.warning(
            "crashed_attempt_detected job_id=%s attempt=%s",
            job.id,
            message.attempt + 1,
        )
        settle_failed_attempt(
            message,
            service,
            queue,
            max_attempts,
            ABANDONED_ATTEMPT_ERROR,
            DeadLetterReason.REPEATED_CRASHES,
            sleep,
        )
        return

    if service.attempts_used(job.id) >= max_attempts:
        # Every allowed attempt has been made, but the worker that recorded
        # the last failure died before dead-lettering the job.
        attempts = tuple(service.get_attempts(job.id))
        error = job.error or (attempts[-1].error if attempts else None) or "retries exhausted"
        dead_letter_exhausted(message, service, queue, error, reason_for_final_attempt(attempts))
        return

    # Failures in these two calls come from the job store, so they propagate
    # and leave the message pending rather than consuming a retry.
    job = service.reset_to_queued(job.id)
    attempt = service.start_attempt(job.id, worker_name)

    try:
        output_key = output_key_for(job.input_key, job.id)
        service.process_job(job.id, storage, output_key, THUMBNAIL_SIZE, attempt=attempt)
    except StaleAttemptError:
        log_superseded(attempt)
        return
    except Exception as exc:
        logger.exception(
            "job_failed job_id=%s attempt=%s attempt_number=%s",
            message.job_id,
            message.attempt + 1,
            attempt.attempt_number,
        )
        # process_job has usually recorded the failure already. This covers
        # errors raised before it could. If the attempt was closed as
        # ABANDONED instead, another worker owns the job now, and settling
        # it here would undo that worker's outcome.
        recorded = service.close_attempt_if_open(attempt, AttemptOutcome.FAILED, str(exc))
        if recorded is AttemptOutcome.ABANDONED:
            log_superseded(attempt)
            return
        settle_failed_attempt(
            message,
            service,
            queue,
            max_attempts,
            str(exc),
            DeadLetterReason.MAX_ATTEMPTS_EXCEEDED,
            sleep,
        )
        return

    # process_job closed the attempt as SUCCEEDED in the same transaction
    # that marked the job COMPLETED.
    queue.acknowledge(message.message_id)
    logger.info(
        "job_completed job_id=%s attempt_number=%s", job.id, attempt.attempt_number
    )


def log_superseded(attempt: JobAttempt) -> None:
    # The message itself was reclaimed and settled by the worker that took
    # over, so there is nothing to acknowledge or retry.
    logger.warning(
        "attempt_superseded job_id=%s attempt_number=%s",
        attempt.job_id,
        attempt.attempt_number,
    )


def settle_failed_attempt(
    message: QueueMessage,
    service: JobService,
    queue: JobQueueProtocol,
    max_attempts: int,
    error: str,
    reason: DeadLetterReason,
    sleep: Callable[[float], None],
) -> None:
    # The count comes from the attempt rows, which survive a crash. The
    # message's attempt number does not: a worker that dies before
    # enqueueing the retry loses it.
    used = service.attempts_used(message.job_id)
    if used < max_attempts:
        service.reset_to_queued(message.job_id)
        sleep(retry_delay_seconds(used - 1))
        # The attempt number in the message is informational only.
        queue.enqueue(message.job_id, used)
        queue.acknowledge(message.message_id)
        return

    dead_letter_exhausted(message, service, queue, error, reason)


def dead_letter_exhausted(
    message: QueueMessage,
    service: JobService,
    queue: JobQueueProtocol,
    error: str,
    reason: DeadLetterReason,
) -> None:
    # PostgreSQL is updated before Redis: if the worker dies between the two,
    # the message stays pending and the DEAD_LETTERED branch of
    # handle_message finishes the move when it is reclaimed. The opposite
    # order could leave a job FAILED with no message left to retry it.
    job = service.get_job(message.job_id)
    if job.status is not JobStatus.FAILED:
        job = service.fail_job(job.id, error)
    job = service.dead_letter_job(job.id)
    attempts = tuple(service.get_attempts(job.id))
    logger.error(
        "job_dead_lettered job_id=%s reason=%s attempts=%s",
        job.id,
        reason.value,
        service.attempts_used(job.id),
    )
    dead_letter(queue, message, reason, job.error, attempts)


def reason_for_final_attempt(attempts: tuple[JobAttempt, ...]) -> DeadLetterReason:
    if attempts and attempts[-1].outcome is AttemptOutcome.ABANDONED:
        return DeadLetterReason.REPEATED_CRASHES
    return DeadLetterReason.MAX_ATTEMPTS_EXCEEDED


def dead_letter(
    queue: JobQueueProtocol,
    message: QueueMessage,
    reason: DeadLetterReason,
    error: str | None,
    attempts: tuple[JobAttempt, ...],
) -> None:
    queue.dead_letter(
        DeadLetter(
            original_message_id=message.message_id,
            reason=reason,
            job_id=message.job_id,
            error=error,
            original_fields={"job_id": str(message.job_id), "attempt": str(message.attempt)},
            attempts=attempts,
        )
    )


class PollOutcome(Enum):
    IDLE = "idle"
    HANDLED = "handled"
    HANDLER_FAILED = "handler_failed"


def poll_once(
    queue: JobQueueProtocol,
    consumer: str,
    handle: Callable[[QueueMessage], None],
    block_ms: int = BLOCK_MS,
    reclaim_after_ms: int = RECLAIM_AFTER_MS,
) -> PollOutcome:
    """Fetch and handle at most one message.

    A malformed message is dead-lettered so it cannot be redelivered forever.
    An error from the handler is logged rather than raised, which leaves the
    message pending for a later reclaim; the HANDLER_FAILED outcome lets the
    caller back off instead of draining the stream while a dependency such as
    PostgreSQL is down. Errors from the queue itself, such as Redis being
    unreachable, propagate to the caller.
    """
    try:
        message = queue.dequeue(consumer, timeout_ms=block_ms)
        if message is None:
            message = queue.recover_stale(consumer, min_idle_ms=reclaim_after_ms)
    except MalformedMessageError as exc:
        logger.error(
            "malformed_message_dead_lettered message_id=%s fields=%r",
            exc.message_id,
            exc.fields,
        )
        queue.dead_letter(
            DeadLetter(
                original_message_id=exc.message_id,
                reason=DeadLetterReason.MALFORMED_MESSAGE,
                job_id=None,
                error=str(exc.__cause__ or exc),
                original_fields=exc.fields or {},
            )
        )
        return PollOutcome.HANDLED

    if message is None:
        return PollOutcome.IDLE

    try:
        handle(message)
    except Exception:
        logger.exception(
            "message_left_pending message_id=%s job_id=%s",
            message.message_id,
            message.job_id,
        )
        return PollOutcome.HANDLER_FAILED
    return PollOutcome.HANDLED


def run_worker() -> None:
    # First, so a storage misconfiguration stops the worker before it connects.
    storage = create_media_storage_from_env()
    engine = create_database_engine()
    redis_client = create_redis_client()
    queue = RedisJobQueue(redis_client)
    service = JobService(DatabaseJobStore(engine))
    consumer = os.getenv("FORGEQUEUE_WORKER_NAME", socket.gethostname())
    max_attempts = int(os.getenv("FORGEQUEUE_MAX_ATTEMPTS", "3"))
    reclaim_after_ms = reclaim_after_ms_from_env()
    stopping = False

    def handle(message: QueueMessage) -> None:
        handle_message(message, service, queue, max_attempts, storage, consumer)

    def request_stop(signum: int, frame: object) -> None:
        nonlocal stopping
        del signum, frame
        stopping = True

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)

    logger.info("worker_started consumer=%s", consumer)
    try:
        while not stopping:
            try:
                outcome = poll_once(
                    queue, consumer, handle, reclaim_after_ms=reclaim_after_ms
                )
            except Exception:
                # Keep the process alive through Redis outages.
                logger.exception("poll_failed consumer=%s", consumer)
                outcome = PollOutcome.HANDLER_FAILED
            if outcome is PollOutcome.HANDLER_FAILED:
                # Pause so a broken dependency is not hit in a tight loop.
                time.sleep(ERROR_PAUSE_SECONDS)
    except KeyboardInterrupt:
        logger.info("worker_stopping")
    finally:
        redis_client.close()
        engine.dispose()


if __name__ == "__main__":
    run_worker()
