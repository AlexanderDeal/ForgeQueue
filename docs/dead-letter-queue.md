# Dead-Letter Queue

When ForgeQueue gives up on a job, it moves the job's message to a separate
Redis stream, `forgequeue:jobs:dead`, together with the error and the job's
full attempt history. An operator can inspect those entries and replay them
once the cause is fixed. Nothing is silently dropped.

## When a message is dead-lettered

| Reason | Trigger | Retried first? |
| --- | --- | --- |
| `max_attempts_exceeded` | Processing failed on every attempt in the retry budget | Yes |
| `repeated_crashes` | Workers died mid-attempt until the retry budget ran out | Yes |
| `job_not_found` | The message names a job with no PostgreSQL row | No |
| `malformed_message` | The stream entry cannot be parsed | No |

A missing job or an unparseable message can never succeed, so retrying would
only waste work. Before the dead-letter queue existed, both of these crashed
the worker that received them, and the next worker to reclaim the message
crashed the same way.

## Retry budget and crash detection

Every attempt is recorded in the `job_attempts` table before processing
begins, and the budget is counted from those rows. After a failed attempt
that leaves `n` attempts used, the worker re-enqueues the job after an
exponential backoff of `min(2^(n-1), 30)` seconds. When `n` reaches
`FORGEQUEUE_MAX_ATTEMPTS` (default 3), the job is dead-lettered instead. A
worker also checks the count before starting an attempt, so a job whose last
allowed attempt failed just before its worker died is dead-lettered rather
than tried again.

If a worker dies mid-attempt, its row stays open. When the job is delivered
again, the receiving worker closes the open row as `ABANDONED` and treats the
crash as one used attempt, exactly like a recorded failure.

The count once lived in the queue message's `attempt` field. A worker that
recorded a failure and then died during the backoff, before enqueueing the
retry, lost the count: the redelivered original message still said attempt 0,
so the job could be tried more times than allowed. A crash test showed 3
attempts with a limit of 2. The message's `attempt` field is now only a hint
for logs.

A replay gives the job a fresh budget. Its old attempts stay in the history,
so the job stores where the current budget starts
(`jobs.replayed_after_attempt`), and only attempts after that count.

A PostgreSQL outage records no attempts, so it consumes no budget. Healthy
jobs are not dead-lettered just because the database was briefly down.
Counting Redis deliveries instead (as SQS `maxReceiveCount` does) would also
count redeliveries caused by outages.

## Entry format

Each entry is self-contained, so it is useful even if the original message
could not be parsed or the job row has since been deleted.

| Field | Contents |
| --- | --- |
| `reason` | One of the four reasons above |
| `job_id` | Job UUID; absent for malformed messages |
| `error` | The last error message |
| `attempts` | JSON list of attempts: number, worker, start, finish, outcome, error |
| `original_message_id` | Stream ID of the message that was given up on |
| `original_fields` | JSON copy of that message's raw fields |
| `dead_lettered_at` | ISO 8601 UTC timestamp |

Scalars are separate stream fields so `redis-cli XRANGE` output stays
readable. The stream has no `MAXLEN`: trimming would silently delete the
evidence it exists to keep. Its length should be monitored instead.

## Consistency

PostgreSQL and Redis cannot share a transaction, so the order of writes is
chosen so that a crash between them is always recoverable.

**Dead-lettering** updates PostgreSQL first (`FAILED` to `DEAD_LETTERED`),
then runs one Redis `MULTI/EXEC` transaction containing `XADD` to the
dead-letter stream and `XACK` of the original message. If the worker dies
between the two steps, the message stays pending. When another worker
reclaims it, it sees the job is already `DEAD_LETTERED` and finishes the
move. The opposite order could leave a job `FAILED` with no message left to
retry it.

`MULTI/EXEC` guarantees that no other client's commands run between `XADD`
and `XACK`, and that neither runs if the connection drops before `EXEC`. It
does not roll back: if `XADD` failed at execution time, `XACK` would still
run. The only realistic cause would be the dead-letter key holding another
data type.

Delivery into the dead-letter stream is at least once. A rare duplicate
entry for the same job is possible, for example if a connection drops after
`EXEC` runs. Replay tolerates duplicates, as described below.

**Replay** also updates PostgreSQL first (`DEAD_LETTERED` to `QUEUED`), then
runs a Lua script that deletes the entry and enqueues a new message only if
the delete removed something. `MULTI/EXEC` cannot branch on a command's
result; a Lua script runs atomically and can. Without that condition, two
operators replaying the same entry at the same time would both enqueue the
job. An integration test replays one entry from 8 threads at once and
checks that exactly one message is enqueued; it fails if the condition is
removed.

## Runbook

The operator tool runs inside a container that has the application's
settings. It is a command-line tool rather than an HTTP endpoint because the
API has no authentication; access to the host is the access control.

### List entries

```powershell
docker compose exec api python -m app.dlq list
```

