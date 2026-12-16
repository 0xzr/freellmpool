"""Local foreground job queue for slow, quota-aware freellmpool work.

The queue is an append-only JSONL log under the user config dir. Every
state transition is a new event, not a mutation of an earlier record — the
queue is replayed from scratch on read so the queue survives process
restart. Cancellation is represented by a dedicated ``cancelled`` event so
it composes with restart-safe replay.

The first slice runs jobs synchronously in the foreground (no daemon); see
``freellmpool jobs run`` for the entry point.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import threading
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from copy import copy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

try:
    import fcntl  # POSIX advisory file locks
except ImportError:  # pragma: no cover - non-POSIX (Windows)
    fcntl = None  # type: ignore[assignment]  # noqa: N806

try:
    import msvcrt  # Windows byte-range locks, for the runner lock
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

from ._file_cache import file_revision
from ._locking import storage_lock
from .artifacts import RunRecordStore, _record_lines, lacks_final_newline
from .mode import WISE_DEFAULT_MAX_TOKENS, WiseQuotaExhausted, is_wise_enabled, wise_prompt_target
from .models import Reply, incomplete_output_note, text_output_error
from .reports import write_report  # re-exported at module level for tests/CLI  # noqa: E402
from .roles import RoleSpec, get_role

JOB_SCHEMA_VERSION = "1.0.0"
JOB_KIND_RECIPE = "recipe"
JOB_KIND_ASK = "ask"

JOB_EVENT_QUEUED = "queued"
JOB_EVENT_STARTED = "started"
JOB_EVENT_COMPLETED = "completed"
JOB_EVENT_FAILED = "failed"
JOB_EVENT_CANCELLED = "cancelled"

JOB_STATUS_PENDING = "pending"
JOB_STATUS_RUNNING = "running"
JOB_STATUS_COMPLETED = "completed"
JOB_STATUS_FAILED = "failed"
JOB_STATUS_CANCELLED = "cancelled"

# WU-009 contract: the set of event types this implementation understands
# and is willing to materialize. Any other event type seen in the JSONL
# must be rejected by ``JobEvent.from_dict`` and skipped during replay
# so a future/unknown event appended by a newer writer can never mutate
# the materialized view of an already-terminal job (e.g. resurrecting a
# ``completed``/``cancelled`` job by emitting a spurious
# ``status="running"`` event after the fact).
_JOB_EVENT_STATUS = {
    JOB_EVENT_QUEUED: JOB_STATUS_PENDING,
    JOB_EVENT_STARTED: JOB_STATUS_RUNNING,
    JOB_EVENT_COMPLETED: JOB_STATUS_COMPLETED,
    JOB_EVENT_FAILED: JOB_STATUS_FAILED,
    JOB_EVENT_CANCELLED: JOB_STATUS_CANCELLED,
}
JOB_KNOWN_EVENT_TYPES = frozenset(_JOB_EVENT_STATUS)
JOB_KNOWN_STATUSES = frozenset(_JOB_EVENT_STATUS.values())

JOB_TERMINAL_STATUSES = frozenset(
    {JOB_STATUS_COMPLETED, JOB_STATUS_FAILED, JOB_STATUS_CANCELLED}
)

_JOB_ID = re.compile(r"^[A-Za-z0-9_-]+$")
# Runner-only outcome: recovery could not tell whether a crashed attempt already
# finished, so the job is left for the next run instead of being executed again.
_DEFERRED = "deferred"
_WRITE_DEFERRED = "write_deferred"
_QUOTA_DEFERRED = "quota_deferred"


class JobError(ValueError):
    """Raised when a job record cannot be parsed or written safely."""


class UnknownJobError(JobError):
    def __init__(self, job_id: str):
        super().__init__(f"unknown job id: {job_id}")
        self.job_id = job_id


class DuplicateJobError(JobError):
    pass


@dataclass(frozen=True)
class JobEvent:
    """One append-only event in the job queue log."""

    seq: int
    event: str
    job_id: str
    created_at: str
    status: str
    spec: Mapping[str, Any] = field(default_factory=dict)
    attempt: int = 0
    attempt_metadata: Mapping[str, Any] = field(default_factory=dict)
    error: str | None = None
    run_id: str | None = None
    output: str | None = None
    provider_id: str | None = None
    model: str | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> JobEvent:
        schema = data.get("schema_version")
        if schema != JOB_SCHEMA_VERSION:
            raise JobError(f"unsupported job schema version: {schema!r}")
        seq = data.get("seq")
        event = data.get("event")
        # WU-009 contract: events must carry a stable top-level ``id`` (==
        # ``job_id``) so future readers can address an event without having
        # to know about the legacy ``job_id`` alias. Accept either form on
        # replay so older logs keep working.
        job_id = data.get("job_id")
        if job_id is None:
            job_id = data.get("id")
        created_at = data.get("created_at")
        status = data.get("status")
        if not isinstance(seq, int):
            raise JobError("job event missing integer seq")
        if not isinstance(event, str) or not event:
            raise JobError("job event missing event type")
        # Reject unknown/future event types so they can never mutate the
        # materialized view of an already-terminal job. ``_read_jsonl_events``
        # catches ``JobError`` and skips the offending line, so an unknown
        # future event appended later in the JSONL is dropped on replay
        # instead of being applied as a fresh status transition.
        if event not in JOB_KNOWN_EVENT_TYPES:
            raise JobError(f"unknown job event type: {event!r}")
        if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
            raise JobError(f"unsafe job id: {job_id!r}")
        if not isinstance(created_at, str) or not created_at:
            raise JobError("job event missing created_at")
        if status is not None and not isinstance(status, str):
            raise JobError("job event status must be a string")
        # A compact writer may omit the redundant status. In particular,
        # a completion, failure or cancellation must never inherit "running"
        # and dispatch again, even if the writer left a stale status behind.
        derived = _JOB_EVENT_STATUS[event]
        if not status or derived in JOB_TERMINAL_STATUSES:
            status = derived
        spec = data.get("spec", {})
        if not isinstance(spec, Mapping):
            raise JobError("job event spec must be an object")
        attempt = data.get("attempt", 0)
        if not isinstance(attempt, int):
            raise JobError("job event attempt must be an integer")
        attempt_metadata = data.get("attempt_metadata", {})
        if not isinstance(attempt_metadata, Mapping):
            raise JobError("job event attempt_metadata must be an object")
        # When only the integer ``attempt`` was stored (older writers or
        # truncated logs), synthesise a minimal ``attempt_metadata`` so the
        # replayed materialised job still exposes a stable expansion point.
        normalised_metadata = {**attempt_metadata, "number": int(attempt)}
        return cls(
            seq=seq,
            event=event,
            job_id=job_id,
            created_at=created_at,
            status=status,
            spec=dict(spec),
            attempt=attempt,
            attempt_metadata=normalised_metadata,
            error=_optional_str(data.get("error")),
            run_id=_optional_str(data.get("run_id")),
            output=_optional_str(data.get("output")),
            provider_id=_optional_str(data.get("provider_id")),
            model=_optional_str(data.get("model")),
        )

    def to_dict(self) -> dict[str, Any]:
        # WU-009 contract: emit a stable top-level ``id`` alias equal to
        # ``job_id`` while still writing ``job_id`` for internal
        # compatibility with the rest of the codepath.
        attempt_metadata = dict(self.attempt_metadata) if self.attempt_metadata else {}
        # Keep ``attempt_metadata.number`` in sync with the integer
        # ``attempt`` so the two never drift on append.
        if attempt_metadata.get("number") != self.attempt:
            attempt_metadata = {**attempt_metadata, "number": int(self.attempt)}
        payload: dict[str, Any] = {
            "schema_version": JOB_SCHEMA_VERSION,
            "seq": self.seq,
            "event": self.event,
            "id": self.job_id,
            "job_id": self.job_id,
            "created_at": self.created_at,
            "status": self.status,
            "spec": dict(self.spec),
            "attempt": self.attempt,
            "attempt_metadata": attempt_metadata,
        }
        if self.error is not None:
            payload["error"] = self.error
        if self.run_id is not None:
            payload["run_id"] = self.run_id
        if self.output is not None:
            payload["output"] = self.output
        if self.provider_id is not None:
            payload["provider_id"] = self.provider_id
        if self.model is not None:
            payload["model"] = self.model
        return payload


@dataclass(frozen=True)
class Job:
    """Materialized view of a job built by replaying JSONL events."""

    job_id: str
    kind: str
    created_at: str
    spec: Mapping[str, Any]
    status: str
    attempt: int
    events: tuple[JobEvent, ...]
    attempt_metadata: Mapping[str, Any] = field(default_factory=dict)
    last_error: str | None = None
    run_id: str | None = None
    output: str | None = None
    provider_id: str | None = None
    model: str | None = None

    @property
    def is_terminal(self) -> bool:
        return self.status in JOB_TERMINAL_STATUSES

    @property
    def label(self) -> str:
        if self.kind == JOB_KIND_RECIPE:
            recipe = self.spec.get("recipe") or self.spec.get("name") or "recipe"
            return f"recipe:{recipe}"
        if self.kind == JOB_KIND_ASK:
            role = self.spec.get("role")
            return f"ask:{role}" if role else "ask"
        return self.kind

    @property
    def output_note(self) -> str:
        return incomplete_output_note(self.attempt_metadata.get("finish_reason"))

    @property
    def title(self) -> str:
        if self.kind == JOB_KIND_RECIPE:
            recipe = self.spec.get("recipe") or self.spec.get("name") or "recipe"
            return f"freellmpool job recipe {recipe}"
        return f"freellmpool job {self.kind}"

    def summary(self) -> str:
        return f"{self.job_id} {self.status:<10} {self.label}"


@dataclass(frozen=True)
class JobSpec:
    """Caller-facing spec describing a queued job.

    ``kind`` is ``"recipe"`` (the common case) or ``"ask"`` for plain
    prompt/role jobs. ``dedupe_key`` is optional; when provided and not
    empty, ``JobStore.add`` rejects re-submissions of the same key.
    """

    kind: str
    payload: Mapping[str, Any]
    dedupe_key: str | None = None


def _dedupe_name(kind: str, value: object) -> object:
    # get_role is case-insensitive, but recipe names and application keys
    # are exact. Older journals and Python callers can use mixed case.
    return value.lower() if kind == JOB_KIND_ASK and isinstance(value, str) else value


@dataclass
class _JobReplay:
    """A single reader's position in the append-only log, never shared across runs."""

    jobs: dict[str, Job] = field(default_factory=dict)
    last_seq: int = 0
    offset: int = 0
    identity: tuple[int, int] | None = None
    modified_ns: int = 0

    def reset(self) -> None:
        self.jobs.clear()
        self.last_seq = self.offset = 0
        self.identity = None

    def events(self, path: Path) -> Iterable[JobEvent]:
        try:
            fh = path.open("rb")
        except FileNotFoundError:
            self.reset()
            return
        with fh:
            stat = os.fstat(fh.fileno())
            identity = (stat.st_dev, stat.st_ino)
            if (
                self.identity != identity
                or stat.st_size < self.offset
                or (stat.st_size == self.offset and stat.st_mtime_ns != self.modified_ns)
            ):
                self.reset()
            fh.seek(self.offset)
            self.identity = identity
            self.modified_ns = stat.st_mtime_ns
            # Restored UTF-16/32 journals can contain a newline byte inside
            # a job output. Missing that completion would spend quota again.
            # Once caught up, this process only appends native UTF-8 lines.
            lines = fh if self.offset else _record_lines(fh)
            last = b"\n"
            for line in lines:
                last = line
                try:
                    data = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if not isinstance(data, Mapping):
                    continue
                # Even a newer event version reserves its sequence number.
                seq = data.get("seq")
                if isinstance(seq, int):
                    self.last_seq = max(self.last_seq, seq)
                try:
                    yield JobEvent.from_dict(data)
                except JobError:
                    continue
            # Recheck an incomplete tail on the next read. A wide prefix
            # may end in a NUL, but only the final row affects the cursor.
            if not last.endswith(b"\n"):
                self.identity = None
            self.offset = fh.tell()

    def refresh(self, path: Path) -> None:
        for retry in (False, True):
            try:
                for event in self.events(path):
                    prior = self.jobs.get(event.job_id)
                    self.jobs[event.job_id] = _materialize_event(event, prior)
                return
            except OSError:
                # The checkpoint only advances at EOF. Never replay an
                # interrupted prefix over its partially materialized events.
                self.reset()
                if retry:
                    raise


