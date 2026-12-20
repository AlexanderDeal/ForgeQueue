# Observability

How to tell whether ForgeQueue is working while it runs.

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
