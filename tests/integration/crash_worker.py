"""Run the real worker, made to die at one chosen step.

    python -m tests.integration.crash_worker <point>

os._exit ends the process at once: no finally blocks, no clean shutdown, no
acknowledgement. To PostgreSQL and Redis that looks like kill -9 or a power
cut. The application code is unchanged; the step is replaced from outside,
at the boundary where the worker calls it.
"""

import os
import sys

import app.job_service as job_service
import app.worker as worker
from app.job_queue import RedisJobQueue
from app.database_job_store import DatabaseJobStore
from app.media_storage import LocalMediaStorage
from app.models import AttemptOutcome

CRASH_EXIT_CODE = 86


def die(*_: object, **__: object) -> None:
    os._exit(CRASH_EXIT_CODE)


def fail(*_: object, **__: object) -> None:
    raise RuntimeError("injected processing failure")


def after(original, condition=lambda *args, **kwargs: True):
    def wrapper(*args, **kwargs):
        result = original(*args, **kwargs)
        if condition(*args, **kwargs):
            die()
        return result

    return wrapper


def install(point: str) -> None:
    if point == "after_dequeue":
        # The message is delivered but nothing is recorded.
        worker.handle_message = die
    elif point == "mid_work":
        # The attempt is recorded and the job is PROCESSING.
        job_service.create_thumbnail = die
    elif point == "after_upload":
        # The thumbnail is stored, but the job is not marked COMPLETED.
        LocalMediaStorage.upload_file = after(LocalMediaStorage.upload_file)
    elif point == "after_complete":
        # Straight after the job is marked COMPLETED. Completing the job and
        # closing its attempt were once two transactions, and a crash between
        # them left the attempt open forever; they are now one, so this is
        # the first moment after either is saved.
        DatabaseJobStore.update_job_and_finish_attempt = after(
            DatabaseJobStore.update_job_and_finish_attempt,
            lambda self, job, number, outcome, *rest: outcome is AttemptOutcome.SUCCEEDED,
        )
    elif point == "before_ack":
        # Everything is recorded, but Redis still has the message pending.
        RedisJobQueue.acknowledge = die
    elif point == "during_backoff":
        # The attempt failed and the job is back to QUEUED, but the retry
        # was never enqueued.
        job_service.create_thumbnail = fail
        worker.retry_delay_seconds = die
    elif point == "after_retry_enqueue":
        # The retry is enqueued, but the original message is not
        # acknowledged, so Redis holds two messages for one job.
        job_service.create_thumbnail = fail
        worker.retry_delay_seconds = lambda attempt: 0
        RedisJobQueue.enqueue = after(RedisJobQueue.enqueue)
    else:
        raise SystemExit(f"unknown crash point {point!r}")


if __name__ == "__main__":
    install(sys.argv[1])
    worker.run_worker()
