"""A transient read error must never quarantine or reset a valid quota/stats file."""

from __future__ import annotations

import contextlib
import errno
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from freellmpool.quota import QuotaStore
from freellmpool.stats import StatsStore

_DAY = "2026-06-02"


def _clock() -> datetime:
    return datetime(2026, 6, 2, 12, 0, tzinfo=UTC)


@contextlib.contextmanager
def _unreadable(monkeypatch: pytest.MonkeyPatch, target: Path) -> Iterator[None]:
    """Make reads of ``target`` fail with EIO while the block runs."""
    real_open = Path.open

    def fake_open(self, mode="r", *args, **kwargs):
        if self == target and "r" in mode:
            raise OSError(errno.EIO, "transient read failure")
        return real_open(self, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", fake_open)
        yield


def _quota_file(path: Path, count: int) -> None:
    path.write_text(json.dumps({_DAY: {"groq::m": count}}), encoding="utf-8")


def _saved_quota(path: Path) -> int:
    return int(json.loads(path.read_text(encoding="utf-8"))[_DAY]["groq::m"])


def test_batched_quota_flush_keeps_file_and_pending_on_read_error(tmp_path, monkeypatch):
    path = tmp_path / "q.json"
    _quota_file(path, 5)
    store = QuotaStore(path=path, clock=_clock, flush_every=10, flush_interval=3600)
    store.record("groq", "m", 2)

    with _unreadable(monkeypatch, path):
        store.flush()

    assert _saved_quota(path) == 5
    assert not path.with_suffix(".json.corrupt").exists()
    store.flush()
    assert _saved_quota(path) == 7


def test_unbatched_quota_record_keeps_file_and_increment_on_read_error(tmp_path, monkeypatch):
    path = tmp_path / "q.json"
    _quota_file(path, 5)
    store = QuotaStore(path=path, clock=_clock, flush_every=1, flush_interval=3600)

    with _unreadable(monkeypatch, path):
        store.record("groq", "m")

    assert _saved_quota(path) == 5
    assert not path.with_suffix(".json.corrupt").exists()
    assert store.record("groq", "m") == 7
    assert _saved_quota(path) == 7


def test_unbatched_quota_record_retries_a_failed_write(tmp_path, monkeypatch):
    path = tmp_path / "q.json"
    store = QuotaStore(path=path, clock=_clock, flush_every=1, flush_interval=3600)
    store.record("groq", "m")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_save", lambda: (_ for _ in ()).throw(OSError("disk full")))
        assert store.record("groq", "m") == 2  # still counted locally
    assert _saved_quota(path) == 1

    # The next successful write carries the earlier failed increment too.
    assert store.record("groq", "m") == 3
    assert _saved_quota(path) == 3
    assert QuotaStore(path=path, clock=_clock).used("groq", "m") == 3


def test_unbatched_quota_retry_timer_persists_a_failed_write(tmp_path, monkeypatch):
    path = tmp_path / "q.json"
    store = QuotaStore(path=path, clock=_clock, flush_every=1, flush_interval=3600)

    with monkeypatch.context() as patch:
        patch.setattr(store, "_save", lambda: (_ for _ in ()).throw(OSError("disk full")))
        store.record("groq", "m")
    assert not path.exists()
    assert store._flush_timer is not None

    store.flush()  # what the retry timer runs
    assert _saved_quota(path) == 1
    assert store._flush_timer is None


def test_stats_add_keeps_file_and_delta_on_read_error(tmp_path, monkeypatch):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"requests": 10, "first_seen": "x", "version": 1}))
    store = StatsStore(path, flush_every=1, flush_interval=3600)

    with _unreadable(monkeypatch, path):
        store.add(requests=1)

    assert json.loads(path.read_text(encoding="utf-8"))["requests"] == 10
    assert not path.with_suffix(".json.corrupt").exists()
    store.add(requests=1)
    assert json.loads(path.read_text(encoding="utf-8"))["requests"] == 12
    assert StatsStore(path).snapshot()["requests"] == 12


def test_malformed_files_are_still_quarantined(tmp_path):
    quota_path = tmp_path / "q.json"
    quota_path.write_text("{not json", encoding="utf-8")
    QuotaStore(path=quota_path, clock=_clock, flush_every=1).record("groq", "m")
    assert quota_path.with_suffix(".json.corrupt").read_text(encoding="utf-8") == "{not json"
    assert _saved_quota(quota_path) == 1

    stats_path = tmp_path / "s.json"
    stats_path.write_text("[1, 2]", encoding="utf-8")
    StatsStore(stats_path, flush_every=1).add(requests=1)
    assert stats_path.with_suffix(".json.corrupt").read_text(encoding="utf-8") == "[1, 2]"
    assert json.loads(stats_path.read_text(encoding="utf-8"))["requests"] == 1
