"""Persistent lifetime StatsStore + Pool write-through."""

from __future__ import annotations

import gc
import os
import signal
import threading
import weakref
from datetime import UTC, datetime
from pathlib import Path

import pytest
from helpers import make_post

from freellmpool.router import Pool
from freellmpool.stats import StatsStore


def _stats_process_add(path: str, amount: int, gate) -> None:
    store = StatsStore(
        Path(path),
        flush_every=100,
        flush_interval=60,
    )
    gate.wait(10)
    store.add(requests=amount)
    store.flush()


def test_stats_persists_and_accumulates_across_instances(tmp_path):
    p = tmp_path / "stats.json"
    s1 = StatsStore(p)
    s1.add(requests=2, prompt_tokens=100, completion_tokens=50)
    s1.add(requests=1, prompt_tokens=10, completion_tokens=5, cache_hits=1)

    s2 = StatsStore(p)  # a fresh instance reads from disk
    snap = s2.snapshot()
    assert snap["requests"] == 3
    assert snap["prompt_tokens"] == 110
    assert snap["completion_tokens"] == 55
    assert snap["cache_hits"] == 1
    assert snap["first_seen"]  # set on the first add


def test_stats_ignores_unknown_and_nonpositive(tmp_path):
    s = StatsStore(tmp_path / "s.json")
    s.add(requests=1, bogus=99, prompt_tokens=0, completion_tokens=-5)
    snap = s.snapshot()
    assert snap["requests"] == 1
    assert "bogus" not in snap
    assert snap["prompt_tokens"] == 0
    assert snap["completion_tokens"] == 0


def test_first_seen_uses_clock(tmp_path):
    fixed = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    s = StatsStore(tmp_path / "s.json", clock=lambda: fixed)
    s.add(requests=1)
    assert s.snapshot()["first_seen"] == "2026-01-02T03:04:05Z"


def test_corrupt_file_does_not_crash(tmp_path):
    p = tmp_path / "s.json"
    p.write_text("{ not json", encoding="utf-8")
    s = StatsStore(p)  # tolerates a garbled file
    assert s.snapshot()["requests"] == 0
    s.add(requests=1)
    assert s.snapshot()["requests"] == 1


def test_stats_save_failure_is_best_effort(tmp_path, monkeypatch):
    s = StatsStore(tmp_path / "s.json")
    monkeypatch.setattr(s, "_save", lambda: (_ for _ in ()).throw(OSError("disk full")))
    s.add(requests=1)  # must not raise
    assert not (tmp_path / "s.json").exists()


def test_pool_writes_through_to_stats_store(providers, env, quota, tmp_path):
    store = StatsStore(tmp_path / "s.json")
    pool = Pool(providers, quota=quota, env=env, post=make_post({}), stats_store=store)
    pool.ask("hello")
    assert store.snapshot()["requests"] >= 1
    assert pool.lifetime_stats()["requests"] >= 1


def test_pool_without_store_reports_session_lifetime(providers, env, quota):
    pool = Pool(providers, quota=quota, env=env, post=make_post({}))
    pool.ask("hi")
    life = pool.lifetime_stats()
    assert life["requests"] >= 1
    assert life["first_seen"] is None


# ---- durability: across installs + backwards/forwards compatibility ----


def test_reads_old_minimal_file_and_stamps_version(tmp_path):
    import json

    p = tmp_path / "s.json"
    p.write_text('{"requests": 5}', encoding="utf-8")  # a pre-version, minimal file
    s = StatsStore(p)
    snap = s.snapshot()
    assert snap["requests"] == 5
    assert snap["prompt_tokens"] == 0  # missing field defaults to 0
    s.add(requests=1)
    saved = json.loads(p.read_text(encoding="utf-8"))
    assert saved["requests"] == 6
    assert saved["version"] == 1  # stamped on first write


