"""Persistent lifetime usage totals behind the "served free / estimated cost avoided" metric.

Unlike :mod:`quota` (per-day, advisory, reset at UTC midnight), this accumulates
*monotonically across restarts* so the tokens-served / estimated-cost figure grows
over a pool's whole lifetime — the number behind ``freellmpool stats``, the SVG
badge, and the dashboard. Same robustness as the quota store: a JSON file, a
cross-process flock around the read-modify-write, and an atomic ``os.replace``.

Durability contract (the number must never silently reset):

* **Across sessions / restarts** — it's a disk file, reloaded on every read.
* **Across installs / upgrades** — it lives in the *user config dir*
  (``~/.config/freellmpool/stats.json``, override with ``FREELLMPOOL_STATS_PATH``),
  never inside the installed package, so ``pip install --upgrade`` / reinstall
  leaves it untouched.
* **Backwards/forwards compatible** — the schema is a flat JSON object that only
  ever *gains* fields. Readers default missing fields to 0, ignore unknown ones,
  and **preserve them on write**, so an older freellmpool won't drop a newer one's
  fields and vice-versa. A ``version`` stamp marks the creating schema for any
  future migration; a corrupt/garbled file degrades to zero rather than crashing.

Tiny and dependency-free so tests can drive it with an explicit path + fixed clock.
"""

from __future__ import annotations

import atexit
import contextlib
import json
import os
import threading
import weakref
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .quota import _count  # a malformed stored counter reads as 0, never raises

try:
    import fcntl  # POSIX advisory file locks
except ImportError:  # pragma: no cover - non-POSIX (Windows)
    fcntl = None  # type: ignore[assignment]

# The cumulative counters we persist. Anything else passed to add() is ignored,
# so a new _bump_stats key can't silently corrupt the file.
_FIELDS = ("requests", "prompt_tokens", "completion_tokens", "cache_hits")
# Schema version stamped into the file. Bump only on a *breaking* layout change
# (additive fields don't need it); a future reader can branch on it to migrate.
_SCHEMA = 1
_LIVE_STORES: weakref.WeakSet[StatsStore] = weakref.WeakSet()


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


def default_stats_path() -> Path:
    override = os.environ.get("FREELLMPOOL_STATS_PATH")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "freellmpool" / "stats.json"