@dataclass
class _AppendIndex:
    """Only IDs and sequence, never a retained copy of prompts or results."""

    revision: tuple[int, ...]
    ids: set[str]
    last_seq: int


class JobStore:
    """Append-only JSONL-backed job queue."""

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[], str] | None = None,
    ):
        self.path = (
            Path(path).expanduser() if path is not None else default_jobs_path()
        )
        self._clock = clock or (lambda: datetime.now(UTC))
        self._id_factory = id_factory or _default_job_id
        self._lock = threading.Lock()
        # Only a private foreground-runner view retains a cursor. Public reads
        # always start fresh, even after a caller mutates a returned mapping.
        self._cursor: _JobReplay | None = None
        self._append_index: _AppendIndex | None = None

    # ---- public API -------------------------------------------------

    def add(self, spec: JobSpec, *, dedupe_by_name: bool = False) -> Job:
        """Append a new ``queued`` event and return the materialized job."""
        kind = spec.kind
        if kind not in {JOB_KIND_RECIPE, JOB_KIND_ASK}:
            raise JobError(f"unsupported job kind: {kind!r}")
        payload = dict(spec.payload)
        if payload.get("kind", kind) != kind:
            raise JobError("payload kind must match JobSpec.kind")
        # Persist the required field even when the caller did not duplicate it
        # in the payload. Older events without a kind still replay as recipes.
        payload["kind"] = kind
        if kind == JOB_KIND_RECIPE and not isinstance(payload.get("synthesize", False), bool):
            raise JobError("'synthesize' must be a boolean")
        dedupe_key = spec.dedupe_key
        name_field = "recipe" if kind == JOB_KIND_RECIPE else "role"
        name = _dedupe_name(kind, payload.get(name_field)) if dedupe_by_name else None
        if dedupe_by_name and not name:
            raise JobError("--dedupe requires a recipe or role")
        with self._lock, self._file_lock():
            # A run of ordinary adds can reuse the previous append's ID set.
            # The journal is locked; another writer or a replacement changes
            # its revision. Dedupe needs the current specs and terminal states.
            index = self._append_index
            if not (dedupe_key or name) and index is not None and file_revision(self.path) == index.revision:
                existing = index.ids
                seq = index.last_seq + 1
            else:
                state = self._state_locked()
                existing = set(state.jobs)
                seq = state.last_seq + 1
                # Name-based CLI checks must also see jobs queued without the
                # flag. Application-provided dedupe keys are a separate namespace.
                if dedupe_key or name:
                    for job in state.jobs.values():
                        if job.is_terminal:
                            continue
                        if name and job.kind == kind and _dedupe_name(kind, job.spec.get(name_field)) == name:
                            raise DuplicateJobError(f"{name_field} {name!r} is already queued or running")
                        if dedupe_key and job.spec.get("dedupe_key") == dedupe_key:
                            raise DuplicateJobError(
                                f"job with dedupe_key {dedupe_key!r} is already queued or running"
                            )
            job_id = self._id_factory()
            if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
                raise JobError("invalid job id")
            if job_id in existing:
                raise DuplicateJobError(f"job id {job_id!r} already exists")
            created_at = self._iso_now()
            stored_spec = dict(payload)
            if dedupe_key:
                stored_spec["dedupe_key"] = dedupe_key
            event = JobEvent(
                seq=seq,
                event=JOB_EVENT_QUEUED,
                job_id=job_id,
                created_at=created_at,
                status=JOB_STATUS_PENDING,
                spec=stored_spec,
                attempt=0,
                attempt_metadata={"number": 0},
            )
            stored = self._append_locked(event)
            revision = file_revision(self.path)
            existing.add(job_id)
            self._append_index = _AppendIndex(revision, existing, seq) if revision is not None else None
            return _materialize_event(stored, None)

    def cancel(self, job_id: str) -> Job:
        """Append a ``cancelled`` tombstone event. Idempotent."""
        with self._lock, self._file_lock():
            state = self._state_locked()
            job = state.jobs.get(job_id)
            if job is None:
                raise UnknownJobError(job_id)
            if job.is_terminal:
                return job
            seq = state.last_seq + 1
            event = JobEvent(
                seq=seq,
                event=JOB_EVENT_CANCELLED,
                job_id=job_id,
                created_at=self._iso_now(),
                status=JOB_STATUS_CANCELLED,
                spec=dict(job.spec),
                attempt=job.attempt,
                attempt_metadata={"number": int(job.attempt)},
            )
            return _materialize_event(self._append_locked(event), job)

    def events(self) -> list[JobEvent]:
        with self._lock:
            return list(self._events_locked())

    def jobs(self) -> list[Job]:
        """Return all jobs in append (FIFO) order.

        Job ids are random UUIDs by default, so a lexicographic sort over
        ``job_id`` would shuffle the queue. We sort by the seq of each
        job's first event (a monotonically increasing counter written at
        append time) and use ``created_at`` as a stable tiebreaker so the
        observed order matches the order callers added jobs in.
        """
        with self._lock:
            return self._jobs_locked()

    def pending(self) -> list[Job]:
        """Return jobs that are still retryable.

        A job is retryable when its last event is *not* a terminal event
        (i.e. it is still ``pending`` *or* stranded in ``started``/
        ``running`` because a previous ``jobs run`` crashed before
        appending ``completed``/``failed``/``cancelled``). The runner
        distinguishes a normal start (including a retry after a quota
        pause) from a stranded attempt that requires crash recovery.
        """
        return [job for job in self.jobs() if not job.is_terminal]

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._state_locked().jobs.get(job_id)

    def jobs_map(self) -> dict[str, Job]:
        with self._lock:
            return dict(self._state_locked().jobs)

    # ---- internal ---------------------------------------------------

    def _append_event_locked(
        self,
        *,
        job_id: str,
        event_type: str,
        status: str,
        spec: Mapping[str, Any],
        attempt: int,
        attempt_metadata: Mapping[str, Any] | None = None,
        unless_terminal: bool = False,
        **fields: Any,
    ) -> JobEvent | None:
        """Append one event; with ``unless_terminal``, append nothing (and
        return ``None``) if the job is already terminal. The check and the
        append share one journal lock, so a concurrent ``cancel`` lands
        either before (and wins) or after (and is ignored)."""
        with self._lock, self._file_lock():
            state = self._state_locked()
            if unless_terminal:
                current = state.jobs.get(job_id)
                if current is not None and current.is_terminal:
                    return None
            seq = state.last_seq + 1
            # Default attempt_metadata always carries ``number`` so future
            # readers have a stable expansion point even when the caller
            # did not provide richer metadata.
            if attempt_metadata is None:
                attempt_metadata = {"number": int(attempt)}
            else:
                attempt_metadata = dict(attempt_metadata)
                attempt_metadata["number"] = int(attempt)
            event = JobEvent(
                seq=seq,
                event=event_type,
                job_id=job_id,
                created_at=self._iso_now(),
                status=status,
                spec=dict(spec),
                attempt=attempt,
                attempt_metadata=attempt_metadata,
                **fields,
            )
            return self._append_locked(event)

    def _state_locked(self) -> _JobReplay:
        state = self._cursor or _JobReplay()
        state.refresh(self.path)
        return state

    def _jobs_locked(self) -> list[Job]:
        """Materialize and sort jobs in append order (FIFO).

        We sort by the seq of each job's *first* event because seq is
        monotonically increasing across the log and is robust to clock
        jitter, fractional seconds, and the random job_id UUIDs.
        ``created_at`` is kept as a tiebreaker so two jobs whose queued
        events somehow share a seq still land in a stable order.
        """
        replay = self._state_locked().jobs
        ordered = sorted(
            replay.values(),
            key=lambda job: (_first_event_seq(job), job.created_at, job.job_id),
        )
        return ordered

    def _events_locked(self) -> Iterable[JobEvent]:
        return _read_jsonl_events(self.path)

    def _append_locked(self, event: JobEvent) -> JobEvent:
        # Serialize before opening the journal. json.dump() could otherwise
        # leave half a record when the caller passed an unserializable field.
        try:
            encoded = json.dumps(event.to_dict(), sort_keys=True, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise JobError("job event is not JSON serializable") from exc
        # Use the same normalized shape as a restart without rereading the log.
        stored = JobEvent.from_dict(json.loads(encoded))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            # WU-009 append-safety: never join a truncated last line.
            if lacks_final_newline(self.path):
                fh.write("\n")
            fh.write(encoded + "\n")
        return stored

    def _file_lock(self) -> contextlib.AbstractContextManager[None]:
        return storage_lock(self.path, open)

    @contextlib.contextmanager
    def _runner_lock(self) -> Iterator[None]:
        """Cross-process lock a runner holds while it selects and executes one job.

        It is separate from the journal lock (``_file_lock``), which guards
        only appends and replays, so ``add`` and ``cancel`` never wait on a
        provider call. Because a runner holds this lock from the moment it
        re-reads a job until that job's terminal event is appended, a
        ``running`` job seen under the lock is truly stranded: the runner
        that started it has exited, and the kernel released its flock when
        the process died, so crash recovery still resumes it. A second
        runner blocks here until the first finishes its current job.
        Raises ``JobError`` when the lock cannot be taken, because running
        without it would let two runners execute the same job.
        """
        if fcntl is None and msvcrt is None:
            raise JobError("no cross-process lock is available to guard the job runner")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_suffix(self.path.suffix + ".runner.lock")
        try:
            fh = open(lock_path, "a+b")
        except OSError as exc:
            raise JobError(
                f"cannot open the job runner lock {lock_path}: "
                f"{exc.strerror or type(exc).__name__}"
            ) from None
        try:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            else:
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b"\0")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
        except OSError as exc:
            fh.close()
            raise JobError(
                f"cannot take the job runner lock {lock_path}: "
                f"{exc.strerror or type(exc).__name__}"
            ) from None
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                else:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            fh.close()

    def _iso_now(self) -> str:
        return self._clock().astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---- runner ---------------------------------------------------------


