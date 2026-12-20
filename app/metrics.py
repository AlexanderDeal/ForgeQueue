"""The /metrics page, in the text format Prometheus reads.

Nothing is counted in memory. Every read of the page asks Redis and
PostgreSQL for current numbers, so the page is correct whichever API process
serves it and however often workers restart. If one source cannot be read,
the page still shows the other, and forgequeue_metrics_source_up says which
one failed.
"""

import logging
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor, wait

from prometheus_client import CollectorRegistry
from prometheus_client.core import (
    CounterMetricFamily,
    GaugeMetricFamily,
    HistogramMetricFamily,
    Metric,
)
from prometheus_client.utils import floatToGoString

from app.job_queue import QueueStats
from app.job_stats import DURATION_BUCKETS, Histogram, JobStats

logger = logging.getLogger("forgequeue.metrics")

# How long a read of /metrics waits for its sources. Prometheus gives up on a
# scrape after 10 seconds by default.
DEADLINE_SECONDS = 2.5


def _gauge(name: str, documentation: str, value: float) -> GaugeMetricFamily:
    return GaugeMetricFamily(name, documentation, value=value)


def _buckets(histogram: Histogram) -> list[tuple[str, int]]:
    bounds = [floatToGoString(bound) for bound in DURATION_BUCKETS]
    return [*zip(bounds, histogram.buckets), ("+Inf", histogram.count)]


def _histogram(name: str, documentation: str, histogram: Histogram) -> HistogramMetricFamily:
    return HistogramMetricFamily(
        name, documentation, buckets=_buckets(histogram), sum_value=histogram.sum
    )


def queue_metrics(stats: QueueStats) -> Iterator[Metric]:
    if stats.waiting is not None:
        yield _gauge(
            "forgequeue_queue_waiting_jobs",
            "Jobs in the queue that no worker has taken yet.",
            stats.waiting,
        )
    yield _gauge(
        "forgequeue_queue_in_progress_jobs",
        "Jobs a worker has taken and not yet settled.",
        stats.in_progress,
    )
    yield _gauge(
        "forgequeue_queue_oldest_waiting_seconds",
        "Age of the oldest job no worker has taken, or 0 when there is none.",
        stats.oldest_waiting_seconds,
    )
    yield _gauge(
        "forgequeue_dead_letter_jobs",
        "Entries in the dead-letter stream.",
        stats.dead_letters,
    )
    yield _gauge(
        "forgequeue_workers_active",
        "Workers that read from the queue in the last 60 seconds.",
        stats.active_workers,
    )


def job_metrics(stats: JobStats) -> Iterator[Metric]:
    jobs = GaugeMetricFamily(
        "forgequeue_jobs", "Jobs in the database, by status.", labels=["status"]
    )
    for status, count in stats.jobs_by_status.items():
        jobs.add_metric([status.lower()], count)
    yield jobs

    attempts = CounterMetricFamily(
        "forgequeue_job_attempts",
        "Finished processing attempts, by outcome. Abandoned means the worker "
        "stopped mid-job, usually a crash.",
        labels=["outcome"],
    )
    for outcome, count in stats.attempts_by_outcome.items():
        attempts.add_metric([outcome.lower()], count)
    yield attempts

    yield CounterMetricFamily(
        "forgequeue_job_retries",
        "Attempts after a job's first.",
        value=stats.retries,
    )
    yield _histogram(
        "forgequeue_job_wait_seconds",
        "Time from a job's creation to the start of its first attempt.",
        stats.wait,
    )
    attempt = HistogramMetricFamily(
        "forgequeue_job_attempt_seconds",
        "Duration of finished attempts, by outcome.",
        labels=["outcome"],
    )
    for outcome, histogram in stats.attempt.items():
        attempt.add_metric([outcome.lower()], _buckets(histogram), histogram.sum)
    yield attempt
    yield _histogram(
        "forgequeue_job_end_to_end_seconds",
        "Time from a job's creation to its completion, retries included.",
        stats.end_to_end,
    )


def _read_source(
    read: Callable[[], object], to_metrics: Callable[[object], Iterable[Metric]]
) -> tuple[list[Metric] | None, float, str | None]:
    started = time.perf_counter()
    try:
        metrics = list(to_metrics(read()))
    except Exception as exc:
        # The type only: the message can name hosts or users.
        return None, time.perf_counter() - started, type(exc).__name__
    return metrics, time.perf_counter() - started, None


class MetricsCollector:
    def __init__(
        self,
        read_queue: Callable[[], QueueStats],
        read_jobs: Callable[[], JobStats],
        deadline_seconds: float = DEADLINE_SECONDS,
    ) -> None:
        self._sources = {
            "redis": (read_queue, queue_metrics),
            "postgres": (read_jobs, job_metrics),
        }
        self._deadline_seconds = deadline_seconds

    def collect(self) -> Iterator[Metric]:
        up = GaugeMetricFamily(
            "forgequeue_metrics_source_up",
            "1 if the last read of this source for /metrics worked, else 0.",
            labels=["source"],
        )
        seconds = GaugeMetricFamily(
            "forgequeue_metrics_source_seconds",
            "How long the last read of this source for /metrics took.",
            labels=["source"],
        )
        # Both sources at once, so the slower sets the time, not their sum.
        # The deadline covers waits the sources' own limits do not, such as
        # Docker taking 4 seconds to report that a stopped container's name
        # is unknown. A read still running then counts as failed and is left
        # to finish on its own.
        started = time.perf_counter()
        pool = ThreadPoolExecutor(max_workers=len(self._sources))
        futures = {
            name: pool.submit(_read_source, read, to_metrics)
            for name, (read, to_metrics) in self._sources.items()
        }
        pool.shutdown(wait=False)
        wait(futures.values(), timeout=self._deadline_seconds)
        for name, future in futures.items():
            if future.done():
                metrics, elapsed, error = future.result()
            else:
                metrics, elapsed, error = None, time.perf_counter() - started, "Timeout"
            if error is not None:
                logger.warning("metrics_source_failed source=%s error=%s", name, error)
            seconds.add_metric([name], elapsed)
            up.add_metric([name], 0 if metrics is None else 1)
            yield from metrics or ()
        yield up
        yield seconds


def build_registry(collector: MetricsCollector) -> CollectorRegistry:
    # A registry of its own: the library's default one also exports Python
    # process metrics, and would collect once at registration to learn the
    # metric names, which here means a database query at startup.
    registry = CollectorRegistry(auto_describe=False)
    registry.register(collector)
    return registry
