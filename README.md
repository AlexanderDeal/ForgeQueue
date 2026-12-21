# ForgeQueue

[![CI](https://github.com/AlexanderDeal/ForgeQueue/actions/workflows/ci.yml/badge.svg)](https://github.com/AlexanderDeal/ForgeQueue/actions/workflows/ci.yml)
[![Python 3.14](https://img.shields.io/badge/Python-3.14-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.141-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)

ForgeQueue is a distributed image-processing service built as a backend
engineering portfolio project. Users upload a PNG or JPEG through a small web
dashboard, the API records a durable job and publishes it to Redis, and a pool
of independent workers creates thumbnails asynchronously.

The project focuses on the systems behind the interface: durable state,
concurrent workers, retry and crash recovery, database migrations, containerized
services, automated tests, and repeatable performance measurement.

![Uploading an image to ForgeQueue on AWS: the job goes from pending to completed, then the thumbnail opens from S3](docs/demo.gif)

*Recorded on the AWS EC2 deployment, with the thumbnail served from a private
S3 bucket. The file picker is cut from the recording.*

## What it demonstrates

- A typed FastAPI API with file-content validation and a 5 MB upload limit
- PostgreSQL as the durable source of truth for job state
- Redis Streams consumer groups for distributing work across worker processes
- Retryable processing with bounded exponential backoff and stale-job recovery
- A dead-letter stream for jobs that exhaust retries, crash workers, or can
  never succeed, with an operator CLI to inspect, replay, and discard them
- Per-attempt job history in PostgreSQL, including attempts lost to crashes
- Idempotent job processing and explicit lifecycle transitions
- Pillow thumbnail generation with aspect-ratio preservation
- Alembic database migrations
- A multi-service Docker Compose development environment
- Unit tests, plus integration tests against real PostgreSQL and Redis, run in
  GitHub Actions CI
- Media storage on local disk or Amazon S3, selected by configuration. In S3
  mode results are served through short-lived presigned URLs. Automated tests
  use moto, a local fake of S3; the AWS deployment was checked against real S3
- A CloudFormation template and [guide](docs/aws-deployment.md) for running the
  stack on one EC2 instance, with an IAM role instead of stored AWS keys
- Continuous deployment from GitHub Actions to AWS without stored AWS keys, with
  a health check and automatic rollback
- Prometheus metrics for queue depth, job timings, failures and retries, plus
  separate liveness and readiness checks ([details](docs/observability.md))
- A local Prometheus and Grafana setup with a ready-made dashboard and
  unit-tested alert rules
- An end-to-end concurrency benchmark

## Architecture

```mermaid
flowchart LR
    Browser[Web dashboard] -->|Upload image| API[FastAPI API]
    API -->|Job metadata| DB[(PostgreSQL)]
    API -->|Job UUID| Queue[(Redis Stream)]
    Queue --> W1[Worker 1]
    Queue --> W2[Worker 2]
    W1 -->|Read and write media| Files[(Shared media volume)]
    W2 -->|Read and write media| Files
    W1 -->|Update status| DB
    W2 -->|Update status| DB
    W1 -->|Give up| DLQ[(Dead-letter stream)]
    W2 -->|Give up| DLQ
    Operator[Operator CLI] -->|Inspect and replay| DLQ
    Browser -->|Poll job status| API
    API -->|Completed thumbnail| Browser
```

PostgreSQL owns job state; Redis is delivery infrastructure. Queue messages
contain only a job UUID and delivery attempt rather than a serialized job.
Workers in one consumer group divide the available work, acknowledge messages
only after handling them, and reclaim stale pending messages after crashes.

Each upload creates one independent job and one result. Multiple workers let
several uploads, from one user or many users, run concurrently.

## Job lifecycle

```text
PENDING -> QUEUED -> PROCESSING -> COMPLETED
             ^            |
             |            +-> FAILED -> RETRYING -> QUEUED  (retry budget left)
             |                  |
             |                  +-> DEAD_LETTERED           (budget used up)
             |                           |
             +---------- replay ---------+
```

Every processing attempt is recorded in PostgreSQL before work begins. A
failed attempt is retried with exponential backoff until
`FORGEQUEUE_MAX_ATTEMPTS` (default 3) is reached. Attempts are counted from
those PostgreSQL rows, not from the queue message, so a crash cannot reset the
count. A worker that dies mid-attempt leaves its attempt open; the next
delivery marks it `ABANDONED` and counts it against the same budget. A job's
final status and its attempt's outcome are saved in one transaction. A worker
that stalls, is presumed dead and later wakes up cannot overwrite the result:
its writes are accepted only while its attempt is still open. When the
budget is used up, the job
becomes `DEAD_LETTERED` and its message moves to the dead-letter stream with
the error and attempt history. Messages for missing jobs and unparseable
messages go straight to the dead-letter stream, since retrying cannot help.

A completed job is not processed again if a duplicate queue delivery occurs.
See [the dead-letter queue design and runbook](docs/dead-letter-queue.md).

## Quick start

### Prerequisites

- Docker Desktop with Docker Compose
- Hardware virtualization enabled if Docker Desktop uses WSL 2 on Windows

### Start the stack

```powershell
git clone https://github.com/AlexanderDeal/ForgeQueue.git
cd ForgeQueue
docker compose up --build
```

Then open:

- Dashboard: <http://127.0.0.1:8000>
- Interactive API documentation: <http://127.0.0.1:8000/docs>
- Health check: <http://127.0.0.1:8000/health>
- Readiness check: <http://127.0.0.1:8000/ready>
- Prometheus metrics: <http://127.0.0.1:8000/metrics>

Compose starts PostgreSQL and Redis, applies Alembic migrations, launches the
API, and starts two worker replicas. PostgreSQL, Redis, and media data use named
volumes, so they survive a normal restart.

Useful commands:

```powershell
# Follow service logs
docker compose logs -f

# Run four workers instead of two
docker compose up -d --scale worker=4

# Stop containers but retain data
docker compose down

# Delete containers and all named-volume data
docker compose down -v
```

## API

| Method | Route | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Check that the API process is running |
| `GET` | `/ready` | Check that the API can reach PostgreSQL and Redis (503 if not) |
| `GET` | `/metrics` | Queue and job metrics in Prometheus format |
| `POST` | `/jobs` | Validate an image and enqueue a job |
| `GET` | `/jobs/{job_id}` | Read the current job status |
| `GET` | `/jobs/{job_id}/result` | Download a completed thumbnail |

Example upload:

```powershell
curl.exe -F "uploaded_file=@C:\path\to\photo.jpg" http://127.0.0.1:8000/jobs
```

### Dead-letter operations

```powershell
docker compose exec api python -m app.dlq list
docker compose exec api python -m app.dlq show <id>
docker compose exec api python -m app.dlq replay <id>
docker compose exec -it api python -m app.dlq replay --all
docker compose exec api python -m app.dlq discard <id>
```

Replay re-enqueues the job with a fresh retry budget. It is safe to run
twice and safe to run concurrently. See
[the runbook](docs/dead-letter-queue.md#runbook) for when to replay and when
to discard.

The dashboard stores friendly filenames in browser local storage. PostgreSQL
stores UUID job identifiers and processing metadata; authentication and
per-user ownership are intentionally outside the current project scope.

### Media storage

Jobs record media keys such as `uploads/<uuid>.png` and
`results/<job id>.png`, which mean the same thing in either backend. The API
and every worker must be given the same settings:

| Variable | Default | Meaning |
| --- | --- | --- |
| `FORGEQUEUE_STORAGE_BACKEND` | `local` | `local` or `s3` |
| `FORGEQUEUE_MEDIA_ROOT` | `storage` | Directory for local storage |
| `FORGEQUEUE_S3_BUCKET` | none | Bucket name; required for `s3` |
| `FORGEQUEUE_S3_REGION` | none | Bucket Region; required for `s3` |
| `FORGEQUEUE_S3_ENDPOINT_URL` | none | Only for a local S3 fake |

A process with incomplete S3 settings refuses to start. S3 credentials come
from boto3's default chain, which on EC2 is the instance role; the settings
never contain keys. In S3 mode, `GET /jobs/{id}/result` answers with a 302
redirect to a presigned URL that expires after 5 minutes.

To run the whole stack in S3 mode against moto instead of AWS:

```powershell
docker compose -f compose.yaml -f compose.s3-local.yaml up -d --build
```

### Production Compose file

`compose.prod.yaml` is the stack for a single server: S3 media storage,
port 80, restart policies, and log rotation capped at three 10 MB files per
container. PostgreSQL and Redis are not published outside the Compose
network. It has no default password: `deploy/create-env.sh <bucket>
<region>` generates one on the server and writes it to `.env` with mode
600, and Compose refuses to start without it. To try it locally against the
S3 fake, add `-f compose.s3-local.yaml`.

## Development without Docker

Python 3.14, PostgreSQL, and Redis must already be running. Create a virtual
environment, install the project, copy the settings from `.env.example` into
your environment, and start each process separately:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
python -m alembic upgrade head
python -m uvicorn app.main:app --reload
```

In another activated terminal:

```powershell
python -m app.worker
```

## Tests

Unit and API tests use in-memory test doubles and need no services:

```powershell
python -m pytest
```

Integration tests run against real PostgreSQL and Redis. They cover the
Alembic migrations, database constraints, row locking, consumer-group
delivery and reclaim, the atomic dead-letter and replay operations, and
worker processes killed or frozen at each step of a job. They
are skipped unless test servers are configured. To run them locally, start
disposable containers and point the tests at them:

```powershell
docker run -d --rm --name forgequeue-test-pg -e POSTGRES_DB=forgequeue_test -e POSTGRES_USER=forgequeue_test -e POSTGRES_PASSWORD=forgequeue_test -p 55432:5432 postgres:18-alpine
docker run -d --rm --name forgequeue-test-redis -p 56379:6379 redis:8-alpine
$env:FORGEQUEUE_TEST_DATABASE_URL = "postgresql+psycopg://forgequeue_test:forgequeue_test@localhost:55432/forgequeue_test"
$env:FORGEQUEUE_TEST_REDIS_URL = "redis://localhost:56379/0"
python -m pytest
```

The PostgreSQL fixture drops and recreates the schema, so it refuses any
database whose name does not contain `test`. Redis tests use uniquely named
streams and delete only those.

GitHub Actions runs every test against PostgreSQL and Redis service
containers on every push and pull request. CI sets
`FORGEQUEUE_REQUIRE_INTEGRATION=1`, so a missing service fails the build
instead of silently skipping the integration tests.

If the tests pass, CI builds the Docker image for ARM and runs the production
stack from it: it migrates a database, uploads a picture and checks the
thumbnail. On `main`, that same image is then published to GitHub's container
registry, tagged with its commit. A last job signs in to AWS without stored
keys and asks the server to switch to that image. It skips when no server is
running, which is the normal state of this demo. To run the check locally, with ports 80 and
5000 free:

```sh
docker build -t forgequeue:local .
sh deploy/smoke-test.sh forgequeue:local
```

## Monitoring

Add `compose.monitoring.yaml` to start Prometheus and Grafana beside the
application:

```bash
docker compose -f compose.yaml -f compose.monitoring.yaml up --build
```

- Grafana dashboard: <http://127.0.0.1:3000>
- Prometheus, including its Alerts page: <http://127.0.0.1:9090>

![Grafana dashboard during a minute of uploads faster than two workers could process: the backlog rises to about 3,600 jobs and drains](docs/grafana-dashboard.png)

The screenshot was taken during a minute of uploads at about 128 a second,
faster than two workers could process them. See
[docs/observability.md](docs/observability.md#dashboard-and-alerts).

## Performance

The benchmark submits images concurrently and measures the entire interval from
upload through `COMPLETED` status. On the development machine, using a 2.8 MB,
2400×1600 JPEG for 30 requests at concurrency 10 produced:

| Workers | Throughput | Mean latency | p95 latency |
| ---: | ---: | ---: | ---: |
| 1 | 28.87 jobs/s | 0.310 s | 0.520 s |
| 2 | 40.30 jobs/s | 0.228 s | 0.363 s |
| 4 | 41.14 jobs/s | 0.223 s | 0.344 s |

Two workers increased throughput by approximately 40%. Four workers produced
little further improvement, showing that another local resource had become the
bottleneck. These numbers describe one machine and workload, not universal
capacity. See [the complete benchmark notes](docs/benchmark-results.md).

Run the same benchmark against a live local stack:

```powershell
python scripts/benchmark.py sample.jpg --workers 2 --requests 100 --concurrency 20
```

## Repository structure

```text
app/                    API, domain model, queue, worker, and storage code
app/dlq.py              Dead-letter inspection and replay CLI
app/static/             Browser dashboard
migrations/             Alembic database migrations
scripts/benchmark.py    Concurrent end-to-end benchmark
tests/                  Unit and API tests
tests/integration/      PostgreSQL and Redis integration tests
docs/                   Design and benchmark documentation
compose.yaml            Local multi-service environment
compose.s3-local.yaml   Override that runs the stack against a fake S3
compose.prod.yaml       Single-server production stack
deploy/create-env.sh    Generates the production .env on the server
deploy/smoke-test.sh    Runs one job through the stack from a built image
deploy/publish-image.sh Pushes an image and prints its digest
deploy/deploy.sh        Switches the server to an image, with rollback
deploy/start-deploy.sh  Asks AWS to run a deploy and reports the result
infra/forgequeue.yaml   CloudFormation template for the AWS deployment
infra/forgequeue-github.yaml  Keyless AWS sign-in for GitHub Actions
Dockerfile              Shared API and worker image
```

## Design trade-offs and next steps

- PostgreSQL and Redis cannot share one atomic transaction. A transactional
  outbox would close the gap between committing a job and publishing it.
- A message idle for 60 seconds can be reclaimed from a worker that is still
  running, which then counts as a crash. The outcome stays correct, because
  the slow worker's late writes are rejected, but the work is done twice and a
  retry is charged. Leases with heartbeats would make this rarer.
- Retry backoff is a `sleep` in the worker, so a worker waiting to retry
  cannot process other jobs. A delayed-retry scheduler would remove this.
- The main job stream is never trimmed, so acknowledged messages accumulate
  in Redis memory.
- Local storage needs the API and workers to share one volume, so it only
  works on a single host. S3 mode removes that limit.
- The result is uploaded before the job is marked completed, so a crash in
  between can leave an orphaned object. The retry overwrites it, because each
  job has one fixed result key, but if every retry fails the object stays.
- The application does not yet implement accounts, authorization, rate limits,
  or per-user job history.
- `/ready` does not check S3 or the workers. A deploy checks the workers
  separately, by watching for restarts.

## AWS deployment

`infra/forgequeue.yaml` creates one `t4g.small` EC2 instance, a private S3
bucket and an IAM role. The instance runs `compose.prod.yaml`. It reads and
writes media with the role's temporary credentials, accepts HTTP from one IP
address, and is managed through AWS Systems Manager instead of SSH.

Each push to `main` that passes CI deploys the tested image by its digest.
GitHub signs in to AWS with a short-lived token and can run only one fixed
command on the server. In a test on AWS, a release that was broken on purpose
passed CI, failed on the server, and was rolled back automatically. All 263
uploads accepted during that test were completed. With one server, a deploy
pauses uploads for about 10 seconds.

This was deployed and tested in `us-east-2` on 2026-12-19 and 2026-12-20 (UTC),
then torn down to stop the cost, so there is no live copy. Running it costs about $17.51 per
month at on-demand prices, or about $5.25 while the `t4g.small` free trial
applies. Nothing in this repository creates AWS resources unless you run the
commands in the [deployment guide](docs/aws-deployment.md), which covers cost,
setup, operation, teardown, and what was and was not tested.

A single instance has no failover and no database backups. A larger deployment
could move the same image to ECS, with RDS for PostgreSQL and ElastiCache for
Redis, at a higher cost.

## License

This project is available under the [MIT License](LICENSE).
