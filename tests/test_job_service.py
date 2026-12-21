import tempfile
from pathlib import Path
from uuid import uuid4

import pytest
from PIL import Image

from app.job_service import JobNotFoundError, JobService
from app.job_store import JobStore
from app.media_storage import LocalMediaStorage, MediaNotFoundError
from app.models import AttemptOutcome, InvalidJobTransitionError, JobStatus


def save_image(media_root: Path, key: str, size: tuple[int, int] = (400, 400)) -> None:
    path = media_root / key
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color="blue").save(path)


class TestJobService:
    def test_create_job(self) -> None:
        store = JobStore()
        job_service = JobService(store)
        job = job_service.create_job("uploads/input.png")
        assert store.get(job.id) is job
        assert job.status is JobStatus.PENDING
        assert job.input_key == "uploads/input.png"
        assert job_service.get_job(job.id) is job

    def test_unknown_job_id(self) -> None:
        store = JobStore()
        job_service = JobService(store)
        with pytest.raises(JobNotFoundError):
            job_service.get_job(uuid4())

    def test_process_job_creates_resized_output(self, tmp_path: Path) -> None:
        store = JobStore()
        save_image(tmp_path, "uploads/input.png")
        job_service = JobService(store)
        job = job_service.create_job("uploads/input.png")
        output_key = f"results/{job.id}.png"
        processed_job = job_service.process_job(job.id, LocalMediaStorage(tmp_path), output_key, (200, 200))
        assert job is processed_job
        assert processed_job.status is JobStatus.COMPLETED
        assert processed_job.output_key == output_key
        with Image.open(tmp_path / output_key) as output_image:
            assert output_image.size == (200, 200)
        assert processed_job.updated_at >= processed_job.created_at

    def test_process_job_records_failure(self, tmp_path: Path) -> None:
        store = JobStore()
        job_service = JobService(store)
        job = job_service.create_job("uploads/missing.png")
        with pytest.raises(MediaNotFoundError):
            job_service.process_job(
                job_id=job.id,
                storage=LocalMediaStorage(tmp_path),
                output_key=f"results/{job.id}.png",
                max_size=(200, 200),
            )

        assert job.status is JobStatus.FAILED
        assert job.error
        assert job.output_key is None
        assert job.updated_at >= job.created_at

    def test_process_completed_job_rejects_transition_without_overwriting_output(
        self, tmp_path: Path
    ) -> None:
        store = JobStore()
        save_image(tmp_path, "uploads/input.png")
        job_service = JobService(store)
        job = job_service.create_job("uploads/input.png")
        output_key = f"results/{job.id}.png"
        output_path = tmp_path / output_key
        job_service.process_job(job.id, LocalMediaStorage(tmp_path), output_key, (200, 200))
        original_output = output_path.read_bytes()

        with pytest.raises(InvalidJobTransitionError) as exc_info:
            job_service.process_job(job.id, LocalMediaStorage(tmp_path), output_key, (100, 100))

        assert exc_info.value.current_status is JobStatus.COMPLETED
        assert exc_info.value.requested_status is JobStatus.PROCESSING
        assert job.status is JobStatus.COMPLETED
        assert job.output_key == output_key
        assert output_path.read_bytes() == original_output

@pytest.mark.parametrize(
    "path",
    [
        [],
        [JobStatus.PROCESSING],
        [JobStatus.PROCESSING, JobStatus.FAILED],
        [JobStatus.PROCESSING, JobStatus.RETRYING],
    ],
    ids=["queued", "processing", "failed", "retrying"],
)
def test_reset_to_queued_recovers_any_unfinished_state(
    tmp_path: Path, path: list[JobStatus]
) -> None:
    service = JobService(JobStore())
    job = service.queue_job(service.create_job(tmp_path / "input.png").id)
    for status in path:
        job.transition_to(status)

    reset = service.reset_to_queued(job.id)

    assert reset.status is JobStatus.QUEUED


def test_reset_to_queued_rejects_completed_job(tmp_path: Path) -> None:
    service = JobService(JobStore())
    job = service.queue_job(service.create_job(tmp_path / "input.png").id)
    job.transition_to(JobStatus.PROCESSING)
    job.transition_to(JobStatus.COMPLETED)

    with pytest.raises(InvalidJobTransitionError):
        service.reset_to_queued(job.id)


def test_fail_job_records_error(tmp_path: Path) -> None:
    service = JobService(JobStore())
    job = service.queue_job(service.create_job(tmp_path / "input.png").id)

    failed = service.fail_job(job.id, "disk full")

    assert failed.status is JobStatus.FAILED
    assert failed.error == "disk full"


def test_attempts_are_recorded_through_service(tmp_path: Path) -> None:
    service = JobService(JobStore())
    job = service.create_job(tmp_path / "input.png")

    attempt = service.start_attempt(job.id, "worker-a")
    service.finish_attempt(attempt, AttemptOutcome.SUCCEEDED)

    [recorded] = service.get_attempts(job.id)
    assert recorded.attempt_number == 1
    assert recorded.worker == "worker-a"
    assert recorded.outcome is AttemptOutcome.SUCCEEDED
    assert recorded.finished_at is not None
    assert recorded.finished_at >= recorded.started_at


