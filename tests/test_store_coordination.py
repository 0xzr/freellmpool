"""Writer coordination and transient local storage failures."""

from __future__ import annotations

import pytest
from helpers import make_post

from freellmpool import Pool
from freellmpool.quota import QuotaStore
from freellmpool.route_health import RouteHealthStore
from freellmpool.stats import StatsStore


@pytest.mark.parametrize("unavailable", ["quota", "stats"])
@pytest.mark.parametrize("flush_every", [1, 2])
def test_successful_reply_survives_unavailable_counter_directory(
    providers, env, tmp_path, unavailable, flush_every
):
    blocked = tmp_path / "temporarily-unavailable"
    blocked.write_text("occupied", encoding="utf-8")
    q_path = (blocked if unavailable == "quota" else tmp_path) / "quota.json"
    s_path = (blocked if unavailable == "stats" else tmp_path) / "stats.json"
    quota = QuotaStore(path=q_path, flush_every=flush_every, flush_interval=60)
    stats = StatsStore(path=s_path, flush_every=flush_every, flush_interval=60)
    pool = Pool(providers[:1], quota=quota, env=env, post=make_post({}), stats_store=stats)

    for _ in range(2):
        assert pool.ask("hello", model="alpha-small").text == "ok"
    pool.flush()
    assert quota.snapshot()["alpha::alpha-small"] == 2
    assert stats.snapshot()["requests"] == 2

    blocked.rename(tmp_path / "original-file")
    pool.flush()
    pool.flush()
    assert QuotaStore(path=q_path).used("alpha", "alpha-small") == 2
    assert StatsStore(s_path).snapshot()["requests"] == 2


def test_windows_counter_and_record_writers_lock_the_same_byte(tmp_path, monkeypatch):
    import os

    from freellmpool import _locking
    from freellmpool.artifacts import RunRecordStore
    from freellmpool.jobs import JobSpec, JobStore

    calls = []

    class WinLocks:
        LK_LOCK, LK_UNLCK = 1, 2

        @staticmethod
        def locking(fd, flag, count):
            calls.append((flag, os.lseek(fd, 0, os.SEEK_CUR), count))

    monkeypatch.setattr(_locking, "fcntl", None)
    monkeypatch.setattr(_locking, "msvcrt", WinLocks)
    for _ in range(2):
        StatsStore(tmp_path / "stats.json", flush_every=1).add(requests=1)
        QuotaStore(tmp_path / "quota.json", flush_every=1).record("alpha", "m")
        RunRecordStore(tmp_path / "runs.jsonl").append_new(kind="ask", title="local")
        JobStore(tmp_path / "jobs.jsonl").add(JobSpec(kind="ask", payload={"prompt": "local"}))
    assert calls == [(WinLocks.LK_LOCK, 0, 1), (WinLocks.LK_UNLCK, 0, 1)] * 8
    assert sorted(path.stat().st_size for path in tmp_path.glob("*.lock")) == [1, 1, 1, 1]


@pytest.mark.parametrize("kind", ["runs", "jobs"])
def test_journal_does_not_append_unlocked_while_writer_lock_is_unavailable(tmp_path, kind):
    from freellmpool.artifacts import RunRecordStore
    from freellmpool.jobs import JobSpec, JobStore

    path = tmp_path / f"{kind}.jsonl"
    lock = path.with_suffix(".jsonl.lock")
    lock.mkdir()

    def append():
        if kind == "jobs":
            JobStore(path).add(JobSpec(kind="ask", payload={"prompt": "local"}))
        else:
            RunRecordStore(path).append_new(kind="ask", title="local")

    with pytest.raises(OSError):
        append()
    assert not path.exists()
    lock.rmdir()
    append()
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1


