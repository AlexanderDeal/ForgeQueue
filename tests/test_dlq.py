import io
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

import pytest
from PIL import Image

from app.dead_letter import DeadLetter, DeadLetterReason
from app.dlq import run
from app.job_queue import InMemoryJobQueue
from app.job_service import JobService
from app.job_store import JobStore
from app.media_storage import LocalMediaStorage
from app.models import InvalidJobTransitionError, Job, JobStatus
from app.worker import handle_message

MAX_ATTEMPTS = 3


class Cli:
    def __init__(self, service: JobService, queue: InMemoryJobQueue) -> None:
        self.service = service
        self.queue = queue
        self.prompts: list[str] = []

    def __call__(self, *argv: str, answer: str = "y") -> tuple[int, str]:
        out = io.StringIO()

        def confirm(prompt: str) -> str:
            self.prompts.append(prompt)
            return answer

        code = run(list(argv), self.service, self.queue, out=out, confirm=confirm)
        return code, out.getvalue()


@pytest.fixture
def service() -> JobService:
    return JobService(JobStore())


@pytest.fixture
def queue() -> InMemoryJobQueue:
    return InMemoryJobQueue()


@pytest.fixture
def cli(service: JobService, queue: InMemoryJobQueue) -> Cli:
    return Cli(service, queue)


def dead_lettered_job(
    service: JobService, queue: InMemoryJobQueue, tmp_path: Path
) -> tuple[Job, str]:
    """Dead-letter a job through the real worker path: its input is missing,
    so every allowed attempt fails."""
    input_key = f"uploads/{uuid4()}.png"
    job = service.queue_job(service.create_job(input_key).id)
    queue.enqueue(job.id)
    while (message := queue.dequeue("worker-1")) is not None:
        handle_message(
            message,
            service,
            queue,
            max_attempts=MAX_ATTEMPTS,
            storage=LocalMediaStorage(tmp_path),
            worker_name="worker-1",
            sleep=lambda seconds: None,
        )
    assert service.get_job(job.id).status is JobStatus.DEAD_LETTERED
    return service.get_job(job.id), queue.dead_letters[-1].dead_letter_id


def malformed_entry(queue: InMemoryJobQueue) -> str:
    return queue.dead_letter(
        DeadLetter("1-0", DeadLetterReason.MALFORMED_MESSAGE, None, "bad", {"job_id": "x"})
    )


def missing_job_entry(queue: InMemoryJobQueue) -> str:
    job_id = uuid4()
    return queue.dead_letter(
        DeadLetter("2-0", DeadLetterReason.JOB_NOT_FOUND, job_id, "gone", {"job_id": str(job_id)})
    )


def test_list_reports_empty_queue(cli: Cli) -> None:
    code, output = cli("list")

    assert code == 0
    assert "No dead letters" in output


def test_list_shows_each_entry_and_total(
    cli: Cli, service: JobService, queue: InMemoryJobQueue, tmp_path: Path
) -> None:
    job, dead_letter_id = dead_lettered_job(service, queue, tmp_path)
    malformed_id = malformed_entry(queue)

    code, output = cli("list")

    assert code == 0
    assert dead_letter_id in output
    assert str(job.id) in output
    assert "max_attempts_exceeded" in output
    assert malformed_id in output
    assert "malformed_message" in output
    assert "2 of 2" in output


def test_list_pages_with_after(
    cli: Cli, service: JobService, queue: InMemoryJobQueue, tmp_path: Path
) -> None:
    first_job, first = dead_lettered_job(service, queue, tmp_path)
    second_job, _ = dead_lettered_job(service, queue, tmp_path)

    _, page_one = cli("list", "--count", "1")
    _, page_two = cli("list", "--count", "1", "--after", first)

    # Compare job UUIDs: an in-memory entry ID such as "2-0" is short enough
    # to turn up by chance inside a random UUID on the other page.
    assert str(first_job.id) in page_one and str(second_job.id) not in page_one
    assert f"--after {first}" in page_one
    assert str(second_job.id) in page_two and str(first_job.id) not in page_two