def test_process_job_closes_its_attempt_when_it_finishes(tmp_path: Path) -> None:
    service = JobService(JobStore())
    storage = LocalMediaStorage(tmp_path)
    save_image(tmp_path, "uploads/good.png")
    good = service.queue_job(service.create_job("uploads/good.png").id)
    missing = service.queue_job(service.create_job("uploads/missing.png").id)

    completed = service.process_job(
        good.id, storage, "results/good.png", (200, 200),
        attempt=service.start_attempt(good.id, "worker-a"),
    )
    with pytest.raises(Exception):
        service.process_job(
            missing.id, storage, "results/missing.png", (200, 200),
            attempt=service.start_attempt(missing.id, "worker-a"),
        )

    assert completed.status is JobStatus.COMPLETED
    [succeeded] = service.get_attempts(good.id)
    assert succeeded.outcome is AttemptOutcome.SUCCEEDED
    [failed] = service.get_attempts(missing.id)
    assert failed.outcome is AttemptOutcome.FAILED
    assert failed.error == service.get_job(missing.id).error


def test_reset_to_queued_does_not_resurrect_dead_lettered_job(tmp_path: Path) -> None:
    service = JobService(JobStore())
    job = service.queue_job(service.create_job(tmp_path / "input.png").id)
    job.transition_to(JobStatus.FAILED)
    job.transition_to(JobStatus.DEAD_LETTERED)

    with pytest.raises(InvalidJobTransitionError):
        service.reset_to_queued(job.id)

    assert service.get_job(job.id).status is JobStatus.DEAD_LETTERED


def test_dead_letter_job_moves_failed_job_to_dead_lettered(tmp_path: Path) -> None:
    service = JobService(JobStore())
    job = service.queue_job(service.create_job(tmp_path / "input.png").id)
    service.fail_job(job.id, "boom")

    dead = service.dead_letter_job(job.id)

    assert dead.status is JobStatus.DEAD_LETTERED
    assert dead.error == "boom"


def test_abandon_open_attempts_through_service(tmp_path: Path) -> None:
    service = JobService(JobStore())
    job = service.create_job(tmp_path / "input.png")
    service.start_attempt(job.id, "crashed-worker")

    assert service.abandon_open_attempts(job.id) == 1
    assert service.get_attempts(job.id)[0].outcome is AttemptOutcome.ABANDONED


def test_successful_retry_clears_previous_error(tmp_path: Path) -> None:
    service = JobService(JobStore())
    job = service.queue_job(service.create_job("uploads/input.png").id)
    with pytest.raises(MediaNotFoundError):
        service.process_job(job.id, LocalMediaStorage(tmp_path), "results/out.png", (200, 200))
    assert service.get_job(job.id).error

    save_image(tmp_path, "uploads/input.png")
    service.reset_to_queued(job.id)
    completed = service.process_job(job.id, LocalMediaStorage(tmp_path), "results/out.png", (200, 200))

    assert completed.status is JobStatus.COMPLETED
    assert completed.error is None


class UnreachableUploads(LocalMediaStorage):
    def upload_file(self, source: Path, key: str, content_type: str) -> None:
        raise OSError("bucket unreachable")


def test_failed_result_upload_leaves_job_failed_without_output(tmp_path: Path) -> None:
    # The result is uploaded before the job is marked COMPLETED, so a
    # COMPLETED job always has its thumbnail in storage.
    service = JobService(JobStore())
    save_image(tmp_path, "uploads/input.png")
    job = service.create_job("uploads/input.png")

    with pytest.raises(OSError, match="bucket unreachable"):
        service.process_job(job.id, UnreachableUploads(tmp_path), "results/out.png", (200, 200))

    job = service.get_job(job.id)
    assert job.status is JobStatus.FAILED
    assert job.output_key is None
    assert "bucket unreachable" in (job.error or "")


@pytest.mark.parametrize("input_exists", [True, False], ids=["success", "failure"])
def test_process_job_leaves_no_temporary_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, input_exists: bool
) -> None:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(work_dir))
    service = JobService(JobStore())
    if input_exists:
        save_image(tmp_path / "media", "uploads/input.png")
    job = service.create_job("uploads/input.png")
    storage = LocalMediaStorage(tmp_path / "media")

    try:
        service.process_job(job.id, storage, "results/out.png", (200, 200))
    except MediaNotFoundError:
        assert not input_exists

    assert list(work_dir.iterdir()) == []


def test_only_attempts_since_the_last_replay_count_toward_the_limit(tmp_path: Path) -> None:
    service = JobService(JobStore())
    job = service.queue_job(service.create_job("uploads/input.png").id)
    for _ in range(3):
        attempt = service.start_attempt(job.id, "worker-a")
        service.finish_attempt(attempt, AttemptOutcome.FAILED, "boom")
    assert service.attempts_used(job.id) == 3

    service.fail_job(job.id, "boom")
    service.dead_letter_job(job.id)
    service.replay_job(job.id)
    assert service.attempts_used(job.id) == 0

    service.start_attempt(job.id, "worker-a")
    assert service.attempts_used(job.id) == 1
    assert len(service.get_attempts(job.id)) == 4
