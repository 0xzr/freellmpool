"""AsyncPool: async failover, gemini shape, and shared metrics/quota bookkeeping.

Driven with asyncio.run so no pytest-asyncio dependency is needed.
"""

from __future__ import annotations

import asyncio
import threading

import pytest
from helpers import gemini_body, make_post, openai_body

from freellmpool import client as sync_client
from freellmpool.aio import AsyncPool
from freellmpool.errors import AllProvidersExhausted, ProviderHTTPError
from freellmpool.models import Model, Provider
from freellmpool.router import Pool


def _async_post(script):
    """Adapt the sync fake transport into an async one (await apost(...))."""
    sync = make_post(script)

    async def apost(url, headers, body, timeout):
        return sync(url, headers, body, timeout)

    apost.calls = sync.calls
    return apost


def test_aask_succeeds(providers, env, quota):
    pool = AsyncPool(Pool(providers, quota=quota, env=env), apost=_async_post({}))
    reply = asyncio.run(pool.aask("hi"))
    assert reply.text == "ok"
    assert reply.provider_id in {p.id for p in providers}


def test_async_failover_skips_500(providers, env, quota):
    apost = _async_post({"alpha.test": (500, {"error": "boom"})})
    pool = AsyncPool(Pool(providers, quota=quota, env=env), apost=apost)
    reply = asyncio.run(
        pool.achat([{"role": "user", "content": "hi"}], providers=["alpha", "beta"])
    )
    assert reply.provider_id == "beta"  # alpha 500'd, failed over to beta
    assert pool.metrics.get("alpha/alpha-small").fail >= 1
    assert pool.metrics.get("beta/beta-1").ok == 1


def test_async_account_quota_exhaustion_deprioritizes_provider(providers, env, quota):
    calls = []

    async def apost(url, headers, body, timeout):
        calls.append(url)
        if "alpha.test" in url:
            return sync_client.HTTPResult(
                402,
                {"error": "You have depleted your monthly included credits."},
                "",
            )
        return sync_client.HTTPResult(
            200,
            {"choices": [{"message": {"content": "ok"}}]},
            "",
        )

    pool = AsyncPool(Pool(providers[:2], quota=quota, env=env), apost=apost)
    assert asyncio.run(pool.aask("first")).provider_id == "beta"
    calls.clear()

    assert asyncio.run(pool.aask("second")).provider_id == "beta"
    assert "beta.test" in calls[0]


def test_async_account_quota_is_not_surfaced_as_client_error(providers, env, quota):
    apost = _async_post(
        {"test": (402, {"error": "You have depleted your monthly included credits."})}
    )
    pool = AsyncPool(Pool(providers[:2], quota=quota, env=env), apost=apost)

    with pytest.raises(AllProvidersExhausted) as exc_info:
        asyncio.run(pool.achat([{"role": "user", "content": "hi"}]))

    assert exc_info.value.client_status is None


def test_async_chat_uses_one_overall_failover_timeout(providers, env, quota):
    clock = {"now": 0.0}
    seen: list[float] = []

    async def apost(url, headers, body, timeout):
        seen.append(timeout)
        clock["now"] += 40.0
        return sync_client.HTTPResult(503, {"error": "down"}, "down")

    pool = AsyncPool(
        Pool(providers[:2], quota=quota, env=env, clock=lambda: clock["now"]),
        apost=apost,
    )

    with pytest.raises(AllProvidersExhausted):
        asyncio.run(pool.achat([{"role": "user", "content": "hi"}], timeout=60.0))
    assert seen == [60.0, 20.0]


def test_async_surfaces_nonretryable_client_error(providers, env, quota):
    apost = _async_post({"test": (400, {"error": {"message": "bad request"}})})
    pool = AsyncPool(Pool(providers, quota=quota, env=env), apost=apost)

    with pytest.raises(AllProvidersExhausted) as exc_info:
        asyncio.run(pool.achat([{"role": "user", "content": "hi"}], providers=["alpha", "beta"]))

    assert exc_info.value.client_status == 400
    assert "bad request" in (exc_info.value.client_message or "")


def test_async_gemini_shape(providers, env, quota):
    apost = _async_post({"gee.test": (200, gemini_body("hi from gemini"))})
    pool = AsyncPool(Pool(providers, quota=quota, env=env), apost=apost)
    reply = asyncio.run(pool.achat([{"role": "user", "content": "hi"}], providers=["gee"]))
    assert reply.text == "hi from gemini"


@pytest.mark.parametrize("model", ["gemini-3.6-flash", "gemini-3.7-flash"])
def test_async_gemini_36_and_37_omit_sampling_and_receive_thinking_headroom(model, quota):
    provider = Provider(
        id="gemini",
        label="Gemini",
        adapter="gemini",
        base_url="https://gee.test",
        key_env="GEMINI_API_KEY",
        models=(Model(model),),
    )
    apost = _async_post({"gee.test": (200, gemini_body("ok"))})
    pool = AsyncPool(Pool([provider], quota=quota, env={"GEMINI_API_KEY": "g"}), apost=apost)

    reply = asyncio.run(
        pool.achat(
            [{"role": "user", "content": "hi"}],
            model=model,
            max_tokens=512,
            temperature=0.7,
        )
    )

    assert reply.text == "ok"
    assert apost.calls[0]["body"]["generationConfig"] == {"maxOutputTokens": 4096}


def test_async_records_quota_and_stats(providers, env, quota):
    pool = AsyncPool(Pool(providers, quota=quota, env=env), apost=_async_post({}))
    asyncio.run(pool.aask("hi"))
    assert pool.stats["requests"] == 1


def test_async_context_manager_closes(providers, env, quota):
    async def run():
        async with AsyncPool(Pool(providers, quota=quota, env=env), apost=_async_post({})) as pool:
            return await pool.aask("hi")

    reply = asyncio.run(run())
    assert reply.text == "ok"


def test_async_client_disables_redirects(providers, env, quota, monkeypatch):
    import httpx

    seen = {}

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        async def aclose(self):
            return None

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    pool = AsyncPool(Pool(providers, quota=quota, env=env))

    async def run():
        await pool._client_obj()
        await pool.aclose()

    asyncio.run(run())
    assert seen["follow_redirects"] is False


def test_async_no_providers_raises(quota):
    from freellmpool.errors import NoProvidersConfigured

    pool = AsyncPool(Pool([], quota=quota, env={}), apost=_async_post({}))
    try:
        asyncio.run(pool.aask("hi"))
        raise AssertionError("expected NoProvidersConfigured")
    except NoProvidersConfigured:
        pass


