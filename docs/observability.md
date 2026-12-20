# Observability

How to tell whether ForgeQueue is working while it runs.

- [Health and readiness](#health-and-readiness): is it up, and can it work?
- [Metrics](#metrics): how much work is waiting, how long it takes, and what
  is failing.

## Health and readiness

The API has two checks, because they answer different questions.

| Route | Question | Checks | Fails when |
| --- | --- | --- | --- |
| `GET /health` | Is the API process running? | Nothing else | The process is dead or stuck |
| `GET /ready` | Can the API do its work right now? | PostgreSQL and Redis | Either one cannot be reached |

`/health` deliberately ignores other services. If it failed during a database
outage, a supervisor could restart API processes that were fine, which adds
load and noise and fixes nothing.

`/ready` is what Docker's health check and deploys wait for. A new version that
cannot reach its database or queue is therefore rolled back.

A failing `/ready` returns 503 and names the service:

```json
{"status": "not ready", "checks": {"postgres": "ok", "redis": "unavailable"}}
```

The response never includes error text, because the route is public and an
error can name hosts or users. The API log records the error type instead, for
example `redis_unavailable error=ConnectionError`.

### How the checks stay fast

- Each check opens a new connection with a 2 second time limit, runs a trivial
  command (`SELECT 1` or `PING`) and closes it. A new connection proves that
  connecting still works, and no connection is held open in between.
- The two checks run at the same time, so the slower one sets the total.
- The route stops waiting after 2.5 seconds whatever the checks are doing. This
  matters because Docker takes 4 seconds to report that a stopped container's
  name is unknown, before any connection time limit starts.

### Measured locally

With the production Compose file on Docker Desktop, 2026-12-20:

| Event | `/ready` result | Time to notice | `/health` |
| --- | --- | --- | --- |
| Redis stopped | 503, Redis unavailable | 2.5 s | 200 |
| PostgreSQL stopped | 503, PostgreSQL unavailable | 2.5 s | 200 |
| PostgreSQL frozen (`docker pause`) | 503, PostgreSQL unavailable | 2.0 s | 200 |
| Each service started again | 200 | On the next request | 200 |

Docker marked the API container unhealthy 65 seconds after Redis stopped,
because it waits for several failed checks in a row.

### Limits

- `/ready` does not check S3 or the workers.
- If PostgreSQL freezes after accepting a connection, `/ready` still answers on
  time, but that check's thread waits until the operating system gives up on
  the connection.
- These checks have not yet run on AWS.

## Metrics

`GET /metrics` serves the numbers below in the text format Prometheus reads.

| Metric | Type | Meaning |
| --- | --- | --- |
| `forgequeue_queue_waiting_jobs` | Gauge | Jobs no worker has taken yet |
| `forgequeue_queue_in_progress_jobs` | Gauge | Jobs a worker has taken and not yet settled |
| `forgequeue_queue_oldest_waiting_seconds` | Gauge | Age of the oldest waiting job, or 0 |
| `forgequeue_dead_letter_jobs` | Gauge | Entries in the dead-letter stream |
| `forgequeue_workers_active` | Gauge | Workers that read from the queue in the last 60 seconds |
| `forgequeue_jobs{status}` | Gauge | Jobs in the database by status |
| `forgequeue_job_attempts_total{outcome}` | Counter | Finished attempts: `succeeded`, `failed` or `abandoned` (the worker stopped mid-job) |
| `forgequeue_job_retries_total` | Counter | Attempts after a job's first |
| `forgequeue_job_wait_seconds` | Histogram | From creation to the start of the first attempt |
| `forgequeue_job_attempt_seconds{outcome}` | Histogram | Length of succeeded and failed attempts |
| `forgequeue_job_end_to_end_seconds` | Histogram | From creation to completion, retries included |
| `forgequeue_metrics_source_up{source}` | Gauge | 1 if the last read of `redis` or `postgres` worked |
| `forgequeue_metrics_source_seconds{source}` | Gauge | How long that read took |

### Computed when read, not counted in memory

Each read of `/metrics` asks Redis and PostgreSQL for current numbers. The
workers keep no counters of their own.

- Nothing is lost when a worker restarts or crashes, and the numbers cover
  every worker whichever API process serves the page.
- Workers need no extra code and no HTTP server.
- The cost is that each read scans the `jobs` and `job_attempts` tables. See
  [Cost](#cost).

The histograms are built from timestamps already stored for each job and
attempt. Rows are only added, never changed after they finish, so the bucket
counts only grow. That is what Prometheus needs to work out rates and
percentiles over any time window.

### Choices worth knowing

- **Backlog from the consumer group, not the stream length.** Finished entries
  stay in a Redis stream, so its length never goes down. In a test, the length
  stayed at 5 after every job was taken. The group's lag (entries not yet read)
  and pending count (read, not yet acknowledged) are the real numbers.
- **Redis's clock for ages.** The oldest job's age compares its stream ID,
  which starts with Redis's time in milliseconds, with Redis's `TIME`. A clock
  difference between the API and Redis cannot distort it.
- **One snapshot.** The PostgreSQL numbers come from one `REPEATABLE READ`
  transaction, so they describe the same moment.
- **Fail fast.** PostgreSQL queries have a 2 second statement time limit, so a
  table lock held by a migration makes the read fail instead of hang. Redis
  reads use their own client with a 2 second limit. Both sources are read at
  once, and the page stops waiting after 2.5 seconds.
- **Partial results.** If one source fails, the page still shows the other,
  and `forgequeue_metrics_source_up` is 0 for the failed one. The error type is
  logged as `metrics_source_failed`; the message is not, because it can name
  hosts or users.
- **Abandoned attempts have no timing.** Their finish time is when the crash
  was noticed, not when work stopped.

### Measured locally

Production Compose file with two workers on Docker Desktop, 2026-12-20. 300
PNG uploads (1600 by 1200 pixels) sent by 16 clients at once:

| Check | Result |
| --- | --- |
| Uploads accepted | 300 of 300 in 4.1 s |
| All completed | 9.7 s after the first upload |
| Highest values seen during the burst (read every 0.25 s) | 130 waiting, oldest 3.0 s, 2 in progress, 2 active workers |
| After the burst | 0 waiting, 0 in progress, oldest 0 |
| Completed jobs and succeeded attempts | 300 on the page, 300 in the database |
| Histogram counts (wait, attempt, end to end) | 300 each |
| Mean attempt time | 0.041 s on the page, 0.041 s in the database |
| `/metrics` response time | 22 ms median, 34 ms slowest of 20 |
| Redis stopped | Page answered in 2.5 s, Redis marked down, PostgreSQL numbers still shown |
| One of two workers stopped | Active workers fell from 2 to 1 after 61 s |

### Cost

Time for PostgreSQL to compute the numbers, median of 15 reads, on a 24-core
desktop with a realistic mix (90% succeed first time, 8% after one retry, 2%
dead-lettered after three failures):

| Jobs | Attempts | Time |
| --- | --- | --- |
| 1,000 | 1,120 | 7 ms |
| 10,000 | 11,238 | 33 ms |
| 100,000 | 111,833 | 205 ms |
| 1,000,000 | 1,118,418 | 1,186 ms |

The time grows in step with history. At the benchmark's 40 jobs a second, a
million jobs is about 7 hours of full load, and a small server is several
times slower than this desktop, so it would reach the 2 second limit well
before then. If that mattered, the options are, in order of effort: cache the
result for a few seconds, keep running totals in a summary table updated by
the workers, or count in each process and export with Prometheus's
multiprocess support.

### Limits

- `forgequeue_workers_active` counts recent readers. A worker sleeping before
  a retry is quiet for up to 30 seconds, still inside the 60 second window.
  Redis keeps the name of every worker that ever read, and a container gets a
  new name each time it is recreated, so the list of names only grows.
- End-to-end time uses the job's last update as its completion time, which
  holds because a completed job never changes.
- Waiting time covers the first attempt only. Time spent waiting between
  retries is inside end-to-end time.
- `/metrics` is as open as the rest of the API. On AWS, the security group
  limits it to one address.
- Not yet run on AWS, and no alerts are defined.
