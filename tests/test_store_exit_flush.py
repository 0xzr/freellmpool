"""Batched stores flush at exit through one hook and are not pinned for the process life."""

from __future__ import annotations

import gc
import json
import subprocess
import sys
import weakref
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from freellmpool import quota, route_health, stats
from freellmpool.quota import QuotaStore
from freellmpool.route_health import RouteHealthStore
from freellmpool.stats import StatsStore


def _clock() -> datetime:
    return datetime(2026, 6, 2, 12, 0, tzinfo=UTC)


def _quota(path: Path) -> QuotaStore:
    return QuotaStore(path=path, clock=_clock, flush_every=100, flush_interval=3600)


def _stats(path: Path) -> StatsStore:
    return StatsStore(path, flush_every=100, flush_interval=3600)


def _health(path: Path) -> RouteHealthStore:
    return RouteHealthStore(path=path, success_flush_every=100, success_flush_interval=3600)


# (factory, record one batched update, pending flush timer, module, persisted check)
_STORES: dict[str, tuple[Any, Any, Any, Any, Any]] = {
    "quota": (
        _quota,
        lambda store: store.record("groq", "m", 2),
        lambda store: store._flush_timer,
        quota,
        lambda path: json.loads(path.read_text())["2026-06-02"]["groq::m"] == 2,
    ),
    "stats": (
        _stats,
        lambda store: store.add(requests=2),
        lambda store: store._flush_timer,
        stats,
        lambda path: json.loads(path.read_text())["requests"] == 2,
    ),
    "route_health": (
        _health,
        lambda store: store.record_success("p/m", 5.0),
        lambda store: store._success_flush_timer,
        route_health,
        lambda path: "p/m" in json.loads(path.read_text())["routes"],
    ),
}


@pytest.mark.parametrize("kind", sorted(_STORES))
def test_idle_batched_store_is_collectable(tmp_path, kind):
    factory, *_ = _STORES[kind]
    store = factory(tmp_path / "state.json")
    reference = weakref.ref(store)

    del store
    gc.collect()

    assert reference() is None


@pytest.mark.parametrize("kind", sorted(_STORES))
def test_exit_hook_flushes_a_dropped_store_with_a_pending_batch(tmp_path, kind):
    factory, record, timer_of, module, persisted = _STORES[kind]
    path = tmp_path / "state.json"
    store = factory(path)
    record(store)
    timer = timer_of(store)
    assert timer is not None and not path.exists()
    reference = weakref.ref(store)

    del store
    gc.collect()
    assert reference() is not None  # the pending batch keeps it alive

    module._flush_live_stores_at_exit()

    assert persisted(path)
    timer.join(5)
    del timer  # the cancelled Timer object still references store.flush
    gc.collect()
    assert reference() is None


def test_interpreter_exit_flushes_pending_batches(tmp_path):
    src = Path(quota.__file__).resolve().parents[1]
    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(src)!r})\n"
        "from pathlib import Path\n"
        "from freellmpool.quota import QuotaStore\n"
        "from freellmpool.route_health import RouteHealthStore\n"
        "from freellmpool.stats import StatsStore\n"
        f"root = Path({str(tmp_path)!r})\n"
        "QuotaStore(path=root / 'q.json', flush_every=100, flush_interval=3600)"
        ".record('groq', 'm', 2)\n"
        "StatsStore(root / 's.json', flush_every=100, flush_interval=3600).add(requests=2)\n"
        "RouteHealthStore(path=root / 'h.json', success_flush_every=100,"
        " success_flush_interval=3600).record_success('p/m', 5.0)\n"
    )
    subprocess.run([sys.executable, "-I", "-c", script], check=True, timeout=60)

    assert sum(json.loads((tmp_path / "q.json").read_text()).popitem()[1].values()) == 2
    assert json.loads((tmp_path / "s.json").read_text())["requests"] == 2
    assert "p/m" in json.loads((tmp_path / "h.json").read_text())["routes"]
