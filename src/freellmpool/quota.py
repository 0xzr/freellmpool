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
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

try:
    import fcntl  # POSIX advisory file locks
except ImportError:  # pragma: no cover - non-POSIX (Windows)
    fcntl = None  # type: ignore[assignment]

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


def default_quota_path() -> Path:
    override = os.environ.get("FREELLMPOOL_QUOTA_PATH")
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
        if flush_interval is None:
            try:
                flush_interval = float(
                    os.environ.get("FREELLMPOOL_QUOTA_FLUSH_INTERVAL", "1.0")
                )
            except ValueError:
                flush_interval = 1.0
        self.flush_interval = max(0.001, float(flush_interval))
        self._pending_counts: dict[str, dict[str, int]] = {}
        self._pending_ops = 0
        self._flush_timer: threading.Timer | None = None
        self._reload_after_fork = False
        self._data: dict[str, Any] = self._load()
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
            self._data = self._load()
            self._reload_after_fork = False

    def _load(self) -> dict[str, Any]:
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, json.JSONDecodeError, OSError, ValueError):
            return {}

    def _load_for_write(self) -> dict[str, Any]:
        """Load a writable object, quarantining a present corrupt file first.

        Only confirmed-malformed content (undecodable JSON or a non-object) is
        quarantined. A failed read raises ``OSError`` instead, so a transient I/O
        error on a valid file can never reset the persisted counters."""
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return data
        except FileNotFoundError:
            return {}
        except ValueError:  # JSONDecodeError, UnicodeDecodeError, int-digit limit
            pass
        with contextlib.suppress(OSError):
            if self.path.exists():
                self.path.replace(self.path.with_suffix(self.path.suffix + ".corrupt"))
        return {}

    @contextlib.contextmanager
    def _file_lock(self) -> Iterator[None]:
        """Cross-process exclusive lock around a read-modify-write of the quota
        file, so a second process (proxy + CLI + MCP all share one file) can't
        clobber another's increments. No-op where flock is unavailable.

        Raises ``OSError`` when the lock cannot be set up, so the caller keeps
        its increments pending instead of merging without the lock."""
        if fcntl is None:
            yield
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        with open(lock_path, "w") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Unique temp name so concurrent savers never clobber each other's temp.
        tmp = self.path.with_suffix(f"{self.path.suffix}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            with tmp.open("w", encoding="utf-8") as fh:
                json.dump(self._data, fh, indent=2, sort_keys=True)
            os.replace(tmp, self.path)
        finally:
            tmp.unlink(missing_ok=True)

    def _today(self) -> dict[str, Any]:
        day = _utc_day(self._clock())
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
        with self._lock:
            self._prepare_after_fork_locked()
            return _count(self._today().get(self._key(provider_id, model)))

    def record(self, provider_id: str, model: str, n: int = 1) -> int:
        with self._lock:
            self._prepare_after_fork_locked()
            if self.flush_every <= 1:
                return self._record_and_save_locked(provider_id, model, n)

            day = _utc_day(self._clock())
            bucket = self._today()
            key = self._key(provider_id, model)
            bucket[key] = _count(bucket.get(key)) + n
            self._pending_counts.setdefault(day, {})
            self._pending_counts[day][key] = int(self._pending_counts[day].get(key, 0)) + n
            self._pending_ops += 1
            count = bucket[key]
            if self._pending_ops >= self.flush_every:
                self._flush_locked()
            if self._pending_counts:
                self._schedule_flush_locked()
            return int(count)

    def _record_and_save_locked(self, provider_id: str, model: str, n: int) -> int:
        # Queue the increment as a batch of one: a failed read or write keeps it
        # pending for the retry instead of losing it on the next reload.
        day = _utc_day(self._clock())
        bucket = self._today()
        key = self._key(provider_id, model)
        bucket[key] = _count(bucket.get(key)) + n
        self._pending_counts.setdefault(day, {})
        self._pending_counts[day][key] = int(self._pending_counts[day].get(key, 0)) + n
        self._pending_ops += 1
        # The flush reloads under the lock so concurrent processes' increments
        # survive (we'd otherwise write a stale whole-file snapshot over theirs).
        self._flush_locked(drop_stale_days=True)
        if self._pending_counts:
            # Quota is advisory — never let a persistence hiccup abort an
            # otherwise-successful completion; retry the merge later.
            self._schedule_flush_locked()
        return _count(self._today().get(key))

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
        timer.start()

    def _cancel_flush_timer_locked(self) -> None:
        timer = self._flush_timer
        self._flush_timer = None
        if timer is not None:
            timer.cancel()

    def _flush_locked(self, *, drop_stale_days: bool = False) -> None:
        if not self._pending_counts:
            return
        old_data = self._data
        try:
            # A lock, read or write that fails right now keeps the pending
            # increments for a later retry instead of failing the request.
            with self._file_lock():
                merged = self._load_for_write()
                if drop_stale_days and not isinstance(merged.get(_utc_day(self._clock())), dict):
                    merged = {}  # new UTC day → drop stale buckets, as _today() does
                for day, changes in self._pending_counts.items():
                    bucket = merged.get(day)
                    if not isinstance(bucket, dict):
                        bucket = merged[day] = {}
                    for key, amount in changes.items():
                        bucket[key] = _count(bucket.get(key)) + amount
                self._data = merged
                self._save()
        except OSError:
            self._data = old_data
            return
        self._pending_counts.clear()
        self._pending_ops = 0
        self._cancel_flush_timer_locked()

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
            loaded = self._load()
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