def test_async_uses_response_cache(providers, env, quota, tmp_path):
    from freellmpool.cache import Cache

    apost = _async_post({})
    cache = Cache(ttl=60, path=tmp_path / "cache.sqlite")  # isolated, not the shared default
    pool = AsyncPool(Pool(providers, quota=quota, env=env, cache=cache), apost=apost)

    async def run():
        first = await pool.aask("same question")
        second = await pool.aask("same question")
        return first, second

    first, second = asyncio.run(run())
    assert first.cached is False
    assert second.cached is True  # served from cache, no second upstream call
    assert pool.stats["cache_hits"] == 1
    # only one real upstream call happened
    assert len(apost.calls) == 1


def test_async_cache_key_includes_pool_routing(providers, env, quota, tmp_path):
    from freellmpool.cache import Cache

    cache = Cache(ttl=60, path=tmp_path / "cache.sqlite")
    fast_post = _async_post({})
    fast = AsyncPool(
        Pool(providers, quota=quota, env=env, cache=cache, routing="fast"),
        apost=fast_post,
    )
    asyncio.run(fast.aask("same question", providers=["alpha", "beta"]))
    assert len(fast_post.calls) == 1

    quality_post = _async_post({})
    quality = AsyncPool(
        Pool(providers, quota=quota, env=env, cache=cache, routing="quality"),
        apost=quality_post,
    )
    reply = asyncio.run(quality.aask("same question", providers=["alpha", "beta"]))

    assert reply.cached is False
    assert len(quality_post.calls) == 1
    assert quality.stats["cache_hits"] == 0


def test_async_custom_adapter_runs_via_thread(quota):
    from freellmpool import plugins
    from freellmpool.models import Model, Provider, Reply

    plugins._reset_for_tests()
    try:

        def my_adapter(provider, model, messages, **kw):
            return Reply(text="from-plugin", provider_id=provider.id, model=model, raw={})

        plugins.register_adapter("weird", my_adapter)
        prov = Provider(
            id="w",
            label="W",
            adapter="weird",
            base_url="https://w.test",
            auth="none",
            models=(Model("w-1"),),
        )
        pool = AsyncPool(Pool([prov], quota=quota, env={}), apost=_async_post({}))
        reply = asyncio.run(pool.aask("hi"))
        assert reply.text == "from-plugin"  # plugin adapter reached on the async path
    finally:
        plugins._reset_for_tests()


@pytest.mark.parametrize("builtin", ["openai", "gemini"])
def test_async_honors_a_plugin_that_replaces_a_builtin_adapter(quota, builtin):
    """The registry lets a plugin replace a built-in adapter; the async pool
    must call it just as the sync pool does, not the native transport."""
    from freellmpool import plugins
    from freellmpool.models import Model, Provider, Reply

    plugins._reset_for_tests()
    try:

        def override(provider, model, messages, **kw):
            return Reply(text="from-override", provider_id=provider.id, model=model, raw={})

        plugins.register_adapter(builtin, override)
        prov = Provider(
            id="o",
            label="O",
            adapter=builtin,
            base_url="https://o.test/v1",
            auth="none",
            models=(Model("o-1"),),
        )
        sync_pool = Pool([prov], quota=quota, env={})
        assert sync_pool.ask("hi").text == "from-override"
        pool = AsyncPool(Pool([prov], quota=quota, env={}), apost=_async_post({}))
        assert asyncio.run(pool.aask("hi")).text == "from-override"
    finally:
        plugins._reset_for_tests()


class _AsyncResp:
    def __init__(self, chunks, *, status=200, headers=None):
        self._chunks = chunks
        self.status_code = status
        self.headers = headers or {"content-type": "application/json"}

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk


class _AsyncCM:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *args):
        return False


def test_async_default_apost_streams_response(providers, env, quota):
    class Client:
        def stream(self, *args, **kwargs):
            return _AsyncCM(_AsyncResp([b'{"choices":[{"message":{"content":"ok"}}]}']))

    pool = AsyncPool(Pool(providers, quota=quota, env=env))

    async def client_obj():
        return Client()

    pool._client_obj = client_obj
    result = asyncio.run(pool._apost("https://x.test/v1", {}, {}, 30.0))
    assert result.body["choices"][0]["message"]["content"] == "ok"


def test_async_default_apost_caps_oversized_response(providers, env, quota, monkeypatch):
    class Client:
        def stream(self, *args, **kwargs):
            return _AsyncCM(_AsyncResp([b"xx", b"xx"]))

    pool = AsyncPool(Pool(providers, quota=quota, env=env))

    async def client_obj():
        return Client()

    pool._client_obj = client_obj
    monkeypatch.setattr(sync_client, "_MAX_RESPONSE_BYTES", 3)
    with pytest.raises(ProviderHTTPError):
        asyncio.run(pool._apost("https://x.test/v1", {}, {}, 30.0))


def test_async_default_apost_retries_with_original_request_headers(providers, env, quota):
    calls = []
    request_headers = {"Authorization": "Bearer k", "Content-Type": "application/json"}

    class Client:
        def stream(self, *args, **kwargs):
            calls.append(dict(kwargs["headers"]))
            if len(calls) == 1:
                return _AsyncCM(
                    _AsyncResp(
                        [b'{"error":"slow"}'],
                        status=429,
                        headers={"Retry-After": "0", "x-response": "provider"},
                    )
                )
            return _AsyncCM(_AsyncResp([b'{"choices":[{"message":{"content":"ok"}}]}']))

    pool = AsyncPool(Pool(providers, quota=quota, env=env))

    async def client_obj():
        return Client()

    pool._client_obj = client_obj
    result = asyncio.run(pool._apost("https://x.test/v1", request_headers, {}, 30.0))
    assert result.status == 200
    assert calls == [request_headers, request_headers]


def _async_diversity_providers():
    return [
        Provider(
            id=provider_id,
            label=provider_id.upper(),
            adapter="openai",
            base_url=f"https://{provider_id}.test/v1",
            auth="none",
            models=(Model("shared"),),
        )
        for provider_id in ("alpha", "beta")
    ]


def test_async_unpinned_chat_tries_distinct_provider_before_retry(
    quota, tmp_path, monkeypatch
):
    from freellmpool.route_health import RouteHealthStore

    calls: list[str] = []

    class Client:
        def stream(self, method, url, **kwargs):
            provider = "alpha" if "alpha.test" in url else "beta"
            calls.append(provider)
            status = 503 if provider == "alpha" else 200
            body = (
                b'{"error":"down"}'
                if status != 200
                else b'{"choices":[{"message":{"content":"ok"}}]}'
            )
            return _AsyncCM(_AsyncResp([body], status=status))

    health = RouteHealthStore(path=tmp_path / "health.json")
    pool = AsyncPool(
        Pool(
            _async_diversity_providers(),
            quota=quota,
            env={},
            route_health=health,
        )
    )

    async def client_obj():
        return Client()

    pool._client_obj = client_obj
    monkeypatch.setattr(sync_client, "_RETRY_BACKOFF_S", 0.0)

    reply = asyncio.run(
        pool.achat([{"role": "user", "content": "hi"}], model="shared")
    )
    assert reply.provider_id == "beta"
    assert calls == ["alpha", "beta"]
    assert RouteHealthStore(path=tmp_path / "health.json").state("alpha/shared").failures == 1


