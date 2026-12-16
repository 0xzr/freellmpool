"""Embeddings and transcription share the same local wait and failover rules."""

from __future__ import annotations

import httpx
import pytest

from freellmpool.client import HTTPResult
from freellmpool.errors import AllProvidersExhausted
from freellmpool.route_health import RouteHealthStore
from freellmpool.router import Pool


def _request(pool, mode):
    if mode == "embed":
        return pool.embed("example", timeout=1.0)
    return pool.transcribe(b"sample", "sample.wav", timeout=1.0)


@pytest.mark.parametrize("mode", ["embed", "transcribe"])
def test_media_failover_spends_one_timeout_across_targets(mode, providers, env, quota):
    now = [100.0]
    timeouts = []

    def post(*args):
        timeout = args[-1]
        timeouts.append(timeout)
        now[0] += min(0.75, timeout)
        return HTTPResult(503, {}, "")

    pool = Pool(
        [], env=env, quota=quota, post=post, transcribe_post=post,
        embedders=providers[:2], transcribers=providers[:2], clock=lambda: now[0],
    )
    with pytest.raises(AllProvidersExhausted):
        _request(pool, mode)
    assert timeouts == [1.0, 0.25]


@pytest.mark.parametrize("mode", ["embed", "transcribe"])
@pytest.mark.parametrize("condition", ["local_wait", "local_saturation"])
def test_media_releases_inconclusive_probes(
    tmp_path, monkeypatch, providers, env, quota, mode, condition,
):
    now = [100.0]
    health = RouteHealthStore(
        path=tmp_path / "health.json", clock=lambda: now[0],
        failure_threshold=1, base_cooldown=1.0,
    )
    key = "beta/beta-1"
    health.record_failure(key, "availability")
    now[0] += 2.0
    acquire = health.acquire_many
    calls = []

    def slow_acquire(keys):
        lease = acquire(keys)
        if condition == "local_wait":
            now[0] += 1.5
        return lease

    def post(*args):
        calls.append(args[-1])
        raise httpx.PoolTimeout("local connection pool busy")

    monkeypatch.setattr(health, "acquire_many", slow_acquire)
    pool = Pool(
        [], env=env, quota=quota, post=post, transcribe_post=post,
        embedders=providers[1:2], transcribers=providers[1:2],
        clock=lambda: now[0], route_health=health,
    )
    with pytest.raises(AllProvidersExhausted):
        _request(pool, mode)
    assert calls == ([] if condition == "local_wait" else [1.0])
    row = health.state(key)
    assert (row.successes, row.failures) == (0, 1)
    assert health.reset_remaining(row) == 0
    assert pool.stats_snapshot()["requests"] == 0


@pytest.mark.parametrize("mode", ["embed", "transcribe"])
def test_zero_budget_never_dispatches(mode, providers, env, quota):
    calls = []

    def post(*args):
        calls.append(args[-1])
        return HTTPResult(503, {}, "")

    pool = Pool(
        [], env=env, quota=quota, post=post, transcribe_post=post,
        embedders=providers[:2], transcribers=providers[:2],
    )
    with pytest.raises(AllProvidersExhausted, match="timeout exhausted"):
        if mode == "embed":
            pool.embed("example", timeout=0.0)
        else:
            pool.transcribe(b"sample", "sample.wav", timeout=0.0)
    assert calls == []


@pytest.mark.parametrize("mode", ["embed", "transcribe"])
@pytest.mark.parametrize(
    ("pin", "selection", "expected"),
    [
        (None, None, "ordinary"),
        (None, ["demo"], "ordinary"),
        ("manual", None, "manual"),
        ("manual", ["demo"], "manual"),
    ],
)
def test_media_skips_pin_only_models_unless_named(mode, pin, selection, expected, quota):
    from freellmpool.models import Model, Provider

    provider = Provider(
        id="demo", label="Demo", adapter="openai", auth="none",
        base_url="https://demo.test/v1",
        models=(Model("manual", auto=False), Model("ordinary")),
    )
    sent = []

    def post(*args):
        sent.append(args[-2]["model"])
        return HTTPResult(200, {"text": "ok", "data": [{"embedding": [1.0]}]}, "")

    pool = Pool(
        [], env={}, quota=quota, post=post, transcribe_post=post,
        embedders=[provider], transcribers=[provider],
    )
    if mode == "embed":
        result = pool.embed("test", providers=selection, model=pin)
    else:
        result = pool.transcribe(b"test", "clip.wav", providers=selection, model=pin)
    assert result.model == expected
    assert sent == [expected]
    assert quota.snapshot() == {f"demo::{expected}": 1}