@dataclass(frozen=True)
class RunOutcome:
    """Result of one foreground ``jobs run`` invocation."""

    completed: tuple[Job, ...]
    failed: tuple[Job, ...]
    cancelled: tuple[Job, ...]
    pending: tuple[Job, ...]
    consecutive_failures: int
    halted_by_max_failures: bool
    deferred: tuple[Job, ...] = ()
    halted_by_quota: bool = False

    @property
    def total_processed(self) -> int:
        return len(self.completed) + len(self.failed)

    @property
    def had_failures(self) -> bool:
        return bool(self.failed)


def run_pending_jobs(
    store: JobStore,
    *,
    pool_factory: Callable[[], Any] | None = None,
    record_store: Any | None = None,
    recipes_module: Any | None = None,
    pool_module: Any | None = None,
    dry_run: bool = False,
    max_failures: int | None = None,
    limit: int | None = None,
) -> RunOutcome:
    """Process pending queued jobs foreground-style.

    The runner is intentionally minimal: it appends a ``started`` event,
    invokes the appropriate execution path, then appends either a
    ``completed`` or ``failed`` event. Cancellation that arrived between
    replay and dispatch is honoured (the runner skips the job rather than
    running it). Reports are written for completed jobs via the WU-008
    ``RunRecord``/``write_report`` helpers.

    Stranded ``started`` events from a crashed previous run are picked
    up too: the materialized status of such a job is ``running`` (not
    terminal), so the loop re-runs it and appends a fresh ``started``
    event with an incremented attempt before doing the work. Old
    ``started`` records are never mutated — only new events are
    appended.

    Each job is re-read and executed under the store's cross-process
    runner lock, so a concurrent runner waits for a job that is running
    instead of mistaking it for a stranded one and executing it twice.
    """
    if max_failures is not None and max_failures < 1:
        raise JobError("--max-failures must be >= 1")
    if limit is not None and limit < 1:
        raise JobError("--limit must be >= 1")
    pool_factory = pool_factory or _default_pool_factory(pool_module)
    recipes_module = recipes_module or _import_recipes()
    record_store = record_store if record_store is not None else _default_record_store()

    completed: list[Job] = []
    failed: list[Job] = []
    cancelled: list[Job] = []
    deferred_ids: set[str] = set()
    consecutive_failures = 0
    halted_by_max_failures = False
    halted_by_quota = False
    # Never share a cursor across independent runners. Keep the same locks and
    # refresh external appends before every read and conditional transition.
    store = copy(store)
    store._cursor = _JobReplay()
    pending_snapshot = store.pending()

    for job in pending_snapshot:
        if limit is not None and len(completed) + len(failed) >= limit:
            break
        if max_failures is not None and consecutive_failures >= max_failures:
            halted_by_max_failures = True
            break
        if dry_run:
            # Dry-run never mutates the queue.
            continue
        with store._runner_lock():
            refreshed = store.get(job.job_id)
            if refreshed is None:
                continue
            # Honour cancellation that arrived between snapshot and dispatch
            # (the materialized view only flips to ``cancelled`` after a
            # ``cancelled`` tombstone event is appended).
            if refreshed.is_terminal and refreshed.status != JOB_STATUS_CANCELLED:
                # Another runner already finished the job (e.g. terminal
                # ``completed``/``failed`` appeared between snapshot and
                # dispatch). Skip it without recording it as cancelled.
                continue
            if refreshed.status == JOB_STATUS_CANCELLED:
                cancelled.append(refreshed)
                continue
            outcome = _execute_job(
                refreshed,
                store=store,
                pool_factory=pool_factory,
                record_store=record_store,
                recipes_module=recipes_module,
            )
        if outcome is None:
            continue
        if outcome in (_DEFERRED, _WRITE_DEFERRED):
            deferred_ids.add(refreshed.job_id)
            if outcome == _WRITE_DEFERRED:
                # A provider already answered, but the journal is unavailable.
                # Don't start more work or let a deferred write exceed --limit.
                break
            continue
        final = store.get(job.job_id) or refreshed
        if final.is_terminal:
            # The journal decides: a cancel that beat our terminal append wins.
            outcome = final.status
        elif outcome == _QUOTA_DEFERRED:
            halted_by_quota = True
            break
        if outcome == JOB_STATUS_COMPLETED:
            completed.append(final)
            consecutive_failures = 0
        elif outcome == JOB_STATUS_FAILED:
            failed.append(final)
            consecutive_failures += 1
            if max_failures is not None and consecutive_failures >= max_failures:
                halted_by_max_failures = True
                break
        else:  # cancelled before/during execution
            cancelled.append(final)

    # Recovery can be cancelled while reading records or processing a later
    # job. Use the same final snapshot for retries and the pending count.
    final_jobs = store.jobs()
    pending_after = tuple(job for job in final_jobs if not job.is_terminal)
    if deferred_ids:
        cancelled.extend(
            job for job in final_jobs
            if job.job_id in deferred_ids and job.status == JOB_STATUS_CANCELLED
        )

    return RunOutcome(
        completed=tuple(completed),
        failed=tuple(failed),
        cancelled=tuple(cancelled),
        pending=pending_after,
        consecutive_failures=consecutive_failures,
        halted_by_max_failures=halted_by_max_failures,
        halted_by_quota=halted_by_quota,
        deferred=tuple(job for job in pending_after if job.job_id in deferred_ids),
    )