class StatsStore:
    """JSON-backed lifetime counters (monotonic; never reset)."""

    def __init__(
        self,
        path: Path | str | None = None,
        clock: Callable[[], datetime] | None = None,
        flush_every: int | None = None,
        flush_interval: float | None = None,
    ):
        self.path = Path(path) if path is not None else default_stats_path()
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.Lock()  # the proxy is threaded; guard read-modify-write
        if flush_every is None:
            try:
                flush_every = int(os.environ.get("FREELLMPOOL_STATS_FLUSH_EVERY", "1"))
            except ValueError:
                flush_every = 1
        if flush_interval is None:
            try:
                flush_interval = float(
                    os.environ.get("FREELLMPOOL_STATS_FLUSH_INTERVAL", "1.0")
                )
            except ValueError:
                flush_interval = 1.0
        self.flush_every = max(1, int(flush_every))
        self.flush_interval = max(0.001, float(flush_interval))
        self._pending: dict[str, int] = {}
        self._pending_ops = 0
        self._pending_first_seen: str | None = None
        self._flush_timer: threading.Timer | None = None
        self._reload_after_fork = False
        self._data: dict[str, Any] = self._load()
        _LIVE_STORES.add(self)

    def _after_fork_child(self) -> None:
        """Drop parent-owned batches and locks in a freshly forked child."""
        self._lock = threading.Lock()
        self._pending = {}
        self._pending_ops = 0
        self._pending_first_seen = None
        self._flush_timer = None
        self._reload_after_fork = True

    def _prepare_after_fork_locked(self) -> None:
        if self._reload_after_fork:
            self._data = self._load()
            self._reload_after_fork = False

    def _load(self) -> dict[str, Any]:
        """Parsed file as a dict, or {} if missing/unreadable/garbled. Pure: a read
        never mutates the file (so a corrupt file read by snapshot() returns zeros
        without touching disk)."""
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, json.JSONDecodeError, OSError, ValueError):
            return {}

    def _load_for_write(self) -> dict[str, Any]:
        """Like _load, but if the file EXISTS yet is corrupt/garbled, quarantine it
        (rename to .corrupt) before returning {} — so the next add() can never
        silently overwrite a present-but-unreadable file and zero the lifetime
        total. A missing file just starts fresh; a recoverable file loads normally.
        A failed read raises ``OSError`` rather than counting as corruption, so a
        transient I/O error on a valid file never resets the lifetime total."""
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return data
        except FileNotFoundError:
            return {}
        except ValueError:  # JSONDecodeError, UnicodeDecodeError, int-digit limit
            pass
        # Present but unparseable / not an object: preserve it loudly, don't clobber.
        with contextlib.suppress(OSError):
            if self.path.exists():
                self.path.replace(self.path.with_suffix(self.path.suffix + ".corrupt"))
        return {}

    @contextlib.contextmanager
    def _file_lock(self) -> Iterator[None]:
        """Cross-process exclusive lock around a read-modify-write, so proxy + CLI +
        MCP sharing one file can't clobber each other. No-op where flock is absent."""
        if fcntl is None:
            yield
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        try:
            fh = open(lock_path, "w")
        except OSError:
            yield  # best-effort — fall back to in-process locking only
            return
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            fh.close()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(f"{self.path.suffix}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            with tmp.open("w", encoding="utf-8") as fh:
                json.dump(self._data, fh, indent=2, sort_keys=True)
            os.replace(tmp, self.path)
        finally:
            tmp.unlink(missing_ok=True)

    def add(self, **deltas: int) -> None:
        """Add positive integer deltas to the lifetime counters and persist.

        Unknown keys are ignored. Persistence failures are swallowed — a lifetime
        metric must never abort an otherwise-successful completion."""
        clean = {k: int(v) for k, v in deltas.items() if k in _FIELDS and int(v or 0) > 0}
        if not clean:
            return
        with self._lock:
            self._prepare_after_fork_locked()
            for key, value in clean.items():
                self._data[key] = _count(self._data.get(key, 0)) + value
                self._pending[key] = int(self._pending.get(key, 0)) + value
            if self._pending_first_seen is None:
                self._pending_first_seen = str(
                    self._data.get("first_seen") or self._iso_now()
                )
            self._data.setdefault("first_seen", self._pending_first_seen)
            self._data.setdefault("version", _SCHEMA)
            self._pending_ops += 1
            if self._pending_ops >= self.flush_every:
                self._flush_locked()
            if self._pending:
                self._schedule_flush_locked()

    def flush(self) -> None:
        """Persist locally batched lifetime deltas, merging concurrent writers."""
        with self._lock:
            self._prepare_after_fork_locked()
            self._cancel_flush_timer_locked()
            self._flush_locked()
            if self._pending:
                self._schedule_flush_locked()

    def _flush_locked(self) -> None:
        if not self._pending:
            return
        with self._file_lock():
            try:
                merged = self._load_for_write()
            except OSError:
                return  # unreadable right now: keep the pending deltas, retry later
            for key, value in self._pending.items():
                merged[key] = _count(merged.get(key, 0)) + value
            merged.setdefault("first_seen", self._pending_first_seen or self._iso_now())
            merged.setdefault("version", _SCHEMA)
            old_data = self._data
            self._data = merged
            try:
                self._save()
            except OSError:
                self._data = old_data
                return
            self._pending.clear()
            self._pending_ops = 0
            self._pending_first_seen = None
            self._cancel_flush_timer_locked()

    def _schedule_flush_locked(self) -> None:
        if not self._pending or self._flush_timer is not None:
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

    def snapshot(self) -> dict[str, Any]:
        """Lifetime counters (+ first_seen), reloaded from disk so a long-running
        proxy reflects increments other processes made. Local pending deltas are
        overlaid in memory; a read never forces an fsync."""
        with self._lock:
            self._prepare_after_fork_locked()
            loaded = self._load()
            for key, value in self._pending.items():
                loaded[key] = _count(loaded.get(key, 0)) + value
            self._data = loaded
            out: dict[str, Any] = {k: _count(loaded.get(k, 0)) for k in _FIELDS}
            first_seen = loaded.get("first_seen")
            if not isinstance(first_seen, str) or not first_seen:
                first_seen = self._pending_first_seen
            out["first_seen"] = first_seen
            return out

    def _iso_now(self) -> str:
        return self._clock().astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