def test_preserves_unknown_future_fields_on_roundtrip(tmp_path):
    import json

    p = tmp_path / "s.json"
    p.write_text('{"requests": 2, "version": 999, "future_field": "keep me"}', encoding="utf-8")
    s = StatsStore(p)
    assert s.snapshot()["requests"] == 2
    s.add(prompt_tokens=10)
    saved = json.loads(p.read_text(encoding="utf-8"))
    assert saved["future_field"] == "keep me"  # a newer version's field is not dropped
    assert saved["version"] == 999  # nor its (higher) version stamp downgraded
    assert saved["prompt_tokens"] == 10


def test_corrupt_file_quarantined_not_silently_reset(tmp_path):
    p = tmp_path / "s.json"
    p.write_text("{ this is : not json", encoding="utf-8")
    s = StatsStore(p)
    # a READ returns zeros without mutating the file
    assert s.snapshot()["requests"] == 0
    assert p.read_text(encoding="utf-8").startswith("{ this is")
    # the next WRITE preserves the garbled file (quarantine) instead of clobbering it
    s.add(requests=3)
    assert s.snapshot()["requests"] == 3
    corrupt = p.with_suffix(p.suffix + ".corrupt")
    assert corrupt.exists()
    assert "not json" in corrupt.read_text(encoding="utf-8")


def test_default_path_is_install_independent(monkeypatch):
    from freellmpool.stats import default_stats_path

    monkeypatch.delenv("FREELLMPOOL_STATS_PATH", raising=False)
    p = default_stats_path()
    assert p.name == "stats.json"
    # user config dir, never inside site-packages → survives pip upgrade/reinstall
    assert ".config/freellmpool" in str(p)
    assert "site-packages" not in str(p)
    monkeypatch.setenv("FREELLMPOOL_STATS_PATH", "/tmp/x/custom.json")
    assert str(default_stats_path()) == "/tmp/x/custom.json"


def test_batched_stats_snapshot_visible_without_write(tmp_path):
    path = tmp_path / "stats.json"
    store = StatsStore(path, flush_every=10)
    store.add(requests=1, prompt_tokens=4)

    snap = store.snapshot()
    assert snap["requests"] == 1
    assert snap["prompt_tokens"] == 4
    assert not path.exists()

    store.flush()
    assert StatsStore(path, flush_every=1).snapshot()["requests"] == 1


def test_batched_stats_threshold_and_external_merge(tmp_path):
    path = tmp_path / "stats.json"
    batched = StatsStore(path, flush_every=2)
    immediate = StatsStore(path, flush_every=1)

    batched.add(requests=1)
    immediate.add(prompt_tokens=7)
    batched.add(completion_tokens=3)

    snap = StatsStore(path, flush_every=1).snapshot()
    assert snap["requests"] == 1
    assert snap["prompt_tokens"] == 7
    assert snap["completion_tokens"] == 3


def test_batched_stats_flushes_at_max_age(tmp_path):
    import time

    path = tmp_path / "stats.json"
    store = StatsStore(path, flush_every=100, flush_interval=0.02)
    store.add(requests=1)
    deadline = time.monotonic() + 1.0
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.005)
    assert path.exists()
    assert StatsStore(path, flush_every=1).snapshot()["requests"] == 1


def test_batched_stats_threshold_bounds_physical_writes(tmp_path, monkeypatch):
    store = StatsStore(
        tmp_path / "stats.json", flush_every=4, flush_interval=60
    )
    writes = 0
    original = store._save

    def counted_save() -> None:
        nonlocal writes
        writes += 1
        original()

    monkeypatch.setattr(store, "_save", counted_save)
    for _ in range(3):
        store.add(requests=1)
    assert store.snapshot()["requests"] == 3
    assert writes == 0

    store.add(requests=1)
    assert writes == 1