@pytest.mark.parametrize("mode", ["embed", "transcribe"])
@pytest.mark.parametrize(("status", "message"), [(429, "busy"), (402, "insufficient credits")])
def test_media_respects_provider_wait_without_persistence(
    providers, env, quota, mode, status, message,
):
    now = [100.0]
    sent = []

    def post(*args):
        model = args[-2]["model"]
        sent.append(model)
        if model.startswith("alpha") and now[0] == 100.0:
            return HTTPResult(status, {"error": {"message": message}}, "", {"Retry-After": "125"})
        return HTTPResult(200, {"text": "ok", "data": [{"embedding": [1.0]}]}, "")

    pool = Pool(
        [], env=env, quota=quota, post=post, transcribe_post=post,
        embedders=providers[:2], transcribers=providers[:2],
        clock=lambda: now[0], cooldown_seconds=5.0,
    )
    assert _request(pool, mode).provider_id == "beta"
    assert sent == ["alpha-small", "beta-1"]
    remaining = pool.cooldown_snapshot(now[0])["alpha"]
    assert remaining >= 125.0
    now[0] += 120.0
    assert _request(pool, mode).provider_id == "beta"
    assert sent[-1:] == ["beta-1"]
    now[0] += remaining
    assert _request(pool, mode).provider_id == "alpha"
    assert sent == ["alpha-small", "beta-1", "beta-1", "alpha-small"]
    assert quota.snapshot() == {"alpha::alpha-small": 1, "beta::beta-1": 2}
    assert pool.stats_snapshot()["requests"] == 3


@pytest.mark.parametrize("first", ["ask", "stream", "async"])
@pytest.mark.parametrize(("status", "message"), [(429, "busy"), (402, "insufficient credits")])
def test_chat_wait_also_protects_media_calls(providers, env, quota, first, status, message):
    import asyncio
    import json

    from freellmpool.aio import AsyncPool

    now = [100.0]
    sent = []
    headers = {"Retry-After": "1800"}
    error = {"error": {"message": message}}

    def post(*args):
        sent.append(args[-2]["model"])
        return HTTPResult(status, error, json.dumps(error), headers)

    async def apost(*args):
        return post(*args)

    def stream(*args):
        sent.append(args[-2]["model"])
        return status, headers, iter([json.dumps(error)])

    pool = Pool(
        providers[1:2], env=env, quota=quota, post=post, stream_post=stream,
        embedders=providers[1:2], clock=lambda: now[0], cooldown_seconds=5.0,
    )
    with pytest.raises(AllProvidersExhausted):
        if first == "stream":
            list(pool.stream_chat([{"role": "user", "content": "hi"}], timeout=1.0))
        elif first == "async":
            asyncio.run(AsyncPool(pool, apost=apost).aask("hi", timeout=1.0))
        else:
            pool.ask("hi", timeout=1.0)
    assert sent == ["beta-1"]
    assert pool.cooldown_snapshot(now[0])["beta"] >= 1800
    now[0] += 1200.0
    with pytest.raises(AllProvidersExhausted):
        pool.embed("example", timeout=1.0)
    assert sent == ["beta-1"]
    # A later chat request, including an explicit pin, is not authorized
    # to shorten the wait either.
    with pytest.raises(AllProvidersExhausted):
        pool.ask("hi", providers=["beta"], model="beta-1", timeout=1.0)
    assert sent == ["beta-1"]
    assert quota.snapshot() == {}


@pytest.mark.parametrize("mode", ["embed", "transcribe"])
@pytest.mark.parametrize("outcome", ["ok", "failure", "expired"])
def test_media_routing_events_count_dispatches_not_callback_time(providers, env, quota, mode, outcome):
    now = [0.0]
    events = []
    calls = []

    def hook(event):
        events.append(event)
        if event["event"] == "attempt":
            now[0] += 1.0 if outcome == "expired" else 0.25

    def post(*args):
        calls.append(args[-1])
        now[0] += 0.125
        if outcome == "failure":
            return HTTPResult(503, {"error": {"message": "provider response detail"}}, "")
        return HTTPResult(200, {"text": "ok", "data": [{"embedding": [1.0]}]}, "")

    pool = Pool(
        [], env=env, quota=quota, post=post, transcribe_post=post, on_event=hook,
        embedders=providers[1:2], transcribers=providers[1:2], clock=lambda: now[0],
    )
    if outcome == "ok":
        assert _request(pool, mode).provider_id == "beta"
    else:
        with pytest.raises(AllProvidersExhausted):
            _request(pool, mode)
    assert events[0] == {"event": "attempt", "operation": mode, "target": "beta/beta-1", "n": 1}
    assert all(event["operation"] == mode for event in events)
    assert calls == ([] if outcome == "expired" else [0.75])
    if outcome == "ok":
        assert events[1:] == [{
            "event": "success", "operation": mode, "target": "beta/beta-1",
            "latency_ms": 125.0, "attempts": 1,
        }]
    else:
        if outcome == "failure":
            assert events[1:-1] == [{
                "event": "error", "operation": mode, "target": "beta/beta-1", "reason": "HTTP 503",
            }]
        assert events[-1] == {"event": "exhausted", "operation": mode, "attempts": len(calls)}