def test_async_ready_second_model_runs_before_waiting_on_retry_after(quota, monkeypatch):
    calls: list[str] = []

    class Client:
        def stream(self, method, url, **kwargs):
            provider = "alpha" if "alpha.test" in url else "beta"
            calls.append(provider)
            if provider == "alpha":
                return _AsyncCM(
                    _AsyncResp([b'{"error":"slow"}'], status=429, headers={"Retry-After": "25"})
                )
            if calls.count("beta") == 1:
                return _AsyncCM(_AsyncResp([b'{"error":"down"}'], status=503))
            return _AsyncCM(_AsyncResp([b'{"choices":[{"message":{"content":"ok"}}]}']))

    def retry_delay(remaining, attempt, deadline, clock):
        calls.append("wait")
        return 0.0

    providers = [
        Provider(
            id="alpha",
            label="ALPHA",
            adapter="openai",
            base_url="https://alpha.test/v1",
            auth="none",
            models=(Model("shared"),),
        ),
        Provider(
            id="beta",
            label="BETA",
            adapter="openai",
            base_url="https://beta.test/v1",
            auth="none",
            models=(Model("shared"), Model("spare")),
        ),
    ]
    pool = AsyncPool(Pool(providers, quota=quota, env={}))

    async def client_obj():
        return Client()

    pool._client_obj = client_obj
    monkeypatch.setattr(sync_client, "_RETRY_BACKOFF_S", 0.0)
    monkeypatch.setattr(sync_client, "_retry_delay_seconds", retry_delay)

    reply = asyncio.run(pool.achat([{"role": "user", "content": "hi"}]))
    assert reply.provider_id == "beta"
    assert calls == ["alpha", "beta", "beta"]


def test_async_unpinned_chat_retries_original_after_alternatives(
    quota, tmp_path, monkeypatch
):
    from freellmpool.route_health import RouteHealthStore

    calls: list[str] = []

    class Client:
        def stream(self, method, url, **kwargs):
            provider = "alpha" if "alpha.test" in url else "beta"
            calls.append(provider)
            success = calls == ["alpha", "beta", "alpha"]
            body = (
                b'{"choices":[{"message":{"content":"ok"}}]}'
                if success
                else b'{"error":"down"}'
            )
            return _AsyncCM(_AsyncResp([body], status=200 if success else 503))

    health = RouteHealthStore(
        path=tmp_path / "health.json", failure_threshold=1, base_cooldown=60
    )
    pool = AsyncPool(
        Pool(
            _async_diversity_providers(),
            quota=quota,
            env={},
            route_health=health,
        )
    )

    async def client_obj():
        return Client()

    pool._client_obj = client_obj
    monkeypatch.setattr(sync_client, "_RETRY_BACKOFF_S", 0.0)

    reply = asyncio.run(
        pool.achat([{"role": "user", "content": "hi"}], model="shared")
    )
    assert reply.provider_id == "alpha"
    assert calls == ["alpha", "beta", "alpha"]
    alpha = RouteHealthStore(path=tmp_path / "health.json").state("alpha/shared")
    assert alpha.state == "closed"
    assert alpha.failures == 1 and alpha.successes == 1


def test_async_local_pool_timeout_fails_over_without_poisoning(
    quota, tmp_path, monkeypatch
):
    import httpx

    from freellmpool.route_health import RouteHealthStore

    calls: list[str] = []

    async def apost(url, headers, body, timeout):
        provider = "alpha" if "alpha.test" in url else "beta"
        calls.append(provider)
        if provider == "alpha":
            raise httpx.PoolTimeout("local connection pool saturated")
        return sync_client.HTTPResult(
            200,
            {"choices": [{"message": {"content": "ok"}}]},
            "ok",
        )

    health = RouteHealthStore(path=tmp_path / "health.json")
    pool = AsyncPool(
        Pool(
            _async_diversity_providers(),
            quota=quota,
            env={},
            route_health=health,
        ),
        apost=apost,
    )
    monkeypatch.setattr(sync_client, "_RETRY_BACKOFF_S", 0.0)

    reply = asyncio.run(
        pool.achat([{"role": "user", "content": "hi"}], model="shared")
    )
    alpha = health.state("alpha/shared")
    assert reply.provider_id == "beta"
    assert calls == ["alpha", "beta"]
    assert alpha is not None and alpha.failures == 0 and alpha.state == "closed"


def test_async_local_pool_timeout_releases_expired_open_probe_before_failover_wins(
    quota, tmp_path, monkeypatch
):
    import httpx

    from freellmpool.route_health import RouteHealthStore

    now = [100.0]
    health = RouteHealthStore(
        path=tmp_path / "health.json",
        clock=lambda: now[0],
        failure_threshold=1,
        base_cooldown=1,
    )
    for key in ("alpha/shared", "beta/shared"):
        health.record_failure(key, "availability")
    now[0] = 102.0

    async def apost(url, headers, body, timeout):
        if "alpha.test" in url:
            raise httpx.PoolTimeout("local connection pool saturated")
        return sync_client.HTTPResult(
            200,
            {"choices": [{"message": {"content": "ok"}}]},
            "ok",
        )

    pool = AsyncPool(
        Pool(
            _async_diversity_providers(),
            quota=quota,
            env={},
            route_health=health,
            clock=lambda: now[0],
        ),
        apost=apost,
    )
    monkeypatch.setattr(sync_client, "_RETRY_BACKOFF_S", 0.0)

    reply = asyncio.run(
        pool.achat([{"role": "user", "content": "hi"}], model="shared")
    )
    alpha = health.state("alpha/shared")
    assert reply.provider_id == "beta"
    assert alpha is not None
    assert alpha.failures == 1
    assert alpha.state == "open"
    assert alpha.half_open_until == 0
    assert health.acquire_many(("alpha/shared",)) is not None


