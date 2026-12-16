"""QuotaStore persistence + UTC-day reset."""

from __future__ import annotations

import gc
import json
import os
import signal
import threading
import weakref
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from freellmpool.quota import QuotaStore


def _quota_process_record(path: str, amount: int, gate) -> None:
    store = QuotaStore(
        path=Path(path),
        clock=lambda: datetime(2026, 6, 2, 12, 0, tzinfo=UTC),
        flush_every=100,
        flush_interval=60,
    )
    gate.wait(10)
    store.record("groq", "m", amount)
    store.flush()


def _store(tmp_path, day):
    clock = lambda: datetime(2026, 6, day, 12, 0, tzinfo=UTC)  # noqa: E731
    return QuotaStore(path=tmp_path / "q.json", clock=clock)


def test_record_and_used(tmp_path):
    s = _store(tmp_path, 2)
    assert s.used("groq", "m") == 0
    assert s.record("groq", "m") == 1
    assert s.record("groq", "m") == 2
    assert s.used("groq", "m") == 2


def test_persists_across_instances(tmp_path):
    _store(tmp_path, 2).record("groq", "m", 4)
    assert _store(tmp_path, 2).used("groq", "m") == 4


def test_resets_at_utc_midnight(tmp_path):
    _store(tmp_path, 2).record("groq", "m", 7)
    fresh = _store(tmp_path, 3)  # next UTC day
    assert fresh.used("groq", "m") == 0


def test_over_budget(tmp_path):
    s = _store(tmp_path, 2)
    s.record("groq", "m", 3)
    assert s.over_budget("groq", "m", rpd=3) is True
    assert s.over_budget("groq", "m", rpd=5) is False
    assert s.over_budget("groq", "m", rpd=0) is False  # 0 = unmetered hint


def test_snapshot(tmp_path):
    s = _store(tmp_path, 2)
    s.record("groq", "a", 2)
    s.record("cerebras", "b", 1)
    snap = s.snapshot()
    assert snap == {"groq::a": 2, "cerebras::b": 1}


def test_record_merges_concurrent_external_writes(tmp_path):
    # Two stores share the file (as the proxy + a CLI process would). An increment
    # from store B must not clobber an increment store A persisted in between —
    # record() reloads under a cross-process lock before writing.
    a = _store(tmp_path, 2)
    b = _store(tmp_path, 2)
    a.record("groq", "m", 1)  # A writes groq::m = 1
    b.record("cerebras", "n", 1)  # B records its own key — must preserve A's
    assert b.snapshot() == {"groq::m": 1, "cerebras::n": 1}
    # and A sees B's write after a reload
    assert a.snapshot() == {"groq::m": 1, "cerebras::n": 1}


def test_batched_record_flushes_on_threshold(tmp_path):
    s = QuotaStore(
        path=tmp_path / "q.json",
        clock=lambda: datetime(2026, 6, 2, 12, 0, tzinfo=UTC),
        flush_every=3,
    )
    assert s.record("groq", "m") == 1
    assert not (tmp_path / "q.json").exists()
    assert s.record("groq", "m") == 2
    assert not (tmp_path / "q.json").exists()
    assert s.record("groq", "m") == 3
    assert _store(tmp_path, 2).used("groq", "m") == 3


def test_batched_flush_merges_external_writes(tmp_path):
    a = QuotaStore(
        path=tmp_path / "q.json",
        clock=lambda: datetime(2026, 6, 2, 12, 0, tzinfo=UTC),
        flush_every=10,
    )
    b = _store(tmp_path, 2)
    a.record("groq", "m")
    b.record("cerebras", "n")
    a.flush()
    assert _store(tmp_path, 2).snapshot() == {"groq::m": 1, "cerebras::n": 1}


def test_malformed_quota_file_recovers_on_record(tmp_path):
    path = tmp_path / "q.json"
    path.write_text("{not valid json", encoding="utf-8")
    s = QuotaStore(path=path, clock=lambda: datetime(2026, 6, 2, 12, 0, tzinfo=UTC))
    assert s.record("groq", "m") == 1
    assert _store(tmp_path, 2).snapshot() == {"groq::m": 1}


def test_batched_flush_failure_keeps_pending_visible(tmp_path, monkeypatch):
    s = QuotaStore(
        path=tmp_path / "q.json",
        clock=lambda: datetime(2026, 6, 2, 12, 0, tzinfo=UTC),
        flush_every=10,
    )
    s.record("groq", "m", 2)
    with monkeypatch.context() as m:
        m.setattr(s, "_save", lambda: (_ for _ in ()).throw(OSError("disk full")))
        s.flush()  # best effort; must keep pending increments
        assert s.snapshot() == {"groq::m": 2}

    s.flush()
    assert _store(tmp_path, 2).snapshot() == {"groq::m": 2}