def test_pool_keeps_reply_and_counters_when_flush_worker_unavailable(
    tmp_path, monkeypatch, providers, env,
):
    import threading

    def unavailable(_timer):
        raise RuntimeError("worker unavailable")

    quota_path = tmp_path / "quota.json"
    stats_path = tmp_path / "stats.json"
    health_path = tmp_path / "health.json"
    pool = Pool(
        providers[:1], env=env, post=make_post({}),
        quota=QuotaStore(quota_path, flush_every=32),
        stats_store=StatsStore(stats_path, flush_every=32),
        route_health=RouteHealthStore(path=health_path, success_flush_every=32),
    )
    monkeypatch.setattr(threading.Timer, "start", unavailable)
    reply = pool.ask("hi")
    assert reply.text == "ok"
    assert QuotaStore(quota_path).used("alpha", reply.model) == 1
    assert StatsStore(stats_path).snapshot()["requests"] == 1
    record = RouteHealthStore(path=health_path).state(f"alpha/{reply.model}")
    assert record is not None and record.successes == 1


def test_pool_and_independent_stores_use_a_representable_timer_delay(tmp_path):
    import threading

    for value, expected in [
        ("nan", 1.0),
        ("inf", 1.0),
        (str(2 * threading.TIMEOUT_MAX), 1.0),
        ("0.025", 0.025),
    ]:
        env = {
            "FREELLMPOOL_QUOTA_PATH": str(tmp_path / "q.json"),
            "FREELLMPOOL_STATS_PATH": str(tmp_path / "s.json"),
            "FREELLMPOOL_HEALTH_FILE": str(tmp_path / "h.json"),
            "FREELLMPOOL_QUOTA_FLUSH_INTERVAL": value,
            "FREELLMPOOL_STATS_FLUSH_INTERVAL": value,
            "FREELLMPOOL_ROUTE_HEALTH_FLUSH_INTERVAL": value,
        }
        pool = Pool.from_default_config(env=env)
        assert pool.quota.flush_interval == expected
        assert pool._stats_store.flush_interval == expected
        assert pool.route_health.success_flush_interval == expected
        delay = float(value)
        assert QuotaStore(tmp_path / "q.json", flush_interval=delay).flush_interval == expected
        assert StatsStore(tmp_path / "s.json", flush_interval=delay).flush_interval == expected
        health = RouteHealthStore(path=tmp_path / "h.json", success_flush_interval=delay)
        assert health.success_flush_interval == expected


@pytest.mark.parametrize("flush_every", [1, 10])
def test_replaced_batch_not_retried_if_temp_directory_goes_offline(
    tmp_path, monkeypatch, providers, env, flush_every
):
    """A successful replace consumes the temp file and commits the batch."""
    import os
    from pathlib import Path

    quota_path = tmp_path / "quota.json"
    stats_path = tmp_path / "stats.json"
    health_path = tmp_path / "health.json"
    pool = Pool(
        providers[:1], env=env, post=make_post({}),
        quota=QuotaStore(quota_path, flush_every=flush_every, flush_interval=60),
        stats_store=StatsStore(stats_path, flush_every=flush_every, flush_interval=60),
        route_health=RouteHealthStore(
            path=health_path, success_flush_every=flush_every, success_flush_interval=60,
        ),
    )
    original_unlink = os.unlink

    def interrupted_cleanup(path, *args, **kwargs):
        if Path(path).parent == tmp_path and not Path(path).exists():
            raise OSError("temporary directory unavailable after rename")
        return original_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", interrupted_cleanup)
        reply = pool.ask("hi")
        if flush_every > 1:
            pool.flush()
    pool.flush()
    health = RouteHealthStore(path=health_path).state(f"alpha/{reply.model}")
    assert health is not None
    assert (
        QuotaStore(quota_path).used("alpha", reply.model),
        StatsStore(stats_path).snapshot()["requests"],
        health.successes,
    ) == (1, 1, 1)


@pytest.mark.parametrize("flush_every", [1, 10])
def test_completed_quota_batch_not_retried_when_lock_close_fails(
    tmp_path, monkeypatch, flush_every,
):
    from contextlib import contextmanager

    path = tmp_path / "quota.json"
    store = QuotaStore(path, flush_every=flush_every, flush_interval=60)
    original_lock = store._file_lock

    @contextmanager
    def close_error():
        with original_lock():
            yield
        raise OSError("failed to close the lock handle")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_file_lock", close_error)
        store.record("alpha", "m", 2)
        if flush_every > 1:
            store.flush()
    store.flush()
    assert store.used("alpha", "m") == QuotaStore(path).used("alpha", "m") == 2
