import io
from collections.abc import Iterator
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from PIL import Image
from sqlalchemy import create_engine

import app.job_service as job_service_module
from app.database_job_store import DatabaseJobStore
from app.database_models import Base
from app.dead_letter import DeadLetter, DeadLetterReason
from app.job_queue import InMemoryJobQueue, MalformedMessageError, QueueMessage
from app.job_service import JobService
from app.job_store import ABANDONED_ATTEMPT_ERROR, JobStore
from app.media_storage import LocalMediaStorage, S3MediaStorage
from app.models import AttemptOutcome, Job, JobStatus
from app.worker import PollOutcome, handle_message, poll_once, retry_delay_seconds
from tests.conftest import MEDIA_BUCKET

MAX_ATTEMPTS = 3
WORKER_NAME = "worker-test"


class RecordingSleep:
    def __init__(self) -> None:
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


@pytest.fixture
def service() -> JobService:
    return JobService(JobStore())


@pytest.fixture
def queue() -> InMemoryJobQueue:
    return InMemoryJobQueue()


@pytest.fixture
def sleep() -> RecordingSleep:
    return RecordingSleep()


def queued_job(service: JobService, input_key: str) -> Job:
    job = service.create_job(input_key)
    return service.queue_job(job.id)


def save_image(media_root: Path, key: str) -> None:
    path = media_root / key
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (400, 300), color="green").save(path)


def valid_image(tmp_path: Path) -> str:
    save_image(tmp_path, "uploads/input.png")
    return "uploads/input.png"


def handle(
    message: QueueMessage,
    service: JobService,
    queue: InMemoryJobQueue,
    tmp_path: Path,
    sleep: RecordingSleep,
) -> None:
    handle_message(
        message,
        service,
        queue,
        max_attempts=MAX_ATTEMPTS,
        storage=LocalMediaStorage(tmp_path),
        worker_name=WORKER_NAME,
        sleep=sleep,
    )


def attempt_summary(service: JobService, job_id: UUID) -> list[tuple]:
    return [
        (a.attempt_number, a.worker, a.outcome, a.error is not None)
        for a in service.get_attempts(job_id)
    ]