def test_show_displays_entry_job_status_and_attempt_history(
    cli: Cli, service: JobService, queue: InMemoryJobQueue, tmp_path: Path
) -> None:
    job, dead_letter_id = dead_lettered_job(service, queue, tmp_path)

    code, output = cli("show", dead_letter_id)

    assert code == 0
    assert "max_attempts_exceeded" in output
    assert str(job.id) in output
    assert "DEAD_LETTERED" in output
    assert "worker-1" in output
    assert "FAILED" in output
    assert "Media not found" in output
    assert '"attempt": "2"' in output


def test_show_unknown_entry_fails(cli: Cli) -> None:
    code, output = cli("show", "404-0")

    assert code == 1
    assert "not found" in output


def test_replay_requeues_job_with_fresh_budget_and_removes_entry(
    cli: Cli, service: JobService, queue: InMemoryJobQueue, tmp_path: Path
) -> None:
    job, dead_letter_id = dead_lettered_job(service, queue, tmp_path)

    code, output = cli("replay", dead_letter_id)

    assert code == 0
    assert "Replayed" in output
    job = service.get_job(job.id)
    assert job.status is JobStatus.QUEUED
    assert job.error is None
    assert queue.get_dead_letter(dead_letter_id) is None
    assert [(m.job_id, m.attempt) for m in queue.messages] == [(job.id, 0)]


def test_replayed_job_completes_once_its_cause_is_fixed(
    cli: Cli, service: JobService, queue: InMemoryJobQueue, tmp_path: Path
) -> None:
    job, dead_letter_id = dead_lettered_job(service, queue, tmp_path)
    input_path = tmp_path / job.input_key
    input_path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (400, 300), color="green").save(input_path)

    cli("replay", dead_letter_id)
    message = queue.dequeue("worker-1")
    assert message is not None
    handle_message(
        message, service, queue, MAX_ATTEMPTS, LocalMediaStorage(tmp_path), "worker-1"
    )

    assert service.get_job(job.id).status is JobStatus.COMPLETED
    # Every allowed attempt failed before the replay, then one succeeded.
    assert len(service.get_attempts(job.id)) == MAX_ATTEMPTS + 1


@pytest.mark.parametrize("make_entry", [malformed_entry, missing_job_entry])
def test_replay_refuses_entry_without_a_job_and_keeps_it(
    cli: Cli, queue: InMemoryJobQueue, make_entry: Callable[[InMemoryJobQueue], str]
) -> None:
    dead_letter_id = make_entry(queue)

    code, output = cli("replay", dead_letter_id)

    assert code == 1
    assert "cannot be replayed" in output
    assert "discard" in output
    assert queue.get_dead_letter(dead_letter_id) is not None
    assert queue.messages == []


def test_replay_of_stale_entry_removes_it_without_enqueueing(
    cli: Cli, service: JobService, queue: InMemoryJobQueue, tmp_path: Path
) -> None:
    # A duplicate entry for a job that has since been replayed and completed.
    job, dead_letter_id = dead_lettered_job(service, queue, tmp_path)
    job.transition_to(JobStatus.QUEUED)
    job.transition_to(JobStatus.PROCESSING)
    job.transition_to(JobStatus.COMPLETED)

    code, output = cli("replay", dead_letter_id)

    assert code == 0
    assert "stale" in output
    assert "COMPLETED" in output
    assert queue.get_dead_letter(dead_letter_id) is None
    assert queue.messages == []


def test_replay_finishes_a_replay_interrupted_before_redis(
    cli: Cli, service: JobService, queue: InMemoryJobQueue, tmp_path: Path
) -> None:
    # A previous replay moved the job to QUEUED, then died before Redis.
    job, dead_letter_id = dead_lettered_job(service, queue, tmp_path)
    service.replay_job(job.id)

    code, _ = cli("replay", dead_letter_id)

    assert code == 0
    assert queue.get_dead_letter(dead_letter_id) is None
    assert [(m.job_id, m.attempt) for m in queue.messages] == [(job.id, 0)]


def test_replay_unknown_entry_fails(cli: Cli) -> None:
    code, output = cli("replay", "404-0")

    assert code == 1
    assert "not found" in output