def _completion_metadata(
    metadata: Mapping[str, Any], reason: object
) -> Mapping[str, Any]:
    # Completing an attempt and receiving a complete answer are different.
    # Keep the raw text and the terminal event, avoiding an automatic rerun.
    if incomplete_output_note(reason):
        return {**metadata, "finish_reason": reason}
    return metadata


def _publish_completion(store: JobStore, *, run_id: str | None = None, **fields: Any) -> str:
    """Retry the journal entry, never the answer. A close error can follow a write."""
    def publish() -> None:
        store._append_event_locked(
            event_type=JOB_EVENT_COMPLETED,
            status=JOB_STATUS_COMPLETED,
            run_id=run_id,
            unless_terminal=True,
            **fields,
        )

    try:
        publish()
    except OSError:
        # The conditional append checks for a completed or cancelled job under
        # the file lock, so retrying a committed entry cannot duplicate it.
        try:
            publish()
        except OSError:
            if run_id is not None:
                # A saved recipe can be recovered from this exact attempt.
                return _WRITE_DEFERRED
            raise
    return JOB_STATUS_COMPLETED


def _execute_job(
    job: Job,
    *,
    store: JobStore,
    pool_factory: Callable[[], Any],
    record_store: Any,
    recipes_module: Any,
) -> str | None:
    """Run a single job and append terminal events. Returns final status."""
    attempt = job.attempt + 1
    # Stranded jobs (last event is a non-terminal ``started`` from a
    # crashed previous run) get a resumed marker in attempt_metadata so
    # operators can grep the JSONL for ``"resumed": true`` when triaging
    # crashes.
    is_resumed = bool(job.events) and job.events[-1].event == JOB_EVENT_STARTED
    attempt_metadata: dict[str, Any] = {
        "number": int(attempt),
        "resumed": is_resumed,
    }
    if is_resumed:
        attempt_metadata["previous_event_seq"] = job.events[-1].seq
        try:
            saved = (
                _saved_run_record(record_store, job.job_id, job.attempt)
                if job.kind == JOB_KIND_RECIPE
                else None
            )
        except OSError:
            # The crashed attempt may have finished; never call the provider
            # again on a guess. The job stays recoverable for the next run.
            return _DEFERRED
        if saved is not None:
            # The crashed runner saved this attempt's result but died before
            # journaling it: finish from the record instead of calling again.
            try:
                write_report(saved, "md", store=record_store)
            except Exception:  # noqa: BLE001 - report is best-effort
                pass
            return _publish_completion(
                store, job_id=job.job_id,
                spec=job.spec,
                attempt=job.attempt,
                attempt_metadata=_completion_metadata(
                    job.attempt_metadata, saved.metadata.get("finish_reason")
                ),
                run_id=saved.run_id,
                output=saved.output,
                provider_id=saved.provider_id,
                model=saved.model,
            )
    store._append_event_locked(
        job_id=job.job_id,
        event_type=JOB_EVENT_STARTED,
        status=JOB_STATUS_RUNNING,
        spec=job.spec,
        attempt=attempt,
        attempt_metadata=attempt_metadata,
        unless_terminal=True,
    )
    # Re-check terminal status right before execution starts; honour any
    # terminal event that arrived while we were waiting for the lock above.
    # This generalizes the cancellation recheck to completed/failed races too.
    refreshed = store.get(job.job_id)
    if refreshed is None:
        return JOB_STATUS_CANCELLED
    if refreshed.is_terminal:
        return refreshed.status
    try:
        if job.kind == JOB_KIND_RECIPE:
            result = _execute_recipe_job(
                job,
                pool_factory=pool_factory,
                recipes_module=recipes_module,
            )
            # Re-check terminal status after provider/recipe execution before
            # writing any terminal ``completed`` side effects. If a terminal
            # event arrived during execution (race with another runner), return
            # its status immediately without appending a second terminal event.
            refreshed_after = store.get(job.job_id)
            if refreshed_after is not None and refreshed_after.is_terminal:
                return refreshed_after.status
            for retry in (False, True):
                try:
                    record = recipes_module.write_recipe_record(
                        result,
                        store=record_store,
                        metadata={"job_id": job.job_id, "job_attempt": attempt},
                    )
                except OSError:
                    # An append can fail on close after the result landed.
                    # Only write again if we know this attempt is absent.
                    try:
                        record = _saved_run_record(record_store, job.job_id, attempt)
                    except OSError:
                        return _WRITE_DEFERRED
                    if record is None:
                        if retry:
                            raise
                        current = store.get(job.job_id)
                        if current is not None and current.is_terminal:
                            return current.status
                        continue
                break
            try:
                write_report(record, "md", store=record_store)
            except Exception:  # noqa: BLE001 - report is best-effort
                pass
            return _publish_completion(
                store, job_id=job.job_id,
                spec=job.spec,
                attempt=attempt,
                attempt_metadata=_completion_metadata(
                    attempt_metadata, getattr(result, "finish_reason", None)
                ),
                run_id=record.run_id,
                output=result.output,
                provider_id=result.provider_id,
                model=result.model,
            )
        if job.kind == JOB_KIND_ASK:
            reply = _execute_ask_job(job, pool_factory=pool_factory)
            # Honour terminal status that arrived during ``ask`` execution.
            refreshed_after = store.get(job.job_id)
            if refreshed_after is not None and refreshed_after.is_terminal:
                return refreshed_after.status
            return _publish_completion(
                store, job_id=job.job_id,
                spec=job.spec,
                attempt=attempt,
                attempt_metadata=_completion_metadata(
                    attempt_metadata, getattr(reply, "finish_reason", None)
                ),
                output=reply.text,
                provider_id=reply.provider_id,
                model=reply.model,
            )
    except WiseQuotaExhausted:
        # No provider was called. Return the job to pending in place so
        # list/watch agree with the runner and the next run does not
        # mistake a quota pause for a crash. The first event holds its spec.
        store._append_event_locked(
            job_id=job.job_id,
            event_type=JOB_EVENT_QUEUED,
            status=JOB_STATUS_PENDING,
            spec={},
            attempt=attempt,
            attempt_metadata={**attempt_metadata, "deferred": "quota"},
            unless_terminal=True,
        )
        return _QUOTA_DEFERRED
    except Exception as exc:  # noqa: BLE001 - record failure, keep going
        # Honour terminal status that arrived before the provider raised. Do
        # not append a ``failed`` event for a job that is already terminal.
        refreshed_after = store.get(job.job_id)
        if refreshed_after is not None and refreshed_after.is_terminal:
            return refreshed_after.status
        store._append_event_locked(
            job_id=job.job_id,
            event_type=JOB_EVENT_FAILED,
            status=JOB_STATUS_FAILED,
            spec=job.spec,
            attempt=attempt,
            attempt_metadata=attempt_metadata,
            unless_terminal=True,
            error=_safe_error(exc),
        )
        return JOB_STATUS_FAILED
    return None  # pragma: no cover - defensive


