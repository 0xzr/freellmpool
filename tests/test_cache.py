"""Response cache + Pool integration."""

from __future__ import annotations

import asyncio
import sqlite3
import threading

import pytest
from helpers import make_post, make_stream_post

from freellmpool.cache import Cache
from freellmpool.router import Pool


def test_cache_get_put_and_ttl(tmp_path):
    t = [100.0]
    c = Cache(ttl=50.0, path=tmp_path / "c.db", clock=lambda: t[0])
    key = c.make_key([{"role": "user", "content": "hi"}], None, None, 1024, 0.0, None)
    assert c.get(key) is None
    c.put(key, {"text": "cached"})
    assert c.get(key)["text"] == "cached"
    t[0] = 200.0  # 100s later, ttl 50 → expired
    assert c.get(key) is None


def test_cache_uses_wal_and_prunes_to_max_entries(tmp_path):
    t = [100.0]
    c = Cache(ttl=999.0, path=tmp_path / "c.db", clock=lambda: t[0], max_entries=2)
    with sqlite3.connect(c.path) as con:
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    for key in ("k1", "k2", "k3"):
        c.put(key, {"text": key})
        t[0] += 1
    with sqlite3.connect(c.path) as con:
        rows = con.execute("SELECT key FROM cache ORDER BY created").fetchall()
    assert [row[0] for row in rows] == ["k2", "k3"]


def test_cache_concurrent_get_put_is_best_effort(tmp_path):
    c = Cache(ttl=999.0, path=tmp_path / "c.db", max_entries=100)

    def worker(n):
        for i in range(25):
            key = f"{n}-{i}"
            c.put(key, {"text": key})
            assert c.get(key) in (None, {"text": key})

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    with sqlite3.connect(c.path) as con:
        count = con.execute("SELECT COUNT(*) FROM cache").fetchone()[0]
    assert count <= 100


def test_cache_connection_errors_are_best_effort(tmp_path, monkeypatch):
    c = Cache(ttl=999.0, path=tmp_path / "c.db")

    def broken_conn():
        raise sqlite3.OperationalError("disk unavailable")

    monkeypatch.setattr(c, "_conn", broken_conn)
    assert c.get("missing") is None
    c.put("k", {"text": "ok"})  # must not raise


def test_make_key_includes_tool_choice():
    args = ([{"role": "user", "content": "hi"}], None, None, 1024, 0.0, [{"type": "function"}])
    k_auto = Cache.make_key(*args, "auto")
    k_req = Cache.make_key(*args, "required")
    assert k_auto != k_req  # different tool_choice → different cache entry


def test_make_key_includes_routing():
    # a per-request routing override must not collide with a different mode's cache:
    # a "quality" ask should never be served a cached "fast"-routed reply.
    args = ([{"role": "user", "content": "hi"}], None, None, 1024, 0.0, None, None)
    assert Cache.make_key(*args, routing="fast") != Cache.make_key(*args, routing="quality")
    # the same effective mode still shares a bucket
    assert Cache.make_key(*args, routing="fair") == Cache.make_key(*args, routing="fair")


def test_make_key_includes_task_hint():
    args = ([{"role": "user", "content": "read this"}], None, None, 1024, 0.0, None, None)
    assert Cache.make_key(*args, routing="quality", task="general") != Cache.make_key(
        *args,
        routing="quality",
        task="grounded-reading",
    )


def test_make_key_includes_response_format_and_protocol():
    args = ([{"role": "user", "content": "hi"}], None, None, 1024, 0.0, None, None)
    plain = Cache.make_key(*args, routing="fair")
    structured = Cache.make_key(
        *args,
        routing="fair",
        response_format={"type": "json_object"},
    )
    responses = Cache.make_key(*args, routing="fair", protocol="responses")
    messages = Cache.make_key(*args, routing="fair", protocol="anthropic_messages")

    assert len({plain, structured, responses, messages}) == 4


def test_pool_uses_cache(providers, env, quota, tmp_path):
    cache = Cache(ttl=999.0, path=tmp_path / "c.db")
    post = make_post({})  # returns "ok", counts calls
    pool = Pool(providers, quota=quota, env=env, post=post, cache=cache)

    r1 = pool.ask("hello")
    assert r1.text == "ok" and not r1.cached
    n_after_first = len(post.calls)

    r2 = pool.ask("hello")  # identical → served from cache, no new provider call
    assert r2.text == "ok" and r2.cached
    assert r2.provider_id == r1.provider_id  # cached reply preserves the original provider
    assert len(post.calls) == n_after_first  # no extra network call
    assert pool.stats["cache_hits"] == 1