def test_async_persistent_stats_writes_run_off_event_loop_for_success_and_cache_hit(
    providers, env, quota, tmp_path, monkeypatch
):
    from freellmpool.cache import Cache
    from freellmpool.stats import StatsStore

    stats = StatsStore(tmp_path / "stats.json", flush_every=1)
    save_threads: list[int] = []
    original_save = stats._save

    def observed_save() -> None:
        save_threads.append(threading.get_ident())
        original_save()

    monkeypatch.setattr(stats, "_save", observed_save)
    cache = Cache(ttl=60, path=tmp_path / "cache.sqlite")
    pool = AsyncPool(
        Pool(
            providers,
            quota=quota,
            env=env,
            cache=cache,
            stats_store=stats,
        ),
        apost=_async_post({}),
    )

    async def run() -> tuple[int, bool]:
        loop_thread = threading.get_ident()
        await pool.aask("same question")
        cached = await pool.aask("same question")
        return loop_thread, cached.cached

    loop_thread, cached = asyncio.run(run())
    assert cached is True
    assert len(save_threads) == 2
    assert all(thread_id != loop_thread for thread_id in save_threads)
    assert stats.snapshot()["requests"] == 1
    assert stats.snapshot()["cache_hits"] == 1


def test_async_close_flushes_underlying_pool_telemetry(tmp_path):
    from freellmpool.quota import QuotaStore
    from freellmpool.route_health import RouteHealthStore
    from freellmpool.stats import StatsStore

    quota = QuotaStore(path=tmp_path / "quota.json", flush_every=100)
    stats = StatsStore(tmp_path / "stats.json", flush_every=100)
    health = RouteHealthStore(
        path=tmp_path / "health.json",
        success_flush_every=100,
        success_flush_interval=60,
    )
    apost = _async_post({})
    pool = AsyncPool(
        Pool(
            _async_diversity_providers(),
            quota=quota,
            env={},
            stats_store=stats,
            route_health=health,
        ),
        apost=apost,
    )

    async def run():
        await pool.aask("hello")
        await pool.aclose()

    asyncio.run(run())
    assert (tmp_path / "quota.json").exists()
    assert (tmp_path / "stats.json").exists()
    assert (tmp_path / "health.json").exists()


def test_async_chat_accepts_multipart_text_like_sync(providers, env, quota):
    body = {
        "choices": [{"message": {"content": [{"type": "text", "text": "hello"}]}}],
        "usage": {"prompt_tokens": "3", "completion_tokens": 1},
    }
    apost = _async_post({"alpha.test": (200, body)})
    pool = AsyncPool(Pool(providers[:1], quota=quota, env=env), apost=apost)
    reply = asyncio.run(pool.aask("hi"))
    assert reply.text == "hello"
    assert reply.prompt_tokens == 3