def _saved_run_record(record_store: Any, job_id: str, attempt: int) -> Any | None:
    """The completed run record saved for this job attempt, if there is one.

    Raises ``OSError`` when the records file exists but cannot be read."""

    def matches(record: Any) -> bool:
        return bool(
            record.status == "completed"
            and record.metadata.get("job_id") == job_id
            and record.metadata.get("job_attempt") == attempt
        )

    if isinstance(record_store, RunRecordStore):
        return record_store.latest_matching(matches, strict=True)
    # Preserve the original interface for custom record stores.
    return next((r for r in reversed(record_store.records(strict=True)) if matches(r)), None)


@contextlib.contextmanager
def _job_pool(pool_factory: Callable[[], Any]) -> Iterator[Any]:
    """Publish batched accounting before a subsequent job chooses a route."""
    pool = pool_factory()
    try:
        yield pool
    finally:
        flush = getattr(pool, "flush", None)
        if callable(flush):
            # Advisory storage must not replace the actual dispatch outcome.
            with contextlib.suppress(OSError):
                flush()


def _job_allowance(pool: Any) -> Mapping[str, int] | None:
    """Use the runner's current mode and this pool's own settings revision."""
    if is_wise_enabled(getattr(pool, "env", {}), settings=getattr(pool, "_mode_settings", None)):
        return cast(Mapping[str, int], pool.quota.snapshot())
    return None


