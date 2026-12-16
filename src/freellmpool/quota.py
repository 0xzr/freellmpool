"""Persistent, per-provider/model/day request counters.

Counters live in a JSON file (default ``~/.config/freellmpool/quota.json``) and
reset at UTC midnight. They are advisory: freellmpool uses them to spread load
and to skip providers that have hit their free-tier daily hint, but it never
guarantees a provider's real server-side limit.

The store is intentionally tiny and dependency-free so it can be embedded in
tests with an explicit path and a fixed clock.
"""

from __future__ import annotations

import atexit
import contextlib
import json
import os
import sys
import threading
import weakref
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from ._counter_file import load_for_update
from ._locking import fcntl as fcntl
from ._locking import storage_lock
from .config import storage_flush_interval

_LIVE_STORES: weakref.WeakSet[QuotaStore] = weakref.WeakSet()


def _reset_live_stores_after_fork() -> None:
    for store in tuple(_LIVE_STORES):
        store._after_fork_child()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_live_stores_after_fork)


def _flush_live_stores_at_exit() -> None:
    """Persist every live store's pending batch at interpreter exit.

    One module-level hook instead of an ``atexit`` entry per instance, whose bound
    ``flush`` kept every store alive for the whole process. A store with a pending
    batch cannot be collected before it flushes: its flush timer holds it.
    """
    for store in tuple(_LIVE_STORES):
        with contextlib.suppress(Exception):
            store.flush()


atexit.register(_flush_live_stores_at_exit)


_EXHAUSTED_COUNT = sys.maxsize


def _count(value: Any) -> int:
    """A stored counter as an int; malformed persisted values count as 0.

    A positive overflow (``Infinity`` or ``1e400`` in the JSON) reads as an
    exhausted counter instead, so corruption never reopens a provider's quota.
    """
    try:
        return int(value)
    except OverflowError:
        return _EXHAUSTED_COUNT if value > 0 else 0
    except (TypeError, ValueError):
        return 0