def test_batched_stats_flush_merges_real_processes(tmp_path):
    import multiprocessing

    import freellmpool.stats as stats_module

    if stats_module.fcntl is None:
        import pytest

        pytest.skip("cross-process file locking is unavailable")
    context = multiprocessing.get_context("spawn")
    gate = context.Event()
    path = tmp_path / "stats.json"
    processes = [
        context.Process(target=_stats_process_add, args=(str(path), amount, gate))
        for amount in (1, 2, 3, 4)
    ]
    for process in processes:
        process.start()
    gate.set()
    for process in processes:
        process.join(15)
        assert process.exitcode == 0
    assert StatsStore(path).snapshot()["requests"] == 10


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires POSIX fork")
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded.*:DeprecationWarning")
def test_batched_stats_rebases_pending_deltas_after_fork(tmp_path):
    path = tmp_path / "stats.json"
    store = StatsStore(path, flush_every=100, flush_interval=3600)
    store._schedule_flush_locked = lambda: None
    store.add(requests=1)

    child = os.fork()
    if child == 0:
        try:
            store.add(requests=10)
            store.flush()
        except BaseException:
            os._exit(1)
        os._exit(0)

    _pid, status = os.waitpid(child, 0)
    assert os.waitstatus_to_exitcode(status) == 0
    store.flush()
    assert StatsStore(path).snapshot()["requests"] == 11


@pytest.mark.skipif(not hasattr(os, "register_at_fork"), reason="requires POSIX at-fork hooks")
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded.*:DeprecationWarning")
def test_immediate_stats_replaces_inherited_lock_after_fork(tmp_path):
    store = StatsStore(tmp_path / "stats.json", flush_every=1)
    held = threading.Event()
    release = threading.Event()

    def hold_store_lock():
        with store._lock:
            held.set()
            release.wait(5)

    thread = threading.Thread(target=hold_store_lock)
    thread.start()
    assert held.wait(2)

    child = os.fork()
    if child == 0:
        signal.alarm(2)
        try:
            store.snapshot()
        except BaseException:
            os._exit(1)
        os._exit(0)

    try:
        _pid, status = os.waitpid(child, 0)
    finally:
        release.set()
        thread.join(2)
    assert os.waitstatus_to_exitcode(status) == 0


@pytest.mark.skipif(not hasattr(os, "register_at_fork"), reason="requires at-fork hooks")
def test_immediate_stats_at_fork_registry_does_not_retain_store(tmp_path):
    store = StatsStore(tmp_path / "stats.json", flush_every=1)
    reference = weakref.ref(store)

    del store
    gc.collect()

    assert reference() is None


@pytest.mark.parametrize("flush_first", ["early", "late"])
def test_first_seen_is_first_activity_not_first_batch_to_flush(tmp_path, flush_first):
    path = tmp_path / "stats.json"

    def at(hour):
        return StatsStore(
            path, flush_every=20, flush_interval=60,
            clock=lambda: datetime(2026, 1, 2, hour, tzinfo=UTC),
        )

    early, late = at(8), at(9)
    early.add(requests=1)
    late.add(requests=2)
    first, second = (early, late) if flush_first == "early" else (late, early)
    first.flush()
    try:
        pending = second.snapshot()
    finally:
        second.flush()
    final = StatsStore(path).snapshot()
    for snap in (pending, final):
        assert snap["requests"] == 3
        assert snap["first_seen"] == "2026-01-02T08:00:00Z"


def test_unavailable_stats_lock_keeps_delta_pending_until_recovery(tmp_path, monkeypatch):
    from freellmpool import stats as stats_module

    path = tmp_path / "stats.json"
    store = StatsStore(path, flush_every=1, flush_interval=60)
    store.add(requests=2)

    def busy(*args, **kwargs):
        raise OSError("lock file unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(stats_module, "open", busy, raising=False)
        store.add(requests=3)
        before = StatsStore(path).snapshot()["requests"]
        pending = store.snapshot()["requests"]
    store.flush()
    assert (before, pending, StatsStore(path).snapshot()["requests"]) == (2, 5, 5)


def test_utf8_signature_preserves_lifetime_counts_and_metadata(tmp_path):
    import json

    path = tmp_path / "stats.json"
    path.write_text('{"requests": 17, "later_field": "Lumière"}', encoding="utf-8-sig")
    store = StatsStore(path, flush_every=1)
    before = store.snapshot()
    store.add(requests=1)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert (before["requests"], saved["requests"]) == (17, 18)
    assert saved["later_field"] == "Lumière"
    assert not path.with_suffix(".json.corrupt").exists()