```text
ID                 REASON                 JOB                                  ATTEMPTS  DEAD-LETTERED AT         ERROR
1797644150121-0    max_attempts_exceeded  2683b800-8226-4c2c-be95-e0516fd43db2        3  2026-12-19 01:35:50 UTC  Media not found: uploads/06404f3d-79f4-4b9a-a191-2a973c25...
1797635985335-0    job_not_found          b988a831-f339-4ec5-9a8f-e5ebba7faa26        0  2026-12-18 23:19:45 UTC  Job not found: b988a831-f339-4ec5-9a8f-e5ebba7faa26
1797635989327-0    malformed_message      -                                           0  2026-12-18 23:19:49 UTC  badly formed hexadecimal UUID string
1797636000513-0    repeated_crashes       6ccaa7ba-c5e3-4bdb-965d-a8dcd79ec67f        1  2026-12-18 23:20:00 UTC  Worker stopped before recording an outcome

Showing 4 of 4 dead letters.
```

Use `--count N` and `--after <id>` to page through long lists. The rows
above come from two runs: the first was captured again after media moved to
keys, so its error text matches the current code.

### Inspect one entry

```powershell
docker compose exec api python -m app.dlq show 1797644150121-0
```

```text
Dead letter       1797644150121-0
Reason            max_attempts_exceeded
Job               2683b800-8226-4c2c-be95-e0516fd43db2 (current status: DEAD_LETTERED)
Dead-lettered at  2026-12-19 01:35:50 UTC
Original message  1797644150098-0 {"attempt": "2", "job_id": "2683b800-8226-4c2c-be95-e0516fd43db2"}
Error             Media not found: uploads/06404f3d-79f4-4b9a-a191-2a973c256207.png

Attempts
    #  OUTCOME    WORKER               STARTED                  FINISHED                 ERROR
    1  FAILED     efa5ebc7ec3d         2026-12-19 01:35:47 UTC  2026-12-19 01:35:47 UTC  Media not found: ...
    2  FAILED     9c706a221228         2026-12-19 01:35:48 UTC  2026-12-19 01:35:48 UTC  Media not found: ...
    3  FAILED     efa5ebc7ec3d         2026-12-19 01:35:50 UTC  2026-12-19 01:35:50 UTC  Media not found: ...
```

The attempt errors are shortened here; the tool prints them in full. The
worker column is the consumer name, which defaults to the container's host
name.

### Decide what to do

| Reason | Usual cause | Action |
| --- | --- | --- |
| `max_attempts_exceeded` | Bad input, missing file, or a bug | Fix the cause, then `replay` |
| `repeated_crashes` | Out-of-memory or a crash in native code | Find why workers die (container logs, memory limits), then `replay` |
| `job_not_found` | Job row deleted, or a message from another environment | `discard` |
| `malformed_message` | A message written by something other than the API | Investigate the producer, then `discard` |

Replaying without fixing the cause just dead-letters the job again after
another full retry budget.

### Replay

```powershell
docker compose exec api python -m app.dlq replay 1797635979650-0
```

```text
Replayed dead letter 1797635979650-0: job f1286833-e047-454f-b9c8-544583425aa6 is queued as message 1797636417263-0 with a fresh retry budget.
```

Replay looks at the job's current state rather than assuming it:

| Job state | What replay does |
| --- | --- |
| `DEAD_LETTERED` | Moves the job to `QUEUED`, clears its last error, and enqueues a new message with `attempt` 0 |
| `QUEUED`, entry still present | Finishes an earlier replay that died between PostgreSQL and Redis |
| Any other state | Treats the entry as a stale duplicate and removes it without enqueueing |
| No job, or job row missing | Refuses with exit code 1 and suggests `discard` |

Running the same replay twice is safe: the second run reports that the entry
was not found.

To replay everything, optionally filtered by reason:

```powershell
docker compose exec -it api python -m app.dlq replay --all --reason max_attempts_exceeded
```

It asks for confirmation. Without a terminal (`exec -T`, scripts), it aborts
unless `--yes` is passed.

### Discard

```powershell
docker compose exec api python -m app.dlq discard 1797635989327-0
```

This deletes the entry permanently. The job row, if any, keeps its status
and attempt history.

## Known limitations

- **Slow workers look like crashes.** A message idle for 60 seconds can be
  reclaimed from a worker that is still running. The new worker closes the
  running attempt as `ABANDONED` and charges a retry. The slow worker's late
  writes are then rejected, so the outcome stays correct, but the work is
  done twice. Leases with heartbeats would make this rarer; they would not
  remove the need for the fence, since a lease can also expire while its
  holder is stalled.
- **Replay and job creation still cross two systems.** Replay recovers from a
  crash between its PostgreSQL and Redis steps when it is run again, but
  only if an operator runs it again. A transactional outbox would make
  publication automatic.
- **Backoff blocks the worker.** The retry delay is a `sleep` in the worker,
  which cannot process other jobs while it waits. A delayed-retry scheduler
  would remove this.