def test_successful_attempt_is_recorded(
    service: JobService, queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    job = queued_job(service, valid_image(tmp_path))

    handle(QueueMessage("m-1", job.id), service, queue, tmp_path, sleep)

    assert attempt_summary(service, job.id) == [
        (1, WORKER_NAME, AttemptOutcome.SUCCEEDED, False)
    ]


def test_every_failed_attempt_is_recorded_with_its_error(
    service: JobService, queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    job = queued_job(service, "uploads/missing.png")
    queue.enqueue(job.id)

    while (message := queue.dequeue("worker-1")) is not None:
        handle(message, service, queue, tmp_path, sleep)

    assert attempt_summary(service, job.id) == [
        (number, WORKER_NAME, AttemptOutcome.FAILED, True)
        for number in range(1, MAX_ATTEMPTS + 1)
    ]


def earlier_failed_attempts(service: JobService, job: Job, count: int) -> None:
    # The database is the record of how many attempts a job has had; the
    # attempt number in a message is only a hint.
    for _ in range(count):
        attempt = service.start_attempt(job.id, "earlier-worker")
        service.finish_attempt(attempt, AttemptOutcome.FAILED, "earlier failure")


def crashed_mid_attempt(service: JobService, job: Job) -> None:
    # Simulate a worker that started an attempt and died before finishing it.
    service.start_attempt(job.id, "crashed-worker")
    job.transition_to(JobStatus.PROCESSING)


def test_detected_crash_uses_a_retry_and_requeues_with_backoff(
    service: JobService, queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    job = queued_job(service, valid_image(tmp_path))
    crashed_mid_attempt(service, job)

    handle(QueueMessage("m-1", job.id, attempt=0), service, queue, tmp_path, sleep)

    assert attempt_summary(service, job.id) == [
        (1, "crashed-worker", AttemptOutcome.ABANDONED, True)
    ]
    assert service.get_job(job.id).status is JobStatus.QUEUED
    assert [(m.job_id, m.attempt) for m in queue.messages] == [(job.id, 1)]
    assert sleep.calls == [1]
    assert queue.acknowledged == ["m-1"]


def test_job_requeued_after_crash_is_processed_on_next_delivery(
    service: JobService, queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    job = queued_job(service, valid_image(tmp_path))
    crashed_mid_attempt(service, job)
    handle(QueueMessage("m-1", job.id), service, queue, tmp_path, sleep)

    retry = queue.dequeue("worker-1")
    assert retry is not None
    handle(retry, service, queue, tmp_path, sleep)

    assert service.get_job(job.id).status is JobStatus.COMPLETED
    assert attempt_summary(service, job.id) == [
        (1, "crashed-worker", AttemptOutcome.ABANDONED, True),
        (2, WORKER_NAME, AttemptOutcome.SUCCEEDED, False),
    ]


def test_crash_on_final_attempt_dead_letters_as_repeated_crashes(
    service: JobService, queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    job = queued_job(service, valid_image(tmp_path))
    earlier_failed_attempts(service, job, MAX_ATTEMPTS - 1)
    crashed_mid_attempt(service, job)

    handle(
        QueueMessage("m-1", job.id, attempt=MAX_ATTEMPTS - 1),
        service,
        queue,
        tmp_path,
        sleep,
    )

    job = service.get_job(job.id)
    assert job.status is JobStatus.DEAD_LETTERED
    assert job.error == ABANDONED_ATTEMPT_ERROR
    [entry] = queue.dead_letters
    assert entry.reason is DeadLetterReason.REPEATED_CRASHES
    assert entry.job_id == job.id
    assert entry.original_message_id == "m-1"
    assert [a.outcome for a in entry.attempts] == [AttemptOutcome.FAILED] * (
        MAX_ATTEMPTS - 1
    ) + [AttemptOutcome.ABANDONED]
    assert queue.messages == []
    assert queue.acknowledged == ["m-1"]
    assert sleep.calls == []


def test_duplicate_delivery_of_completed_job_records_no_attempt(
    service: JobService, queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    job = queued_job(service, valid_image(tmp_path))
    handle(QueueMessage("m-1", job.id), service, queue, tmp_path, sleep)

    handle(QueueMessage("m-2", job.id), service, queue, tmp_path, sleep)

    assert len(service.get_attempts(job.id)) == 1


def test_successful_job_is_completed_and_acknowledged(
    service: JobService, queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    job = queued_job(service, valid_image(tmp_path))
    message = QueueMessage("m-1", job.id, attempt=0)

    handle(message, service, queue, tmp_path, sleep)

    job = service.get_job(job.id)
    assert job.status is JobStatus.COMPLETED
    assert job.output_key == f"results/{job.id}.png"
    with Image.open(tmp_path / job.output_key) as thumbnail:
        assert thumbnail.size == (200, 150)
    assert queue.acknowledged == ["m-1"]
    assert queue.messages == []
    assert sleep.calls == []


def test_duplicate_delivery_of_completed_job_is_acknowledged_without_reprocessing(
    service: JobService, queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    job = queued_job(service, valid_image(tmp_path))
    handle(QueueMessage("m-1", job.id), service, queue, tmp_path, sleep)
    completed_at = service.get_job(job.id).updated_at

    handle(QueueMessage("m-2", job.id), service, queue, tmp_path, sleep)

    job = service.get_job(job.id)
    assert job.status is JobStatus.COMPLETED
    assert job.updated_at == completed_at
    assert queue.acknowledged == ["m-1", "m-2"]
    assert queue.messages == []


def test_reclaimed_job_left_processing_by_crashed_worker_is_completed(
    service: JobService, queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    job = queued_job(service, valid_image(tmp_path))
    job.transition_to(JobStatus.PROCESSING)

    handle(QueueMessage("m-1", job.id), service, queue, tmp_path, sleep)

    assert service.get_job(job.id).status is JobStatus.COMPLETED
    assert queue.acknowledged == ["m-1"]


def test_failure_before_final_attempt_requeues_with_backoff(
    service: JobService, queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    job = queued_job(service, "uploads/missing.png")
    earlier_failed_attempts(service, job, 1)

    handle(QueueMessage("m-1", job.id, attempt=1), service, queue, tmp_path, sleep)

    job = service.get_job(job.id)
    assert job.status is JobStatus.QUEUED
    assert job.error
    assert sleep.calls == [2]
    assert [(m.job_id, m.attempt) for m in queue.messages] == [(job.id, 2)]
    assert queue.acknowledged == ["m-1"]


def test_failure_on_final_attempt_dead_letters_job(
    service: JobService, queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    job = queued_job(service, "uploads/missing.png")
    final_attempt = MAX_ATTEMPTS - 1
    earlier_failed_attempts(service, job, final_attempt)

    handle(
        QueueMessage("m-1", job.id, attempt=final_attempt),
        service,
        queue,
        tmp_path,
        sleep,
    )

    job = service.get_job(job.id)
    assert job.status is JobStatus.DEAD_LETTERED
    [entry] = queue.dead_letters
    assert entry.reason is DeadLetterReason.MAX_ATTEMPTS_EXCEEDED
    assert entry.job_id == job.id
    assert entry.error
    assert entry.error == job.error
    assert entry.original_message_id == "m-1"
    assert entry.original_fields == {"job_id": str(job.id), "attempt": str(final_attempt)}
    assert [(a.attempt_number, a.outcome) for a in entry.attempts] == [
        (number, AttemptOutcome.FAILED) for number in range(1, MAX_ATTEMPTS + 1)
    ]
    assert queue.messages == []
    assert queue.acknowledged == ["m-1"]
    assert sleep.calls == []


def test_persistently_failing_job_is_attempted_max_attempts_times(
    service: JobService, queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    job = queued_job(service, "uploads/missing.png")
    queue.enqueue(job.id)

    handled = 0
    while (message := queue.dequeue("worker-1")) is not None:
        handle(message, service, queue, tmp_path, sleep)
        handled += 1

    assert handled == MAX_ATTEMPTS
    assert service.get_job(job.id).status is JobStatus.DEAD_LETTERED
    assert queue.acknowledged == ["1", "2", "3"]
    assert queue.pending == {}
    assert sleep.calls == [1, 2]
    [entry] = queue.dead_letters
    assert [a.outcome for a in entry.attempts] == [AttemptOutcome.FAILED] * MAX_ATTEMPTS


def test_message_for_unknown_job_is_dead_lettered_without_retrying(
    service: JobService, queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    message = QueueMessage("m-1", uuid4())

    handle(message, service, queue, tmp_path, sleep)

    [entry] = queue.dead_letters
    assert entry.reason is DeadLetterReason.JOB_NOT_FOUND
    assert entry.job_id == message.job_id
    assert entry.error
    assert entry.attempts == ()
    assert queue.acknowledged == ["m-1"]
    assert queue.messages == []
    assert sleep.calls == []


def fail_before_processing(service: JobService, monkeypatch: pytest.MonkeyPatch) -> None:
    # process_job raises before moving the job to PROCESSING, as a storage
    # outage would, so the worker itself must mark the job FAILED.
    def unavailable(*args: object, **kwargs: object) -> None:
        raise OSError("media storage unavailable")

    monkeypatch.setattr(service, "process_job", unavailable)


def test_failure_before_processing_starts_is_retried(
    service: JobService,
    queue: InMemoryJobQueue,
    sleep: RecordingSleep,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = queued_job(service, valid_image(tmp_path))
    fail_before_processing(service, monkeypatch)

    handle(QueueMessage("m-1", job.id), service, queue, tmp_path, sleep)

    assert service.get_job(job.id).status is JobStatus.QUEUED
    assert [(m.job_id, m.attempt) for m in queue.messages] == [(job.id, 1)]
    assert queue.acknowledged == ["m-1"]


def test_failure_before_processing_starts_on_final_attempt_dead_letters_job(
    service: JobService,
    queue: InMemoryJobQueue,
    sleep: RecordingSleep,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = queued_job(service, valid_image(tmp_path))
    earlier_failed_attempts(service, job, MAX_ATTEMPTS - 1)
    fail_before_processing(service, monkeypatch)

    handle(
        QueueMessage("m-1", job.id, attempt=MAX_ATTEMPTS - 1),
        service,
        queue,
        tmp_path,
        sleep,
    )

    job = service.get_job(job.id)
    assert job.status is JobStatus.DEAD_LETTERED
    assert job.error
    [entry] = queue.dead_letters
    assert entry.reason is DeadLetterReason.MAX_ATTEMPTS_EXCEEDED
    assert queue.messages == []
    assert queue.acknowledged == ["m-1"]


def test_reclaimed_job_left_retrying_by_crashed_worker_is_completed(
    service: JobService, queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    job = queued_job(service, valid_image(tmp_path))
    job.transition_to(JobStatus.PROCESSING)
    job.transition_to(JobStatus.RETRYING)

    handle(QueueMessage("m-1", job.id), service, queue, tmp_path, sleep)

    assert service.get_job(job.id).status is JobStatus.COMPLETED
    assert queue.acknowledged == ["m-1"]


class UnavailableStore(JobStore):
    def get(self, job_id: UUID) -> Job | None:
        raise ConnectionError("database unavailable")


def test_unavailable_job_store_leaves_message_unacknowledged(
    queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    service = JobService(UnavailableStore())

    with pytest.raises(ConnectionError):
        handle(QueueMessage("m-1", uuid4()), service, queue, tmp_path, sleep)

    assert queue.acknowledged == []
    assert queue.messages == []


@pytest.mark.parametrize(
    ("attempt", "expected"),
    [(0, 1), (1, 2), (2, 4), (4, 16), (5, 30), (10, 30)],
)
def test_retry_delay_is_exponential_and_capped(attempt: int, expected: int) -> None:
    assert retry_delay_seconds(attempt) == expected


class ScriptedQueue(InMemoryJobQueue):
    """In-memory queue whose dequeue and reclaim results are set by the test."""

    def __init__(
        self,
        dequeued: QueueMessage | Exception | None = None,
        reclaimed: QueueMessage | Exception | None = None,
    ) -> None:
        super().__init__()
        self._dequeued = dequeued
        self._reclaimed = reclaimed
        self.dequeue_timeouts: list[int] = []
        self.reclaim_idle_times: list[int] = []

    @staticmethod
    def _deliver(result: QueueMessage | Exception | None) -> QueueMessage | None:
        if isinstance(result, Exception):
            raise result
        return result

    def dequeue(self, consumer: str, timeout_ms: int = 5000) -> QueueMessage | None:
        self.dequeue_timeouts.append(timeout_ms)
        return self._deliver(self._dequeued)

    def recover_stale(
        self, consumer: str, min_idle_ms: int = 60_000
    ) -> QueueMessage | None:
        self.reclaim_idle_times.append(min_idle_ms)
        return self._deliver(self._reclaimed)


def test_poll_once_waits_and_reclaims_on_the_production_schedule() -> None:
    queue = ScriptedQueue()
    poll_once(queue, "worker-1", lambda message: None)
    assert queue.dequeue_timeouts == [5000]
    # A job is taken from a worker only after a minute without progress.
    assert queue.reclaim_idle_times == [60_000]


def test_poll_once_timings_can_be_shortened_for_tests() -> None:
    queue = ScriptedQueue()
    poll_once(queue, "worker-1", lambda message: None, block_ms=100, reclaim_after_ms=200)
    assert queue.dequeue_timeouts == [100]
    assert queue.reclaim_idle_times == [200]


def test_reclaim_delay_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.worker import reclaim_after_ms_from_env

    assert reclaim_after_ms_from_env({}) == 60_000
    assert reclaim_after_ms_from_env({"FORGEQUEUE_RECLAIM_AFTER_MS": "500"}) == 500
    with pytest.raises(ValueError):
        reclaim_after_ms_from_env({"FORGEQUEUE_RECLAIM_AFTER_MS": "0"})


def test_poll_once_hands_new_message_to_handler() -> None:
    message = QueueMessage("m-1", uuid4())
    handled: list[QueueMessage] = []

    outcome = poll_once(ScriptedQueue(dequeued=message), "worker-1", handled.append)

    assert outcome is PollOutcome.HANDLED
    assert handled == [message]


def test_poll_once_reclaims_stale_message_when_no_new_message() -> None:
    message = QueueMessage("m-1", uuid4())
    handled: list[QueueMessage] = []

    outcome = poll_once(ScriptedQueue(reclaimed=message), "worker-1", handled.append)

    assert outcome is PollOutcome.HANDLED
    assert handled == [message]


def test_poll_once_reports_idle_when_nothing_to_do() -> None:
    handled: list[QueueMessage] = []

    assert poll_once(ScriptedQueue(), "worker-1", handled.append) is PollOutcome.IDLE
    assert handled == []


@pytest.mark.parametrize("source", ["dequeued", "reclaimed"])
def test_poll_once_dead_letters_malformed_message(source: str) -> None:
    error = MalformedMessageError("9-0", {"job_id": "garbage"})
    queue = ScriptedQueue(**{source: error})
    handled: list[QueueMessage] = []

    assert poll_once(queue, "worker-1", handled.append) is PollOutcome.HANDLED
    [entry] = queue.dead_letters
    assert entry.reason is DeadLetterReason.MALFORMED_MESSAGE
    assert entry.job_id is None
    assert entry.error
    assert entry.original_message_id == "9-0"
    assert entry.original_fields == {"job_id": "garbage"}
    assert queue.acknowledged == ["9-0"]
    assert handled == []


def test_poll_once_dead_letters_entry_with_no_fields() -> None:
    queue = ScriptedQueue(reclaimed=MalformedMessageError("9-0", None))

    poll_once(queue, "worker-1", lambda message: None)

    [entry] = queue.dead_letters
    assert entry.original_fields == {}


def test_poll_once_reports_handler_error_and_leaves_message_pending() -> None:
    queue = ScriptedQueue(dequeued=QueueMessage("m-1", uuid4()))

    def failing_handler(message: QueueMessage) -> None:
        raise ConnectionError("database unavailable")

    outcome = poll_once(queue, "worker-1", failing_handler)

    assert outcome is PollOutcome.HANDLER_FAILED
    assert queue.acknowledged == []


def test_poll_once_propagates_queue_errors() -> None:
    queue = ScriptedQueue(dequeued=ConnectionError("redis unavailable"))

    with pytest.raises(ConnectionError):
        poll_once(queue, "worker-1", lambda message: None)


@pytest.mark.parametrize(
    ("last_outcome", "reason"),
    [
        (AttemptOutcome.FAILED, DeadLetterReason.MAX_ATTEMPTS_EXCEEDED),
        (AttemptOutcome.ABANDONED, DeadLetterReason.REPEATED_CRASHES),
    ],
)
def test_redelivered_message_for_dead_lettered_job_completes_the_move(
    service: JobService,
    queue: InMemoryJobQueue,
    sleep: RecordingSleep,
    tmp_path: Path,
    last_outcome: AttemptOutcome,
    reason: DeadLetterReason,
) -> None:
    # The job was marked DEAD_LETTERED but the worker died before the Redis
    # transaction, so the message is still pending and has been reclaimed.
    job = queued_job(service, valid_image(tmp_path))
    attempt = service.start_attempt(job.id, "worker-a")
    service.finish_attempt(attempt, last_outcome, "boom")
    service.fail_job(job.id, "boom")
    service.dead_letter_job(job.id)

    handle(QueueMessage("m-1", job.id), service, queue, tmp_path, sleep)

    assert service.get_job(job.id).status is JobStatus.DEAD_LETTERED
    [entry] = queue.dead_letters
    assert entry.reason is reason
    assert entry.error == "boom"
    assert [a.outcome for a in entry.attempts] == [last_outcome]
    assert len(service.get_attempts(job.id)) == 1
    assert queue.acknowledged == ["m-1"]
    assert queue.messages == []


class FailingDeadLetterQueue(InMemoryJobQueue):
    """Fails the first dead_letter call, as if Redis dropped the connection."""

    def __init__(self) -> None:
        super().__init__()
        self.fail_next_dead_letter = True

    def dead_letter(self, entry: DeadLetter) -> str:
        if self.fail_next_dead_letter:
            self.fail_next_dead_letter = False
            raise ConnectionError("redis unavailable")
        return super().dead_letter(entry)


def test_dead_letter_interrupted_after_database_update_completes_on_reclaim(
    service: JobService, sleep: RecordingSleep, tmp_path: Path
) -> None:
    queue = FailingDeadLetterQueue()
    job = queued_job(service, "uploads/missing.png")
    earlier_failed_attempts(service, job, MAX_ATTEMPTS - 1)
    queue.enqueue(job.id, attempt=MAX_ATTEMPTS - 1)
    message = queue.dequeue("worker-1")
    assert message is not None

    with pytest.raises(ConnectionError):
        handle(message, service, queue, tmp_path, sleep)

    assert service.get_job(job.id).status is JobStatus.DEAD_LETTERED
    assert set(queue.pending) == {message.message_id}
    assert queue.dead_letters == []

    reclaimed = queue.recover_stale("rescuer", min_idle_ms=0)
    assert reclaimed is not None
    handle(reclaimed, service, queue, tmp_path, sleep)

    [entry] = queue.dead_letters
    assert entry.reason is DeadLetterReason.MAX_ATTEMPTS_EXCEEDED
    assert queue.pending == {}
    # Finishing the move records no further attempt.
    assert len(service.get_attempts(job.id)) == MAX_ATTEMPTS




def test_job_that_fails_then_succeeds_reports_no_error(
    service: JobService, queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    job = queued_job(service, "uploads/late.png")
    queue.enqueue(job.id)
    handle(queue.dequeue("worker-1"), service, queue, tmp_path, sleep)
    assert service.get_job(job.id).error

    save_image(tmp_path, "uploads/late.png")
    handle(queue.dequeue("worker-1"), service, queue, tmp_path, sleep)

    job = service.get_job(job.id)
    assert job.status is JobStatus.COMPLETED
    assert job.error is None
    assert [a.outcome for a in service.get_attempts(job.id)] == [
        AttemptOutcome.FAILED,
        AttemptOutcome.SUCCEEDED,
    ]


def image_bytes(image_format: str) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (400, 300), color="green").save(buffer, format=image_format)
    return buffer.getvalue()


def handle_with_storage(
    message: QueueMessage,
    service: JobService,
    queue: InMemoryJobQueue,
    storage: S3MediaStorage,
    sleep: RecordingSleep,
) -> None:
    handle_message(
        message,
        service,
        queue,
        max_attempts=MAX_ATTEMPTS,
        storage=storage,
        worker_name=WORKER_NAME,
        sleep=sleep,
    )


@pytest.mark.parametrize(
    ("image_format", "input_key", "content_type", "suffix"),
    [
        ("PNG", "uploads/in.png", "image/png", ".png"),
        ("JPEG", "uploads/in.jpg", "image/jpeg", ".jpg"),
    ],
)
def test_job_stored_in_s3_is_processed_into_s3(
    service: JobService,
    queue: InMemoryJobQueue,
    sleep: RecordingSleep,
    s3_storage: S3MediaStorage,
    image_format: str,
    input_key: str,
    content_type: str,
    suffix: str,
) -> None:
    s3_storage.put_bytes(input_key, image_bytes(image_format), content_type)
    job = queued_job(service, input_key)

    handle_with_storage(QueueMessage("m-1", job.id), service, queue, s3_storage, sleep)

    job = service.get_job(job.id)
    assert job.status is JobStatus.COMPLETED
    assert job.output_key == f"results/{job.id}{suffix}"
    stored = s3_storage.client.get_object(Bucket=MEDIA_BUCKET, Key=job.output_key)
    assert stored["ContentType"] == content_type
    with Image.open(io.BytesIO(stored["Body"].read())) as thumbnail:
        assert thumbnail.format == image_format
        assert thumbnail.size == (200, 150)
    assert queue.acknowledged == ["m-1"]


def test_missing_s3_input_is_recorded_and_retried(
    service: JobService,
    queue: InMemoryJobQueue,
    sleep: RecordingSleep,
    s3_storage: S3MediaStorage,
) -> None:
    job = queued_job(service, "uploads/missing.png")

    handle_with_storage(QueueMessage("m-1", job.id), service, queue, s3_storage, sleep)

    [attempt] = service.get_attempts(job.id)
    assert attempt.outcome is AttemptOutcome.FAILED
    assert attempt.error == "Media not found: uploads/missing.png"
    assert service.get_job(job.id).status is JobStatus.QUEUED
    assert [(m.job_id, m.attempt) for m in queue.messages] == [(job.id, 1)]


def test_the_database_count_decides_retries_not_the_message(
    service: JobService, queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    # The message says this is the first attempt, but the job has already
    # used all but one. That happens when a worker dies after recording a
    # failure and before enqueueing the retry that would carry the count.
    job = queued_job(service, "uploads/missing.png")
    earlier_failed_attempts(service, job, MAX_ATTEMPTS - 1)

    handle(QueueMessage("m-1", job.id, attempt=0), service, queue, tmp_path, sleep)

    assert service.get_job(job.id).status is JobStatus.DEAD_LETTERED
    assert len(service.get_attempts(job.id)) == MAX_ATTEMPTS
    assert queue.messages == []
    assert sleep.calls == []


def test_a_job_out_of_attempts_is_dead_lettered_without_another_attempt(
    service: JobService, queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    # Every allowed attempt failed, and the worker that recorded the last one
    # died before dead-lettering it. The job is QUEUED and the message is
    # redelivered.
    job = queued_job(service, valid_image(tmp_path))
    earlier_failed_attempts(service, job, MAX_ATTEMPTS)

    handle(QueueMessage("m-1", job.id, attempt=0), service, queue, tmp_path, sleep)

    job = service.get_job(job.id)
    assert job.status is JobStatus.DEAD_LETTERED
    assert job.error == "earlier failure"
    assert len(service.get_attempts(job.id)) == MAX_ATTEMPTS
    [entry] = queue.dead_letters
    assert entry.reason is DeadLetterReason.MAX_ATTEMPTS_EXCEEDED
    assert queue.acknowledged == ["m-1"]


def test_a_replayed_job_gets_a_fresh_set_of_attempts(
    service: JobService, queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    job = queued_job(service, valid_image(tmp_path))
    earlier_failed_attempts(service, job, MAX_ATTEMPTS)
    service.fail_job(job.id, "earlier failure")
    service.dead_letter_job(job.id)
    service.replay_job(job.id)

    handle(QueueMessage("m-1", job.id, attempt=0), service, queue, tmp_path, sleep)

    assert service.get_job(job.id).status is JobStatus.COMPLETED
    assert [a.outcome for a in service.get_attempts(job.id)][-1] is AttemptOutcome.SUCCEEDED



@pytest.fixture
def db_service() -> Iterator[JobService]:
    # The takeover tests use the real database store. The in-memory double
    # hands callers its stored Job objects, so a change a late worker makes
    # in memory would show up as if it had been written, hiding exactly the
    # writes these tests are about.
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    yield JobService(DatabaseJobStore(engine))
    engine.dispose()


def take_over(service: JobService, job: Job, tmp_path: Path) -> None:
    """Another worker decides the frozen one is dead and completes the job."""
    service.abandon_open_attempts(job.id)
    service.reset_to_queued(job.id)
    rescue = service.start_attempt(job.id, "rescuer")
    service.process_job(
        job.id, LocalMediaStorage(tmp_path), f"results/{job.id}.png", (200, 200),
        attempt=rescue,
    )


@pytest.mark.parametrize("late_failure", [False, True])
def test_a_worker_whose_job_was_taken_over_mid_attempt_changes_nothing(
    db_service: JobService,
    queue: InMemoryJobQueue,
    sleep: RecordingSleep,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    late_failure: bool,
) -> None:
    service = db_service
    job = queued_job(service, valid_image(tmp_path))
    real_thumbnail = job_service_module.create_thumbnail

    def stall_then_resume(*args, **kwargs):
        # The worker stalls here long enough to be presumed dead.
        monkeypatch.setattr(job_service_module, "create_thumbnail", real_thumbnail)
        take_over(service, job, tmp_path)
        if late_failure:
            raise RuntimeError("late failure")
        return real_thumbnail(*args, **kwargs)

    monkeypatch.setattr(job_service_module, "create_thumbnail", stall_then_resume)
    handle(QueueMessage("m-1", job.id), service, queue, tmp_path, sleep)
    completed = service.get_job(job.id)

    assert completed.status is JobStatus.COMPLETED
    assert attempt_summary(service, job.id) == [
        (1, WORKER_NAME, AttemptOutcome.ABANDONED, True),
        (2, "rescuer", AttemptOutcome.SUCCEEDED, False),
    ]
    assert queue.messages == []
    assert queue.dead_letters == []
    assert sleep.calls == []


def test_a_worker_whose_job_was_taken_over_before_it_started_work_changes_nothing(
    db_service: JobService,
    queue: InMemoryJobQueue,
    sleep: RecordingSleep,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = db_service
    # The stall comes straight after the attempt is recorded, before the job
    # is marked PROCESSING. The late PROCESSING write must not land.
    job = queued_job(service, valid_image(tmp_path))
    real_start = service.start_attempt

    def start_then_stall(job_id, worker):
        attempt = real_start(job_id, worker)
        monkeypatch.setattr(service, "start_attempt", real_start)
        take_over(service, job, tmp_path)
        return attempt

    monkeypatch.setattr(service, "start_attempt", start_then_stall)
    handle(QueueMessage("m-1", job.id), service, queue, tmp_path, sleep)

    assert service.get_job(job.id).status is JobStatus.COMPLETED
    assert [a.outcome for a in service.get_attempts(job.id)] == [
        AttemptOutcome.ABANDONED,
        AttemptOutcome.SUCCEEDED,
    ]
    assert queue.messages == []
    assert queue.dead_letters == []


def test_a_late_processing_write_cannot_spoil_the_rescuing_attempt(
    db_service: JobService,
    queue: InMemoryJobQueue,
    sleep: RecordingSleep,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = db_service
    # The frozen worker wakes after the rescuer has taken the job over and
    # started its attempt, but before the rescuer begins work. Its late
    # PROCESSING write would make the rescuer's own start look invalid.
    job = queued_job(service, valid_image(tmp_path))
    real_start = service.start_attempt
    rescue = []

    def start_then_stall(job_id, worker):
        attempt = real_start(job_id, worker)
        monkeypatch.setattr(service, "start_attempt", real_start)
        service.abandon_open_attempts(job.id)
        service.reset_to_queued(job.id)
        rescue.append(real_start(job.id, "rescuer"))
        return attempt

    monkeypatch.setattr(service, "start_attempt", start_then_stall)
    handle(QueueMessage("m-1", job.id), service, queue, tmp_path, sleep)

    service.process_job(
        job.id, LocalMediaStorage(tmp_path), f"results/{job.id}.png", (200, 200),
        attempt=rescue[0],
    )
    assert service.get_job(job.id).status is JobStatus.COMPLETED
    assert [a.outcome for a in service.get_attempts(job.id)] == [
        AttemptOutcome.ABANDONED,
        AttemptOutcome.SUCCEEDED,
    ]