def test_batched_flush_persists_prior_day_pending_after_utc_midnight(tmp_path):
    path = tmp_path / "q.json"
    day2 = datetime(2026, 6, 2, 23, 59, tzinfo=UTC)
    day3 = datetime(2026, 6, 3, 0, 1, tzinfo=UTC)
    now = {"value": day2}
    store = QuotaStore(path=path, clock=lambda: now["value"], flush_every=10)

    store.record("groq", "m", 3)
    now["value"] = day3
    store.flush()

    assert QuotaStore(path=path, clock=lambda: day2).used("groq", "m") == 3
    assert QuotaStore(path=path, clock=lambda: day3).used("groq", "m") == 0


def test_batched_snapshot_is_visible_without_forcing_disk_flush(tmp_path):
    path = tmp_path / "q.json"
    store = QuotaStore(
        path=path,
        clock=lambda: datetime(2026, 6, 2, 12, 0, tzinfo=UTC),
        flush_every=10,
    )
    store.record("groq", "m", 2)

    assert store.snapshot() == {"groq::m": 2}
    assert not path.exists()


def test_batched_quota_flushes_at_max_age(tmp_path):
    import time

    path = tmp_path / "q.json"
    store = QuotaStore(
        path=path,
        clock=lambda: datetime(2026, 6, 2, 12, 0, tzinfo=UTC),
        flush_every=100,
        flush_interval=0.02,
    )
    store.record("groq", "m")
    deadline = time.monotonic() + 1.0
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.005)
    assert path.exists()
    assert QuotaStore(
        path=path,
        clock=lambda: datetime(2026, 6, 2, 12, 0, tzinfo=UTC),
        flush_every=1,
    ).snapshot()["groq::m"] == 1


def test_batched_quota_threshold_bounds_physical_writes(tmp_path, monkeypatch):
    store = QuotaStore(
        path=tmp_path / "q.json",
        clock=lambda: datetime(2026, 6, 2, 12, 0, tzinfo=UTC),
        flush_every=4,
        flush_interval=60,
    )
    writes = 0
    original = store._save

    def counted_save() -> None:
        nonlocal writes
        writes += 1
        original()

    monkeypatch.setattr(store, "_save", counted_save)
    for _ in range(3):
        store.record("groq", "m")
    assert store.snapshot()["groq::m"] == 3
    assert writes == 0

    store.record("groq", "m")
    assert writes == 1


def test_batched_quota_flush_merges_real_processes(tmp_path):
    import multiprocessing

    import freellmpool.quota as quota_module

    if quota_module.fcntl is None:
        import pytest

        pytest.skip("cross-process file locking is unavailable")
    context = multiprocessing.get_context("spawn")
    gate = context.Event()
    path = tmp_path / "q.json"
    processes = [
        context.Process(target=_quota_process_record, args=(str(path), amount, gate))
        for amount in (1, 2, 3, 4)
    ]
    for process in processes:
        process.start()
    gate.set()
    for process in processes:
        process.join(15)
        assert process.exitcode == 0
    assert _store(tmp_path, 2).snapshot()["groq::m"] == 10


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires POSIX fork")
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded.*:DeprecationWarning")
def test_batched_quota_rebases_pending_deltas_after_fork(tmp_path):
    path = tmp_path / "q.json"
    clock = lambda: datetime(2026, 6, 2, 12, 0, tzinfo=UTC)  # noqa: E731
    store = QuotaStore(
        path=path,
        clock=clock,
        flush_every=100,
        flush_interval=3600,
    )
    store._schedule_flush_locked = lambda: None
    store.record("groq", "m")

    child = os.fork()
    if child == 0:
        try:
            store.record("groq", "m", 10)
            store.flush()
        except BaseException:
            os._exit(1)
        os._exit(0)

    _pid, status = os.waitpid(child, 0)
    assert os.waitstatus_to_exitcode(status) == 0
    store.flush()
    assert QuotaStore(path=path, clock=clock).snapshot()["groq::m"] == 11


@pytest.mark.skipif(not hasattr(os, "register_at_fork"), reason="requires POSIX at-fork hooks")
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded.*:DeprecationWarning")
def test_immediate_quota_replaces_inherited_lock_after_fork(tmp_path):
    store = QuotaStore(path=tmp_path / "q.json", flush_every=1)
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
def test_immediate_quota_at_fork_registry_does_not_retain_store(tmp_path):
    store = QuotaStore(path=tmp_path / "quota.json", flush_every=1)
    reference = weakref.ref(store)

    del store
    gc.collect()

    assert reference() is None


def test_non_object_quota_file_is_treated_as_empty(tmp_path):
    from freellmpool.quota import QuotaStore

    path = tmp_path / "quota.json"
    path.write_text("[1, 2, 3]", encoding="utf-8")
    store = QuotaStore(path=path)
    assert store.used("p", "m") == 0


