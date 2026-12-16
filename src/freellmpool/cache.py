"""Opt-in response cache (sqlite) — skip re-asking the same thing.

Off by default. Enable with a positive TTL via ``FREELLMPOOL_CACHE_TTL`` (seconds)
or ``[settings] cache_ttl`` in config.toml. Handy for dev/test loops where the
same prompts run repeatedly: it saves quota and answers instantly.

Keyed on a hash of the request and routing/task intent, so only *identical*
requests hit the cache. Standard-library sqlite3, no deps.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import sys
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any


def default_cache_path(env: dict[str, str] | None = None) -> Path:
    override = (env or {}).get("FREELLMPOOL_CACHE_PATH") or os.environ.get("FREELLMPOOL_CACHE_PATH")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "freellmpool" / "cache.db"


def default_max_entries(env: dict[str, str] | None = None) -> int:
    name = "FREELLMPOOL_CACHE_MAX_ENTRIES"
    try:
        return max(0, int((env or {}).get(name, os.environ.get(name, "10000"))))
    except ValueError:
        return 10000


# 2: 0.14.0 stopped caching cut-off replies and tightened tool/JSON checks.
_ENTRY_VERSION = 2

class Cache:
    def __init__(
        self,
        ttl: float,
        path: Path | None = None,
        clock: Callable[[], float] | None = None,
        max_entries: int | None = None,
    ):
        self.ttl = ttl
        self.path = path or default_cache_path()
        self._clock = clock or time.time
        self.max_entries = default_max_entries() if max_entries is None else max(0, max_entries)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # `with sqlite3.connect()` manages the transaction but NOT the connection,
        # so every call must also close() it (via contextlib.closing) or it leaks a
        # file handle until GC. `, con` keeps the transaction-commit behavior.
        with closing(self._conn()) as con, con:
            self._enable_wal(con)
            con.execute(
                "CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT, created REAL)"
            )
            con.execute("CREATE INDEX IF NOT EXISTS idx_cache_created ON cache(created)")

    @staticmethod
    def _enable_wal(con: sqlite3.Connection) -> None:
        # Simultaneous first opens can fail the journal-mode lock upgrade
        # immediately, even with busy_timeout. Only retry that fast failure;
        # don't multiply SQLite's normal five-second wait or retry writes.
        deadline = time.monotonic() + 0.05
        for attempt in range(3):
            try:
                con.execute("PRAGMA journal_mode=WAL")
                return
            except sqlite3.OperationalError as exc:
                if (
                    getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY
                    or attempt == 2
                    or time.monotonic() >= deadline
                ):
                    raise
                time.sleep(0.005 * (attempt + 1))

    def _conn(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=5)
        con.execute("PRAGMA busy_timeout=5000")
        return con

    @staticmethod
    def make_key(
        messages: Any,
        model: Any,
        providers: Any,
        max_tokens: Any,
        temperature: Any,
        tools: Any,
        tool_choice: Any = None,
        routing: Any = None,
        response_format: Any = None,
        protocol: Any = None,
        task: Any = None,
    ) -> str | None:
        try:
            payload = json.dumps(
                {
                    # Bump when stored replies or the checks a reply must pass
                    # change, so entries written by an older version never hit.
                    "version": _ENTRY_VERSION,
                    "messages": messages,
                    "model": model,
                    "providers": sorted(providers) if providers is not None else None,
                    "max_tokens": max_tokens,
                    "temperature": temperature,
                    "tools": tools,
                    "tool_choice": tool_choice,
                    # routing mode expresses an intent about answer source/quality, so
                    # a quality request must not be served a cached fast-routed answer.
                    "routing": routing,
                    "response_format": response_format,
                    "protocol": protocol,
                    # Explicit task intent can select a different model under the
                    # same routing mode and therefore needs its own cache bucket.
                    "task": task,
                },
                # Schema-guided models may emit object fields in declared
                # order, including inside tool arguments. Sorting nested
                # properties would replay a differently ordered answer.
                # Keep existing cache keys for plain text requests.
                sort_keys=tools is None and response_format is None,
            )
        except TypeError:
            # Non-JSON-native content (an enum, object, ...): don't cache rather
            # than risk a lossy str() key that could collide on different requests.
            return None
        return hashlib.sha256(payload.encode()).hexdigest()

    def get(self, key: str | None) -> dict[str, Any] | None:
        if not key:
            return None
        cutoff = self._clock() - self.ttl
        try:
            with closing(self._conn()) as con:
                row = con.execute(
                    "SELECT value, created FROM cache WHERE key = ?", (key,)
                ).fetchone()
        except sqlite3.Error:
            return None
        if not row:
            return None
        raw, created = row
        if not isinstance(created, (int, float)) or not math.isfinite(created) or created < cutoff:
            return None
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def put(self, key: str | None, value: dict[str, Any]) -> bool:
        """Whether the best-effort write committed, for accurate cache telemetry."""
        if not key:
            return False
        try:
            now = self._clock()
            with closing(self._conn()) as con, con:
                con.execute(
                    "INSERT OR REPLACE INTO cache (key, value, created) VALUES (?, ?, ?)",
                    (key, json.dumps(value), now),
                )
                # Reclaim expired rows on write so the table can't grow without bound.
                # A restored row may have no timestamp or a nonnumeric one.
                # SQLite sorts text/blob timestamps above all REAL values,
                # so these three indexed ranges also remove invalid dates.
                con.execute(
                    "DELETE FROM cache WHERE created IS NULL OR created < ? OR created > ?",
                    (now - self.ttl, sys.float_info.max),
                )
                if self.max_entries:
                    # Keep the count and eviction in the same write transaction.
                    # Seek only the oldest excess rows through idx_cache_created,
                    # not every retained key. A replacement wins timestamp ties.
                    count = con.execute("SELECT COUNT(*) FROM cache").fetchone()[0]
                    excess = count - self.max_entries
                    if excess > 0:
                        con.execute(
                            """
                            DELETE FROM cache WHERE rowid IN (
                                SELECT rowid FROM cache ORDER BY created, rowid LIMIT ?
                            )
                            """,
                            (excess,),
                        )
        except (sqlite3.Error, TypeError, ValueError):
            return False  # cache is best-effort — never break a request over it
        return True