def _utc_day(now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    return now.astimezone(UTC).strftime("%Y-%m-%d")


def default_quota_path(env: dict[str, str] | None = None) -> Path:
    override = (env or {}).get("FREELLMPOOL_QUOTA_PATH") or os.environ.get("FREELLMPOOL_QUOTA_PATH")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "freellmpool" / "quota.json"


class QuotaStore:
    """A small JSON-backed counter keyed by (day, provider_id, model)."""

    def __init__(
        self,
        path: Path | None = None,
        clock: Callable[[], datetime] | None = None,
        flush_every: int | None = None,
        flush_interval: float | None = None,
    ):
        self.path = path or default_quota_path()
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.Lock()  # the proxy is threaded; guard read-modify-write
        if flush_every is None:
            try:
                flush_every = int(os.environ.get("FREELLMPOOL_QUOTA_FLUSH_EVERY", "1"))
            except ValueError:
                flush_every = 1
        self.flush_every = max(1, flush_every)
        self.flush_interval = storage_flush_interval(
            os.environ.get("FREELLMPOOL_QUOTA_FLUSH_INTERVAL") if flush_interval is None else flush_interval
        )
        self._pending_counts: dict[str, dict[str, int]] = {}
        self._pending_ops = 0
        self._flush_timer: threading.Timer | None = None
        self._reload_after_fork = False
        self._data: dict[str, Any] = self._load(initial=True)
        _LIVE_STORES.add(self)

    def _after_fork_child(self) -> None:
        """Drop parent-owned batches and locks in a freshly forked child."""
        self._lock = threading.Lock()
        self._pending_counts = {}
        self._pending_ops = 0
        self._flush_timer = None
        self._reload_after_fork = True

    def _prepare_after_fork_locked(self) -> None:
        if self._reload_after_fork:
            self._data = self._load(initial=True)
            self._reload_after_fork = False

    def _load(self, *, initial: bool = False) -> dict[str, Any]:
        try:
            with self.path.open("r", encoding="utf-8-sig") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, ValueError):
            return {}
        except OSError:
            # Only a cold store has no last-known counts to fall back to.
            if initial:
                return {}
            raise

    def _file_lock(self) -> contextlib.AbstractContextManager[None]:
        return storage_lock(self.path, open)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Unique temp name so concurrent savers never clobber each other's temp.
        tmp = self.path.with_suffix(f"{self.path.suffix}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            with tmp.open("w", encoding="utf-8") as fh:
                json.dump(self._data, fh, indent=2, sort_keys=True)
            os.replace(tmp, self.path)
        except BaseException:
            # A successful replace consumes tmp. A later cleanup error
            # must never cause the committed increments to be retried.
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            raise

    def _today(self, day: str) -> dict[str, Any]:
        bucket = self._data.get(day)
        if not isinstance(bucket, dict):
            # New UTC day → drop stale buckets to keep the file small.
            self._data = {day: {}}
            bucket = self._data[day]
        return cast(dict[str, Any], bucket)

    @staticmethod
    def _key(provider_id: str, model: str) -> str:
        return f"{provider_id}::{model}"

    def used(self, provider_id: str, model: str) -> int:
        # The CLI, proxy and other clients may share this quota file.
        return self.snapshot().get(self._key(provider_id, model), 0)

    def record(self, provider_id: str, model: str, n: int = 1) -> int:
        """Count requests and return the local total, including any merge this triggers."""
        with self._lock:
            self._prepare_after_fork_locked()
            # Every increment is queued, an unbatched one as a batch of one: a
            # failed read or write keeps it pending for the retry instead of
            # losing it on the next reload.
            day = _utc_day(self._clock())
            bucket = self._today(day)
            key = self._key(provider_id, model)
            bucket[key] = _count(bucket.get(key)) + n
            pending = self._pending_counts.setdefault(day, {})
            pending[key] = pending.get(key, 0) + n
            self._pending_ops += 1
            if self._pending_ops >= self.flush_every:
                self._flush_locked()
            # Quota is advisory — never let a persistence hiccup abort an
            # otherwise-successful completion; retry the merge later.
            self._schedule_flush_locked()
            # Either a normal flush or a timer fallback can replace the local
            # bucket with a merged one containing other processes' increments.
            return _count(self._today(day).get(key))

    def flush(self) -> None:
        """Persist any locally batched quota increments."""
        with self._lock:
            self._prepare_after_fork_locked()
            self._cancel_flush_timer_locked()
            self._flush_locked()
            if self._pending_counts:
                self._schedule_flush_locked()

    def _schedule_flush_locked(self) -> None:
        if not self._pending_counts or self._flush_timer is not None:
            return
        timer = threading.Timer(self.flush_interval, self.flush)
        timer.daemon = True
        self._flush_timer = timer
        try:
            timer.start()
        except RuntimeError:
            # The interpreter may be shutting down, or no thread may be available.
            # Try once inline; a later explicit flush can still retry pending work.
            self._flush_timer = None
            self._flush_locked()

    def _cancel_flush_timer_locked(self) -> None:
        timer = self._flush_timer
        self._flush_timer = None
        if timer is not None:
            timer.cancel()

    def _flush_locked(self) -> None:
        if not self._pending_counts:
            return
        old_data = self._data
        try:
            # A lock, read or write that fails right now keeps the pending
            # increments for a later retry instead of failing the request.
            with self._file_lock():
                merged = load_for_update(self.path)
                # Bound historical buckets without removing a newer UTC day
                # already written by a faster process or an earlier flush.
                oldest = min(self._pending_counts)
                merged = {day: counts for day, counts in merged.items() if day >= oldest}
                for day, changes in self._pending_counts.items():
                    bucket = merged.get(day)
                    if not isinstance(bucket, dict):
                        bucket = merged[day] = {}
                    for key, amount in changes.items():
                        bucket[key] = _count(bucket.get(key)) + amount
                self._data = merged
                self._save()
                # Commit before leaving the lock: closing its handle may
                # fail even though the data file was already replaced.
                self._pending_counts.clear()
                self._pending_ops = 0
                self._cancel_flush_timer_locked()
        except OSError:
            if self._pending_counts:
                self._data = old_data

    def over_budget(self, provider_id: str, model: str, rpd: int) -> bool:
        """True if a positive rpd hint exists and today's use meets/exceeds it."""
        if rpd <= 0:
            return False
        return self.used(provider_id, model) >= rpd

    def snapshot(self) -> dict[str, int]:
        """Today's counters as a flat {provider::model: count} dict.

        Reloads from disk so a long-running proxy reflects other processes, then
        overlays local pending increments in memory. Reading never forces a write."""
        with self._lock:
            self._prepare_after_fork_locked()
            current_day = _utc_day(self._clock())
            try:
                loaded = self._load()
            except OSError:
                # Our in-memory view already includes pending increments.
                known = self._data.get(current_day)
                return {k: _count(v) for k, v in known.items()} if isinstance(known, dict) else {}
            raw_bucket = loaded.get(current_day)
            bucket = (
                {k: _count(v) for k, v in raw_bucket.items()}
                if isinstance(raw_bucket, dict)
                else {}
            )
            for key, amount in self._pending_counts.get(current_day, {}).items():
                bucket[key] = _count(bucket.get(key)) + amount
            self._data = {current_day: bucket}
            # A copy: later recordings update ``bucket`` while callers iterate this.
            return dict(bucket)
