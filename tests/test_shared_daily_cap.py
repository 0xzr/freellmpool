"""A provider-wide daily cap (OpenRouter's one 50/day allowance) is counted once,
not once per model."""

from __future__ import annotations

from freellmpool.config import load_catalog
from freellmpool.errors import ProviderHTTPError
from freellmpool.mode import (
    declared_quota_exhausted,
    provider_headroom_rows,
    targets_with_declared_headroom,
)
from freellmpool.models import Model, Provider
from freellmpool.proxy import _status_payload
from freellmpool.router import Pool, _is_account_quota_exhaustion

SHARED = Provider(
    id="shared",
    label="Shared",
    adapter="openai",
    base_url="https://shared.test/v1",
    key_env="SHARED_KEY",
    models=(Model("m1", rpd=50), Model("m2", rpd=50), Model("m3", rpd=50)),
    rpd=50,
)
OTHER = Provider(
    id="other",
    label="Other",
    adapter="openai",
    base_url="https://other.test/v1",
    key_env="OTHER_KEY",
    models=(Model("o1", rpd=0),),
)
ENV = {"SHARED_KEY": "s", "OTHER_KEY": "o"}


def test_packaged_openrouter_declares_its_shared_cap():
    openrouter = next(p for p in load_catalog() if p.id == "openrouter")
    assert openrouter.rpd == 50


def test_headroom_counts_the_shared_cap_once():
    row = provider_headroom_rows([SHARED], {"shared::m1": 25, "shared::m2": 25})[0]
    assert (row.limit, row.used, row.remaining, row.status) == (50, 50, 0, "exhausted")


def test_spent_shared_cap_leaves_no_headroom_on_any_model(quota):
    pool = Pool([SHARED], quota=quota, env=ENV)
    targets = pool.rank_targets([{"role": "user", "content": "hi"}])
    snapshot = {"shared::m1": 30, "shared::m2": 20}
    assert targets_with_declared_headroom(targets, snapshot) == []
    assert declared_quota_exhausted(targets, snapshot)
    assert len(targets_with_declared_headroom(targets, {"shared::m1": 49})) == 3


def test_routing_moves_a_capped_provider_behind_others(quota):
    pool = Pool([SHARED, OTHER], quota=quota, env=ENV)
    quota.record("other", "o1", 100)  # busier, but it has no cap
    quota.record("shared", "m1", 50)  # spends the shared cap; m2/m3 are unused
    ranked = [t.name for t in pool.rank_targets([{"role": "user", "content": "hi"}])]
    assert ranked[0] == "other/o1"


def test_status_reports_provider_totals(quota):
    pool = Pool([SHARED], quota=quota, env=ENV)
    quota.record("shared", "m1", 30)
    quota.record("shared", "m2", 15)
    entry = _status_payload(pool, [])["providers"][0]
    assert (entry["used_today"], entry["daily_limit"]) == (45, 50)
    assert {m["name"]: m["remaining"] for m in entry["models"]} == {"m1": 5, "m2": 5, "m3": 5}


def test_openrouter_daily_allowance_is_account_wide():
    exc = ProviderHTTPError(
        429,
        "Rate limit exceeded: free-models-per-day. Add 10 credits to unlock 1000 free model requests per day",
        retryable=True,
    )
    assert _is_account_quota_exhaustion(exc, "openrouter")