def test_feature_cache_hit_is_rejected_after_conformance_regression(
    providers, env, quota, tmp_path
):
    from freellmpool.conformance import (
        FEATURE_TOOLS,
        STATUS_PASS,
        STATUS_UNSUPPORTED,
        ConformanceStore,
    )
    alpha, beta = providers[:2]
    alpha_model = next(model for model in alpha.models if model.enabled)
    beta_model = next(model for model in beta.models if model.enabled)
    store = ConformanceStore(tmp_path / "conformance.json")
    for provider, model in ((alpha, alpha_model), (beta, beta_model)):
        store.record(
            provider,
            model.name,
            FEATURE_TOOLS,
            status=STATUS_PASS,
            classification="verified",
        )
    cache = Cache(ttl=999.0, path=tmp_path / "c.db")
    post = make_post({})
    pool = Pool(
        [alpha, beta],
        quota=quota,
        env=env,
        post=post,
        cache=cache,
        conformance=store,
    )
    tools = [{"type": "function", "function": {"name": "answer", "parameters": {}}}]

    assert pool.chat([{"role": "user", "content": "answer"}], tools=tools).cached is False
    assert post.calls[0]["url"].startswith("https://alpha.test/")
    assert len(post.calls) == 1
    store.record(
        alpha,
        alpha_model.name,
        FEATURE_TOOLS,
        status=STATUS_UNSUPPORTED,
        classification="unsupported",
    )

    reply = pool.chat([{"role": "user", "content": "answer"}], tools=tools)
    assert reply.cached is False
    assert reply.provider_id == "beta"
    assert len(post.calls) == 2


def test_async_feature_cache_hit_is_rejected_after_conformance_regression(
    providers, env, quota, tmp_path
):
    from freellmpool.aio import AsyncPool
    from freellmpool.client import HTTPResult
    from freellmpool.conformance import (
        FEATURE_TOOLS,
        STATUS_PASS,
        STATUS_UNSUPPORTED,
        ConformanceStore,
    )
    from freellmpool.errors import NoProvidersConfigured

    provider = providers[0]
    model = next(model for model in provider.models if model.enabled)
    store = ConformanceStore(tmp_path / "conformance.json")
    store.record(
        provider,
        model.name,
        FEATURE_TOOLS,
        status=STATUS_PASS,
        classification="verified",
    )
    cache = Cache(ttl=999.0, path=tmp_path / "c.db")
    calls = []

    async def apost(url, headers, body, timeout):
        calls.append(url)
        return HTTPResult(
            200,
            {"choices": [{"message": {"role": "assistant", "content": "ok"}}]},
            "",
        )

    pool = AsyncPool(
        Pool(
            [provider],
            quota=quota,
            env=env,
            cache=cache,
            conformance=store,
        ),
        apost=apost,
    )
    tools = [{"type": "function", "function": {"name": "answer", "parameters": {}}}]

    first = asyncio.run(
        pool.achat([{"role": "user", "content": "answer"}], tools=tools)
    )
    assert first.cached is False
    store.record(
        provider,
        model.name,
        FEATURE_TOOLS,
        status=STATUS_UNSUPPORTED,
        classification="unsupported",
    )

    # The cached reply came from a target now recorded as unsupported, so it must not
    # be served; the request goes to an eligible (unverified) target instead.
    second = asyncio.run(pool.achat([{"role": "user", "content": "answer"}], tools=tools))
    assert second.cached is False
    assert second.model != model.name
    assert len(calls) == 2

    for other in provider.models:
        store.record(
            provider, other.name, FEATURE_TOOLS, status=STATUS_UNSUPPORTED, classification="unsupported"
        )
    with pytest.raises(NoProvidersConfigured):
        asyncio.run(pool.achat([{"role": "user", "content": "answer"}], tools=tools))
    assert len(calls) == 2


def test_cache_preserves_tool_calls(providers, env, quota, tmp_path):
    tc = [{"id": "c", "type": "function", "function": {"name": "f", "arguments": "{}"}}]
    post = make_post(
        {
            "alpha.test": (
                200,
                {
                    "choices": [
                        {"message": {"role": "assistant", "content": None, "tool_calls": tc}}
                    ]
                },
            )
        }
    )
    cache = Cache(ttl=999.0, path=tmp_path / "c.db")
    pool = Pool(providers, quota=quota, env=env, post=post, cache=cache)
    tools = [{"type": "function", "function": {"name": "f"}}]
    pool.ask("hi", providers=["alpha"], tools=tools)
    n = len(post.calls)
    r2 = pool.ask("hi", providers=["alpha"], tools=tools)  # identical → cached
    assert r2.cached
    assert r2.message["tool_calls"] == tc  # tool_calls survive the round-trip through cache
    assert len(post.calls) == n  # no new provider call


