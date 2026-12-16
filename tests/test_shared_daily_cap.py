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


def test_provider_usage_counts_unmetered_models(quota):
    """Calls to a model without an rpd hint still count toward the provider total."""
    assert provider_headroom_rows([OTHER], {"other::o1": 12})[0].used == 12
    pool = Pool([OTHER], quota=quota, env=ENV)
    quota.record("other", "o1", 12)
    entry = _status_payload(pool, [])["providers"][0]
    assert (entry["used_today"], entry["daily_limit"]) == (12, None)


INDEPENDENT = Provider(
    id="indep",
    label="Independent",
    adapter="openai",
    base_url="https://indep.test/v1",
    key_env="INDEP_KEY",
    models=(Model("a", rpd=60), Model("b", rpd=60), Model("free", rpd=0)),
)


def test_independent_caps_keep_their_own_remaining():
    """Spending one model's own cap (or unmetered calls) leaves the other model's allowance."""
    row = provider_headroom_rows([INDEPENDENT], {"indep::a": 60, "indep::free": 5})[0]
    assert (row.used, row.limit, row.remaining, row.status) == (65, 120, 60, "available")


def test_mcp_quota_reports_outstanding_allowance(quota):
    from freellmpool.mcp_server import handle_message

    pool = Pool([INDEPENDENT, SHARED], quota=quota, env={**ENV, "INDEP_KEY": "i"})
    quota.record("indep", "a", 60)
    quota.record("shared", "m1", 30)
    quota.record("shared", "m2", 15)
    resp = handle_message(
        pool,
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "free_llm_quota"}},
    )
    lines = resp["result"]["content"][0]["text"].splitlines()
    assert next(line for line in lines if line.startswith("indep")).split() == ["indep", "60", "~120", "60"]
    assert next(line for line in lines if line.startswith("shared")).split() == ["shared", "45", "~50", "5"]


def test_readiness_spent_shared_cap_is_not_ready():
    from freellmpool.readiness import readiness_snapshot

    snapshot = readiness_snapshot(
        [SHARED], env=ENV, quota={"shared::m1": 25, "shared::m2": 25}, cooldowns={}
    )
    provider = snapshot.providers[0]
    assert (provider.status, provider.ready_models) == ("quota_exhausted", 0)
    assert {m.name: m.remaining for m in provider.models} == {"m1": 0, "m2": 0, "m3": 0}
    payload = snapshot.provider_payload()["data"][0]
    assert (payload["used_today"], payload["daily_limit"], payload["remaining"]) == (50, 50, 0)


def test_capacity_counts_the_shared_cap_once():
    from freellmpool.capacity import build_capacity_report

    class FakeQuota:
        def snapshot(self):
            return {"shared::m1": 25, "shared::m2": 25}

    report = build_capacity_report(env=ENV, quota=FakeQuota(), catalog=[SHARED])
    row = report.providers[0]
    assert (row.status, row.quota_hint, row.used_today) == ("exhausted", 50, 50)


MIXED = Provider(
    id="mixed",
    label="Mixed",
    adapter="openai",
    base_url="https://mixed.test/v1",
    key_env="MIXED_KEY",
    models=(Model("a", rpd=1), Model("b", rpd=0)),
    rpd=10,
)


def test_uncapped_model_can_spend_the_rest_of_a_shared_allowance(quota):
    """Model a's own cap is spent, but b (no cap of its own) still has the shared 8 left;
    no model reports a negative remaining."""
    row = provider_headroom_rows([MIXED], {"mixed::a": 2})[0]
    assert (row.used, row.limit, row.remaining, row.status) == (2, 10, 8, "available")
    assert provider_headroom_rows([MIXED], {"mixed::a": 2, "mixed::b": 8})[0].status == "exhausted"

    pool = Pool([MIXED], quota=quota, env={"MIXED_KEY": "m"})
    quota.record("mixed", "a", 2)
    entry = _status_payload(pool, [])["providers"][0]
    assert {m["name"]: m["remaining"] for m in entry["models"]} == {"a": 0, "b": 8}


def test_an_uncapped_model_without_a_shared_cap_keeps_the_provider_unmetered():
    """Spent per-model caps do not make the provider exhausted while another
    enabled model has no declared limit at all."""
    from freellmpool.mode import provider_headroom_rows

    provider = Provider(
        id="mixed",
        label="Mixed",
        adapter="openai",
        base_url="https://mixed.test/v1",
        auth="none",
        models=(Model("capped", rpd=2), Model("open")),
    )
    [row] = provider_headroom_rows([provider], {"mixed::capped": 2})
    assert row.status == "unknown"
    assert row.remaining is None
    assert row.used == 2


