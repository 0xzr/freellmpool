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
