"""Response cache + Pool integration."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from contextlib import closing
from types import SimpleNamespace

import pytest
from helpers import gemini_body, make_post, make_stream_post, openai_body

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


@pytest.mark.parametrize("lock", ["transient", "persistent", "slow"])
def test_cache_cold_start_retries_only_fast_busy_wal_transitions(tmp_path, monkeypatch, lock):
    import freellmpool.cache as cache_module

    path = tmp_path / "shared.db"
    attempts = []
    waits = []
    clock = SimpleNamespace(
        time=lambda: 100,
        monotonic=lambda: 5 if lock == "slow" and attempts else 0,
        sleep=waits.append,
    )
    monkeypatch.setattr(cache_module, "time", clock)
    with closing(sqlite3.connect(path)) as other:
        other.execute("BEGIN EXCLUSIVE")

        class Observed(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                try:
                    return super().execute(sql, parameters)
                except sqlite3.OperationalError as exc:
                    attempts.append(exc.sqlite_errorcode)
                    if lock == "transient":
                        other.rollback()
                    raise

        def connect(cache):
            return sqlite3.connect(cache.path, timeout=0, factory=Observed)

        monkeypatch.setattr(Cache, "_conn", connect)
        if lock == "transient":
            cache = Cache(ttl=60, path=path)
            assert attempts == [sqlite3.SQLITE_BUSY]
            assert cache.put("x", {"text": "ok"})
            assert cache.get("x") == {"text": "ok"}
        else:
            with pytest.raises(sqlite3.OperationalError):
                Cache(ttl=60, path=path)
            expected = 1 if lock == "slow" else 3
            assert attempts == [sqlite3.SQLITE_BUSY] * expected
        assert len(waits) == len(attempts) - int(lock != "transient")
        assert sum(waits) < 0.05


def test_cache_cold_start_does_not_retry_an_unavailable_database(tmp_path, monkeypatch):
    calls = []

    def unavailable(cache):
        calls.append(cache.path)
        raise sqlite3.OperationalError("database unavailable")

    monkeypatch.setattr(Cache, "_conn", unavailable)
    path = tmp_path / "unavailable.db"
    with pytest.raises(sqlite3.OperationalError, match="database unavailable"):
        Cache(ttl=60, path=path)
    assert calls == [path]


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
    assert not c.put("k", {"text": "ok"})  # must not raise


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
    assert (r1.attempts, r2.attempts) == (1, 0)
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


@pytest.mark.parametrize("gemini", [False, True])
def test_legacy_layout_recovers_indentation_when_source_is_available(
    providers, env, quota, tmp_path, gemini,
):
    cache = Cache(ttl=600, path=tmp_path / "c.db")
    text = "    return 17\n"
    if gemini:
        post = make_post({"gee.test": (200, gemini_body(text))})
        provider = providers[2]
    else:
        post = make_post({"alpha.test": (200, openai_body("<think>draft</think>" + text))})
        provider = providers[0]
    pool = Pool([provider], env=env, quota=quota, cache=cache, post=post)
    pool.ask("complete")
    [key] = _keys(cache)
    legacy = cache.get(key)
    legacy.pop("exact_text", None)
    legacy["text"] = text.strip()
    cache.put(key, legacy)

    reply = pool.ask("complete")
    assert reply.text == text
    assert reply.cached == (not gemini)  # only OpenAI entries include the original message
    again = pool.ask("complete")
    assert again.cached and again.text == text
    assert len(post.calls) == (2 if gemini else 1)


def test_legacy_layout_does_not_reintroduce_non_json_spacing(providers, env, quota, tmp_path):
    cache = Cache(ttl=600, path=tmp_path / "c.db")
    text = '{"value": 17}'
    post = make_post({"alpha.test": (200, openai_body("\u3000" + text + "\u00a0"))})
    pool = Pool(providers[:1], env=env, quota=quota, cache=cache, post=post)
    messages = [{"role": "user", "content": "value?"}]
    shape = {"type": "json_object"}
    pool.chat(messages, response_format=shape)
    [key] = _keys(cache)
    legacy = cache.get(key)
    legacy.pop("exact_text", None)
    legacy["text"] = text
    cache.put(key, legacy)
    reply = pool.chat(messages, response_format=shape)
    assert reply.cached and reply.text == text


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


@pytest.mark.parametrize(
    ("value", "created"),
    [
        (None, 50.0),
        ("{}", None),
        ("{}", "unknown"),
        ("{}", float("inf")),
        ("[]", 50.0),
    ],
)
def test_cache_treats_incomplete_restored_rows_as_misses(tmp_path, value, created):
    cache = Cache(ttl=30, path=tmp_path / "cache.db", clock=lambda: 60.0)
    cache.put("stable", {"text": "unaffected"})
    with closing(sqlite3.connect(cache.path)) as con, con:
        con.execute("INSERT INTO cache VALUES (?, ?, ?)", ("partial", value, created))
    assert cache.get("partial") is None
    assert cache.get("stable") == {"text": "unaffected"}
    cache.put("partial", {"text": "refreshed"})
    assert cache.get("partial") == {"text": "refreshed"}


def test_cache_keeps_new_entries_after_restoring_an_unknown_timestamp(tmp_path):
    cache = Cache(ttl=30, path=tmp_path / "cache.db", clock=lambda: 60.0, max_entries=2)
    with closing(sqlite3.connect(cache.path)) as con, con:
        con.execute("INSERT INTO cache VALUES (?, ?, ?)", ("partial", "{}", "unknown"))
    cache.put("first", {"text": "one"})
    cache.put("second", {"text": "two"})
    assert cache.get("first") == {"text": "one"}
    assert cache.get("second") == {"text": "two"}
    cache.put("newest", {"text": "three"})
    assert cache.get("first") is None
    assert cache.get("second") == {"text": "two"}
    assert cache.get("newest") == {"text": "three"}


def test_cache_shrinking_capacity_keeps_newest_writes_even_with_tied_times(tmp_path):
    path = tmp_path / "cache.db"
    unlimited = Cache(ttl=100, path=path, clock=lambda: 20.0, max_entries=0)
    for i in range(30):
        unlimited.put(str(i), {"text": str(i)})
    capped = Cache(ttl=100, path=path, clock=lambda: 20.0, max_entries=3)
    capped.put("1", {"text": "updated"})
    assert capped.get("1") == {"text": "updated"}
    assert capped.get("27") is None
    assert capped.get("28") == {"text": "28"}
    assert capped.get("29") == {"text": "29"}
    with closing(sqlite3.connect(path)) as con:
        assert con.execute("SELECT COUNT(*) FROM cache").fetchone() == (3,)


def test_large_cache_capacity_cannot_interrupt_a_successful_answer(providers, env, quota, tmp_path):
    cache = Cache(ttl=30, path=tmp_path / "cache.db", max_entries=2**63)
    post = make_post({})
    pool = Pool(providers, env=env, quota=quota, post=post, cache=cache)
    assert not pool.ask("Hello").cached
    assert pool.ask("Hello").cached
    assert len(post.calls) == 1


def test_put_reports_only_committed_writes(tmp_path):
    cache = Cache(ttl=60.0, path=tmp_path / "cache.db")
    assert not cache.put(None, {"text": "skipped"})
    assert cache.put("key", {"text": "first"})
    assert not cache.put("key", {"text": object()})
    assert cache.get("key") == {"text": "first"}


def test_cache_does_not_replay_unconverted_function_preambles(providers, env, quota, tmp_path):
    cache = Cache(ttl=999.0, path=tmp_path / "c.db")
    post = make_post({})
    pool = Pool(providers, quota=quota, env=env, post=post, cache=cache)
    pool.ask("Which shade?")
    with sqlite3.connect(cache.path) as con:
        (key,) = con.execute("SELECT key FROM cache").fetchone()
    # Older versions could store an introduction as a successful answer.
    old = cache.get(key)
    old["text"] = old["message"]["content"] = "Checking."
    old["message"]["function_call"] = {"name": "palette", "arguments": "{}"}
    assert cache.put(key, old)
    reply = pool.ask("Which shade?")
    assert not reply.cached and reply.text == "ok"
    assert pool.ask("Which shade?").cached
    assert len(post.calls) == 2


@pytest.mark.parametrize("kind", ["response_format", "tools"])
def test_cached_schema_retains_requested_property_order(kind, providers, env, quota, tmp_path):
    import json

    from helpers import openai_body

    def respond(url, headers, body):
        if kind == "tools":
            schema = body["tools"][0]["function"]["parameters"]
        else:
            schema = body["response_format"]["json_schema"]["schema"]
        return 200, openai_body(json.dumps(dict.fromkeys(schema["properties"], "test")))

    post = make_post({"alpha.test": respond})
    cache = Cache(ttl=600, path=tmp_path / "cache.db")
    pool = Pool(providers[:1], quota=quota, env=env, post=post, cache=cache)
    for keys in [("title", "artist"), ("artist", "title")]:
        schema = {
            "type": "object",
            "properties": {key: {"type": "string"} for key in keys},
            "required": ["title", "artist"],
            "additionalProperties": False,
        }
        if kind == "tools":
            fn = {"name": "album", "strict": True, "parameters": schema}
            options = {"tools": [{"type": "function", "function": fn}]}
        else:
            fmt = {"name": "album", "strict": True, "schema": schema}
            options = {"response_format": {"type": "json_schema", "json_schema": fmt}}
        for replay in [False, True]:
            reply = pool.chat([{"role": "user", "content": "album"}], **options)
            assert tuple(json.loads(reply.text)) == keys
            assert reply.cached == replay
    assert len(post.calls) == 2


def test_replay_preserves_supported_token_breakdowns_without_extra_charges(
    tmp_path, providers, quota, env,
):
    from freellmpool.models import reply_usage
    from freellmpool.proxy import _to_openai_response, _to_responses_object

    cache = Cache(ttl=600, path=tmp_path / "cache.db")
    body = openai_body("blue")
    details = {
        "prompt_tokens_details": {"cached_tokens": 1, "cache_write_tokens": 0},
        "completion_tokens_details": {"reasoning_tokens": 2},
    }
    body["usage"] = {
        "prompt_tokens": 7, "completion_tokens": 4, **details,
        "provider_specific": "not a portable field",
    }
    post = make_post({"alpha.test": (200, body)})
    pool = Pool(providers[:1], env=env, quota=quota, post=post, cache=cache)
    live = pool.ask("sky")
    hit = pool.ask("sky")
    assert hit.cached and len(post.calls) == 1
    assert reply_usage(hit) == {}
    for render in (_to_openai_response, _to_responses_object):
        assert render(hit)["usage"] == render(live)["usage"]
    [key] = _keys(cache)
    saved = cache.get(key)
    assert saved["usage_details"] == details
    assert "provider_specific" not in json.dumps(saved)
    # Ignore invalid optional metadata without losing a valid replay.
    cache.put(key, {**saved, "usage_details": {"prompt_tokens_details": False}})
    replay = pool.ask("sky")
    assert replay.cached and replay.text == "blue"
    assert "prompt_tokens_details" not in _to_openai_response(replay)["usage"]
    stats = pool.stats_snapshot()
    assert (stats["requests"], stats["cache_hits"]) == (1, 2)
    assert (stats["prompt_tokens"], stats["completion_tokens"]) == (7, 4)
