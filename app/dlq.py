"""Operator tool for the dead-letter stream.

Run inside a container that has the application's settings, for example:

    docker compose exec api python -m app.dlq list
    docker compose exec api python -m app.dlq show <id>
    docker compose exec api python -m app.dlq replay <id>
    docker compose exec api python -m app.dlq replay --all [--reason R] [--yes]
    docker compose exec api python -m app.dlq discard <id>

This is a command-line tool rather than an HTTP endpoint because the API has
no authentication: a replay endpoint would let anyone re-run jobs. Access to
the host that runs the containers is the access control.
"""

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import TextIO
from uuid import UUID

from app.dead_letter import DeadLetter, DeadLetterReason
from app.job_queue import JobQueueProtocol
from app.job_service import JobNotFoundError, JobService
from app.models import JobStatus

ERROR_PREVIEW_CHARS = 60


class ReplayOutcome(Enum):
    REPLAYED = "replayed"
    STALE_REMOVED = "stale_removed"
    NOT_REPLAYABLE = "not_replayable"
    ALREADY_REMOVED = "already_removed"


@dataclass(frozen=True)
class ReplayResult:
    outcome: ReplayOutcome
    detail: str


def replay_entry(
    entry: DeadLetter, service: JobService, queue: JobQueueProtocol
) -> ReplayResult:
    """Replay one dead-letter entry, deciding what to do from the job's state.

    PostgreSQL is updated before Redis, as when dead-lettering. If the
    process dies in between, the job is left QUEUED with its entry still
    present, and replaying the entry again finishes the job.
    """
    if entry.dead_letter_id is None:
        raise ValueError("Only stored dead-letter entries can be replayed")
    if entry.job_id is None:
        return ReplayResult(
            ReplayOutcome.NOT_REPLAYABLE, "it is a malformed message with no job"
        )
    try:
        job = service.get_job(entry.job_id)
    except JobNotFoundError:
        return ReplayResult(
            ReplayOutcome.NOT_REPLAYABLE, f"job {entry.job_id} no longer exists"
        )

    if job.status is JobStatus.DEAD_LETTERED:
        service.replay_job(job.id)
    elif job.status is not JobStatus.QUEUED:
        # A duplicate entry for a job that has already been replayed and has
        # moved on. Enqueueing it again would only cause a duplicate delivery.
        if not queue.discard_dead_letter(entry.dead_letter_id):
            return ReplayResult(ReplayOutcome.ALREADY_REMOVED, "")
        return ReplayResult(
            ReplayOutcome.STALE_REMOVED,
            f"job {job.id} is already {job.status.value}, so nothing was enqueued",
        )
    # QUEUED with its entry still present means an earlier replay updated
    # PostgreSQL but died before Redis; enqueueing now finishes it.

    message_id = queue.replay_dead_letter(entry.dead_letter_id, job.id)
    if message_id is None:
        return ReplayResult(ReplayOutcome.ALREADY_REMOVED, "")
    return ReplayResult(
        ReplayOutcome.REPLAYED,
        f"job {job.id} is queued as message {message_id} with a fresh retry budget",
    )


def _format_time(value: datetime | None) -> str:
    if value is None:
        return "-"
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _preview(text: str | None) -> str:
    if not text:
        return "-"
    single_line = " ".join(text.split())
    if len(single_line) <= ERROR_PREVIEW_CHARS:
        return single_line
    return single_line[: ERROR_PREVIEW_CHARS - 3] + "..."


def _job_status(service: JobService, job_id: UUID | None) -> str:
    if job_id is None:
        return "-"
    try:
        return f"{job_id} (current status: {service.get_job(job_id).status.value})"
    except JobNotFoundError:
        return f"{job_id} (job not found)"


def _list(args: argparse.Namespace, queue: JobQueueProtocol, out: TextIO) -> int:
    total = queue.count_dead_letters()
    entries = queue.list_dead_letters(count=args.count, after=args.after)
    if not entries:
        print("No dead letters." if args.after is None else
              f"No dead letters after {args.after}.", file=out)
        return 0

    row = "{:<18} {:<22} {:<36} {:>8}  {:<23}  {}"
    print(row.format("ID", "REASON", "JOB", "ATTEMPTS", "DEAD-LETTERED AT", "ERROR"), file=out)
    for entry in entries:
        print(
            row.format(
                str(entry.dead_letter_id),
                entry.reason.value,
                str(entry.job_id) if entry.job_id else "-",
                len(entry.attempts),
                _format_time(entry.dead_lettered_at),
                _preview(entry.error),
            ),
            file=out,
        )
    print(f"\nShowing {len(entries)} of {total} dead letters.", file=out)
    last_id = entries[-1].dead_letter_id
    if len(entries) == args.count and queue.list_dead_letters(count=1, after=last_id):
        print(f"Next page: python -m app.dlq list --count {args.count} --after {last_id}",
              file=out)
    return 0


def _show(
    args: argparse.Namespace, service: JobService, queue: JobQueueProtocol, out: TextIO
) -> int:
    entry = queue.get_dead_letter(args.id)
    if entry is None:
        print(f"Dead letter {args.id} not found.", file=out)
        return 1

    print(f"Dead letter       {entry.dead_letter_id}", file=out)
    print(f"Reason            {entry.reason.value}", file=out)
    print(f"Job               {_job_status(service, entry.job_id)}", file=out)
    print(f"Dead-lettered at  {_format_time(entry.dead_lettered_at)}", file=out)
    print(
        f"Original message  {entry.original_message_id} "
        f"{json.dumps(entry.original_fields, sort_keys=True)}",
        file=out,
    )
    print(f"Error             {entry.error or '-'}", file=out)
    print("\nAttempts", file=out)
    if not entry.attempts:
        print("  none recorded", file=out)
        return 0
    row = "  {:>3}  {:<10} {:<20} {:<23}  {:<23}  {}"
    print(row.format("#", "OUTCOME", "WORKER", "STARTED", "FINISHED", "ERROR"), file=out)
    for attempt in entry.attempts:
        print(
            row.format(
                attempt.attempt_number,
                attempt.outcome.value if attempt.outcome else "OPEN",
                attempt.worker,
                _format_time(attempt.started_at),
                _format_time(attempt.finished_at),
                attempt.error or "-",
            ),
            file=out,
        )
    return 0