def test_replay_all_asks_for_confirmation_and_can_be_declined(
    cli: Cli, service: JobService, queue: InMemoryJobQueue, tmp_path: Path
) -> None:
    job, dead_letter_id = dead_lettered_job(service, queue, tmp_path)

    code, output = cli("replay", "--all", answer="n")

    assert code == 1
    assert "1 dead letter" in cli.prompts[0]
    assert "Aborted" in output
    assert service.get_job(job.id).status is JobStatus.DEAD_LETTERED
    assert queue.get_dead_letter(dead_letter_id) is not None


def test_replay_all_replays_what_it_can_and_reports_the_rest(
    cli: Cli, service: JobService, queue: InMemoryJobQueue, tmp_path: Path
) -> None:
    first, _ = dead_lettered_job(service, queue, tmp_path)
    second, _ = dead_lettered_job(service, queue, tmp_path)
    malformed_id = malformed_entry(queue)

    code, output = cli("replay", "--all", "--yes")

    assert code == 0
    assert cli.prompts == []
    assert service.get_job(first.id).status is JobStatus.QUEUED
    assert service.get_job(second.id).status is JobStatus.QUEUED
    assert [e.dead_letter_id for e in queue.list_dead_letters()] == [malformed_id]
    assert "replayed 2" in output
    assert "skipped 1" in output


def test_replay_all_can_filter_by_reason(
    cli: Cli, service: JobService, queue: InMemoryJobQueue, tmp_path: Path
) -> None:
    job, _ = dead_lettered_job(service, queue, tmp_path)
    missing_id = missing_job_entry(queue)

    code, _ = cli("replay", "--all", "--yes", "--reason", "max_attempts_exceeded")

    assert code == 0
    assert service.get_job(job.id).status is JobStatus.QUEUED
    assert [e.dead_letter_id for e in queue.list_dead_letters()] == [missing_id]


def test_replay_all_with_nothing_to_replay(cli: Cli) -> None:
    code, output = cli("replay", "--all")

    assert code == 0
    assert "No dead letters" in output


def test_replay_needs_an_id_or_all(cli: Cli) -> None:
    with pytest.raises(SystemExit) as exc_info:
        cli("replay")

    assert exc_info.value.code == 2


def test_discard_removes_entry(cli: Cli, queue: InMemoryJobQueue) -> None:
    dead_letter_id = malformed_entry(queue)

    code, output = cli("discard", dead_letter_id)

    assert code == 0
    assert "Discarded" in output
    assert queue.count_dead_letters() == 0


def test_discard_unknown_entry_fails(cli: Cli) -> None:
    code, output = cli("discard", "404-0")

    assert code == 1
    assert "not found" in output


@pytest.mark.parametrize(
    "path",
    [[], [JobStatus.QUEUED], [JobStatus.QUEUED, JobStatus.PROCESSING, JobStatus.RETRYING]],
    ids=["pending", "queued", "retrying"],
)
def test_replay_job_rejects_job_that_is_not_dead_lettered(
    service: JobService, tmp_path: Path, path: list[JobStatus]
) -> None:
    # PENDING and RETRYING can legally move to QUEUED, but that is not a replay.
    job = service.create_job(tmp_path / "input.png")
    for status in path:
        job.transition_to(status)

    with pytest.raises(InvalidJobTransitionError):
        service.replay_job(job.id)

    assert service.get_job(job.id).status is (path[-1] if path else JobStatus.PENDING)


def test_replay_all_without_terminal_input_aborts_instead_of_crashing(
    service: JobService, queue: InMemoryJobQueue, tmp_path: Path
) -> None:
    job, _ = dead_lettered_job(service, queue, tmp_path)
    out = io.StringIO()

    def no_terminal(prompt: str) -> str:
        raise EOFError

    code = run(["replay", "--all"], service, queue, out=out, confirm=no_terminal)

    assert code == 1
    assert "Aborted" in out.getvalue()
    assert "--yes" in out.getvalue()
    assert service.get_job(job.id).status is JobStatus.DEAD_LETTERED