def _execute_recipe_job(
    job: Job, *, pool_factory: Callable[[], Any], recipes_module: Any
) -> Any:
    recipe = recipes_module.get_recipe(job.spec["recipe"])
    # Relative inputs are read from the directory the job was queued from.
    # Jobs queued before that was recorded read from the runner's directory.
    cwd = job.spec.get("cwd")
    input_text, path = recipes_module.collect_recipe_input(
        recipe,
        prompt=job.spec.get("prompt", "") or "",
        stdin="",
        input_file=job.spec.get("input"),
        path=job.spec.get("path"),
        cwd=cwd,
    )
    validation_output = job.spec.get("validation_output")
    validation_output_file = job.spec.get("validation_output_file")
    if validation_output_file:
        validation_output = recipes_module.read_input_file(validation_output_file, cwd=cwd)
    with _job_pool(pool_factory) as pool:
        allowance = _job_allowance(pool)
        return recipes_module.run_recipe(
            pool,
            recipe,
            input_text=input_text,
            path=path,
            validation_output=validation_output,
            opinions=int(job.spec.get("opinions", 3)),
            synthesize=job.spec.get("synthesize", False),
            max_tokens=job.spec.get("max_tokens"),
            timeout=float(job.spec.get("timeout", 90.0)),
            **({"quota_snapshot": allowance} if allowance is not None else {}),
        )


