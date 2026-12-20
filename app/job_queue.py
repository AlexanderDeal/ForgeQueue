import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Protocol
from uuid import UUID

from redis import Redis
from redis.exceptions import ResponseError

from app.dead_letter import DeadLetter, decode_dead_letter, encode_dead_letter


@dataclass(frozen=True)
class QueueMessage:
    message_id: str
    job_id: UUID
    attempt: int = 0


@dataclass(frozen=True)
class QueueStats:
    # None when Redis cannot work out the backlog, which happens only after
    # entries are deleted from the main stream or its ID is moved by hand.
    waiting: int | None
    in_progress: int
    oldest_waiting_seconds: float
    dead_letters: int
    active_workers: int


class MalformedMessageError(Exception):
    """A delivered stream entry that cannot be turned into a QueueMessage.

    It carries the entry ID so the caller can still settle the delivery.
    """

    def __init__(self, message_id: str, fields: Mapping[str, str] | None) -> None:
        self.message_id = message_id
        self.fields = dict(fields) if fields is not None else None
        super().__init__(f"Malformed queue message {message_id}: {self.fields!r}")


def parse_message(message_id: str, fields: Mapping[str, str] | None) -> QueueMessage:
    if fields is None:
        # Redis before 7.0 returns a claimed entry with no body if the entry
        # was deleted from the stream while it was pending.
        raise MalformedMessageError(str(message_id), fields)
    try:
        attempt = int(fields.get("attempt", 0))
        if attempt < 0:
            raise ValueError(f"negative attempt {attempt}")
        return QueueMessage(
            message_id=str(message_id),
            job_id=UUID(str(fields["job_id"])),
            attempt=attempt,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise MalformedMessageError(str(message_id), fields) from exc


class JobQueueProtocol(Protocol):
    def enqueue(self, job_id: UUID, attempt: int = 0) -> str: ...

    def dequeue(self, consumer: str, timeout_ms: int = 5000) -> QueueMessage | None: ...

    def acknowledge(self, message_id: str) -> None: ...

    def recover_stale(
        self, consumer: str, min_idle_ms: int = 60_000
    ) -> QueueMessage | None: ...

    def dead_letter(self, entry: DeadLetter) -> str:
        """Record entry in the dead-letter stream and settle its original message.

        Both happen together or not at all. Returns the dead-letter entry ID.
        """
        ...

    def list_dead_letters(
        self, count: int = 100, after: str | None = None
    ) -> list[DeadLetter]:
        """Return up to count entries, oldest first, after the given entry ID."""
        ...

    def get_dead_letter(self, dead_letter_id: str) -> DeadLetter | None: ...

    def count_dead_letters(self) -> int: ...

    def replay_dead_letter(self, dead_letter_id: str, job_id: UUID) -> str | None:
        """Remove the entry and enqueue job_id with a fresh retry budget.

        The job is enqueued only if this call removed the entry, so replaying
        the same entry twice, even concurrently, enqueues it once. Returns the
        new message ID, or None if the entry was already gone.
        """
        ...

    def discard_dead_letter(self, dead_letter_id: str) -> bool:
        """Delete the entry without replaying it. Returns False if absent."""
        ...


# Deletes the dead-letter entry and enqueues the job only if the delete
# removed something. MULTI/EXEC cannot branch on a command's result, but a
# Lua script runs atomically and can, which makes concurrent replays of the
# same entry enqueue the job once.
_REPLAY_SCRIPT = """
if redis.call('XDEL', KEYS[1], ARGV[1]) == 1 then
    return redis.call('XADD', KEYS[2], '*', 'job_id', ARGV[2], 'attempt', '0')
end
return false
"""


class RedisJobQueue:
    def __init__(
        self,
        client: Redis,
        stream: str = "forgequeue:jobs",
        group: str = "forgequeue-workers",
        dead_letter_stream: str | None = None,
    ) -> None:
        self._client = client
        self._stream = stream
        self._group = group
        self._dead_letter_stream = dead_letter_stream or f"{stream}:dead"
        self._replay_script = client.register_script(_REPLAY_SCRIPT)
        try:
            self._client.xgroup_create(stream, group, id="0", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    @property
    def stream(self) -> str:
        return self._stream

    @property
    def group(self) -> str:
        return self._group

    @property
    def dead_letter_stream(self) -> str:
        return self._dead_letter_stream

    def enqueue(self, job_id: UUID, attempt: int = 0) -> str:
        return str(
            self._client.xadd(
                self._stream,
                {"job_id": str(job_id), "attempt": str(attempt)},
            )
        )

    def dequeue(self, consumer: str, timeout_ms: int = 5000) -> QueueMessage | None:
        response = self._client.xreadgroup(
            self._group,
            consumer,
            {self._stream: ">"},
            count=1,
            block=timeout_ms,
        )
        if not response:
            return None
        _, messages = response[0]
        message_id, fields = messages[0]
        return parse_message(message_id, fields)

    def acknowledge(self, message_id: str) -> None:
        self._client.xack(self._stream, self._group, message_id)

    def recover_stale(
        self, consumer: str, min_idle_ms: int = 60_000
    ) -> QueueMessage | None:
        response = self._client.xautoclaim(
            self._stream,
            self._group,
            consumer,
            min_idle_ms,
            "0-0",
            count=1,
        )
        messages = response[1]
        if not messages:
            return None
        message_id, fields = messages[0]
        return parse_message(message_id, fields)

    def dead_letter(self, entry: DeadLetter) -> str:
        # MULTI/EXEC runs both commands with no other client's commands in
        # between, and neither runs if the connection drops before EXEC. It
        # does not roll back: if XADD failed at execution time (only possible
        # if the dead-letter key held another data type), XACK would still
        # run. XACK of an already-acknowledged message is a no-op, so a
        # retried call still records the entry.
        #
        # The dead-letter stream has no MAXLEN: trimming would silently
        # delete the entries it exists to keep. Its growth should alert.
        pipeline = self._client.pipeline(transaction=True)
        pipeline.xadd(self._dead_letter_stream, encode_dead_letter(entry))
        pipeline.xack(self._stream, self._group, entry.original_message_id)
        dead_letter_id, _ = pipeline.execute()
        return str(dead_letter_id)

    def list_dead_letters(
        self, count: int = 100, after: str | None = None
    ) -> list[DeadLetter]:
        # "(" makes the range start exclusive, so paging never repeats an entry.
        start = f"({after}" if after is not None else "-"
        entries = self._client.xrange(self._dead_letter_stream, min=start, max="+", count=count)
        return [decode_dead_letter(str(entry_id), fields) for entry_id, fields in entries]

    def get_dead_letter(self, dead_letter_id: str) -> DeadLetter | None:
        entries = self._client.xrange(
            self._dead_letter_stream, min=dead_letter_id, max=dead_letter_id, count=1
        )
        if not entries:
            return None
        entry_id, fields = entries[0]
        return decode_dead_letter(str(entry_id), fields)

    def count_dead_letters(self) -> int:
        return int(self._client.xlen(self._dead_letter_stream))

    def replay_dead_letter(self, dead_letter_id: str, job_id: UUID) -> str | None:
        message_id = self._replay_script(
            keys=[self._dead_letter_stream, self._stream],
            args=[dead_letter_id, str(job_id)],
        )
        return str(message_id) if message_id is not None else None

    def discard_dead_letter(self, dead_letter_id: str) -> bool:
        return self._client.xdel(self._dead_letter_stream, dead_letter_id) == 1

    def stats(self, active_within_ms: int = 60_000) -> QueueStats:
        """Read the queue's numbers for monitoring.

        The stream's length is not the backlog: acknowledged entries stay in
        the stream. The consumer group tracks the real numbers. Its lag is
        how many entries no worker has read yet, and its pending count is how
        many were read but not yet acknowledged.

        A worker counts as active if it read from the queue within
        active_within_ms. Idle workers poll every few seconds, but one
        sleeping before a retry can be quiet for up to 30 seconds.
        """
        pipeline = self._client.pipeline(transaction=False)
        pipeline.xinfo_groups(self._stream)
        pipeline.xinfo_consumers(self._stream, self._group)
        pipeline.xlen(self._dead_letter_stream)
        # Redis's clock, not this machine's, so the age is right even if
        # the two clocks disagree.
        pipeline.time()
        groups, consumers, dead_letters, (seconds, microseconds) = pipeline.execute()
        group = next(g for g in groups if g["name"] == self._group)

        # The oldest entry after the group's last-delivered ID is the oldest
        # one no worker has read. Stream IDs start with a millisecond time.
        oldest = self._client.xrange(
            self._stream, min=f"({group['last-delivered-id']}", max="+", count=1
        )
        oldest_waiting_seconds = 0.0
        if oldest:
            added_ms = _stream_id_key(str(oldest[0][0]))[0]
            now_ms = seconds * 1000 + microseconds / 1000
            oldest_waiting_seconds = max(now_ms - added_ms, 0) / 1000

        return QueueStats(
            waiting=group["lag"],
            in_progress=int(group["pending"]),
            oldest_waiting_seconds=oldest_waiting_seconds,
            dead_letters=int(dead_letters),
            active_workers=sum(1 for c in consumers if c["idle"] < active_within_ms),
        )


def _stream_id_key(entry_id: str) -> tuple[int, int]:
    milliseconds, _, sequence = entry_id.partition("-")
    return int(milliseconds), int(sequence or 0)


class InMemoryJobQueue:
    """A single-process stand-in for RedisJobQueue used in unit tests.

    It models the consumer group's pending list: a dequeued message stays
    pending until it is acknowledged or dead-lettered, and recover_stale
    returns pending messages that have been idle for min_idle_ms.
    """

    def __init__(self) -> None:
        self.messages: list[QueueMessage] = []
        self.pending: dict[str, QueueMessage] = {}
        self.acknowledged: list[str] = []
        self.dead_letters: list[DeadLetter] = []
        self._delivered_at: dict[str, float] = {}
        self._next_dead_letter_id = 1
        self._next_id = 1

    def enqueue(self, job_id: UUID, attempt: int = 0) -> str:
        message_id = str(self._next_id)
        self._next_id += 1
        self.messages.append(QueueMessage(message_id, job_id, attempt))
        return message_id

    def dequeue(self, consumer: str, timeout_ms: int = 5000) -> QueueMessage | None:
        del consumer, timeout_ms
        if not self.messages:
            return None
        message = self.messages.pop(0)
        self._mark_delivered(message)
        return message

    def acknowledge(self, message_id: str) -> None:
        self.acknowledged.append(message_id)
        self.pending.pop(message_id, None)
        self._delivered_at.pop(message_id, None)

    def recover_stale(
        self, consumer: str, min_idle_ms: int = 60_000
    ) -> QueueMessage | None:
        del consumer
        now = time.monotonic()
        for message_id, message in self.pending.items():
            if (now - self._delivered_at[message_id]) * 1000 >= min_idle_ms:
                self._mark_delivered(message)
                return message
        return None

    def dead_letter(self, entry: DeadLetter) -> str:
        dead_letter_id = f"{self._next_dead_letter_id}-0"
        self._next_dead_letter_id += 1
        self.dead_letters.append(replace(entry, dead_letter_id=dead_letter_id))
        self.acknowledge(entry.original_message_id)
        return dead_letter_id

    def list_dead_letters(
        self, count: int = 100, after: str | None = None
    ) -> list[DeadLetter]:
        entries = self.dead_letters
        if after is not None:
            entries = [
                e for e in entries if _stream_id_key(e.dead_letter_id) > _stream_id_key(after)
            ]
        return entries[:count]

    def get_dead_letter(self, dead_letter_id: str) -> DeadLetter | None:
        for entry in self.dead_letters:
            if entry.dead_letter_id == dead_letter_id:
                return entry
        return None

    def count_dead_letters(self) -> int:
        return len(self.dead_letters)

    def replay_dead_letter(self, dead_letter_id: str, job_id: UUID) -> str | None:
        if not self.discard_dead_letter(dead_letter_id):
            return None
        return self.enqueue(job_id, attempt=0)

    def discard_dead_letter(self, dead_letter_id: str) -> bool:
        for index, entry in enumerate(self.dead_letters):
            if entry.dead_letter_id == dead_letter_id:
                del self.dead_letters[index]
                return True
        return False

    def _mark_delivered(self, message: QueueMessage) -> None:
        self.pending[message.message_id] = message
        self._delivered_at[message.message_id] = time.monotonic()