def test_oversized_integer_quota_file_is_treated_as_empty(tmp_path):
    from freellmpool.quota import QuotaStore

    path = tmp_path / "quota.json"
    path.write_text("1" * 4301, encoding="utf-8")
    store = QuotaStore(path=path)
    assert store.used("p", "m") == 0
    assert store.snapshot() == {}


def test_non_object_day_bucket_is_reset(tmp_path):
    import json

    from freellmpool.quota import QuotaStore, _utc_day

    path = tmp_path / "quota.json"
    store = QuotaStore(path=path)
    path.write_text(json.dumps({_utc_day(store._clock()): ["bad"]}), encoding="utf-8")
    store = QuotaStore(path=path)
    assert store.used("p", "m") == 0


def test_batched_flush_repairs_non_object_day_bucket(tmp_path):
    import json

    from freellmpool.quota import QuotaStore, _utc_day

    path = tmp_path / "quota.json"
    store = QuotaStore(path=path, flush_every=3)
    day = _utc_day(store._clock())
    path.write_text(json.dumps({day: ["bad"]}), encoding="utf-8")
    store = QuotaStore(path=path, flush_every=3)
    for _ in range(3):
        store.record("p", "m")
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved[day] == {store._key("p", "m"): 3}


def test_snapshot_treats_non_object_day_bucket_as_empty(tmp_path):
    import json

    from freellmpool.quota import QuotaStore, _utc_day

    path = tmp_path / "quota.json"
    store = QuotaStore(path=path)
    path.write_text(json.dumps({_utc_day(store._clock()): ["bad"]}), encoding="utf-8")
    store = QuotaStore(path=path)
    assert store.snapshot() == {}


@pytest.mark.parametrize("bad", ["x", None, [1], {"a": 1}, float("-inf"), float("nan")])
def test_non_numeric_counter_values_are_treated_as_zero(tmp_path, bad):
    import json

    from freellmpool.quota import QuotaStore, _utc_day

    path = tmp_path / "quota.json"
    store = QuotaStore(path=path)
    day = _utc_day(store._clock())
    key = store._key("p", "m")
    path.write_text(json.dumps({day: {key: bad, "other::m": 5}}), encoding="utf-8")
    store = QuotaStore(path=path, flush_every=100)
    assert store.used("p", "m") == 0
    assert store.record("p", "m") == 1
    snap = store.snapshot()
    assert snap[key] == 1
    assert snap["other::m"] == 5
    assert all(isinstance(v, int) for v in snap.values())


def test_positive_infinite_counter_reads_as_exhausted(tmp_path):
    import json

    from freellmpool.quota import QuotaStore, _utc_day

    path = tmp_path / "quota.json"
    store = QuotaStore(path=path)
    day = _utc_day(store._clock())
    key = store._key("p", "m")
    path.write_text(json.dumps({day: {key: float("inf")}}), encoding="utf-8")
    store = QuotaStore(path=path)
    assert store.over_budget("p", "m", rpd=1000)
    assert store.used("p", "m") > 10**15


def test_snapshot_is_not_changed_by_later_recordings(tmp_path):
    store = QuotaStore(
        path=tmp_path / "q.json",
        clock=lambda: datetime(2026, 6, 2, 12, 0, tzinfo=UTC),
        flush_every=10,
        flush_interval=3600,
    )
    store.record("groq", "m")
    snapshot = store.snapshot()

    store.record("cerebras", "n")
    store.record("groq", "m")

    assert snapshot == {"groq::m": 1}
    assert store.snapshot() == {"groq::m": 2, "cerebras::n": 1}


def test_quota_directory_failure_does_not_fail_a_completed_request(tmp_path, monkeypatch):
    from helpers import make_post

    from freellmpool.models import Model, Provider
    from freellmpool.router import Pool

    path = tmp_path / "state" / "q.json"
    store = QuotaStore(
        path=path,
        clock=lambda: datetime(2026, 6, 2, 12, 0, tzinfo=UTC),
        flush_every=1,
        flush_interval=3600,
    )
    provider = Provider(
        id="x",
        label="X",
        adapter="openai",
        base_url="https://x.test/v1",
        key_env="X_KEY",
        models=(Model("m"),),
    )
    pool = Pool([provider], quota=store, env={"X_KEY": "k"}, post=make_post({}))
    real_mkdir = Path.mkdir

    def refuse_state_dir(self, *args, **kwargs):
        if self == path.parent:
            raise PermissionError(13, "Permission denied")
        return real_mkdir(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "mkdir", refuse_state_dir)
        reply = pool.chat([{"role": "user", "content": "hi"}])

    assert reply.text == "ok"
    assert not path.exists()
    assert store.used("x", "m") == 1
    store.flush()  # what the retry timer runs once the directory can be made
    assert QuotaStore(path=path, clock=store._clock).used("x", "m") == 1