def ask_job_role(name: str | None) -> RoleSpec | None:
    """The role preset a queued ask job runs with (None without one).

    Raises ``JobError`` for an unknown role, and for ``second-opinion``: that
    role asks a panel of models, while an ask job sends one request, so it is
    queued as the recipe of the same name instead.
    """
    if not name:
        return None
    role = get_role(name)
    if role is None:
        raise JobError(f"unknown role {name!r}; see `freellmpool roles`")
    if role.name == "second-opinion":
        raise JobError(
            "role 'second-opinion' asks a panel of models; queue it with "
            "`freellmpool jobs add --recipe second-opinion \"<prompt>\"`"
        )
    return role


def _execute_ask_job(job: Job, *, pool_factory: Callable[[], Any]) -> Reply:
    # The role fills in what the job leaves unset, as `freellmpool ask --role` does.
    role = ask_job_role(job.spec.get("role"))
    prompt = job.spec.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise JobError("ask jobs require a non-empty text prompt")
    system = job.spec.get("system")
    if system is None and role is not None:
        system = role.system_prefix
    max_tokens = job.spec.get("max_tokens")
    if max_tokens is None and role is not None:
        max_tokens = role.max_tokens
    temperature = job.spec.get("temperature")
    if temperature is None:
        temperature = (
            role.temperature if role is not None and role.temperature is not None else 0.0
        )
    routing = job.spec.get("routing")
    task = job.spec.get("task")
    if role is not None:
        if routing is None:
            routing = role.routing
        if task is None:
            task = role.task
    with _job_pool(pool_factory) as pool:
        allowance = _job_allowance(pool)
        if max_tokens is None:
            max_tokens = WISE_DEFAULT_MAX_TOKENS if allowance is not None else 1024
        target = wise_prompt_target(
            pool, prompt, system=system, routing=routing, task=task, max_tokens=max_tokens,
            snapshot=allowance,
        )
        selection = {"model": target.model, "providers": [target.provider.id]} if target else {}
        reply = pool.ask(
            prompt,
            system=system,
            max_tokens=max_tokens,
            temperature=temperature,
            timeout=float(job.spec.get("timeout", 90.0)),
            routing=routing,
            task=task,
            **selection,
        )
    if problem := text_output_error(reply):
        raise JobError(problem)
    return cast(Reply, reply)


def _safe_error(exc: BaseException) -> str:
    name = type(exc).__name__
    message = str(exc).strip()
    final: str = f"{name}: {message}" if message else name
    return final


# ---- path defaults --------------------------------------------------


def default_jobs_path() -> Path:
    override = os.environ.get("FREELLMPOOL_JOBS_PATH")
    if override:
        return Path(override).expanduser()
    from .artifacts import default_data_dir

    return default_data_dir() / "jobs.jsonl"


def _default_job_id() -> str:
    return uuid.uuid4().hex


def _import_recipes() -> Any:
    from . import recipes as recipes_module

    return recipes_module


def _default_pool_factory(pool_module: Any | None) -> Callable[[], Any]:
    if pool_module is not None:

        def _module_factory() -> Any:
            return pool_module.Pool.from_default_config()

        return _module_factory
    from .router import Pool

    def _factory() -> Any:
        return Pool.from_default_config()

    return _factory


