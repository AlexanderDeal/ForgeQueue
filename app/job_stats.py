"""Job numbers and timings for monitoring, read from PostgreSQL.

Everything is computed from rows the application already writes, so nothing
is lost when a worker restarts or crashes, and every worker is covered. The
cost is that each read scans the jobs and job_attempts tables; see
docs/observability.md for measurements.

The timings are cumulative histograms over all history. Rows are only ever
added, so the bucket counts only grow, which is what Prometheus needs to work
out rates and percentiles over any time window.
"""

from dataclasses import dataclass

from sqlalchemy import Connection, Engine, text

from app.models import AttemptOutcome, JobStatus

# Upper bounds in seconds. A thumbnail attempt takes 25 to 50 ms, so two
# bounds sit below 50 ms to tell fast attempts apart. Waits and end-to-end
# times include retry back-off, which reaches 30 seconds.
DURATION_BUCKETS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300)

# Abandoned attempts are left out of attempt timings: their finish time is
# when the crash was noticed, not when the work stopped.
TIMED_OUTCOMES = (AttemptOutcome.SUCCEEDED.value, AttemptOutcome.FAILED.value)


@dataclass(frozen=True)
class Histogram:
    # buckets[i] counts values <= DURATION_BUCKETS[i]; count includes all.
    buckets: tuple[int, ...]
    count: int
    sum: float


@dataclass(frozen=True)
class JobStats:
    jobs_by_status: dict[str, int]
    attempts_by_outcome: dict[str, int]
    retries: int
    wait: Histogram
    attempt: dict[str, Histogram]
    end_to_end: Histogram


# From creation to the start of the first attempt.
_WAIT = """
    SELECT extract(epoch FROM a.started_at - j.created_at) AS seconds
    FROM job_attempts a JOIN jobs j ON j.id = a.job_id
    WHERE a.attempt_number = 1
"""
_ATTEMPT = """
    SELECT extract(epoch FROM finished_at - started_at) AS seconds
    FROM job_attempts WHERE outcome = :outcome
"""
# updated_at is the completion time: a completed job never changes again.
_END_TO_END = """
    SELECT extract(epoch FROM updated_at - created_at) AS seconds
    FROM jobs WHERE status = 'COMPLETED'
"""


def _histogram(connection: Connection, values_sql: str, **params: object) -> Histogram:
    # The bounds are constants defined above, never user input.
    columns = ", ".join(
        f"count(*) FILTER (WHERE seconds <= {bound})" for bound in DURATION_BUCKETS
    )
    row = connection.execute(
        text(f"SELECT {columns}, count(*), coalesce(sum(seconds), 0) FROM ({values_sql}) v"),
        params,
    ).one()
    return Histogram(
        buckets=tuple(int(c) for c in row[:-2]), count=int(row[-2]), sum=float(row[-1])
    )


def read_job_stats(engine: Engine, timeout_ms: int = 2000) -> JobStats:
    # One REPEATABLE READ transaction, so all the numbers describe the same
    # moment. The time limit applies to each statement, so a table lock held
    # by a migration makes this fail fast instead of waiting.
    with engine.connect().execution_options(
        isolation_level="REPEATABLE READ"
    ) as connection, connection.begin():
        connection.execute(text(f"SET LOCAL statement_timeout = {int(timeout_ms)}"))
        jobs_by_status = {status.value: 0 for status in JobStatus}
        jobs_by_status.update(
            connection.execute(text("SELECT status, count(*) FROM jobs GROUP BY status")).all()
        )
        attempts_by_outcome = {outcome.value: 0 for outcome in AttemptOutcome}
        attempts_by_outcome.update(
            connection.execute(
                text(
                    "SELECT outcome, count(*) FROM job_attempts"
                    " WHERE outcome IS NOT NULL GROUP BY outcome"
                )
            ).all()
        )
        retries = connection.execute(
            text("SELECT count(*) FROM job_attempts WHERE attempt_number > 1")
        ).scalar_one()
        return JobStats(
            jobs_by_status=jobs_by_status,
            attempts_by_outcome=attempts_by_outcome,
            retries=int(retries),
            wait=_histogram(connection, _WAIT),
            attempt={o: _histogram(connection, _ATTEMPT, outcome=o) for o in TIMED_OUTCOMES},
            end_to_end=_histogram(connection, _END_TO_END),
        )