def test_streaming_bypasses_cache(providers, env, quota, tmp_path):
    cache = Cache(ttl=999.0, path=tmp_path / "c.db")
    sp = make_stream_post({})
    pool = Pool(providers, quota=quota, env=env, post=make_post({}), stream_post=sp, cache=cache)
    list(pool.stream_chat([{"role": "user", "content": "hi"}], providers=["alpha"]))
    list(pool.stream_chat([{"role": "user", "content": "hi"}], providers=["alpha"]))
    assert len(sp.calls) == 2  # streaming is not cached — both hit the provider
    assert pool.stats["cache_hits"] == 0


def test_cache_distinguishes_prompts(providers, env, quota, tmp_path):
    cache = Cache(ttl=999.0, path=tmp_path / "c.db")
    post = make_post({})
    pool = Pool(providers, quota=quota, env=env, post=post, cache=cache)
    pool.ask("first")
    pool.ask("second")  # different prompt → not a cache hit
    assert pool.stats["cache_hits"] == 0


def test_cache_disabled_by_default(providers, env, quota):
    post = make_post({})
    pool = Pool(providers, quota=quota, env=env, post=post)  # no cache
    pool.ask("hello")
    pool.ask("hello")
    assert len(post.calls) == 2  # both hit the provider


def test_cache_key_changes_with_entry_version(monkeypatch):
    import freellmpool.cache as cache_module

    args = ([{"role": "user", "content": "hi"}], None, None, 16, 0.0, None)
    current = Cache.make_key(*args)
    monkeypatch.setattr(cache_module, "_ENTRY_VERSION", 1)
    assert Cache.make_key(*args) != current


def test_cached_answer_from_a_removed_target_is_not_served(providers, env, quota, tmp_path):
    cache = Cache(ttl=999.0, path=tmp_path / "c.db")
    first = Pool(providers[:1], quota=quota, env=env, post=make_post({}), cache=cache)
    assert first.ask("hello").provider_id == "alpha"

    post = make_post({})
    second = Pool(providers[1:2], quota=quota, env=env, post=post, cache=cache)
    reply = second.ask("hello")

    assert reply.provider_id == "beta" and not reply.cached
    assert len(post.calls) == 1


@pytest.mark.parametrize(
    "entry",
    [
        {"text": None, "provider_id": "alpha", "model": "alpha-small"},
        {"text": "ok", "provider_id": "alpha", "model": "alpha-small", "message": "x"},
        {"text": "ok", "provider_id": 3, "model": "alpha-small"},
    ],
)
def test_malformed_cache_entries_are_misses(providers, env, quota, tmp_path, entry):
    cache = Cache(ttl=999.0, path=tmp_path / "c.db")
    pool = Pool(providers[:1], quota=quota, env=env, post=make_post({}), cache=cache)
    pool.ask("hello")
    [key] = _keys(cache)
    cache.put(key, entry)
    assert not pool.ask("hello").cached


def test_cached_string_usage_counters_are_normalized(providers, env, quota, tmp_path):
    cache = Cache(ttl=999.0, path=tmp_path / "c.db")
    pool = Pool(providers[:1], quota=quota, env=env, post=make_post({}), cache=cache)
    pool.ask("hello")
    key = next(iter(_keys(cache)))
    stored = cache.get(key)
    cache.put(key, {**stored, "prompt_tokens": "7", "completion_tokens": "x"})
    reply = pool.ask("hello")
    assert reply.cached and reply.prompt_tokens == 7 and reply.completion_tokens is None


def _keys(cache):
    with sqlite3.connect(cache.path) as conn:
        return [row[0] for row in conn.execute("SELECT key FROM cache")]


def test_cache_entry_is_not_replayed_after_the_endpoint_changes(providers, env, quota, tmp_path):
    """Same provider id and model, different base URL: the old answer came from
    another endpoint and must not be served."""
    import dataclasses

    cache = Cache(ttl=999.0, path=tmp_path / "c.db")
    first = Pool(providers[:1], quota=quota, env=env, post=make_post({}), cache=cache)
    first.ask("hello")
    assert first.ask("hello").cached

    moved = dataclasses.replace(providers[0], base_url="https://alpha-new.test/v1")
    second = Pool([moved], quota=quota, env=env, post=make_post({}), cache=cache)
    assert not second.ask("hello").cached