def _default_record_store() -> Any:
    return RunRecordStore()


# ---- helpers --------------------------------------------------------


def _first_event_seq(job: Job) -> int:
    """Return the seq of the job's earliest recorded event.

    Used as the FIFO sort key in ``_jobs_locked``. A job whose log starts
    with seq=42 will always sort before a job whose log starts with seq=43
    even when its random UUID id would have placed it elsewhere in a
    lexicographic sort.
    """
    if not job.events:
        return 0
    return min(event.seq for event in job.events)


def _materialize_event(event: JobEvent, prior: Job | None) -> Job:
    """Reduce an event onto the materialized job view."""
    # Terminal events (completed, failed, cancelled) freeze the materialized
    # view: once a job has reached a terminal status, later known events in the
    # append-only log must be tolerated (the log is append-only and may already
    # contain them) but must not overwrite the terminal state. Preserve the
    # first terminal event's status, attempt metadata, error, run_id, output,
    # provider_id, and model across trailing events.
    if prior is not None and prior.is_terminal:
        return replace(
            prior,
            events=(*prior.events, event),
            attempt_metadata=dict(prior.attempt_metadata),
        )
    spec = dict(event.spec) if prior is None else dict(prior.spec)
    if event.spec:
        for key, value in event.spec.items():
            spec[key] = value
    kind = spec.get("kind") or (prior.kind if prior else JOB_KIND_RECIPE)
    if "kind" not in spec and prior is not None:
        spec["kind"] = prior.kind
    status = event.status or (prior.status if prior else JOB_STATUS_PENDING)
    attempt = event.attempt or (prior.attempt if prior else 0)
    attempt_metadata = (
        dict(event.attempt_metadata)
        if event.attempt_metadata
        else (dict(prior.attempt_metadata) if prior else {"number": int(attempt)})
    )
    # Keep ``attempt_metadata.number`` aligned with the integer ``attempt``
    # so the materialized view never has them disagree.
    attempt_metadata["number"] = int(attempt)
    last_error = event.error if event.error is not None else (
        prior.last_error if prior else None
    )
    run_id = event.run_id if event.run_id is not None else (
        prior.run_id if prior else None
    )
    output = event.output if event.output is not None else (
        prior.output if prior else None
    )
    provider_id = event.provider_id if event.provider_id is not None else (
        prior.provider_id if prior else None
    )
    model = event.model if event.model is not None else (
        prior.model if prior else None
    )
    created_at = prior.created_at if prior else event.created_at
    return Job(
        job_id=event.job_id,
        kind=kind,
        created_at=created_at,
        spec=spec,
        status=status,
        attempt=attempt,
        events=(*(prior.events if prior else ()), event),
        attempt_metadata=attempt_metadata,
        last_error=last_error,
        run_id=run_id,
        output=output,
        provider_id=provider_id,
        model=model,
    )


def _read_jsonl_events(path: Path) -> Iterable[JobEvent]:
    return _JobReplay().events(path)


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if text else None


# ---- rendering ------------------------------------------------------


def render_jobs(jobs: Iterable[Job]) -> str:
    """Stable text table for ``freellmpool jobs list`` and ``jobs watch``."""
    rows = list(jobs)
    if not rows:
        return "No jobs in queue."
    headers = ("job id", "status", "kind", "label", "created", "attempt")
    body = [
        headers,
        *(
            (
                job.job_id,
                job.status,
                job.kind,
                f"{job.label} {job.output_note}".rstrip(),
                job.created_at,
                str(job.attempt),
            )
            for job in rows
        ),
    ]
    widths = [max(len(str(row[idx])) for row in body) for idx in range(len(headers))]
    lines = []
    for idx, row in enumerate(body):
        if idx == 0:
            lines.append(
                "  ".join(str(cell).ljust(widths[i]) for i, cell in enumerate(row))
            )
            lines.append("  ".join("-" * widths[i] for i in range(len(headers))))
        else:
            lines.append(
                "  ".join(str(cell).ljust(widths[i]) for i, cell in enumerate(row))
            )
    return "\n".join(lines)


def render_run_plan(jobs: Iterable[Job], *, limit: int | None = None) -> str:
    """Pretty execution order for ``jobs run --dry-run``.

    ``jobs`` is expected to be the same snapshot ``run_pending_jobs``
    would iterate (i.e. the pending FIFO list, including stranded
    started jobs). ``limit`` mirrors ``--limit`` on ``jobs run`` and
    caps how many lines the plan prints — so a dry-run produces the
    same shape a real limited run would.
    """
    rows = list(jobs)
    if limit is not None:
        if limit < 1:
            raise JobError("--limit must be >= 1")
        rows = rows[:limit]
    if not rows:
        return "No pending jobs to run."
    lines = ["Execution plan:"]
    for idx, job in enumerate(rows, start=1):
        lines.append(f"  {idx}. {job.job_id}  {job.label}  ({job.kind})")
    return "\n".join(lines)


def render_run_summary(outcome: RunOutcome) -> str:
    lines = [
        f"completed: {len(outcome.completed)}",
        f"failed:    {len(outcome.failed)}",
        f"cancelled: {len(outcome.cancelled)}",
        f"pending:   {len(outcome.pending)}",
    ]
    for job in outcome.completed:
        if note := job.output_note:
            lines.append(f"{job.job_id}: answer is {note}")
    if outcome.deferred:
        lines.append(
            f"deferred:  {len(outcome.deferred)} (result storage unavailable; "
            "run again to finish recovery)"
        )
    if outcome.halted_by_quota:
        lines.append("halted: declared local free quota exhausted in wise mode; rerun after reset")
    if outcome.halted_by_max_failures:
        lines.append("halted: --max-failures reached")
    return "\n".join(lines)