def test_shared_counts_scan_history_once_per_provider_and_snapshot(quota, monkeypatch):
    from freellmpool.mode import shared_allowance

    class Counts(dict):
        scans = 0

        def items(self):
            self.scans += 1
            return super().items()

    # Usage on a retired model still counts. Another provider with a
    # similar name must not be charged against this account.
    history = Counts({"shared::retired": 48, "shared-extra::m1": 5})
    pool = Pool([SHARED, OTHER], quota=quota, env=ENV)
    monkeypatch.setattr(quota, "snapshot", lambda: history)
    ranked = pool.rank_targets([{"role": "user", "content": "hi"}])
    assert ranked[0].provider.id == "shared"
    assert history.scans == 1

    targets = [t for t in ranked if t.provider == SHARED]
    assert targets_with_declared_headroom(targets, history) == targets
    assert history.scans == 2
    take = shared_allowance(history)
    assert [take(t) for t in targets] == [True, True, False]
    assert history.scans == 3
    history["shared::m1"] = 2
    assert declared_quota_exhausted(targets, history)
    assert history.scans == 4
    assert pool.rank_targets([{"role": "user", "content": "hi"}])[0].provider == OTHER
    assert history.scans == 5


def test_reports_scan_history_once_per_snapshot(quota, monkeypatch):
    from freellmpool.capacity import build_capacity_report
    from freellmpool.readiness import readiness_snapshot

    class Counts(dict):
        scans = 0

        def items(self):
            self.scans += 1
            return super().items()

    history = Counts({"shared::m1": 1, "shared::retired": 47, "other::o1": 3, "else::x": 9})
    monkeypatch.setattr(quota, "snapshot", lambda: history)
    providers = [OTHER, SHARED]
    pool = Pool(providers, quota=quota, env=ENV)
    rows = provider_headroom_rows(providers, history)
    assert {row.provider_id: row.used for row in rows} == {"shared": 48, "other": 3}
    assert history.scans == 1
    report = build_capacity_report(env=ENV, catalog=providers, quota=quota)
    assert {p.provider_id: p.used_today for p in report.providers} == {"shared": 48, "other": 3}
    assert history.scans == 2
    ready = readiness_snapshot(providers, quota=history, env=ENV, cooldowns={})
    assert [row.used_today for row in ready.providers] == [3, 48]
    assert history.scans == 3
    history["shared::m2"] = 2
    assert [p["used_today"] for p in _status_payload(pool, [])["providers"]] == [3, 50]
    assert history.scans == 4


def test_headroom_counts_match_provider_prefixes_for_names_containing_colons():
    from dataclasses import replace

    from freellmpool.mode import provider_usage_lookup, provider_used

    providers = [replace(OTHER, id=pid) for pid in ("team", "team:", "team::a", "team:a")]
    history = {"team::m": 3, "team:::m": 2, "team::a::m": 5, "team:a::m": 7, "unknown": 9}
    usage = provider_usage_lookup(history)
    for row in provider_headroom_rows(providers, history):
        assert usage(row.provider_id) == row.used == provider_used(history, row.provider_id)


def test_many_shared_caps_do_not_rescan_every_history_row_per_account(quota, monkeypatch):
    from dataclasses import replace

    from freellmpool.mode import shared_allowance

    class History(dict):
        scans = 0

        def items(self):
            self.scans += 1
            return super().items()

    providers = [replace(SHARED, id=f"team-{n}") for n in range(24)]
    history = History({f"{p.id}::retired": 49 for p in providers})
    history["team-2::retired"] = 50
    monkeypatch.setattr(quota, "snapshot", lambda: history)
    pool = Pool(providers, quota=quota, env=ENV)
    ranked = pool.rank_targets([{"role": "user", "content": "hi"}])
    assert len(ranked) == 24 * len(SHARED.models)
    eligible = targets_with_declared_headroom(ranked, history)
    assert {t.provider.id for t in eligible} == {p.id for p in providers} - {"team-2"}
    take = shared_allowance(history)
    assert len([t for t in eligible if take(t)]) == 23
    # Each operation can directly count the first account and index once
    # if a second account needs the same snapshot.
    assert history.scans <= 6


def test_disabled_catalog_never_advertises_shared_room_or_triggers_low_quota():
    from dataclasses import replace

    from freellmpool.mode import recommended_mode
    from freellmpool.readiness import readiness_snapshot

    disabled = replace(SHARED, models=(Model("off", enabled=False),))
    usage = {"shared::retired": 12}
    [row] = provider_headroom_rows([disabled], usage)
    assert (row.used, row.limit) == (12, 50)
    assert (row.remaining, row.status) == (None, "disabled")
    [entry] = readiness_snapshot([disabled], env=ENV, quota=usage, cooldowns={}).providers
    assert entry.status == "no_enabled_models" and entry.remaining is None
    rows = provider_headroom_rows([disabled], {"shared::retired": 50})
    assert recommended_mode(rows) == "normal"


def test_empty_catalog_quota_reports_are_not_unmetered_or_available(quota):
    from dataclasses import replace

    from freellmpool.mcp_server import handle_message

    pool = Pool([replace(SHARED, models=()), replace(OTHER, models=())], env=ENV, quota=quota)
    for name in ("free_llm_quota", "free_llm_quota_wise"):
        response = handle_message(
            pool,
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name}},
        )
        rows = response["result"]["content"][0]["text"].splitlines()
        for provider in ("shared", "other"):
            [row] = [line for line in rows if line.strip().startswith(provider + " ")]
            assert "disabled" in row and "unmetered" not in row