def test_cache_entry_without_an_endpoint_fingerprint_is_ignored(providers, env, quota, tmp_path):
    cache = Cache(ttl=999.0, path=tmp_path / "c.db")
    pool = Pool(providers[:1], quota=quota, env=env, post=make_post({}), cache=cache)
    pool.ask("hello")
    [key] = _keys(cache)
    stored = cache.get(key)
    stored.pop("target")
    cache.put(key, stored)
    assert not pool.ask("hello").cached


def test_cloudflare_accounts_sharing_a_cache_do_not_share_answers(quota, tmp_path):
    """Same catalog entry, different CLOUDFLARE_ACCOUNT_ID: each account is its
    own endpoint, so one account's answer is never replayed for another."""
    from freellmpool.models import Model, Provider

    cf = Provider(
        id="cloudflare",
        label="Cloudflare",
        adapter="cloudflare",
        base_url="https://api.cloudflare.test/client/v4/accounts/{account_id}/ai/v1",
        key_env="CLOUDFLARE_API_TOKEN",
        models=(Model("@cf/meta/llama"),),
    )
    cache = Cache(ttl=999.0, path=tmp_path / "c.db")
    env_a = {"CLOUDFLARE_API_TOKEN": "t", "CLOUDFLARE_ACCOUNT_ID": "acct-a"}
    env_b = {"CLOUDFLARE_API_TOKEN": "t", "CLOUDFLARE_ACCOUNT_ID": "acct-b"}
    first = Pool([cf], quota=quota, env=env_a, post=make_post({}), cache=cache)
    first.ask("hello")
    assert first.ask("hello").cached
    post_b = make_post({})
    second = Pool([cf], quota=quota, env=env_b, post=post_b, cache=cache)
    assert not second.ask("hello").cached
    assert "acct-b" in post_b.calls[0]["url"]


def test_registered_adapter_answers_are_not_cached(quota, tmp_path):
    """A plugin adapter's implementation can change without the catalog entry
    changing, so its answers bypass the response cache."""
    from freellmpool import plugins
    from freellmpool.models import Model, Provider, Reply

    calls = []

    def adapter(provider, model, messages, **kw):
        calls.append(model)
        return Reply(text=f"plugin-{len(calls)}", provider_id=provider.id, model=model, raw={})

    plugins._reset_for_tests()
    try:
        plugins.register_adapter("openai", adapter)
        prov = Provider(
            id="p",
            label="P",
            adapter="openai",
            base_url="https://p.test/v1",
            auth="none",
            models=(Model("p-1"),),
        )
        cache = Cache(ttl=999.0, path=tmp_path / "c.db")
        pool = Pool([prov], quota=quota, env={}, post=make_post({}), cache=cache)
        assert pool.ask("hello").text == "plugin-1"
        second = pool.ask("hello")
        assert second.text == "plugin-2" and not second.cached
        assert _keys(cache) == []
    finally:
        plugins._reset_for_tests()


def test_default_pool_reads_conformance_evidence_for_its_own_cloudflare_account(tmp_path):
    """Evidence recorded for one Cloudflare account is what that account's pool
    sees, and another account's pool does not inherit it."""
    from freellmpool.conformance import (
        FEATURE_TOOLS,
        STATUS_UNSUPPORTED,
        ConformanceStore,
    )

    path = tmp_path / "conformance.json"
    base = {
        "CLOUDFLARE_API_TOKEN": "t",
        "FREELLMPOOL_CONFORMANCE_FILE": str(path),
        "FREELLMPOOL_CONFIG_FILE": str(tmp_path / "none.toml"),
    }
    env_a = {**base, "CLOUDFLARE_ACCOUNT_ID": "acct-a"}
    env_b = {**base, "CLOUDFLARE_ACCOUNT_ID": "acct-b"}
    pool_a = Pool.from_default_config(env=env_a, quota=None)
    [cf] = [p for p in pool_a.providers if p.id == "cloudflare"]
    model = next(m.name for m in cf.models if m.enabled)
    ConformanceStore(path, env=env_a).record(
        cf, model, FEATURE_TOOLS, status=STATUS_UNSUPPORTED, classification="unsupported"
    )

    assert pool_a.conformance.evidence(cf, model)
    pool_b = Pool.from_default_config(env=env_b, quota=None)
    assert pool_b.conformance.evidence(cf, model) == {}