def _report(entry: DeadLetter, result: ReplayResult, out: TextIO) -> None:
    entry_id = entry.dead_letter_id
    if result.outcome is ReplayOutcome.REPLAYED:
        print(f"Replayed dead letter {entry_id}: {result.detail}.", file=out)
    elif result.outcome is ReplayOutcome.STALE_REMOVED:
        print(f"Removed stale dead letter {entry_id}: {result.detail}.", file=out)
    elif result.outcome is ReplayOutcome.ALREADY_REMOVED:
        print(f"Dead letter {entry_id} was already removed by another replay.", file=out)
    else:
        print(
            f"Dead letter {entry_id} cannot be replayed: {result.detail}. "
            f"Remove it with: python -m app.dlq discard {entry_id}",
            file=out,
        )


def _all_entries(queue: JobQueueProtocol, reason: str | None) -> list[DeadLetter]:
    entries: list[DeadLetter] = []
    after: str | None = None
    while page := queue.list_dead_letters(count=100, after=after):
        entries.extend(e for e in page if reason is None or e.reason.value == reason)
        after = page[-1].dead_letter_id
    return entries


def _replay(
    args: argparse.Namespace,
    service: JobService,
    queue: JobQueueProtocol,
    out: TextIO,
    confirm: Callable[[str], str],
) -> int:
    if args.id is not None:
        entry = queue.get_dead_letter(args.id)
        if entry is None:
            print(f"Dead letter {args.id} not found.", file=out)
            return 1
        result = replay_entry(entry, service, queue)
        _report(entry, result, out)
        return 1 if result.outcome is ReplayOutcome.NOT_REPLAYABLE else 0

    entries = _all_entries(queue, args.reason)
    if not entries:
        print("No dead letters to replay.", file=out)
        return 0
    noun = "dead letter" if len(entries) == 1 else "dead letters"
    if not args.yes:
        try:
            answer = confirm(f"Replay {len(entries)} {noun}? [y/N] ")
        except EOFError:
            # No terminal attached, as with `docker compose exec -T`.
            answer = ""
        if answer.strip().lower() not in {"y", "yes"}:
            print("Aborted; nothing was replayed. Pass --yes to skip this prompt.", file=out)
            return 1

    counts = {outcome: 0 for outcome in ReplayOutcome}
    for entry in entries:
        result = replay_entry(entry, service, queue)
        counts[result.outcome] += 1
        _report(entry, result, out)
    print(
        f"\nDone: replayed {counts[ReplayOutcome.REPLAYED]}, "
        f"removed {counts[ReplayOutcome.STALE_REMOVED]} stale, "
        f"skipped {counts[ReplayOutcome.NOT_REPLAYABLE]}, "
        f"already removed {counts[ReplayOutcome.ALREADY_REMOVED]}.",
        file=out,
    )
    return 0


def _discard(args: argparse.Namespace, queue: JobQueueProtocol, out: TextIO) -> int:
    if not queue.discard_dead_letter(args.id):
        print(f"Dead letter {args.id} not found.", file=out)
        return 1
    print(f"Discarded dead letter {args.id}.", file=out)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.dlq", description="Inspect and replay dead-lettered jobs."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    list_parser = commands.add_parser("list", help="list entries, oldest first")
    list_parser.add_argument("--count", type=int, default=50)
    list_parser.add_argument("--after", help="show entries after this ID")

    show_parser = commands.add_parser("show", help="show one entry in full")
    show_parser.add_argument("id")

    replay_parser = commands.add_parser("replay", help="re-enqueue dead-lettered jobs")
    replay_parser.add_argument("id", nargs="?")
    replay_parser.add_argument("--all", action="store_true", help="replay every entry")
    replay_parser.add_argument(
        "--reason",
        choices=[reason.value for reason in DeadLetterReason],
        help="with --all, only entries with this reason",
    )
    replay_parser.add_argument("--yes", action="store_true", help="skip confirmation")

    discard_parser = commands.add_parser("discard", help="delete an entry without replay")
    discard_parser.add_argument("id")
    return parser


def run(
    argv: list[str],
    service: JobService,
    queue: JobQueueProtocol,
    out: TextIO = sys.stdout,
    confirm: Callable[[str], str] = input,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "replay":
        if (args.id is None) == (not args.all):
            parser.error("replay needs either an entry ID or --all")
        if args.reason and not args.all:
            parser.error("--reason only applies with --all")

    if args.command == "list":
        return _list(args, queue, out)
    if args.command == "show":
        return _show(args, service, queue, out)
    if args.command == "replay":
        return _replay(args, service, queue, out, confirm)
    return _discard(args, queue, out)


def main() -> int:
    # Imported here so that tests of run() need no database or Redis.
    from app.database import create_database_engine
    from app.database_job_store import DatabaseJobStore
    from app.job_queue import RedisJobQueue
    from app.redis_client import create_redis_client

    engine = create_database_engine()
    redis_client = create_redis_client()
    try:
        return run(
            sys.argv[1:],
            JobService(DatabaseJobStore(engine)),
            RedisJobQueue(redis_client),
        )
    finally:
        redis_client.close()
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