def test_quota_lock_that_cannot_be_opened_defers_the_write(tmp_path, monkeypatch):
    import freellmpool.quota as quota_module

    if quota_module.fcntl is None:
        pytest.skip("cross-process file locking is unavailable")
    path = tmp_path / "q.json"
    clock = lambda: datetime(2026, 6, 2, 12, 0, tzinfo=UTC)  # noqa: E731
    store = QuotaStore(path=path, clock=clock, flush_every=1, flush_interval=3600)
    store.record("groq", "m")

    def refuse_lock(file, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(file))

    with monkeypatch.context() as patch:
        patch.setattr(quota_module, "open", refuse_lock, raising=False)
        assert store.record("groq", "m") == 2

    # No unlocked read-modify-write happened; the increment waits for the lock.
    assert QuotaStore(path=path, clock=clock).used("groq", "m") == 1
    assert store._flush_timer is not None
    store.flush()
    assert QuotaStore(path=path, clock=clock).used("groq", "m") == 2


@pytest.mark.parametrize("flush_every", [1, 32])
def test_daily_quota_file_stays_bounded_across_days(tmp_path, flush_every):

    path = tmp_path / "quota.json"
    day = datetime(2026, 6, 1, tzinfo=UTC)
    quota = QuotaStore(path=path, clock=lambda: day, flush_every=flush_every)
    for _ in range(5):
        assert quota.record("alpha", "m") == 1
        quota.flush()
        day += timedelta(days=1)
    assert json.loads(path.read_text(encoding="utf-8")) == {"2026-06-05": {"alpha::m": 1}}


def test_used_and_over_budget_include_other_writers_and_pending_deltas(tmp_path):
    path = tmp_path / "counts.json"
    observer = QuotaStore(path=path, flush_every=10, flush_interval=3600)
    writer = QuotaStore(path=path, flush_every=1)
    try:
        observer.record("alpha", "m")
        writer.record("alpha", "m", 3)
        assert observer.used("alpha", "m") == 4
        assert observer.over_budget("alpha", "m", 4)
        assert writer.used("alpha", "m") == 3  # Reading did not write the batch.
    finally:
        observer.flush()
    assert writer.used("alpha", "m") == 4


@pytest.mark.parametrize("flush_every", [1, 32])
def test_late_previous_day_record_never_discards_newer_writer(tmp_path, flush_every):
    path = tmp_path / "quota.json"
    old = QuotaStore(
        path=path, clock=lambda: datetime(2026, 6, 1, tzinfo=UTC), flush_every=flush_every,
    )
    new = QuotaStore(path=path, clock=lambda: datetime(2026, 6, 2, tzinfo=UTC), flush_every=1)
    new.record("alpha", "m", 2)
    old.record("alpha", "m", 5)
    old.flush()
    assert new.snapshot()["alpha::m"] == 2
    assert old.snapshot()["alpha::m"] == 5


def test_record_samples_utc_day_once_across_midnight(tmp_path):
    before = datetime(2026, 6, 1, 23, 59, 59, tzinfo=UTC)
    after = before + timedelta(seconds=1)
    ticks = iter([before])
    path = tmp_path / "quota.json"
    store = QuotaStore(path=path, clock=lambda: next(ticks, after), flush_every=1)
    assert store.record("alpha", "m") == 1
    assert json.loads(path.read_text(encoding="utf-8")) == {"2026-06-01": {"alpha::m": 1}}
    assert store.snapshot() == {}


@pytest.mark.parametrize("inline", [False, True])
def test_record_reports_merged_total_after_batched_write(tmp_path, monkeypatch, inline):
    batch = QuotaStore(
        path=tmp_path / "q.json",
        clock=lambda: datetime(2026, 6, 2, 12, 0, tzinfo=UTC),
        flush_every=2,
        flush_interval=60,
    )
    other = _store(tmp_path, 2)
    if inline:
        def no_workers(self):
            raise RuntimeError("timer unavailable")

        monkeypatch.setattr(threading.Timer, "start", no_workers)
    else:
        assert batch.record("demo", "m") == 1

    other.record("demo", "m", 3)
    result = batch.record("demo", "m", 2)
    assert result == other.used("demo", "m") == (5 if inline else 6)


def test_utf8_signature_preserves_daily_counts_on_read_and_update(tmp_path):
    path = tmp_path / "quota.json"
    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    path.write_text('{"2026-06-02": {"alpha::blue": 17}}', encoding="utf-8-sig")
    store = QuotaStore(path=path, clock=lambda: now, flush_every=1)
    before = store.snapshot()
    store.record("alpha", "blue")
    assert (before, store.snapshot()) == ({"alpha::blue": 17}, {"alpha::blue": 18})
    assert not path.with_suffix(".json.corrupt").exists()
