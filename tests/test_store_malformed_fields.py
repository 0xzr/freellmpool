"""Valid JSON with wrongly typed fields must degrade, not break normal operation."""

from __future__ import annotations

import json

import pytest

from freellmpool.conformance import (
    FEATURE_CHAT,
    FEATURE_TOOLS,
    STATUS_PASS,
    ConformanceStore,
    target_fingerprint,
)
from freellmpool.models import Model, Provider
from freellmpool.stats import StatsStore
from freellmpool.svg import summary_svg


def _provider() -> Provider:
    return Provider(
        id="alpha",
        label="alpha",
        adapter="openai",
        base_url="https://alpha.test/v1",
        auth="none",
        models=(Model("model-1"),),
    )


def _evidence(status: object) -> dict[str, object]:
    return {
        "status": status,
        "classification": "verified",
        "verified_at": "2026-12-01T00:00:00Z",
        "verification_count": 1,
    }


@pytest.mark.parametrize("status", [[], {}, ["pass"], {"pass": 1}, 1, None])
def test_evidence_with_unhashable_status_is_dropped_not_raised(tmp_path, status):
    path = tmp_path / "conformance.json"
    provider = _provider()
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "targets": {
                    "alpha/model-1": {
                        "fingerprint": target_fingerprint(provider, "model-1"),
                        "features": {
                            FEATURE_CHAT: _evidence(status),
                            FEATURE_TOOLS: _evidence(STATUS_PASS),
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    store = ConformanceStore(path)

    assert store.evidence(provider, "model-1") == {FEATURE_TOOLS: _evidence(STATUS_PASS)}
    store.record(provider, "model-1", FEATURE_CHAT, status=STATUS_PASS, classification="verified")
    assert store.passes(provider, "model-1", (FEATURE_CHAT, FEATURE_TOOLS))


@pytest.mark.parametrize("bad", [None, "x", [1], {"a": 1}, float("nan")])
@pytest.mark.parametrize("flush_every", [1, 10])
def test_malformed_stats_counter_reads_as_zero(tmp_path, bad, flush_every):
    path = tmp_path / "s.json"
    path.write_text(
        json.dumps(
            {
                "requests": bad,
                "prompt_tokens": 7,
                "first_seen": "2026-01-01T00:00:00Z",
                "version": 1,
            }
        ),
        encoding="utf-8",
    )
    store = StatsStore(path, flush_every=flush_every, flush_interval=3600)

    snap = store.snapshot()
    assert snap["requests"] == 0
    assert snap["prompt_tokens"] == 7

    store.add(requests=2, prompt_tokens=1)
    assert store.snapshot()["requests"] == 2
    store.flush()
    fresh = StatsStore(path).snapshot()
    assert fresh["requests"] == 2
    assert fresh["prompt_tokens"] == 8
    assert fresh["first_seen"] == "2026-01-01T00:00:00Z"


def test_numeric_string_stats_counter_is_kept(tmp_path):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"requests": "41"}), encoding="utf-8")
    store = StatsStore(path)
    store.add(requests=1)
    assert StatsStore(path).snapshot()["requests"] == 42


@pytest.mark.parametrize("bad", [5, ["2026"], {"a": 1}, ""])
def test_malformed_first_seen_does_not_break_the_summary_card(tmp_path, bad):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"requests": 3, "first_seen": bad}), encoding="utf-8")
    snap = StatsStore(path).snapshot()

    assert snap["first_seen"] is None
    assert "<svg" in summary_svg(snap)