def test_async_required_tool_choice_rejects_prose(providers, env, quota):
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]
    call = {"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}
    apost = _async_post(
        {
            "alpha.test": (200, {"choices": [{"message": {"content": "prose"}}]}),
            "beta.test": (200, {"choices": [{"message": {"tool_calls": [call]}}]}),
        }
    )
    pool = AsyncPool(Pool(providers[:2], quota=quota, env=env), apost=apost)
    reply = asyncio.run(
        pool.achat([{"role": "user", "content": "hi"}], tools=tools, tool_choice="required")
    )
    assert any("alpha.test" in c["url"] for c in apost.calls)
    assert reply.provider_id == "beta"


@pytest.mark.parametrize("surface", ["chat", "async", "stream"])
@pytest.mark.parametrize("planning_time", [0.25, 1.25])
def test_local_planning_counts_against_overall_timeout(
    providers, env, quota, surface, planning_time, monkeypatch,
):
    from helpers import make_stream_post

    now = [100.0]
    snapshot = quota.snapshot
    calls = []
    post = make_post({})
    stream = make_stream_post()

    def slow_snapshot():
        result = snapshot()
        now[0] += planning_time
        return result

    def send(url, headers, body, timeout):
        calls.append(timeout)
        dispatch = stream if surface == "stream" else post
        return dispatch(url, headers, body, timeout)

    async def apost(*args):
        return send(*args)

    monkeypatch.setattr(quota, "snapshot", slow_snapshot)
    pool = Pool(
        providers[:2], env=env, quota=quota, clock=lambda: now[0], post=send, stream_post=send,
    )

    def complete():
        messages = [{"role": "user", "content": "Hello."}]
        if surface == "chat":
            return pool.chat(messages, timeout=1)
        if surface == "stream":
            return list(pool.stream_chat(messages, timeout=1))
        return asyncio.run(AsyncPool(pool, apost=apost).achat(messages, timeout=1))

    if planning_time > 1:
        with pytest.raises(AllProvidersExhausted, match="timeout"):
            complete()
        assert not calls
    else:
        complete()
        assert calls == [pytest.approx(1 - planning_time)]


def test_async_gemini_keeps_only_visible_parts_and_usage(providers, env, quota):
    body = gemini_body("unused")
    body["candidates"][0]["content"]["parts"] = [
        {"thought": True, "text": "draft"},
        {"text": "hello"},
        {"inlineData": {"mimeType": "image/png"}},
        {"text": " world", "thought": False},
    ]
    body["usageMetadata"] = {"promptTokenCount": 18, "candidatesTokenCount": 3}
    apost = _async_post({"gee.test": (200, body)})
    pool = AsyncPool(Pool(providers, quota=quota, env=env), apost=apost)
    reply = asyncio.run(pool.aask("hi", providers=["gee"]))
    assert (reply.text, reply.prompt_tokens, reply.completion_tokens) == ("hello world", 18, 3)
    assert len(apost.calls) == 1


@pytest.mark.parametrize("surface", ["sync", "async", "stream"])
@pytest.mark.parametrize("reason", ["length", "content_filter"])
def test_known_incomplete_terminal_is_not_an_empty_transport_failure(
    providers, env, quota, surface, reason,
):
    import json

    usage = {"prompt_tokens": 8, "completion_tokens": 4}
    body = {
        "choices": [{
            "message": {"role": "assistant", "content": None},
            "finish_reason": reason,
        }],
        "usage": usage,
    }
    script = {"alpha.test": (200, body)}
    post = make_post(script)
    calls = post.calls

    def stream_post(url, headers, body, timeout):
        calls.append({"url": url})
        terminal = {"choices": [{"delta": {}, "finish_reason": reason}], "usage": usage}
        return 200, iter(["data: " + json.dumps(terminal), "data: [DONE]"])

    pool = Pool(providers[:2], env=env, quota=quota, post=post, stream_post=stream_post)
    messages = [{"role": "user", "content": "Hello"}]
    if surface == "stream":
        stream = pool.stream_chat(messages, include_usage=True)
        meta = next(stream)
        assert list(stream) == []
        assert meta["provider"] == "alpha" and meta["finish_reason"] == reason
        assert meta["usage"] == usage
    else:
        if surface == "sync":
            reply = pool.chat(messages)
        else:
            adapter = _async_post(script)
            calls = adapter.calls
            reply = asyncio.run(AsyncPool(pool, apost=adapter).achat(messages))
        assert reply.provider_id == "alpha" and reply.finish_reason == reason
        assert reply.text == ""
        assert (reply.prompt_tokens, reply.completion_tokens) == (8, 4)
    assert len(calls) == 1
    stat = pool.metrics.get("alpha/alpha-small")
    assert (stat.ok, stat.fail) == (1, 0)


@pytest.mark.parametrize("surface", ["sync", "async", "stream"])
def test_explicit_assistant_refusal_is_not_retried_as_empty(providers, env, quota, surface):
    import json

    text = "That edition is unavailable."
    message = {"role": "assistant", "content": None, "refusal": text}
    script = {"alpha.test": (200, {"choices": [{"message": message, "finish_reason": "stop"}]})}
    post = make_post(script)
    calls = post.calls

    def stream_post(url, headers, body, timeout):
        calls.append({"url": url})
        lines = [
            "data: " + json.dumps({"choices": [{"delta": {"refusal": part}}]})
            for part in ("That edition ", "is unavailable.")
        ]
        end = 'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}'
        return 200, iter([*lines, end, "data: [DONE]"])

    pool = Pool(providers[:2], env=env, quota=quota, post=post, stream_post=stream_post)
    messages = [{"role": "user", "content": "Which editions are available?"}]
    if surface == "stream":
        stream = pool.stream_chat(messages)
        meta = next(stream)
        assert meta["provider"] == "alpha" and meta["refusal"] is True
        assert "".join(stream) == text
        assert meta.get("finish_reason") is None  # only early finishes set this field
    else:
        if surface == "sync":
            reply = pool.chat(messages)
        else:
            adapter = _async_post(script)
            calls = adapter.calls
            reply = asyncio.run(AsyncPool(pool, apost=adapter).achat(messages))
        assert reply.provider_id == "alpha" and reply.text == text
        assert reply.message["refusal"] == text
    assert len(calls) == 1


def test_keyless_text_adapter_uses_the_same_request_for_async_and_sync(quota):
    provider = Provider(
        id="gee", label="Example", adapter="gemini", base_url="https://gee.test/v1beta",
        auth="none", models=(Model("test"),),
    )
    script = {"gee.test": (200, gemini_body("sample"))}
    sync = make_post(script)
    async_post = _async_post(script)
    pool = Pool([provider], env={}, quota=quota, post=sync)
    messages = [{"role": "user", "content": [{"type": "text", "text": "Hello"}]}]

    assert pool.chat(messages).text == "sample"
    assert asyncio.run(AsyncPool(pool, apost=async_post).achat(messages)).text == "sample"
    assert sync.calls[0]["body"]["contents"] == [{"role": "user", "parts": [{"text": "Hello"}]}]
    assert async_post.calls == sync.calls


@pytest.mark.parametrize("surface", ["sync", "async"])
def test_explicit_plain_text_is_supported_by_the_text_adapter(providers, env, quota, surface):
    post = (_async_post if surface == "async" else make_post)(
        {"gee.test": (200, gemini_body("ok"))}
    )
    pool = Pool([providers[2]], env=env, quota=quota, post=post if surface == "sync" else make_post({}))
    messages = [{"role": "user", "content": "Hello"}]
    if surface == "sync":
        reply = pool.chat(messages, response_format={"type": "text"})
    else:
        reply = asyncio.run(
            AsyncPool(pool, apost=post).achat(messages, response_format={"type": "text"})
        )
    assert reply.text == "ok"
    assert "response_format" not in post.calls[0]["body"]


@pytest.mark.parametrize("surface", ["sync", "async"])
@pytest.mark.parametrize("kind", ["tools", "response_format"])
def test_pinned_gemini_adapter_reports_unsupported_features_as_a_request_error(
    providers, env, quota, surface, kind,
):
    post = (_async_post if surface == "async" else make_post)({})
    pool = Pool([providers[2]], env=env, quota=quota, post=post if surface == "sync" else make_post({}))
    kwargs = {"model": "gee-flash", "providers": ["gee"]}
    messages = [{"role": "user", "content": "Hello"}]
    if kind == "tools":
        kwargs["tools"] = [{"type": "function", "function": {"name": "size"}}]
    elif kind == "response_format":
        kwargs["response_format"] = {"type": "json_object"}
    with pytest.raises(AllProvidersExhausted) as exc_info:
        if surface == "sync":
            pool.chat(messages, **kwargs)
        else:
            asyncio.run(AsyncPool(pool, apost=post).achat(messages, **kwargs))
    assert exc_info.value.client_status == 400
    assert "gemini adapter" in exc_info.value.client_message
    assert not post.calls
    assert pool.metrics.get("gee/gee-flash") is None


def test_preview_reports_no_compatible_route_but_dispatch_preserves_precise_error(
    providers, env, quota,
):
    post = make_post({})
    pool = Pool([providers[2]], env=env, quota=quota, post=post)
    messages = [{"role": "tool", "tool_call_id": "sample", "content": "4"}]
    assert not pool.rank_targets(messages)
    assert pool.rank_targets(messages, providers=["gee"], model="gee-flash")
    with pytest.raises(AllProvidersExhausted) as exc_info:
        pool.chat(messages)
    assert exc_info.value.client_status == 400
    assert "tool history" in exc_info.value.client_message
    assert not post.calls


@pytest.mark.parametrize("surface", ["sync", "async"])
def test_plain_gemini_never_flattens_tool_history_to_a_user_prompt(providers, env, quota, surface):
    call = {"id": "sample", "type": "function", "function": {"name": "size", "arguments": "{}"}}
    messages = [
        {"role": "user", "content": "How large?"},
        {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "content": "4", "tool_call_id": "sample"},
    ]
    transport = _async_post if surface == "async" else make_post
    post = transport({"gee.test": (200, gemini_body("missing context"))})
    pool = Pool(
        [providers[2], providers[1]], env=env, quota=quota,
        post=post if surface == "sync" else make_post({}),
    )
    if surface == "sync":
        reply = pool.chat(messages)
    else:
        reply = asyncio.run(AsyncPool(pool, apost=post).achat(messages))

    assert reply.provider_id == "beta"
    assert [t.provider.id for t in pool.rank_targets(messages)] == ["beta"]
    assert len(post.calls) == 1 and post.calls[0]["body"]["messages"] == messages
    assert pool.metrics.get("gee/gee-flash") is None


def test_replacing_native_gemini_can_support_tool_history(providers, env, quota):
    from freellmpool import plugins
    from freellmpool.models import Reply

    seen = []

    def adapter(provider, model, messages, **kwargs):
        seen.append(messages)
        return Reply(text="ok", provider_id=provider.id, model=model, raw={})

    plugins._reset_for_tests()
    try:
        plugins.register_adapter("gemini", adapter)
        pool = Pool([providers[2]], env=env, quota=quota, post=make_post({}))
        messages = [{"role": "tool", "tool_call_id": "sample", "content": "4"}]
        assert [target.provider.id for target in pool.rank_targets(messages)] == ["gee"]
        assert pool.chat(messages).text == "ok"
        assert asyncio.run(AsyncPool(pool, apost=_async_post({})).achat(messages)).text == "ok"
        assert seen == [messages, messages]
    finally:
        plugins._reset_for_tests()


def test_sole_quality_candidate_needs_no_comparison_but_keeps_validation_and_counts(
    providers, env, quota, monkeypatch,
):
    from helpers import make_stream_post

    from freellmpool import router, task_quality

    post = make_post({})
    stream = make_stream_post({"beta.test": (200, ["ok"])})
    pool = Pool(providers[:2], env=env, quota=quota, post=post, stream_post=stream)
    params = {"routing": "quality", "model": "beta-1", "providers": ["beta"]}
    messages = [{"role": "user", "content": "Hello"}]

    def unnecessary(*args, **kwargs):
        raise AssertionError("no other candidate to compare against")

    monkeypatch.setattr(router, "prompt_difficulty", unnecessary)
    monkeypatch.setattr(task_quality, "classify_task", unnecessary)
    monkeypatch.setattr(pool.metrics, "snapshot", unnecessary)
    assert [t.name for t in pool.rank_targets(messages, **params)] == ["beta/beta-1"]
    assert pool.chat(messages, **params).text == "ok"
    gen = pool.stream_chat(messages, **params)
    assert next(gen)["model"] == "beta-1"
    assert "".join(gen) == "ok"
    ap = AsyncPool(pool, apost=_async_post({}))
    assert asyncio.run(ap.achat(messages, **params)).text == "ok"
    assert quota.snapshot()["beta::beta-1"] == 3
    assert pool.metrics.get("beta/beta-1").ok == 3
    for call in (pool.rank_targets, pool.chat, lambda *a, **kw: next(pool.stream_chat(*a, **kw))):
        with pytest.raises(ValueError, match="unknown task"):
            call(messages, **params, task="unknown")
    with pytest.raises(ValueError, match="unknown task"):
        asyncio.run(ap.achat(messages, **params, task="unknown"))
    assert quota.snapshot()["beta::beta-1"] == 3


@pytest.mark.parametrize("surface", ["rank", "chat", "stream", "async"])
def test_quality_estimates_input_once_per_plan(providers, env, quota, surface, monkeypatch):
    from helpers import make_stream_post

    from freellmpool import capability, router

    calls = []
    original = router.estimate_input_tokens

    def estimate(messages, tools=None):
        calls.append(messages)
        return original(messages, tools)

    monkeypatch.setattr(router, "estimate_input_tokens", estimate)
    monkeypatch.setattr(capability, "estimate_input_tokens", estimate)
    pool = Pool(
        providers[:2], env=env, quota=quota, post=make_post({}), stream_post=make_stream_post(),
    )
    messages = [{"role": "user", "content": "Help me compare these."}]
    options = {"routing": "quality", "max_tokens": 128}
    if surface == "rank":
        assert pool.rank_targets(messages, routing="quality")
    elif surface == "chat":
        assert pool.chat(messages, **options).text
    elif surface == "stream":
        assert list(pool.stream_chat(messages, **options))[1:] == ["ok"]
    else:
        assert asyncio.run(AsyncPool(pool, apost=_async_post({})).achat(messages, **options)).text
    assert calls == [messages]


@pytest.mark.parametrize("surface", ["chat", "stream", "async"])
def test_planning_work_stays_inside_the_request_deadline(providers, env, quota, surface, monkeypatch):
    from helpers import make_stream_post

    from freellmpool import router

    now = [0.0]
    sync, stream, apost = make_post({}), make_stream_post(), _async_post({})
    pool = Pool(
        providers[:2], env=env, quota=quota, post=sync, stream_post=stream, clock=lambda: now[0],
    )

    def estimate(messages, tools=None):
        now[0] += 2.0
        return 8

    monkeypatch.setattr(router, "estimate_input_tokens", estimate)
    messages = [{"role": "user", "content": "Help me compare these."}]
    options = {"routing": "quality", "max_tokens": 128, "timeout": 1.0}
    with pytest.raises(AllProvidersExhausted, match="timeout"):
        if surface == "chat":
            pool.chat(messages, **options)
        elif surface == "stream":
            list(pool.stream_chat(messages, **options))
        else:
            asyncio.run(AsyncPool(pool, apost=apost).achat(messages, **options))
    assert not sync.calls and not stream.calls and not apost.calls


def test_single_quality_candidate_still_distinguishes_cached_task_intent(
    providers, env, quota, tmp_path,
):
    from freellmpool.cache import Cache

    post = make_post({})
    apost = _async_post({})
    pool = Pool(
        providers[1:2], env=env, quota=quota, post=post, routing="quality",
        cache=Cache(ttl=60, path=tmp_path / "one-route.sqlite"),
    )
    messages = [{"role": "user", "content": "Summarize this."}]
    assert not pool.chat(messages, task="general").cached

    async def ask():
        ap = AsyncPool(pool, apost=apost)
        assert not (await ap.achat(messages, task="grounded-reading")).cached
        assert (await ap.achat(messages, task="general")).cached

    asyncio.run(ask())
    assert pool.chat(messages, task="grounded-reading").cached
    assert len(post.calls) == len(apost.calls) == 1


@pytest.mark.parametrize("adapter", ["openai", "gemini"])
def test_async_embedded_error_keeps_retry_after_and_provider_status(adapter, providers, env, quota):
    from dataclasses import replace

    async def apost(*_args, **_kwargs):
        return sync_client.HTTPResult(
            200, {"error": {"code": 503, "message": "not ready"}}, "",
            {"Retry-After": "42"},
        )

    provider = replace(providers[0], adapter=adapter)
    pool = AsyncPool(Pool([provider], env=env, quota=quota), apost=apost)
    with pytest.raises(ProviderHTTPError) as caught:
        asyncio.run(pool._acall(
            provider, "m", [{"role": "user", "content": "hi"}], max_tokens=128,
            temperature=0, timeout=10, tools=None, tool_choice=None, response_format=None,
        ))
    assert caught.value.status == 503 and caught.value.retry_after == 42


@pytest.mark.parametrize("surface", ["sync", "async", "stream", "embed", "transcribe"])
@pytest.mark.parametrize("setup", [0.25, 1.25])
def test_http_client_acquisition_uses_the_remaining_budget(
    providers, env, quota, monkeypatch, surface, setup,
):
    """A cold client or a wait for the shared lock must not restart the timeout."""
    from types import SimpleNamespace

    import httpx

    now = 10.0
    observed = []

    def clock():
        return now

    def respond(request):
        observed.append(request.extensions["timeout"]["read"])
        if surface == "stream":
            chunk = b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n'
            return httpx.Response(200, content=chunk, headers={"Content-Type": "text/event-stream"})
        if surface == "embed":
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.25]}]})
        if surface == "transcribe":
            return httpx.Response(200, json={"text": "ok"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(sync_client, "time", SimpleNamespace(monotonic=clock))
    pool = Pool(
        providers[:1], quota=quota, env=env, clock=clock, embedders=providers[:1],
        transcribers=providers[:1],
    )
    messages = [{"role": "user", "content": "hello"}]

    async def achat():
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "time", clock)
        client = AsyncPool(pool)

        async with httpx.AsyncClient(transport=transport) as http:
            async def acquire():
                nonlocal now
                now += setup
                return http

            monkeypatch.setattr(client, "_client_obj", acquire)
            return await client.achat(messages, timeout=1.0)

    def execute():
        if surface == "async":
            return asyncio.run(achat())
        with httpx.Client(transport=transport) as http:
            def acquire():
                nonlocal now
                now += setup
                return http

            monkeypatch.setattr(sync_client, "_client", acquire)
            if surface == "stream":
                return list(pool.stream_chat(messages, timeout=1.0))
            if surface == "embed":
                return pool.embed("hello", timeout=1.0)
            if surface == "transcribe":
                return pool.transcribe(b"sample", "note.wav", timeout=1.0)
            return pool.chat(messages, timeout=1.0)

    if setup > 1:
        def provider_failure(*args, **kwargs):
            pytest.fail("client acquisition timeout counted against provider health")

        monkeypatch.setattr(pool, "_record_route_failure", provider_failure)
        with pytest.raises(AllProvidersExhausted):
            execute()
        assert not observed
        assert not quota.snapshot()
    else:
        assert execute()
        assert observed == [0.75]


@pytest.mark.parametrize("failure", [OSError, asyncio.CancelledError])
def test_interrupted_async_close_does_not_reuse_a_closed_transport(
    providers, env, quota, monkeypatch, failure,
):
    import httpx

    created = []
    calls = []
    original = httpx.AsyncClient

    def respond(request):
        calls.append(request.url.host)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    class Interrupted(httpx.MockTransport):
        async def aclose(self):
            raise failure("local close interrupted")

    def factory(**kwargs):
        transport = httpx.MockTransport(respond) if created else Interrupted(respond)
        client = original(transport=transport, trust_env=False, **kwargs)
        created.append(client)
        return client

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    pool = AsyncPool(Pool(providers[:1], quota=quota, env=env))

    async def exercise():
        assert (await pool.aask("first")).text == "ok"
        with pytest.raises(failure, match="local close interrupted"):
            await pool.aclose()
        assert created[0].is_closed
        async with pool:
            assert (await pool.aask("second")).text == "ok"

    asyncio.run(exercise())
    assert len(created) == 2 and all(client.is_closed for client in created)
    assert calls == ["alpha.test", "alpha.test"]


def test_repeated_event_loops_get_fresh_clients_after_old_loop_cleanup(
    providers, env, quota, monkeypatch,
):
    import httpx

    created = []
    original = httpx.AsyncClient

    def factory(**kwargs):
        def respond(request):
            return httpx.Response(200, json={"choices": [{"message": {"content": "answer"}}]})

        client = original(transport=httpx.MockTransport(respond), trust_env=False, **kwargs)
        created.append(client)
        return client

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    pool = AsyncPool(Pool(providers[:1], quota=quota, env=env))

    async def exercise():
        assert (await pool.aask("one")).text == "answer"
        assert (await pool.aask("two")).text == "answer"

    for cycle in range(3):
        asyncio.run(exercise())
        assert len(created) == cycle + 1
        assert all(client.is_closed for client in created[:-1])
    asyncio.run(pool.aclose())
    asyncio.run(pool.aclose())
    assert all(client.is_closed for client in created)


@pytest.mark.parametrize("chunks", [[], [b'{"text":"blue"}']])
def test_apost_includes_wait_for_end_of_response_in_deadline(providers, env, quota, monkeypatch, chunks):
    now = 0.0
    closed = []

    class Response(_AsyncResp):
        async def aiter_bytes(self):
            nonlocal now
            for chunk in self._chunks:
                yield chunk
            now = 1.2

    class Context(_AsyncCM):
        async def __aexit__(self, *args):
            closed.append(True)

    class Client:
        def stream(self, *args, **kwargs):
            return Context(Response(chunks))

    async def client_obj():
        return Client()

    async def run():
        pool = AsyncPool(Pool(providers, quota=quota, env=env))
        pool._client_obj = client_obj
        with monkeypatch.context() as scoped:
            scoped.setattr(asyncio.get_running_loop(), "time", lambda: now)
            with pytest.raises(ProviderHTTPError, match="deadline") as exc:
                await pool._apost("https://x.test/v1", {}, {}, 1.0)
            assert exc.value.status == 504 and exc.value.retryable
        assert closed == [True]

    asyncio.run(run())


@pytest.mark.parametrize("phase", ["custom", "client", "headers", "body"])
def test_async_transport_interrupts_an_idle_phase_at_the_overall_deadline(
    providers, env, quota, phase, monkeypatch,
):
    import httpx

    async def exercise():
        events = []
        budget = 5.0

        async def stall(*_):
            # A loaded worker can spend 50 ms setting up the response and
            # correctly time out before reaching the phase under test. Move
            # the loop past its deadline only after entering that phase.
            loop = asyncio.get_running_loop()
            clock = loop.time
            monkeypatch.setattr(loop, "time", lambda: clock() + budget + 0.01)
            try:
                await asyncio.Event().wait()
            finally:
                events.append("interrupted")

        class DelayedBody(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'{"choices":[]}'
                await stall()

            async def aclose(self):
                events.append("closed")

        async def handle(request):
            if phase == "headers":
                await stall()
            return httpx.Response(200, stream=DelayedBody())

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            async def acquire():
                if phase == "client":
                    await stall()
                return http

            pool = AsyncPool(
                Pool(providers, quota=quota, env=env), apost=stall if phase == "custom" else None
            )
            pool._client_obj = acquire
            error = httpx.PoolTimeout if phase == "client" else ProviderHTTPError
            with pytest.raises(error, match="deadline"):
                # The outer watchdog still catches a missing inner timeout.
                await asyncio.wait_for(pool._apost("https://x.test/v1", {}, {}, budget), budget + 2)
            assert events == (["interrupted", "closed"] if phase == "body" else ["interrupted"])

    asyncio.run(exercise())


def test_async_transport_does_not_relabel_a_custom_timeout(providers, env, quota):
    error = TimeoutError("adapter deadline")

    async def custom(*args):
        raise error

    pool = AsyncPool(Pool(providers, quota=quota, env=env), apost=custom)
    with pytest.raises(TimeoutError) as exc:
        asyncio.run(pool._apost("https://x.test/v1", {}, {}, 1.0))
    assert exc.value is error


def test_async_request_cancellation_is_not_a_timeout(providers, env, quota):
    async def exercise():
        entered = asyncio.Event()

        async def custom(*args):
            entered.set()
            await asyncio.Event().wait()

        pool = AsyncPool(Pool(providers[:1], quota=quota, env=env), apost=custom)
        task = asyncio.create_task(pool.aask("hello", timeout=10.0))
        await asyncio.wait_for(entered.wait(), 2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not quota.snapshot()

    asyncio.run(exercise())


def test_contended_client_lock_survives_event_loop_replacement(providers, env, quota, monkeypatch):
    import httpx

    original = httpx.AsyncClient
    clients = []

    class YieldingClose(httpx.MockTransport):
        async def aclose(self):
            # Let the sibling callers queue behind client replacement.
            await asyncio.sleep(0)
            await super().aclose()

    def create(**kwargs):
        transport = YieldingClose(lambda req: httpx.Response(200, json=openai_body("ok")))
        client = original(transport=transport, trust_env=False, **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(httpx, "AsyncClient", create)
    pool = AsyncPool(Pool(providers[:1], env=env, quota=quota))

    async def cycle():
        shared = await asyncio.gather(*(pool._client_obj() for _ in range(4)))
        assert all(c is clients[-1] for c in shared)
        assert (await pool.aask("hello")).text == "ok"

    for index in range(4):
        asyncio.run(cycle())
        assert len(clients) == index + 1
        assert all(c.is_closed for c in clients[:-1])
    asyncio.run(pool.aclose())
    assert all(c.is_closed for c in clients)


@pytest.mark.parametrize("stage", ["queued", "health", "quota", "stats", "close", "close_twice"])
def test_cancellation_after_upstream_success_keeps_accounting_consistent(
    providers, env, quota, tmp_path, monkeypatch, stage
):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from freellmpool.route_health import RouteHealthStore
    from freellmpool.stats import StatsStore

    pool = Pool(
        providers,
        quota=quota,
        env=env,
        route_health=RouteHealthStore(path=tmp_path / "health.json"),
        stats_store=StatsStore(tmp_path / "stats.json", flush_every=100, flush_interval=3600),
    )
    calls = []

    async def exercise():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        entered = asyncio.Event()
        release = threading.Event()

        def pause():
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(timeout=5)

        if stage != "queued":
            obj, name = {
                "health": (pool, "_record_route_success"),
                "quota": (pool.quota, "record"),
                "stats": (pool, "_bump_stats"),
                "close": (pool.quota, "record"),
                "close_twice": (pool.quota, "record"),
            }[stage]
            original = getattr(obj, name)

            def paused(*args, **kwargs):
                pause()
                return original(*args, **kwargs)

            monkeypatch.setattr(obj, name, paused)

        async def post(*_args):
            calls.append("sent")
            if stage == "queued":
                loop.run_in_executor(None, pause)
                await entered.wait()
                loop.call_soon(attempt.cancel)
            return sync_client.HTTPResult(
                200,
                {
                    "choices": [{"message": {"content": "done"}}],
                    "usage": {"prompt_tokens": 7, "completion_tokens": 4},
                },
                "",
            )

        async_pool = AsyncPool(pool, apost=post)
        attempt = asyncio.create_task(async_pool.aask("hi", providers=["alpha"]))
        try:
            if stage != "queued":
                await asyncio.wait_for(entered.wait(), timeout=3)
                attempt.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(attempt, timeout=1)
            if stage in {"close", "close_twice"}:
                closing = asyncio.create_task(async_pool.aclose())
                await asyncio.sleep(0)  # enter close while the worker is still busy
                closing.cancel()
                if stage == "close_twice":
                    # E.g. the enclosing timeout and task group both cancel
                    # during shutdown, while the accounting job still runs.
                    await asyncio.sleep(0)
                    closing.cancel()
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(closing, timeout=2)
        finally:
            release.set()

    asyncio.run(exercise())
    if stage in {"close", "close_twice"}:
        assert StatsStore(tmp_path / "stats.json").snapshot()["requests"] == 1
    pool.flush()
    assert calls == ["sent"]
    assert sum(quota.snapshot().values()) == 1
    assert pool.stats["requests"] == 1
    assert pool.stats["prompt_tokens"] == 7
    assert pool.stats["completion_tokens"] == 4


@pytest.mark.parametrize("construction", ["factory", "wrapped"])
@pytest.mark.parametrize("transport", ["post", "apost", "both"])
def test_async_pool_honors_transport_injection(
    providers, env, quota, monkeypatch, construction, transport
):
    from freellmpool import router

    monkeypatch.setattr(router, "load_pool_catalogs", lambda env: (providers[:1], [], []))
    calls = []
    owner = threading.get_ident()

    async def unexpected_client(self):
        pytest.fail("a supplied transport must not fall through to the default HTTP client")

    monkeypatch.setattr(AsyncPool, "_client_obj", unexpected_client)

    def post(*args):
        calls.append(("post", threading.get_ident() == owner))
        return sync_client.HTTPResult(200, openai_body("sync"), "")

    async def apost(*args):
        calls.append(("apost", threading.get_ident() == owner))
        return sync_client.HTTPResult(200, openai_body("async"), "")

    async def run():
        options = {"post": post} if transport != "apost" else {}
        async_options = {"apost": apost} if transport != "post" else {}
        if construction == "factory":
            ap = AsyncPool.from_default_config(env=env, quota=quota, **options, **async_options)
        else:
            ap = AsyncPool(Pool(providers[:1], env=env, quota=quota, **options), **async_options)
        async with ap:
            return await ap.aask("hello")

    reply = asyncio.run(run())
    assert calls == ([("post", False)] if transport == "post" else [("apost", True)])
    assert reply.text == ("sync" if transport == "post" else "async")
    assert quota.used(reply.provider_id, reply.model) == 1
