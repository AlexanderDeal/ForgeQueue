"""Checks on /metrics, the Prometheus page, with fixed numbers in place of
Redis and PostgreSQL. The real reads are tested in tests/integration."""

import threading
import time
from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

from app.job_queue import QueueStats
from app.job_stats import DURATION_BUCKETS, Histogram, JobStats
from app.main import app, get_metrics_registry
from app.metrics import MetricsCollector, build_registry
from app.models import AttemptOutcome, JobStatus

client = TestClient(app)

QUEUE = QueueStats(
    waiting=3, in_progress=1, oldest_waiting_seconds=2.5, dead_letters=4, active_workers=2
)


def histogram(values: list[float]) -> Histogram:
    return Histogram(
        buckets=tuple(sum(1 for v in values if v <= b) for b in DURATION_BUCKETS),
        count=len(values),
        sum=sum(values),
    )


JOBS = JobStats(
    jobs_by_status={s.value: 0 for s in JobStatus} | {"COMPLETED": 7, "QUEUED": 2},
    attempts_by_outcome={"SUCCEEDED": 7, "FAILED": 2, "ABANDONED": 1},
    retries=3,
    wait=histogram([0.03, 0.2, 40]),
    attempt={"SUCCEEDED": histogram([0.07, 0.3]), "FAILED": histogram([2])},
    end_to_end=histogram([0.5, 400]),
)


@pytest.fixture
def serve() -> Iterator[Callable[..., dict[tuple, float]]]:
    """Serve /metrics from the given readers and return its samples by
    (name, labels)."""

    def get(read_queue=lambda: QUEUE, read_jobs=lambda: JOBS) -> dict[tuple, float]:
        registry = build_registry(MetricsCollector(read_queue, read_jobs))
        app.dependency_overrides[get_metrics_registry] = lambda: registry
        response = client.get("/metrics")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/plain")
        return {
            (s.name, tuple(sorted(s.labels.items()))): s.value
            for family in text_string_to_metric_families(response.text)
            for s in family.samples
        }

    yield get
    app.dependency_overrides.clear()


def test_queue_numbers(serve) -> None:
    samples = serve()
    assert samples[("forgequeue_queue_waiting_jobs", ())] == 3
    assert samples[("forgequeue_queue_in_progress_jobs", ())] == 1
    assert samples[("forgequeue_queue_oldest_waiting_seconds", ())] == 2.5
    assert samples[("forgequeue_dead_letter_jobs", ())] == 4
    assert samples[("forgequeue_workers_active", ())] == 2


def test_job_counts(serve) -> None:
    samples = serve()
    assert samples[("forgequeue_jobs", (("status", "completed"),))] == 7
    assert samples[("forgequeue_jobs", (("status", "dead_lettered"),))] == 0
    assert samples[("forgequeue_job_attempts_total", (("outcome", "abandoned"),))] == 1
    assert samples[("forgequeue_job_retries_total", ())] == 3


def test_timings_are_prometheus_histograms(serve) -> None:
    samples = serve()
    wait = "forgequeue_job_wait_seconds"
    assert samples[(f"{wait}_bucket", (("le", "0.05"),))] == 1
    assert samples[(f"{wait}_bucket", (("le", "1.0"),))] == 2
    assert samples[(f"{wait}_bucket", (("le", "+Inf"),))] == 3
    assert samples[(f"{wait}_count", ())] == 3
    assert samples[(f"{wait}_sum", ())] == pytest.approx(40.23)
    attempt = "forgequeue_job_attempt_seconds"
    assert samples[(f"{attempt}_bucket", (("le", "0.1"), ("outcome", "succeeded")))] == 1
    assert samples[(f"{attempt}_count", (("outcome", "failed"),))] == 1
    assert samples[("forgequeue_job_end_to_end_seconds_count", ())] == 2


def test_each_source_reports_that_it_worked(serve) -> None:
    samples = serve()
    for source in ("redis", "postgres"):
        assert samples[("forgequeue_metrics_source_up", (("source", source),))] == 1
        assert samples[("forgequeue_metrics_source_seconds", (("source", source),))] >= 0


def test_one_source_down_leaves_the_other(serve, caplog) -> None:
    def broken() -> QueueStats:
        raise ConnectionError("cannot reach redis at secret-host")

    samples = serve(read_queue=broken)

    assert samples[("forgequeue_metrics_source_up", (("source", "redis"),))] == 0
    assert samples[("forgequeue_metrics_source_up", (("source", "postgres"),))] == 1
    assert ("forgequeue_queue_waiting_jobs", ()) not in samples
    assert samples[("forgequeue_jobs", (("status", "completed"),))] == 7
    assert "metrics_source_failed source=redis error=ConnectionError" in caplog.text
    assert "secret-host" not in caplog.text


def test_unknown_backlog_is_left_out(serve) -> None:
    samples = serve(read_queue=lambda: QueueStats(None, 1, 0.0, 0, 1))
    assert ("forgequeue_queue_waiting_jobs", ()) not in samples
    assert samples[("forgequeue_queue_in_progress_jobs", ())] == 1


def test_a_stuck_source_cannot_hold_up_the_page(serve) -> None:
    # Docker takes 4 seconds to report that a stopped container's name is
    # unknown, before the Redis client's own time limit starts.
    release = threading.Event()

    def stuck() -> QueueStats:
        release.wait(30)
        return QUEUE

    started = time.monotonic()
    samples = serve(read_queue=stuck)
    elapsed = time.monotonic() - started
    release.set()

    assert elapsed < 3
    assert samples[("forgequeue_metrics_source_up", (("source", "redis"),))] == 0
    assert samples[("forgequeue_metrics_source_up", (("source", "postgres"),))] == 1


def test_sources_are_read_at_the_same_time(serve) -> None:
    def slow(stats):
        def read():
            time.sleep(0.6)
            return stats
        return read

    started = time.monotonic()
    serve(read_queue=slow(QUEUE), read_jobs=slow(JOBS))
    assert time.monotonic() - started < 1.1


def test_buckets_can_tell_fast_attempts_apart() -> None:
    # A thumbnail attempt takes about 40 ms. With no bucket bound below 50 ms,
    # every attempt lands in the first bucket and Prometheus can only guess a
    # median of 25 ms and a 95th percentile of 47.5 ms, whatever the truth.
    assert sum(1 for bound in DURATION_BUCKETS if bound < 0.05) >= 2
    assert list(DURATION_BUCKETS) == sorted(DURATION_BUCKETS)
