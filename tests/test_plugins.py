"""Plugin system: custom provider registration and custom adapters."""

from __future__ import annotations

import pytest
from helpers import make_post

from freellmpool import client as _client
from freellmpool import plugins
from freellmpool.models import Model, Provider, Reply
from freellmpool.router import Pool


@pytest.fixture(autouse=True)
def _clean_registries():
    plugins._reset_for_tests()
    yield
    plugins._reset_for_tests()


def test_register_provider_shows_up(providers, env, quota):
    custom = Provider(
        id="custom",
        label="Custom",
        adapter="openai",
        base_url="https://custom.test/v1",
        auth="none",
        models=(Model("custom-1"),),
    )
    plugins.register_provider(custom)
    assert any(p.id == "custom" for p in plugins.registered_providers())


def test_register_adapter_is_used_by_call():
    seen = {}

    def my_adapter(
        provider,
        model,
        messages,
        *,
        api_key,
        env,
        max_tokens,
        temperature,
        timeout,
        tools,
        tool_choice,
        post,
    ):
        seen["called"] = (provider.id, model)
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
    reply = _client.call(prov, "w-1", [{"role": "user", "content": "hi"}], api_key=None, env={})
    assert reply.text == "from-plugin"
    assert seen["called"] == ("w", "w-1")


@pytest.mark.parametrize("kind", ["json_object", "json_schema"])
def test_plugin_returns_the_validated_json_body(quota, kind):
    import json

    def adapter(provider, model, messages, **kwargs):
        return Reply(
            text='\u3000{"value": 17}\u00a0', provider_id=provider.id, model=model, raw={},
        )

    plugins.register_adapter("custom", adapter)
    provider = Provider(
        id="custom", label="Custom", adapter="custom", auth="none",
        base_url="https://custom.test/v1", models=(Model("mini"),),
    )
    reply = Pool([provider], quota=quota, env={}).chat(
        [{"role": "user", "content": "value?"}], response_format={"type": kind},
    )
    assert json.loads(reply.text) == {"value": 17}


def test_unknown_adapter_falls_back_to_openai(providers, env, quota):
    prov = Provider(
        id="z",
        label="Z",
        adapter="totally-unknown",
        base_url="https://z.test/v1",
        auth="none",
        models=(Model("z-1"),),
    )
    pool = Pool([prov], quota=quota, env={}, post=make_post({}))
    reply = pool.chat([{"role": "user", "content": "hi"}])
    assert reply.text == "ok"  # routed through the openai shape and parsed fine


def test_register_provider_rejects_non_provider():
    with pytest.raises(TypeError):
        plugins.register_provider("not a provider")  # type: ignore[arg-type]


def test_plugin_provider_merges_by_id(monkeypatch):
    # a plugin reusing a built-in id overrides it rather than duplicating, so
    # from_default_config never yields two providers with the same id.
    from freellmpool import router as router_mod

    builtin = Provider(
        id="dup",
        label="Builtin",
        adapter="openai",
        base_url="https://builtin.test/v1",
        auth="none",
        models=(Model("a"),),
    )
    plugin = Provider(
        id="dup",
        label="Plugin",
        adapter="openai",
        base_url="https://plugin.test/v1",
        auth="none",
        models=(Model("b"),),
    )
    monkeypatch.setattr(router_mod, "load_pool_catalogs", lambda env: ([builtin], [], []))
    plugins.register_provider(plugin)
    pool = Pool.from_default_config(env={})  # env={} → no embedders/keys configured
    dups = [p for p in pool.providers if p.id == "dup"]
    assert len(dups) == 1
    assert dups[0].label == "Plugin"  # plugin won the id


def test_cli_ask_accepts_qualified_plugin_model(tmp_path, monkeypatch, capsys):
    from freellmpool.cli import main

    seen = []

    def adapter(provider, model, messages, **kwargs):
        seen.append((provider.id, model))
        return Reply(text="plugin answer", provider_id=provider.id, model=model, raw={})

    plugins.register_adapter("offline-example", adapter)
    plugins.register_provider(
        Provider(
            id="custom",
            label="Custom",
            adapter="offline-example",
            base_url="https://custom.test/v1",
            auth="none",
            models=(Model("family/small"),),
        )
    )
    monkeypatch.setattr("freellmpool.config._PACKAGED_CATALOG", tmp_path / "empty.toml")
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")
    for name in ("QUOTA_PATH", "STATS_PATH", "HEALTH_FILE"):
        monkeypatch.setenv(f"FREELLMPOOL_{name}", str(tmp_path / f"{name}.json"))
    assert main(["ask", "hello", "--model", "custom/family/small"]) == 0
    assert capsys.readouterr().out.strip() == "plugin answer"
    assert seen == [("custom", "family/small")]


def test_first_lookup_includes_providers_registered_during_import(monkeypatch, providers):
    from importlib import metadata
    from types import SimpleNamespace

    explicit, discovered = providers[:2]
    loads = []

    def load():
        loads.append(True)
        plugins.register_provider(explicit)
        return lambda: (discovered,)

    monkeypatch.setattr(metadata, "entry_points", lambda **kwargs: [SimpleNamespace(load=load)])
    assert plugins.registered_providers() == [explicit, discovered]
    assert plugins.registered_providers() == [explicit, discovered]
    assert len(loads) == 1


