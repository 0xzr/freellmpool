"""Stale-sample cleanup must not discard a circuit whose cooldown is still running."""

from __future__ import annotations

import json

import pytest

from freellmpool.route_health import RouteHealthStore

_DAY = 24 * 60 * 60.0


def test_long_retry_after_cooldown_survives_the_retention_window(tmp_path):
    path = tmp_path / "health.json"
    now = [1_000_000.0]
    store = RouteHealthStore(path=path, clock=lambda: now[0])
    store.record_failure("p/m", "rate_limit", retry_after=16 * _DAY, open_immediately=True)

    now[0] += 8 * _DAY  # past the 7-day retention, still inside the cooldown

    assert store.route_cooldowns()["p/m"] == pytest.approx(8 * _DAY)
    assert store.acquire_many(("p/m",)) is None
    other_process = RouteHealthStore(path=path, clock=lambda: now[0])
    assert other_process.allow("p/m") is False
    # A write by an unrelated route must not prune the live circuit either.
    other_process.record_success("q/m", 5.0)
    assert "p/m" in json.loads(path.read_text(encoding="utf-8"))["routes"]

    now[0] += 8 * _DAY + 1  # cooldown over and the sample is stale: drop it
    assert "p/m" not in store.snapshot()
    assert store.allow("p/m") is True


def test_active_half_open_probe_and_closed_rows_follow_their_own_deadline(tmp_path):
    path = tmp_path / "health.json"
    now = 50 * _DAY
    old = now - 8 * _DAY
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "routes": {
                    "probe/m": {
                        "state": "half_open",
                        "half_open_until": now + 10.0,
                        "updated_at": old,
                    },
                    "expired/m": {"state": "open", "open_until": now - 1.0, "updated_at": old},
                    "closed/m": {"state": "closed", "open_until": now + 99.0, "updated_at": old},
                },
            }
        ),
        encoding="utf-8",
    )
    store = RouteHealthStore(path=path, clock=lambda: now)

    assert set(store.snapshot()) == {"probe/m"}


@pytest.mark.parametrize("batch", [1, 8])
def test_bounded_history_preserves_active_service_outages_before_ordinary_samples(tmp_path, batch):
    path = tmp_path / "health.json"
    now = [1000.0]
    store = RouteHealthStore(
        path=path, clock=lambda: now[0], max_entries=3,
        success_flush_every=batch, success_flush_interval=60,
    )
    store.record_failure("offline/model", "availability", retry_after=90, open_immediately=True)
    store.record_failure("offline/*", "availability", retry_after=90, open_immediately=True)
    try:
        for name in ("a", "b", "c"):
            now[0] += 1
            store.record_success(f"healthy/{name}", 5.0)
        rows = store.snapshot()
        assert set(rows) == {"offline/model", "offline/*", "healthy/c"}
        assert store.reset_remaining(rows["offline/model"]) == 87
    finally:
        store.flush()
    reader = RouteHealthStore(path=path, clock=lambda: now[0], max_entries=3)
    assert reader.snapshot() == rows

    # Once the outage window ends, those rows age out as ordinary history.
    now[0] += 91
    reader.record_success_many(("healthy/d", "healthy/e"), 3.0)
    assert set(reader.snapshot()) == {"healthy/c", "healthy/d", "healthy/e"}


def test_bounded_history_keeps_an_active_recovery_probe_and_remains_bounded(tmp_path):
    now = 1000.0
    path = tmp_path / "health.json"
    rows = {
        "recovering/model": {"state": "half_open", "half_open_until": now + 5, "updated_at": now - 9},
        "old/a": {"state": "closed", "updated_at": now - 2},
        "new/b": {"state": "closed", "updated_at": now - 1},
    }
    path.write_text(json.dumps({"version": 1, "routes": rows}), encoding="utf-8")
    reader = RouteHealthStore(path=path, clock=lambda: now, max_entries=2)
    assert set(reader.snapshot()) == {"recovering/model", "new/b"}
    reader.record_success("new/c", 9)
    assert set(json.loads(path.read_text(encoding="utf-8"))["routes"]) == {"recovering/model", "new/c"}


def test_even_active_observations_are_hard_bounded(tmp_path):
    now = 1000.0
    path = tmp_path / "health.json"
    store = RouteHealthStore(path=path, clock=lambda: now, max_entries=2)
    for name in ("a", "b", "c"):
        now += 1
        store.record_failure(name, "availability", open_immediately=True, retry_after=120)
    assert set(store.snapshot()) == {"b", "c"}
    assert set(json.loads(path.read_text(encoding="utf-8"))["routes"]) == {"b", "c"}
