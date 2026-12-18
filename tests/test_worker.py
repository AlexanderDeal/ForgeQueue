from pathlib import Path
from uuid import UUID, uuid4

import pytest
from PIL import Image

from app.job_queue import InMemoryJobQueue, QueueMessage
from app.job_service import JobService
from app.job_store import JobStore
from app.models import Job, JobStatus
from app.worker import handle_message, retry_delay_seconds

MAX_ATTEMPTS = 3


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


def queued_job(service: JobService, input_path: Path) -> Job:
    job = service.create_job(input_path)
    return service.queue_job(job.id)


def valid_image(tmp_path: Path) -> Path:
    path = tmp_path / "input.png"
    Image.new("RGB", (400, 300), color="green").save(path)
    return path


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
        result_dir=tmp_path / "results",
        sleep=sleep,
    )


def test_successful_job_is_completed_and_acknowledged(
    service: JobService, queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    job = queued_job(service, valid_image(tmp_path))
    message = QueueMessage("m-1", job.id, attempt=0)

    handle(message, service, queue, tmp_path, sleep)

    job = service.get_job(job.id)
    assert job.status is JobStatus.COMPLETED
    assert job.output_path == tmp_path / "results" / f"{job.id}.png"
    with Image.open(job.output_path) as thumbnail:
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
    job = queued_job(service, tmp_path / "missing.png")

    handle(QueueMessage("m-1", job.id, attempt=1), service, queue, tmp_path, sleep)

    job = service.get_job(job.id)
    assert job.status is JobStatus.QUEUED
    assert job.error
    assert sleep.calls == [2]
    assert [(m.job_id, m.attempt) for m in queue.messages] == [(job.id, 2)]
    assert queue.acknowledged == ["m-1"]


def test_failure_on_final_attempt_leaves_job_failed_and_acknowledged(
    service: JobService, queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    job = queued_job(service, tmp_path / "missing.png")
    final_attempt = MAX_ATTEMPTS - 1

    handle(
        QueueMessage("m-1", job.id, attempt=final_attempt),
        service,
        queue,
        tmp_path,
        sleep,
    )

    assert service.get_job(job.id).status is JobStatus.FAILED
    assert queue.messages == []
    assert queue.acknowledged == ["m-1"]
    assert sleep.calls == []


def test_persistently_failing_job_is_attempted_max_attempts_times(
    service: JobService, queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    job = queued_job(service, tmp_path / "missing.png")
    queue.enqueue(job.id)

    handled = 0
    while (message := queue.dequeue("worker-1")) is not None:
        handle(message, service, queue, tmp_path, sleep)
        handled += 1

    assert handled == MAX_ATTEMPTS
    assert service.get_job(job.id).status is JobStatus.FAILED
    assert queue.acknowledged == ["1", "2", "3"]
    assert sleep.calls == [1, 2]


def test_message_for_unknown_job_is_acknowledged_without_crashing(
    service: JobService, queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    message = QueueMessage("m-1", uuid4())

    handle(message, service, queue, tmp_path, sleep)

    assert queue.acknowledged == ["m-1"]
    assert queue.messages == []
    assert sleep.calls == []


def unwritable_result_dir(tmp_path: Path) -> Path:
    # A regular file where the result directory should be makes mkdir fail
    # before the job reaches PROCESSING, like a misconfigured volume would.
    (tmp_path / "results").write_text("not a directory")
    return tmp_path


def test_failure_before_processing_starts_is_retried(
    service: JobService, queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    job = queued_job(service, valid_image(tmp_path))
    unwritable_result_dir(tmp_path)

    handle(QueueMessage("m-1", job.id), service, queue, tmp_path, sleep)

    assert service.get_job(job.id).status is JobStatus.QUEUED
    assert [(m.job_id, m.attempt) for m in queue.messages] == [(job.id, 1)]
    assert queue.acknowledged == ["m-1"]


def test_failure_before_processing_starts_on_final_attempt_marks_job_failed(
    service: JobService, queue: InMemoryJobQueue, sleep: RecordingSleep, tmp_path: Path
) -> None:
    job = queued_job(service, valid_image(tmp_path))
    unwritable_result_dir(tmp_path)

    handle(
        QueueMessage("m-1", job.id, attempt=MAX_ATTEMPTS - 1),
        service,
        queue,
        tmp_path,
        sleep,
    )

    job = service.get_job(job.id)
    assert job.status is JobStatus.FAILED
    assert job.error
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