def test_failed_plugin_diagnostics_do_not_drop_other_entries(monkeypatch, providers):
    import logging
    from importlib import metadata
    from types import SimpleNamespace

    class FailedHandler(logging.Handler):
        def emit(self, record):
            raise OSError("diagnostic destination closed")

    def failed():
        raise ImportError("optional extension unavailable")

    entries = [
        SimpleNamespace(load=lambda: providers[0]), SimpleNamespace(load=failed),
        SimpleNamespace(load=lambda: providers[1]),
    ]
    logger = logging.Logger("test-plugins", logging.DEBUG)
    logger.addHandler(FailedHandler())
    monkeypatch.setattr(plugins, "logger", logger)
    monkeypatch.setattr(metadata, "entry_points", lambda **kwargs: entries)
    assert plugins.registered_providers() == list(providers[:2])


def test_provider_factory_can_consult_registered_catalog(monkeypatch, providers):
    import threading
    from importlib import metadata
    from types import SimpleNamespace

    explicit, discovered = providers[:2]
    plugins.register_provider(explicit)
    consulted = []
    ready = []

    def factory():
        consulted.append(plugins.registered_providers())
        return discovered

    entry = SimpleNamespace(load=lambda: factory)
    monkeypatch.setattr(metadata, "entry_points", lambda **kwargs: [entry])
    thread = threading.Thread(target=lambda: ready.extend(plugins.registered_providers()), daemon=True)
    thread.start()
    thread.join(timeout=2)
    assert not thread.is_alive(), "plugin discovery blocked its own factory"
    assert consulted == [[explicit]]
    assert ready == [explicit, discovered]
    assert plugins.registered_providers() == ready


def test_concurrent_discovery_publishes_one_complete_snapshot(monkeypatch, providers):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from importlib import metadata
    from types import SimpleNamespace

    first, second = providers[:2]
    loads = []
    ready = threading.Barrier(6)

    def factory():
        loads.append(True)
        return second

    def lookup():
        ready.wait(timeout=5)
        return plugins.registered_providers()

    entries = [SimpleNamespace(load=lambda: first), SimpleNamespace(load=lambda: factory)]
    monkeypatch.setattr(metadata, "entry_points", lambda **kwargs: entries)
    with ThreadPoolExecutor(max_workers=6) as executor:
        futures = [executor.submit(lookup) for _ in range(6)]
        for future in futures:
            assert future.result(timeout=5) == [first, second]
    assert len(loads) == 1


def test_interrupted_provider_discovery_can_retry(monkeypatch, providers):
    from importlib import metadata
    from types import SimpleNamespace

    calls = []

    def load():
        calls.append(1)
        if len(calls) == 1:
            raise KeyboardInterrupt
        return providers[0]

    monkeypatch.setattr(metadata, "entry_points", lambda **kwargs: [SimpleNamespace(load=load)])
    with pytest.raises(KeyboardInterrupt):
        plugins.registered_providers()
    assert plugins.registered_providers() == [providers[0]]


@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize(("counts", "expected"), [
    ((" 12 ", "9"), (12, 9)),
    ((-1, True), (None, None)),
    (("unknown", 3.0), (None, 3)),
])
def test_plugin_usage_is_normalized_before_accounting(quota, async_mode, counts, expected):
    import asyncio

    from freellmpool.aio import AsyncPool

    def adapter(provider, model, messages, **kwargs):
        return Reply(
            text="answer", provider_id=provider.id, model=model, raw={},
            prompt_tokens=counts[0], completion_tokens=counts[1],
        )

    plugins.register_adapter("custom", adapter)
    provider = Provider(
        id="custom", label="Custom", adapter="custom", auth="none",
        base_url="https://custom.test/v1", models=(Model("mini"),),
    )
    pool = Pool([provider], quota=quota, env={})
    messages = [{"role": "user", "content": "hi"}]
    reply = asyncio.run(AsyncPool(pool).achat(messages)) if async_mode else pool.chat(messages)
    assert reply.text == "answer"
    assert (reply.prompt_tokens, reply.completion_tokens) == expected
    stats = pool.stats_snapshot()
    assert stats["requests"] == 1
    assert stats["prompt_tokens"] == (expected[0] or 0)
    assert stats["completion_tokens"] == (expected[1] or 0)


@pytest.mark.parametrize("plugin_id", ["extra", "original"])
def test_capability_sync_uses_runtime_provider_models(monkeypatch, plugin_id):
    from freellmpool import capability, config

    def provider(pid, model):
        return Provider(
            id=pid, label=pid, adapter="openai", auth="none",
            base_url=f"https://{pid}.test/v1", models=(Model(model),),
        )

    monkeypatch.setattr(config, "load_catalog", lambda: [provider("original", "orchid")])
    monkeypatch.setattr(plugins, "_load_entrypoint_providers", lambda: [])
    plugins.register_provider(provider(plugin_id, "crocus"))
    scores = {"orchid": 920, "crocus": 960, "violet": 850}
    expected = {"crocus", "orchid"} if plugin_id == "extra" else {"crocus"}
    assert set(capability.build_capability_table(arena_scores=scores)) == expected
    explicit = capability.build_capability_table(arena_scores=scores, catalog_names=["violet"])
    assert set(explicit) == {"violet"}
