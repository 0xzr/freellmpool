"""CLI helpers that don't need network."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from freellmpool.cli import _strip_fences
from freellmpool.models import Model, Provider, Reply


def test_strip_plain_json():
    assert _strip_fences('{"a": 1}') == '{"a": 1}'


def test_cli_models_json_is_machine_readable(monkeypatch, capsys, tmp_path):
    from freellmpool.cli import main
    from freellmpool.conformance import FEATURE_TOOLS, STATUS_PASS, ConformanceStore

    catalog = [
        Provider(
            id="ready",
            label="Ready",
            adapter="openai",
            base_url="https://ready.test/v1",
            auth="none",
            models=(Model("on"), Model("off", enabled=False)),
        ),
        Provider(
            id="missing",
            label="Missing",
            adapter="openai",
            base_url="https://missing.test/v1",
            key_env="MISSING_KEY",
            models=(Model("other"),),
        ),
    ]
    monkeypatch.setattr("freellmpool.cli.load_catalog", lambda env=None: catalog)
    monkeypatch.setattr(
        "freellmpool.cli.configured_providers",
        lambda providers, env=None: [provider for provider in providers if provider.id == "ready"],
    )
    store = ConformanceStore(tmp_path / "conformance.json")
    store.record(
        catalog[0],
        "on",
        FEATURE_TOOLS,
        status=STATUS_PASS,
        classification="verified",
    )
    monkeypatch.setattr("freellmpool.cli.ConformanceStore", lambda **_kwargs: store)

    assert main(["models", "--json", "--all"]) == 0

    assert json.loads(capsys.readouterr().out) == [
        {
            "provider": "ready",
            "model": "on",
            "enabled": True,
            "configured": True,
            "capabilities": {
                "tools": {
                    "status": "pass",
                    "classification": "verified",
                    "verified_at": json.loads(store.path.read_text())["updated_at"],
                    "verification_count": 1,
                }
            },
            "verified_features": ["tools"],
        },
        {
            "provider": "ready",
            "model": "off",
            "enabled": False,
            "configured": True,
            "capabilities": {},
            "verified_features": [],
        },
        {
            "provider": "missing",
            "model": "other",
            "enabled": True,
            "configured": False,
            "capabilities": {},
            "verified_features": [],
        },
    ]


def test_cli_models_and_conformance_include_plugin_providers(
    monkeypatch, capsys, tmp_path
):
    from freellmpool import plugins
    from freellmpool.cli import main
    from freellmpool.conformance import ConformanceStore

    builtin = Provider(
        id="builtin",
        label="Built in",
        adapter="openai",
        base_url="https://builtin.test/v1",
        auth="none",
        models=(Model("builtin-model"),),
    )
    plugin = Provider(
        id="plugin",
        label="Plugin",
        adapter="plugin-adapter",
        base_url="https://plugin.test/v1",
        auth="none",
        models=(Model("plugin-model"),),
    )
    store = ConformanceStore(tmp_path / "conformance.json")
    captured = []

    def fake_run(provider, model, **kwargs):
        captured.append((provider.id, provider.adapter, model))
        return {"chat": {"status": "pass", "classification": "verified"}}

    monkeypatch.setattr("freellmpool.cli.load_catalog", lambda env=None: [builtin])
    monkeypatch.setattr(plugins, "registered_providers", lambda: [plugin])
    monkeypatch.setattr(
        "freellmpool.cli.configured_providers",
        lambda providers, env=None: providers,
    )
    monkeypatch.setattr("freellmpool.cli.ConformanceStore", lambda **_kwargs: store)
    monkeypatch.setattr("freellmpool.cli.run_target_canaries", fake_run)

    assert main(["models", "--providers", "plugin", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [
        {
            "provider": "plugin",
            "model": "plugin-model",
            "enabled": True,
            "configured": True,
            "capabilities": {},
            "verified_features": [],
        }
    ]

    assert (
        main(
            [
                "conformance",
                "run",
                "--providers",
                "plugin",
                "--features",
                "chat",
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert captured == [("plugin", "plugin-adapter", "plugin-model")]


def test_plugin_provider_overrides_builtin_id_in_cli_catalog(monkeypatch, capsys):
    from freellmpool import plugins
    from freellmpool.cli import main

    builtin = Provider(
        id="same",
        label="Built in",
        adapter="openai",
        base_url="https://builtin.test/v1",
        auth="none",
        models=(Model("old"),),
    )
    plugin = Provider(
        id="same",
        label="Plugin override",
        adapter="openai",
        base_url="https://plugin.test/v1",
        auth="none",
        models=(Model("new"),),
    )
    monkeypatch.setattr("freellmpool.cli.load_catalog", lambda env=None: [builtin])
    monkeypatch.setattr(plugins, "registered_providers", lambda: [plugin])
    monkeypatch.setattr(
        "freellmpool.cli.configured_providers",
        lambda providers, env=None: providers,
    )

    assert main(["models", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [(row["provider"], row["model"]) for row in rows] == [("same", "new")]


def test_cli_conformance_run_is_bounded_machine_readable(monkeypatch, capsys, tmp_path):
    from freellmpool.cli import main
    from freellmpool.conformance import ConformanceStore

    provider = Provider(
        id="ready",
        label="Ready",
        adapter="openai",
        base_url="https://ready.test/v1",
        auth="none",
        models=(Model("first"), Model("second")),
    )
    store = ConformanceStore(tmp_path / "conformance.json")
    captured = []

    def fake_run(provider, model, **kwargs):
        captured.append((provider.id, model, kwargs["features"], kwargs["timeout"]))
        return {
            "chat": {"status": "pass", "classification": "verified"},
            "tools": {"status": "unsupported", "classification": "unsupported"},
        }

    monkeypatch.setattr("freellmpool.cli.load_catalog", lambda env=None: [provider])
    monkeypatch.setattr("freellmpool.cli.configured_providers", lambda catalog, env=None: catalog)
    monkeypatch.setattr("freellmpool.cli.ConformanceStore", lambda **_kwargs: store)
    monkeypatch.setattr("freellmpool.cli.run_target_canaries", fake_run)

    assert (
        main(
            [
                "conformance",
                "run",
                "--providers",
                "ready",
                "--features",
                "chat,tools",
                "--max-targets",
                "1",
                "--timeout",
                "7",
                "--json",
            ]
        )
        == 0
    )

    output = json.loads(capsys.readouterr().out)
    assert captured == [("ready", "first", ("chat", "tools"), 7.0)]
    assert output == [
        {
            "provider": "ready",
            "model": "first",
            "features": {
                "chat": {"status": "pass", "classification": "verified"},
                "tools": {"status": "unsupported", "classification": "unsupported"},
            },
        }
    ]
    evidence = store.evidence(provider, "first")
    assert evidence["chat"]["status"] == "pass"
    assert evidence["tools"]["status"] == "unsupported"


def test_cli_conformance_disabled_canary_requires_one_exact_target(
    monkeypatch, capsys, tmp_path
):
    from freellmpool.cli import main
    from freellmpool.conformance import ConformanceStore

    provider = Provider(
        id="candidate",
        label="Candidate",
        adapter="openai",
        base_url="https://candidate.test/v1",
        auth="none",
        models=(Model("enabled"), Model("disabled", enabled=False)),
    )
    store = ConformanceStore(tmp_path / "conformance.json")
    captured = []

    def fake_run(provider, model, **kwargs):
        captured.append((provider.id, model, kwargs["features"]))
        return {"chat": {"status": "pass", "classification": "verified"}}

    monkeypatch.setattr("freellmpool.cli.load_catalog", lambda env=None: [provider])
    monkeypatch.setattr("freellmpool.cli.configured_providers", lambda catalog, env=None: catalog)
    monkeypatch.setattr("freellmpool.cli.ConformanceStore", lambda **_kwargs: store)
    monkeypatch.setattr("freellmpool.cli.run_target_canaries", fake_run)

    assert (
        main(
            [
                "conformance",
                "run",
                "--include-disabled",
                "--provider",
                "candidate",
                "--features",
                "chat",
            ]
        )
        == 2
    )
    assert captured == []
    assert "requires one exact --provider and --model" in capsys.readouterr().err

    assert (
        main(
            [
                "conformance",
                "run",
                "--include-disabled",
                "--provider",
                "candidate",
                "--model",
                "disabled",
                "--features",
                "chat",
                "--json",
            ]
        )
        == 0
    )
    assert captured == [("candidate", "disabled", ("chat",))]
    payload = json.loads(capsys.readouterr().out)
    assert payload == [
        {
            "provider": "candidate",
            "model": "disabled",
            "features": {"chat": {"status": "pass", "classification": "verified"}},
        }
    ]


def test_cli_conformance_normal_mode_never_selects_disabled_model(monkeypatch, capsys):
    from freellmpool.cli import main

    provider = Provider(
        id="candidate",
        label="Candidate",
        adapter="openai",
        base_url="https://candidate.test/v1",
        auth="none",
        models=(Model("disabled", enabled=False),),
    )
    monkeypatch.setattr("freellmpool.cli.load_catalog", lambda env=None: [provider])
    monkeypatch.setattr("freellmpool.cli.configured_providers", lambda catalog, env=None: catalog)
    monkeypatch.setattr(
        "freellmpool.cli.run_target_canaries",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not probe")),
    )

    assert (
        main(
            [
                "conformance",
                "run",
                "--providers",
                "candidate",
                "--model",
                "disabled",
                "--features",
                "chat",
            ]
        )
        == 3
    )
    assert "no configured provider/model matched" in capsys.readouterr().err


def test_cli_conformance_run_uses_only_catalog_allowlisted_secret_keys(
    monkeypatch, capsys, tmp_path
):
    from freellmpool.cli import main
    from freellmpool.conformance import ConformanceStore

    secret = "provider-secret-value"
    provider = Provider(
        id="ready",
        label="Ready",
        adapter="openai",
        base_url="https://ready.test/v1",
        key_env="READY_KEY",
        models=(Model("first"),),
    )
    store = ConformanceStore(tmp_path / "conformance.json")
    captured = {}

    def fake_run(provider, model, **kwargs):
        captured.update(kwargs["env"])
        return {"chat": {"status": "pass", "classification": "verified"}}

    monkeypatch.delenv("READY_KEY", raising=False)
    monkeypatch.setenv(
        "FREELLMPOOL_CONFORMANCE_KEYS_JSON",
        json.dumps({"READY_KEY": secret, "NOT_IN_CATALOG": "must-not-be-imported"}),
    )
    monkeypatch.setattr("freellmpool.cli.load_catalog", lambda env=None: [provider])
    monkeypatch.setattr("freellmpool.cli.ConformanceStore", lambda **_kwargs: store)
    monkeypatch.setattr("freellmpool.cli.run_target_canaries", fake_run)

    assert main(["conformance", "run", "--features", "chat", "--json"]) == 0
    output = capsys.readouterr()
    assert captured["READY_KEY"] == secret
    assert "NOT_IN_CATALOG" not in captured
    assert "FREELLMPOOL_CONFORMANCE_KEYS_JSON" not in captured
    assert secret not in output.out
    assert secret not in output.err


def test_cli_conformance_status_json_reads_sanitized_store(monkeypatch, capsys, tmp_path):
    from freellmpool.cli import main
    from freellmpool.conformance import FEATURE_CHAT, STATUS_PASS, ConformanceStore

    provider = Provider(
        id="ready",
        label="Ready",
        adapter="openai",
        base_url="https://ready.test/v1",
        auth="none",
        models=(Model("first"),),
    )
    store = ConformanceStore(tmp_path / "conformance.json")
    store.record(
        provider,
        "first",
        FEATURE_CHAT,
        status=STATUS_PASS,
        classification="verified",
    )
    monkeypatch.setenv("FREELLMPOOL_CONFORMANCE_FILE", str(store.path))

    assert main(["conformance", "status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["version"] == 1
    assert payload["targets"]["ready/first"]["features"]["chat"]["status"] == "pass"


def test_cli_tokenmax_smoke(providers, env, quota, monkeypatch, capsys):
    """`freellmpool tokenmax` blasts the fake pool and prints every answer."""
    from helpers import make_post

    from freellmpool.cli import main
    from freellmpool.router import Pool

    pool = Pool(providers, quota=quota, env=env, post=make_post({}))  # all return "ok"
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["tokenmax", "capital of Australia?", "--no-synthesize"]) == 0
    out = capsys.readouterr().out
    assert "TOKENMAX" in out
    assert "###" in out  # at least one model's answer


def test_cli_tokenmax_fails_when_no_model_answers(providers, env, quota, monkeypatch, capsys):
    from helpers import make_post

    from freellmpool.cli import main
    from freellmpool.router import Pool

    post = make_post({"test": (400, {"error": "bad"})})
    pool = Pool(providers, quota=quota, env=env, post=post)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["tokenmax", "hi"]) == 4
    err = capsys.readouterr().err
    assert "alpha/alpha-small" in err  # which models failed stays visible
    assert "no model answered" in err
    assert not any("Synthesize" in str(call["body"]) for call in post.calls)


def test_cli_tokenmax_synthesizes_by_default(providers, env, quota, monkeypatch, capsys):
    from helpers import make_post

    from freellmpool.cli import main
    from freellmpool.router import Pool

    pool = Pool(providers, quota=quota, env=env, post=make_post({}))
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["tokenmax", "hi", "--max-models", "2"]) == 0
    out = capsys.readouterr().out
    assert "SYNTHESIS" in out  # the verdict is produced unless --no-synthesize


def test_cli_tokenmax_rejects_nonpositive_max_models(providers, env, quota, monkeypatch, capsys):
    from helpers import make_post

    from freellmpool.cli import main
    from freellmpool.router import Pool

    post = make_post({})
    pool = Pool(providers, quota=quota, env=env, post=post)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    for bad in ("0", "-1"):
        assert main(["tokenmax", "hi", "--no-synthesize", "--max-models", bad]) == 3
        assert "--max-models must be a positive integer" in capsys.readouterr().err
    assert post.calls == []


def test_cli_ask_passes_timeout(monkeypatch, capsys):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    captured = {}

    class FakePool:
        def ask(self, prompt, **kwargs):
            captured["prompt"] = prompt
            captured["timeout"] = kwargs["timeout"]
            return Reply(text="ok", provider_id="fake", model="fake-model", raw={})

    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: FakePool()))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["ask", "hello", "--timeout", "12.5"]) == 0

    assert captured == {"prompt": "hello", "timeout": 12.5}
    assert capsys.readouterr().out.strip() == "ok"


def test_cli_roles_lists_role_presets(capsys):
    from freellmpool.cli import main

    assert main(["roles"]) == 0

    out = capsys.readouterr().out
    assert "Available roles:" in out
    assert "coder" in out
    assert "critic" in out
    assert "second-opinion" in out


def test_cli_ask_role_applies_role_defaults(monkeypatch, capsys):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    captured = {}

    class FakePool:
        def ask(self, prompt, **kwargs):
            captured.update(kwargs)
            return Reply(text="ok", provider_id="fake", model="fake-model", raw={})

    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: FakePool()))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["ask", "hello", "--role", "coder"]) == 0

    assert captured["routing"] == "quality"
    assert captured["max_tokens"] == 2048
    assert "programmer" in captured["system"].lower()
    assert capsys.readouterr().out.strip() == "ok"


def test_cli_explicit_task_beats_role_task_default(monkeypatch, capsys):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    captured = {}

    class FakePool:
        def ask(self, prompt, **kwargs):
            captured.update(kwargs)
            return Reply(text="ok", provider_id="fake", model="fake-model", raw={})

    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: FakePool()))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert (
        main(
            [
                "ask",
                "Read this Markdown",
                "--role",
                "grounded-reader",
                "--task",
                "general",
            ]
        )
        == 0
    )

    assert captured["task"] == "general"
    assert capsys.readouterr().out.strip() == "ok"


def test_cli_grounded_reader_role_passes_its_task_default(monkeypatch, capsys):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    captured = {}

    class FakePool:
        def ask(self, prompt, **kwargs):
            captured.update(kwargs)
            return Reply(text="ok", provider_id="fake", model="fake-model", raw={})

    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: FakePool()))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["ask", "Read this", "--role", "grounded-reader"]) == 0
    assert captured["task"] == "grounded-reading"
    assert capsys.readouterr().out.strip() == "ok"


def test_cli_ask_second_opinion_prints_two_answers(providers, env, quota, monkeypatch, capsys):
    from helpers import make_post

    from freellmpool.cli import main
    from freellmpool.router import Pool

    pool = Pool(providers, quota=quota, env=env, post=make_post({}))
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["ask", "compare these options", "--second-opinion", "--opinions", "2"]) == 0

    out = capsys.readouterr().out
    assert "second opinion panel" in out
    assert out.count("###") >= 2


def test_cli_ask_second_opinion_can_synthesize(providers, env, quota, monkeypatch, capsys):
    from helpers import make_post

    from freellmpool.cli import main
    from freellmpool.router import Pool

    pool = Pool(providers, quota=quota, env=env, post=make_post({}))
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["ask", "compare these options", "--second-opinion", "--opinions", "2", "--synthesize"]) == 0

    out = capsys.readouterr().out
    assert "### synthesis" in out
    assert out.count("###") >= 3


def test_cli_second_opinion_role_uses_panel(providers, env, quota, monkeypatch, capsys):
    from helpers import make_post

    from freellmpool.cli import main
    from freellmpool.router import Pool

    pool = Pool(providers, quota=quota, env=env, post=make_post({}))
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["ask", "compare these options", "--role", "second-opinion", "--opinions", "2"]) == 0

    out = capsys.readouterr().out
    assert "second opinion panel" in out
    assert out.count("###") >= 2


def test_cli_ask_routing_override_beats_role(monkeypatch):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    captured = {}

    class FakePool:
        def ask(self, prompt, **kwargs):
            captured.update(kwargs)
            return Reply(text="ok", provider_id="fake", model="fake-model", raw={})

    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: FakePool()))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["ask", "hello", "--role", "coder", "--routing", "fast"]) == 0

    assert captured["routing"] == "fast"


def test_cli_ask_routing_auto_beats_role_with_pool_default(monkeypatch):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    captured = {}

    class FakePool:
        def ask(self, prompt, **kwargs):
            captured.update(kwargs)
            return Reply(text="ok", provider_id="fake", model="fake-model", raw={})

    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: FakePool()))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["ask", "hello", "--role", "coder", "--routing", "auto"]) == 0

    assert captured["routing"] is None


def test_cli_ask_without_routing_keeps_pool_default(monkeypatch):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    captured = {}

    class FakePool:
        def ask(self, prompt, **kwargs):
            captured.update(kwargs)
            return Reply(text="ok", provider_id="fake", model="fake-model", raw={})

    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: FakePool()))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["ask", "hello"]) == 0

    assert captured["routing"] is None
    assert captured["max_tokens"] == 1024
    assert captured["temperature"] == 0.0


def test_cli_ask_unknown_role_lists_valid_roles(monkeypatch, capsys):
    from freellmpool.cli import main

    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["ask", "hello", "--role", "missing-role"]) == 2

    err = capsys.readouterr().err
    assert "unknown role 'missing-role'" in err
    assert "Available roles:" in err
    assert "coder" in err


def test_cli_ask_verbose_identifies_replay_without_claiming_new_savings(
    monkeypatch, capsys, providers, quota, env, tmp_path,
):
    from helpers import make_post

    from freellmpool.cache import Cache
    from freellmpool.cli import main
    from freellmpool.router import Pool

    post = make_post({})
    pool = Pool(
        providers[:1], quota=quota, env=env, post=post,
        cache=Cache(ttl=60, path=tmp_path / "reply.db"),
    )
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")
    args = ["ask", "hello", "--model", "alpha/alpha-small", "--verbose"]
    assert main(args) == 0
    fresh = capsys.readouterr()
    assert main(args) == 0
    replay = capsys.readouterr()
    assert len(post.calls) == 1 and fresh.out == replay.out == "ok\n"
    assert "served by alpha/alpha-small" in fresh.err and "estimated" in fresh.err
    assert "cache" in replay.err.lower() and "alpha/alpha-small" in replay.err
    assert "estimated" not in replay.err


def test_cli_ask_role_with_explicit_model_keeps_verbose_provenance(monkeypatch, capsys):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    captured = {}

    class FakePool:
        providers = [SimpleNamespace(id="alpha", models=())]

        def ask(self, prompt, **kwargs):
            captured.update(kwargs)
            return Reply(text="ok", provider_id="alpha", model="alpha-small", raw={})

    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: FakePool()))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["ask", "hello", "--role", "coder", "--model", "alpha/alpha-small", "-v"]) == 0

    assert captured["providers"] == ["alpha"]
    assert captured["model"] == "alpha-small"
    err = capsys.readouterr().err
    assert "served by alpha/alpha-small" in err


def _pin_only_pool(quota, post):
    from freellmpool.router import Pool

    providers = [
        Provider(
            id="plugin",  # registered by a plugin, so absent from the packaged catalog
            label="Plugin",
            adapter="openai",
            base_url="https://plugin.test/v1",
            auth="none",
            models=(Model("custom", auto=False),),
        ),
        Provider(
            id="local_test",
            label="Local",
            adapter="openai",
            base_url="http://127.0.0.1:9/v1",
            auth="none",
            models=(Model("gpt-oss:20b", auto=False),),  # looks like an OpenAI alias
        ),
    ]
    return Pool(providers, quota=quota, env={}, post=post)


def test_cli_ask_pins_resolve_against_the_constructed_pool(quota, monkeypatch, capsys):
    """Pins advertised by `models` and `local import` must run as printed."""
    from helpers import make_post

    from freellmpool.cli import main
    from freellmpool.router import Pool

    post = make_post({})
    pool = _pin_only_pool(quota, post)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    for argv in (
        ["ask", "hi", "--model", "plugin/custom"],
        ["ask", "hi", "--providers", "local_test", "--model", "gpt-oss:20b"],
        ["ask", "hi", "--model", "local_test/gpt-oss:20b"],
    ):
        assert main(argv) == 0, capsys.readouterr().err
    served = [(call["url"].split("/")[2], call["body"]["model"]) for call in post.calls]
    assert served == [
        ("plugin.test", "custom"),
        ("127.0.0.1:9", "gpt-oss:20b"),
        ("127.0.0.1:9", "gpt-oss:20b"),
    ]


def test_cli_ask_named_provider_keeps_a_slash_model_literal(quota, monkeypatch, capsys):
    """`--providers requesty --model nvidia/x` must not be re-split onto provider nvidia."""
    from helpers import make_post

    from freellmpool.cli import main
    from freellmpool.router import Pool

    providers = [
        Provider(
            id="requesty",
            label="Requesty",
            adapter="openai",
            base_url="https://requesty.test/v1",
            auth="none",
            models=(Model("nvidia/muse-glimmer-30b"),),
        ),
        Provider(
            id="nvidia",
            label="NVIDIA",
            adapter="openai",
            base_url="https://nvidia.test/v1",
            auth="none",
            models=(Model("muse-glimmer-30b"),),
        ),
    ]
    post = make_post({})
    pool = Pool(providers, quota=quota, env={}, post=post)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    argv = ["ask", "hi", "--providers", "requesty", "--model", "nvidia/muse-glimmer-30b"]
    assert main(argv) == 0, capsys.readouterr().err
    served = [(call["url"].split("/")[2], call["body"]["model"]) for call in post.calls]
    assert served == [("requesty.test", "nvidia/muse-glimmer-30b")]


def test_cli_tokenmax_passes_timeout(monkeypatch):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    captured = {}
    fake_pool = SimpleNamespace(providers=[object()])

    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: fake_pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")
    monkeypatch.setattr(
        "freellmpool.tokenmax.select_targets",
        lambda pool, messages, max_models, *, routing=None, max_tokens=None: ([SimpleNamespace()], 1),
    )

    def fake_fan_out(pool, messages, picks, *, max_tokens, timeout, progress=None, finish_reasons=None):
        captured["timeout"] = timeout
        captured["max_tokens"] = max_tokens
        return [("fake/model", "ok")], []

    monkeypatch.setattr("freellmpool.tokenmax.fan_out", fake_fan_out)

    assert main(["tokenmax", "hello", "--timeout", "7.25", "--no-synthesize"]) == 0

    assert captured == {"timeout": 7.25, "max_tokens": 400}


def test_cli_tokenmax_passes_timeout_to_synthesis(monkeypatch, capsys):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    captured = {}
    fake_pool = SimpleNamespace(providers=[object()])

    def fake_chat(messages, **kwargs):
        captured["timeout"] = kwargs["timeout"]
        captured["messages"] = messages
        return Reply(text="summary", provider_id="fake", model="synth-model", raw={})

    fake_pool.chat = fake_chat
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: fake_pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")
    monkeypatch.setattr(
        "freellmpool.tokenmax.select_targets",
        lambda pool, messages, max_models, *, routing=None, max_tokens=None: ([SimpleNamespace()], 1),
    )
    monkeypatch.setattr(
        "freellmpool.tokenmax.fan_out",
        lambda pool, messages, picks, *, max_tokens, timeout, progress=None, finish_reasons=None: (
            [("fake/model", "answer")],
            [],
        ),
    )

    assert main(["tokenmax", "hello", "--timeout", "11.5"]) == 0

    assert captured["timeout"] == 11.5
    assert "answer" in captured["messages"][0]["content"]
    assert "SYNTHESIS" in capsys.readouterr().out


def test_tokenmax_fan_out_passes_timeout_to_pool_chat():
    from freellmpool.tokenmax import fan_out

    captured = {}
    target = SimpleNamespace(provider=SimpleNamespace(id="fake"), model="model-a")

    class FakePool:
        def chat(self, messages, **kwargs):
            captured["messages"] = messages
            captured["timeout"] = kwargs["timeout"]
            return Reply(text="ok", provider_id="fake", model="model-a", raw={})

    answered, failed = fan_out(
        FakePool(),
        [{"role": "user", "content": "hello"}],
        [target],
        max_tokens=50,
        timeout=3.5,
    )

    assert answered == [("fake/model-a", "ok")]
    assert failed == []
    assert captured == {
        "messages": [{"role": "user", "content": "hello"}],
        "timeout": 3.5,
    }


def test_strip_fenced_json():
    assert _strip_fences('```json\n{"a": 1}\n```') == '{"a": 1}'


def test_strip_bare_fence():
    assert _strip_fences("```\nhello\n```") == "hello"


def test_cli_capacity_status_smoke(monkeypatch, capsys):
    from freellmpool.cli import main

    monkeypatch.setenv("FREELLMPOOL_KEYS_PATH", "/tmp/freellmpool-test-missing-keys.toml")
    assert main(["capacity", "status", "--target", "1", "--no-catalog-sync"]) == 0
    out = capsys.readouterr().out
    assert "LLM capacity:" in out


def test_cli_capacity_status_is_cache_first_and_refresh_is_explicit(
    tmp_path, monkeypatch, capsys
):
    from freellmpool.cli import main

    calls = []
    monkeypatch.setenv("FREELLMPOOL_KEYS_PATH", str(tmp_path / "missing-keys.toml"))
    monkeypatch.setattr("freellmpool.catalog.load_external_catalog", lambda: [])

    def sync_external_catalog(*, timeout):
        calls.append(timeout)
        return tmp_path / "external.json", []

    monkeypatch.setattr("freellmpool.catalog.sync_external_catalog", sync_external_catalog)

    assert main(["capacity", "status", "--target", "1"]) == 0
    assert calls == []
    assert "External catalog cache:" in capsys.readouterr().out

    assert main(["capacity", "status", "--target", "1", "--refresh"]) == 0
    assert calls == [8.0]
    assert "External catalog refreshed:" in capsys.readouterr().out


def _install_capacity_status_edge_fixture(tmp_path, monkeypatch):
    catalog = [
        Provider(
            id="keyless",
            label="Keyless",
            adapter="openai",
            base_url="https://keyless.test/v1",
            auth="none",
            models=(Model("free-model", rpd=25),),
        ),
        Provider(
            id="low",
            label="Low Quota",
            adapter="openai",
            base_url="https://low.test/v1",
            key_env="LOW_KEY",
            models=(Model("low-model", rpd=10),),
        ),
        Provider(
            id="needskey",
            label="Needs Key",
            adapter="openai",
            base_url="https://needs-key.test/v1",
            key_env="NEEDS_KEY",
            models=(Model("paid-model", rpd=50),),
        ),
    ]

    class FakeQuota:
        def snapshot(self):
            return {"low::low-model": 8}

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(tmp_path / "config.toml"))
    monkeypatch.setenv("FREELLMPOOL_KEYS_PATH", str(tmp_path / "keys.toml"))
    monkeypatch.setenv("FREELLMPOOL_QUOTA_PATH", str(tmp_path / "quota.json"))
    monkeypatch.setenv(
        "FREELLMPOOL_EXTERNAL_CATALOG_PATH",
        str(tmp_path / "provider_catalog.json"),
    )
    monkeypatch.setattr("freellmpool.cli.load_catalog", lambda env=None: catalog)
    monkeypatch.setattr("freellmpool.catalog.load_external_catalog", lambda: [])
    monkeypatch.setattr("freellmpool.key_inventory.load_inventory", lambda path=None: [])
    monkeypatch.setattr("freellmpool.capacity.QuotaStore", lambda path=None: FakeQuota())
    monkeypatch.setattr(
        "freellmpool.capacity.effective_env",
        lambda env=None: {"LOW_KEY": "set"},
    )


def test_cli_capacity_status_all_reports_quota_edges_without_local_state(
    tmp_path, monkeypatch, capsys
):
    from freellmpool.cli import main

    _install_capacity_status_edge_fixture(tmp_path, monkeypatch)

    assert main(["capacity", "status", "--all", "--target", "3", "--no-catalog-sync"]) == 0

    out = capsys.readouterr().out
    assert "LLM capacity: 1/3 healthy providers" in out
    assert "External catalog cache: 0 providers" in out
    assert "Warning: 1 provider(s) are near quota." in out
    assert "Action recommended: add 2 provider(s)." in out
    assert "healthy     keyless" in out
    assert "low_quota   low" in out
    assert "missing     needskey" in out
    assert "used=0/25" in out
    assert "used=8/10" in out
    assert "key=keyless" in out
    assert "key=LOW_KEY" in out
    assert "key=NEEDS_KEY" in out


def test_cli_doctor_smoke(tmp_path, monkeypatch, capsys):
    from freellmpool.cli import main

    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(tmp_path / "config.toml"))
    monkeypatch.setenv("FREELLMPOOL_QUOTA_PATH", str(tmp_path / "quota.json"))
    monkeypatch.setenv("FREELLMPOOL_CACHE_PATH", str(tmp_path / "cache.db"))
    monkeypatch.setenv("FREELLMPOOL_EXTERNAL_CATALOG_PATH", str(tmp_path / "external.json"))

    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "freellmpool" in out
    assert "providers:" in out
    assert "catalog: ok" in out


def test_cli_doctor_uses_effective_config_without_disclosing_secrets(
    tmp_path, monkeypatch, capsys
):
    from freellmpool.cli import main

    secret = "doctor-provider-secret"
    config = tmp_path / "config.toml"
    config.write_text(
        f'[keys]\nDOCTOR_API_KEY = "{secret}"\n[settings]\ncache_ttl = 17\n',
        encoding="utf-8",
    )
    catalog = [
        Provider(
            id="doctor",
            label="Doctor",
            adapter="openai",
            base_url="https://doctor.test/v1",
            key_env="DOCTOR_API_KEY",
            models=(Model("doctor-model"),),
        )
    ]
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(config))
    monkeypatch.setenv("FREELLMPOOL_QUOTA_PATH", str(tmp_path / "quota.json"))
    monkeypatch.setenv("FREELLMPOOL_CACHE_PATH", str(tmp_path / "cache.db"))
    monkeypatch.setenv("FREELLMPOOL_EXTERNAL_CATALOG_PATH", str(tmp_path / "external.json"))
    monkeypatch.setattr("freellmpool.cli.load_catalog", lambda env=None: catalog)

    assert main(["doctor"]) == 0
    captured = capsys.readouterr()
    assert "providers: 1/1 configured" in captured.out
    assert "ttl=17" in captured.out
    assert secret not in captured.out
    assert secret not in captured.err


def test_cli_doctor_fails_with_sanitized_toml_location(tmp_path, monkeypatch, capsys):
    from freellmpool.cli import main

    secret = "malformed-secret-must-not-appear"
    config = tmp_path / "config.toml"
    config.write_text(f'[keys]\nGROQ_API_KEY = "{secret}\n', encoding="utf-8")
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(config))
    monkeypatch.setenv("FREELLMPOOL_QUOTA_PATH", str(tmp_path / "quota.json"))
    monkeypatch.setenv("FREELLMPOOL_CACHE_PATH", str(tmp_path / "cache.db"))
    monkeypatch.setenv("FREELLMPOOL_EXTERNAL_CATALOG_PATH", str(tmp_path / "external.json"))

    assert main(["doctor"]) == 1
    captured = capsys.readouterr()
    assert "config validation: FAIL" in captured.out
    assert "toml_syntax" in captured.out
    assert "line=" in captured.out
    assert "column=" in captured.out
    assert secret not in captured.out
    assert secret not in captured.err


def test_cli_doctor_fails_on_wrong_config_table_type_without_values(
    tmp_path, monkeypatch, capsys
):
    from freellmpool.cli import main

    config = tmp_path / "config.toml"
    config.write_text('keys = "sensitive-wrong-type-value"\n', encoding="utf-8")
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(config))
    monkeypatch.setenv("FREELLMPOOL_QUOTA_PATH", str(tmp_path / "quota.json"))
    monkeypatch.setenv("FREELLMPOOL_CACHE_PATH", str(tmp_path / "cache.db"))
    monkeypatch.setenv("FREELLMPOOL_EXTERNAL_CATALOG_PATH", str(tmp_path / "external.json"))

    assert main(["doctor"]) == 1
    captured = capsys.readouterr()
    assert "table_type" in captured.out
    assert "[keys] must be a table" in captured.out
    assert "sensitive-wrong-type-value" not in captured.out
    assert "sensitive-wrong-type-value" not in captured.err


def test_cli_keys_checklist_smoke(monkeypatch, capsys):
    from freellmpool.cli import main

    monkeypatch.setenv("FREELLMPOOL_KEYS_PATH", "/tmp/freellmpool-test-missing-keys.toml")
    assert main(["keys", "checklist", "--target", "1"]) == 0
    out = capsys.readouterr().out
    assert "healthy providers" in out or "Manual key checklist" in out


def test_cli_keys_add_confirms_fuzzy_external_match(tmp_path, monkeypatch, capsys):
    from freellmpool.cli import main

    cache = tmp_path / "provider_catalog.json"
    user_catalog = tmp_path / "providers.toml"
    config = tmp_path / "config.toml"
    inventory = tmp_path / "keys.toml"
    cache.write_text(
        '{"providers":[{"name":"Hyperbolic","baseUrl":"https://api.hyperbolic.xyz/v1",'
        '"models":[{"id":"meta-llama/Llama-3.3-70B-Instruct","modality":"Text","rateLimit":"100 RPD"}]}]}',
        encoding="utf-8",
    )
    monkeypatch.setenv("FREELLMPOOL_EXTERNAL_CATALOG_PATH", str(cache))
    monkeypatch.setenv("FREELLMPOOL_CONFIG", str(user_catalog))
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(config))
    monkeypatch.setenv("FREELLMPOOL_KEYS_PATH", str(inventory))
    answers = iter(["y", "y"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))

    assert main(["keys", "add", "Hyperbolc", "--value", "secret"]) == 0

    assert 'id = "hyperbolic"' in user_catalog.read_text()
    assert 'HYPERBOLIC_API_KEY = "secret"' in config.read_text()
    assert 'provider = "hyperbolic"' in inventory.read_text()
    assert "Imported external provider 'Hyperbolic'" in capsys.readouterr().out


def test_cli_keys_add_creates_manual_provider(tmp_path, monkeypatch):
    from freellmpool.cli import main

    user_catalog = tmp_path / "providers.toml"
    config = tmp_path / "config.toml"
    inventory = tmp_path / "keys.toml"
    monkeypatch.setenv("FREELLMPOOL_CONFIG", str(user_catalog))
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(config))
    monkeypatch.setenv("FREELLMPOOL_KEYS_PATH", str(inventory))
    monkeypatch.setattr("freellmpool.cli._load_or_sync_external_catalog", lambda: [])
    answers = iter(["y", "https://api.hyperbolic.xyz/v1", "meta-llama/Llama-3.3-70B-Instruct", "y"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))

    assert main(["keys", "add", "Hyperbolic", "--value", "secret"]) == 0

    assert 'id = "hyperbolic"' in user_catalog.read_text()
    assert 'name = "meta-llama/Llama-3.3-70B-Instruct"' in user_catalog.read_text()
    assert 'HYPERBOLIC_API_KEY = "secret"' in config.read_text()


def test_cli_keys_add_cloudflare_prompts_for_account_id(tmp_path, monkeypatch, capsys):
    from freellmpool.cli import main
    from freellmpool.config import effective_env, load_catalog

    config = tmp_path / "config.toml"
    inventory = tmp_path / "keys.toml"
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(config))
    monkeypatch.setenv("FREELLMPOOL_KEYS_PATH", str(inventory))
    answers = iter(["account-123", "y"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))

    assert main(["keys", "add", "cloudflare", "--value", "token-secret"]) == 0

    text = config.read_text()
    assert 'CLOUDFLARE_API_TOKEN = "token-secret"' in text
    assert 'CLOUDFLARE_ACCOUNT_ID = "account-123"' in text
    env = effective_env({"FREELLMPOOL_CONFIG_FILE": str(config)})
    cloudflare = next(p for p in load_catalog() if p.id == "cloudflare")
    assert cloudflare.is_configured(env)
    out = capsys.readouterr().out
    assert "CLOUDFLARE_API_TOKEN, CLOUDFLARE_ACCOUNT_ID" in out
    assert "Unlocked " in out
    assert "freellmpool providers health -p cloudflare" in out
    assert "python3 -m freellmpool" not in out


def test_cli_keys_add_cloudflare_uses_existing_account_id(tmp_path, monkeypatch, capsys):
    from freellmpool.cli import main
    from freellmpool.config import effective_env, load_catalog

    config = tmp_path / "config.toml"
    inventory = tmp_path / "keys.toml"
    config.write_text(
        '[keys]\nCLOUDFLARE_API_TOKEN = "old-token"\nCLOUDFLARE_ACCOUNT_ID = "account-123"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(config))
    monkeypatch.setenv("FREELLMPOOL_KEYS_PATH", str(inventory))
    prompts = []

    def answer_confirm(prompt=""):
        prompts.append(prompt)
        return "y"

    monkeypatch.setattr("builtins.input", answer_confirm)

    assert main(["keys", "add", "cloudflare", "--value", "new-token"]) == 0

    text = config.read_text()
    assert 'CLOUDFLARE_API_TOKEN = "new-token"' in text
    assert 'CLOUDFLARE_ACCOUNT_ID = "account-123"' in text
    env = effective_env({"FREELLMPOOL_CONFIG_FILE": str(config)})
    cloudflare = next(p for p in load_catalog() if p.id == "cloudflare")
    assert cloudflare.is_configured(env)
    assert len(prompts) == 1
    assert "CLOUDFLARE_ACCOUNT_ID" not in prompts[0]
    assert "Wrote: CLOUDFLARE_API_TOKEN" in capsys.readouterr().out


def test_cli_keys_add_autodiscovers_model_when_blank(tmp_path, monkeypatch):
    from freellmpool.cli import main

    user_catalog = tmp_path / "providers.toml"
    config = tmp_path / "config.toml"
    inventory = tmp_path / "keys.toml"
    monkeypatch.setenv("FREELLMPOOL_CONFIG", str(user_catalog))
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(config))
    monkeypatch.setenv("FREELLMPOOL_KEYS_PATH", str(inventory))
    monkeypatch.setattr("freellmpool.cli._load_or_sync_external_catalog", lambda: [])
    monkeypatch.setattr(
        "freellmpool.catalog.discover_openai_models",
        lambda base_url, api_key=None, timeout=10.0: ["model-a", "model-b"],
    )
    answers = iter(["y", "https://api.example.test/v1", "", "2", "y"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))

    assert main(["keys", "add", "Example", "--value", "secret"]) == 0

    assert 'id = "example"' in user_catalog.read_text()
    assert 'name = "model-b"' in user_catalog.read_text()
    assert 'EXAMPLE_API_KEY = "secret"' in config.read_text()


def test_cli_providers_health_smoke(monkeypatch, capsys):
    from freellmpool.cli import main

    monkeypatch.setattr(
        "freellmpool.cli.cmd_providers_health",
        lambda args: print("health smoke") or 0,
    )
    assert main(["providers", "health"]) == 0
    assert "health smoke" in capsys.readouterr().out


def test_dashboard_contains_capacity():
    """The unified shell renders capacity from the authenticated inventory."""
    from freellmpool.proxy import _browser_shell_html

    html = _browser_shell_html()
    assert "healthy providers" in html
    assert "Provider capacity" in html
    assert "protectedFetch('/v1/providers'" in html


# -- WU-001 tailnet CLI ---------------------------------------------------


class _FakePool:
    """Minimal stand-in for freellmpool.cli.Pool used by the proxy/serve tests.

    The real Pool has many surface methods; these tests only exercise
    the start/stop path (and `flush` + `stats_snapshot` on Ctrl-C).
    Anything that would reach the network is intercepted at the
    `freellmpool.proxy.serve` seam, so this fake can be empty.
    """

    def __init__(self, providers=None):
        # Default to a single fake provider so the "no providers
        # configured" guard in cmd_proxy doesn't fire. Tests that need
        # an empty pool pass `providers=[]` explicitly.
        if providers is None:
            providers = [SimpleNamespace(id="fake", label="Fake", models=[SimpleNamespace(enabled=True)])]
        self.providers = list(providers)
        self.quota = SimpleNamespace(flush=lambda: None)
        self.flush_calls = 0
        self.stats_snapshot = lambda: {
            "requests": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
        }

    @classmethod
    def from_default_config(cls):
        return cls()

    def flush(self):
        self.flush_calls += 1


def _patch_pool(monkeypatch, providers=None):
    """Replace Pool.from_default_config with a controllable fake."""
    pool = _FakePool(providers)
    monkeypatch.setattr(
        "freellmpool.cli.Pool", SimpleNamespace(from_default_config=lambda: pool)
    )
    return pool


def _patch_serve(monkeypatch, captured=None):
    """Replace proxy.serve with a fake that records host/port/key and short-circuits."""
    class FakeServer:
        def __init__(self, pool, host="127.0.0.1", port=8080, api_key=None):
            if captured is not None:
                captured["host"] = host
                captured["port"] = port
                captured["api_key"] = api_key
            self.pool = pool

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    monkeypatch.setattr("freellmpool.proxy.serve", FakeServer)



def test_cli_tailnet_status_usable(monkeypatch, capsys):
    from freellmpool import tailnet
    from freellmpool.cli import main

    monkeypatch.setattr(tailnet.shutil, "which", lambda _: "/usr/bin/tailscale")
    monkeypatch.setattr(
        tailnet,
        "detect_tailnet",
        lambda *, binary=None, runner=tailnet._run_tailscale, timeout=4.0: tailnet.TailnetStatus(
            state=tailnet.STATE_USABLE, ipv4="100.64.0.5", raw="100.64.0.5\n",
        ),
    )

    assert main(["tailnet", "status"]) == 0
    out = capsys.readouterr().err
    assert "usable" in out
    assert "100.64.0.5" in out
    assert "tailnet serve" in out  # next-step hint


def test_cli_tailnet_status_cli_missing(monkeypatch, capsys):
    from freellmpool import tailnet
    from freellmpool.cli import main

    monkeypatch.setattr(tailnet.shutil, "which", lambda _: None)
    assert main(["tailnet", "status"]) == 1
    out = capsys.readouterr().err
    assert "missing" in out.lower()
    assert "127.0.0.1" in out  # fallback hint


def test_cli_tailnet_status_logged_out(monkeypatch, capsys):
    from freellmpool import tailnet
    from freellmpool.cli import main

    monkeypatch.setattr(
        tailnet,
        "detect_tailnet",
        lambda *, binary=None, runner=tailnet._run_tailscale, timeout=4.0: tailnet.TailnetStatus(
            state=tailnet.STATE_LOGGED_OUT,
            detail="`tailscale` is not logged in. Run `tailscale up`.",
        ),
    )

    assert main(["tailnet", "status"]) == 1
    out = capsys.readouterr().err
    assert "logged out" in out.lower()


def test_cli_tailnet_status_malformed(monkeypatch, capsys):
    from freellmpool import tailnet
    from freellmpool.cli import main

    monkeypatch.setattr(
        tailnet,
        "detect_tailnet",
        lambda *, binary=None, runner=tailnet._run_tailscale, timeout=4.0: tailnet.TailnetStatus(
            state=tailnet.STATE_MALFORMED,
            raw="192.168.1.42\n",
            detail="`tailscale ip -4` output did not contain a 100.64.0.0/10 address (saw: 192.168.1.42).",
        ),
    )

    assert main(["tailnet", "status"]) == 1
    out = capsys.readouterr().err
    assert "malformed" in out.lower()
    assert "192.168.1.42" in out  # echoed for debug


def test_cli_tailnet_serve_dry_run_uses_detected_ip(monkeypatch, capsys):
    from freellmpool import tailnet
    from freellmpool.cli import main

    monkeypatch.setattr(tailnet.shutil, "which", lambda _: "/usr/bin/tailscale")
    monkeypatch.setattr(
        tailnet,
        "detect_tailnet",
        lambda *, binary=None, runner=tailnet._run_tailscale, timeout=4.0: tailnet.TailnetStatus(
            state=tailnet.STATE_USABLE, ipv4="100.64.0.5", raw="100.64.0.5\n",
        ),
    )

    assert main(["tailnet", "serve", "--dry-run", "--port", "9999"]) == 0
    out = capsys.readouterr().err
    assert "dry run" in out.lower()
    assert "100.64.0.5" in out
    assert "9999" in out
    assert "OPENAI_BASE_URL=http://100.64.0.5:9999/v1" in out
    assert "FREELLMPOOL_BASE_URL=http://100.64.0.5:9999/v1" in out
    # Dry-run must NOT print the real session token.
    assert "<session-token-printed-on-real-run>" in out
    assert "OPENAI_API_KEY='<session-token-printed-on-real-run>'" in out
    assert "OPENAI_API_KEY=anything" not in out


def test_cli_tailnet_serve_refuses_when_tailscale_missing(monkeypatch, capsys):
    from freellmpool import tailnet
    from freellmpool.cli import main

    monkeypatch.setattr(tailnet.shutil, "which", lambda _: None)
    assert main(["tailnet", "serve", "--port", "8080"]) == 3
    err = capsys.readouterr().err
    # The exact wording is part of the user contract: tell the user the
    # CLI is missing and that the loopback proxy still works.
    assert "tailscale" in err.lower()
    assert "loopback" in err.lower() or "127.0.0.1" in err
    # Refuses without leaking any API keys.
    assert "API_KEY" not in err
    assert "Bearer" not in err


def test_cli_tailnet_serve_generates_session_token_when_no_key(monkeypatch, capsys):
    """An interactive run shows its generated key once, outside setup hints."""
    import sys

    from freellmpool import tailnet
    from freellmpool.cli import main

    monkeypatch.setattr(tailnet.shutil, "which", lambda _: "/usr/bin/tailscale")
    monkeypatch.setattr(
        tailnet,
        "detect_tailnet",
        lambda *, binary=None, runner=tailnet._run_tailscale, timeout=4.0: tailnet.TailnetStatus(
            state=tailnet.STATE_USABLE, ipv4="100.64.0.5", raw="100.64.0.5\n",
        ),
    )
    captured = {}
    _patch_pool(monkeypatch)
    _patch_serve(monkeypatch, captured=captured)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)

    assert main(["tailnet", "serve", "--port", "1234"]) == 0
    out = capsys.readouterr().err
    assert "session proxy key" in out.lower()
    assert "100.64.0.5" in out
    assert "1234" in out
    assert out.count(captured["api_key"]) == 1
    assert "OPENAI_API_KEY='<session-token-shown-above>'" in out
    assert "OPENAI_API_KEY=anything" not in out
    # No provider API keys appear in the output.
    assert "GROQ_API_KEY" not in out
    assert "ALPHA_KEY" not in out
    assert "BETA_KEY" not in out


def test_cli_tailnet_serve_refuses_generated_key_without_tty(monkeypatch, capsys):
    """Redirected stderr must never receive an auto-generated bearer key."""
    import sys

    from freellmpool import tailnet
    from freellmpool.cli import main

    monkeypatch.setattr(tailnet.shutil, "which", lambda _: "/usr/bin/tailscale")
    monkeypatch.setattr(
        tailnet,
        "detect_tailnet",
        lambda *, binary=None, runner=tailnet._run_tailscale, timeout=4.0: tailnet.TailnetStatus(
            state=tailnet.STATE_USABLE, ipv4="100.64.0.5", raw="100.64.0.5\n",
        ),
    )
    monkeypatch.setattr(tailnet, "generate_session_token", lambda: "generated-secret")
    monkeypatch.setattr(sys.stderr, "isatty", lambda: False)
    captured = {}
    _patch_pool(monkeypatch)
    _patch_serve(monkeypatch, captured=captured)

    assert main(["tailnet", "serve", "--port", "1234"]) == 2
    out = capsys.readouterr().err
    assert "non-interactive" in out.lower()
    assert "--api-key" in out
    assert "FREELLMPOOL_PROXY_KEY" in out
    assert "generated-secret" not in out
    assert captured == {}


def test_cli_tailnet_serve_uses_explicit_api_key_without_generating(monkeypatch, capsys):
    """If the user supplies --api-key, no new session token is generated."""
    from freellmpool import tailnet
    from freellmpool.cli import main

    monkeypatch.setattr(tailnet.shutil, "which", lambda _: "/usr/bin/tailscale")
    monkeypatch.setattr(
        tailnet,
        "detect_tailnet",
        lambda *, binary=None, runner=tailnet._run_tailscale, timeout=4.0: tailnet.TailnetStatus(
            state=tailnet.STATE_USABLE, ipv4="100.64.0.5", raw="100.64.0.5\n",
        ),
    )
    captured = {}
    _patch_pool(monkeypatch)
    _patch_serve(monkeypatch, captured=captured)

    assert main(["tailnet", "serve", "--port", "1234", "--api-key", "user-supplied-key"]) == 0
    out = capsys.readouterr().err
    # The user-supplied key is forwarded to the server, but not echoed in the banner.
    assert captured["api_key"] == "user-supplied-key"
    assert "session proxy key" not in out.lower()  # no auto-generated token
    # The token *value* itself must not appear in the banner.
    assert "user-supplied-key" not in out
    assert "OPENAI_API_KEY='<your-proxy-key>'" in out


def test_cli_tailnet_secret_never_enters_setup_formatter(monkeypatch, capsys):
    from freellmpool import tailnet
    from freellmpool.cli import main

    monkeypatch.setattr(tailnet.shutil, "which", lambda _: "/usr/bin/tailscale")
    monkeypatch.setattr(
        tailnet,
        "detect_tailnet",
        lambda *, binary=None, runner=tailnet._run_tailscale, timeout=4.0: tailnet.TailnetStatus(
            state=tailnet.STATE_USABLE, ipv4="100.64.0.5", raw="100.64.0.5\n",
        ),
    )
    formatter_calls = []
    monkeypatch.setattr(
        tailnet,
        "format_setup_hints",
        lambda **kwargs: formatter_calls.append(kwargs) or "safe setup block\n",
    )
    captured = {}
    _patch_pool(monkeypatch)
    _patch_serve(monkeypatch, captured=captured)

    assert main(["tailnet", "serve", "--api-key", "sentinel-proxy-secret"]) == 0
    assert captured["api_key"] == "sentinel-proxy-secret"
    assert len(formatter_calls) == 1
    assert set(formatter_calls[0]) == {"base_url", "auth_enabled", "token_label"}
    assert formatter_calls[0]["auth_enabled"] is True
    assert formatter_calls[0]["token_label"] is tailnet.SetupTokenLabel.YOUR_PROXY_KEY
    assert "sentinel-proxy-secret" not in repr(formatter_calls[0])
    assert "sentinel-proxy-secret" not in capsys.readouterr().err


def test_cli_tailnet_serve_refuses_allow_lan_without_auth(monkeypatch, capsys):
    """`--allow-lan` on a LAN host still requires auth or --allow-no-auth."""
    from freellmpool import tailnet
    from freellmpool.cli import main

    # Simulate Tailscale reporting a LAN address (rare but possible with
    # subnet routers, exit nodes, or a forked tailscale). The CLI should
    # still refuse without --allow-lan + auth.
    monkeypatch.setattr(tailnet.shutil, "which", lambda _: "/usr/bin/tailscale")
    monkeypatch.setattr(
        tailnet,
        "detect_tailnet",
        lambda *, binary=None, runner=tailnet._run_tailscale, timeout=4.0: tailnet.TailnetStatus(
            state=tailnet.STATE_USABLE, ipv4="100.64.0.5", raw="100.64.0.5\n",
        ),
    )
    # Force the bind-safety check to fail by pretending 100.64.0.5 isn't a
    # tailnet host (e.g. a unit test for the LAN branch).
    monkeypatch.setattr(tailnet, "is_tailnet_host", lambda host: False)

    assert main(["tailnet", "serve", "--port", "1234", "--api-key", "k"]) == 2
    out = capsys.readouterr().err
    assert "--allow-lan" in out


def test_cli_tailnet_connect_prints_client_setup(monkeypatch, capsys):
    from freellmpool.cli import main

    assert main(["tailnet", "connect", "laptop.tailnet.local", "--port", "7777"]) == 0
    out = capsys.readouterr().err
    assert "OpenAI-compatible base URL" in out
    assert "http://laptop.tailnet.local:7777/v1" in out
    assert "FREELLMPOOL_BASE_URL=http://laptop.tailnet.local:7777/v1" in out
    assert "OPENAI_BASE_URL=http://laptop.tailnet.local:7777/v1" in out
    assert "ANTHROPIC_BASE_URL=http://laptop.tailnet.local:7777" in out
    # Never leaks any provider API keys.
    assert "GROQ_API_KEY" not in out
    assert "OPENAI_API_KEY='<proxy-key-from-server>'" in out
    assert "ANTHROPIC_API_KEY='<proxy-key-from-server>'" in out
    assert "OPENAI_API_KEY=anything" not in out


def test_cli_proxy_tailnet_alias_delegates_to_tailnet_serve(monkeypatch, capsys):
    """`freellmpool proxy --tailnet` must use the same safety logic as `tailnet serve`."""
    from freellmpool import tailnet
    from freellmpool.cli import main

    monkeypatch.setattr(tailnet.shutil, "which", lambda _: "/usr/bin/tailscale")
    monkeypatch.setattr(
        tailnet,
        "detect_tailnet",
        lambda *, binary=None, runner=tailnet._run_tailscale, timeout=4.0: tailnet.TailnetStatus(
            state=tailnet.STATE_USABLE, ipv4="100.64.0.5", raw="100.64.0.5\n",
        ),
    )
    captured = {}
    _patch_pool(monkeypatch)
    _patch_serve(monkeypatch, captured=captured)

    assert main(["proxy", "--tailnet", "--port", "4242", "--api-key", "abc"]) == 0
    out = capsys.readouterr().err
    assert "100.64.0.5" in out
    assert "4242" in out
    # The alias uses the same banner wording as `tailnet serve`.
    assert "Tailnet" in out
    # The alias must bind to the detected Tailnet IP (not 127.0.0.1).
    assert captured["host"] == "100.64.0.5"
    assert captured["api_key"] == "abc"


def test_cli_proxy_tailnet_alias_refuses_missing_tailscale(monkeypatch, capsys):
    """`proxy --tailnet` should not silently fall back to loopback when tailscale is missing."""
    from freellmpool import tailnet
    from freellmpool.cli import main

    monkeypatch.setattr(tailnet.shutil, "which", lambda _: None)
    assert main(["proxy", "--tailnet", "--port", "8080"]) == 3
    out = capsys.readouterr().err
    assert "tailscale" in out.lower()
    assert "127.0.0.1" in out  # the fallback hint to use loopback


def test_cli_proxy_refuses_unsafe_non_loopback_bind(monkeypatch, capsys):
    """`proxy` on a non-loopback, non-Tailnet host without --allow-lan must refuse."""
    from freellmpool.cli import main

    # No providers needed — the safety check fires before pool construction.
    assert main(["proxy", "--host", "192.168.1.10", "--port", "8080"]) == 2
    out = capsys.readouterr().err
    assert "--allow-lan" in out
    assert "192.168.1.10" in out


def test_cli_proxy_refuses_unsafe_bind_before_missing_provider_error(monkeypatch, capsys):
    """Safety errors should be shown even on machines with no configured providers."""
    from freellmpool.cli import main

    _patch_pool(monkeypatch, providers=[])

    assert main(["proxy", "--host", "192.168.1.10", "--port", "8080"]) == 2
    out = capsys.readouterr().err
    assert "--allow-lan" in out
    assert "no providers configured" not in out


def test_cli_proxy_allows_unsafe_bind_with_allow_lan_and_key(monkeypatch, capsys):
    """`proxy --host 192.168.1.10 --allow-lan --api-key K` should reach the server."""
    from freellmpool.cli import main

    captured = {}
    formatter_calls = []
    from freellmpool import tailnet

    monkeypatch.setattr(
        tailnet,
        "format_setup_hints",
        lambda **kwargs: formatter_calls.append(kwargs) or "safe setup block\n",
    )
    _patch_pool(monkeypatch)
    _patch_serve(monkeypatch, captured=captured)

    assert main(
        [
            "proxy",
            "--host",
            "192.168.1.10",
            "--port",
            "8080",
            "--allow-lan",
            "--api-key",
            "sentinel-lan-proxy-secret",
        ]
    ) == 0
    assert captured == {
        "host": "192.168.1.10",
        "port": 8080,
        "api_key": "sentinel-lan-proxy-secret",
    }
    assert len(formatter_calls) == 1
    assert set(formatter_calls[0]) == {"base_url", "auth_enabled", "token_label"}
    assert formatter_calls[0]["auth_enabled"] is True
    assert formatter_calls[0]["token_label"] is tailnet.SetupTokenLabel.YOUR_PROXY_KEY
    assert "sentinel-lan-proxy-secret" not in repr(formatter_calls[0])


def test_cli_proxy_loopback_no_key_unchanged(monkeypatch, capsys):
    """Backward compat: `freellmpool proxy` on loopback with no key still works."""
    from freellmpool import tailnet
    from freellmpool.cli import main

    # The is_loopback_host check must allow 127.0.0.1 even with no key.
    assert tailnet.is_loopback_host("127.0.0.1") is True

    captured = {}
    pool = _patch_pool(monkeypatch)
    _patch_serve(monkeypatch, captured=captured)

    assert main(["proxy"]) == 0  # default host 127.0.0.1, no api key
    out = capsys.readouterr().err
    assert "127.0.0.1" in out
    # No "WARNING" loopback backstop message.
    assert "WARNING" not in out
    assert captured["host"] == "127.0.0.1"
    assert captured["api_key"] is None
    assert pool.flush_calls == 1


def test_cli_playground_probe_is_data_free_and_does_not_follow_redirects(
    monkeypatch, capsys
):
    """The public shell probe must never attach or redirect a proxy bearer token."""
    import urllib.request

    from freellmpool.cli import main

    secret = "sentinel-playground-proxy-secret"
    monkeypatch.setenv("FREELLMPOOL_PROXY_KEY", secret)
    captured = {}

    class _Response:
        status = 200
        headers = {"Content-Type": "text/html; charset=utf-8"}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class _Opener:
        def open(self, request, *, timeout):
            captured["request"] = request
            captured["timeout"] = timeout
            return _Response()

    def _build_opener(*handlers):
        captured["handlers"] = handlers
        return _Opener()

    monkeypatch.setattr(urllib.request, "build_opener", _build_opener)
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("default redirect-following opener used")
        ),
    )

    assert main(["playground", "--port", "8181"]) == 0
    output = capsys.readouterr()
    assert output.out.strip() == "http://127.0.0.1:8181/playground"
    assert secret not in output.out + output.err
    assert captured["request"].get_header("Authorization") is None
    assert captured["timeout"] == 1.5
    assert captured["handlers"]
    redirect_handler = captured["handlers"][0]
    assert isinstance(redirect_handler, urllib.request.HTTPRedirectHandler)
    assert redirect_handler.redirect_request(None, None, 302, "", {}, "https://evil.invalid") is None


def test_cli_conformance_run_reports_an_unsaveable_store_without_a_traceback(
    monkeypatch, capsys, tmp_path
):
    from freellmpool.cli import main
    from freellmpool.conformance import ConformanceStore

    provider = Provider(
        id="ready",
        label="Ready",
        adapter="openai",
        base_url="https://ready.test/v1",
        auth="none",
        models=(Model("first"),),
    )
    store = ConformanceStore(tmp_path / "conformance.json")

    def unreadable(*args, **kwargs):
        raise PermissionError(13, "Permission denied")

    store.record(provider, "first", "chat", status="pass", classification="verified")
    prior = store.path.read_bytes()
    monkeypatch.setattr(store, "_save", unreadable)
    monkeypatch.setattr("freellmpool.cli.load_catalog", lambda env=None: [provider])
    monkeypatch.setattr("freellmpool.cli.ConformanceStore", lambda **_kwargs: store)
    monkeypatch.setattr(
        "freellmpool.cli.run_target_canaries",
        lambda provider, model, **kwargs: {"chat": {"status": "pass", "classification": "verified"}},
    )

    assert main(["conformance", "run", "--features", "chat"]) == 1
    err = capsys.readouterr().err
    assert "could not save conformance evidence" in err
    assert "Permission denied" in err
    assert store.path.read_bytes() == prior


def test_cli_keys_add_refuses_a_provider_catalog_it_cannot_append_to(
    tmp_path, monkeypatch, capsys
):
    from freellmpool.cli import main

    user_catalog = tmp_path / "providers.toml"
    user_catalog.write_text("provider = []\n", encoding="utf-8")
    config = tmp_path / "config.toml"
    inventory = tmp_path / "keys.toml"
    monkeypatch.setenv("FREELLMPOOL_CONFIG", str(user_catalog))
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(config))
    monkeypatch.setenv("FREELLMPOOL_KEYS_PATH", str(inventory))
    monkeypatch.setattr("freellmpool.cli._load_or_sync_external_catalog", lambda: [])
    args = ["keys", "add", "Example", "--value", "secret", "--yes"]
    args += ["--base-url", "https://api.example.test/v1", "--model", "m"]

    assert main(args) == 3

    assert user_catalog.read_text(encoding="utf-8") == "provider = []\n"
    assert not config.exists()
    assert not inventory.exists()
    assert "Could not create provider" in capsys.readouterr().err


def test_cli_keys_add_reports_an_external_import_it_cannot_write(
    tmp_path, monkeypatch, capsys
):
    from freellmpool.cli import main

    cache = tmp_path / "provider_catalog.json"
    cache.write_text(
        '{"providers":[{"name":"Hyperbolic","baseUrl":"https://api.hyperbolic.xyz/v1",'
        '"models":[{"id":"m","modality":"Text","rateLimit":"100 RPD"}]}]}',
        encoding="utf-8",
    )
    user_catalog = tmp_path / "providers.toml"
    user_catalog.write_text("provider = []\n", encoding="utf-8")
    monkeypatch.setenv("FREELLMPOOL_EXTERNAL_CATALOG_PATH", str(cache))
    monkeypatch.setenv("FREELLMPOOL_CONFIG", str(user_catalog))
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(tmp_path / "config.toml"))
    monkeypatch.setenv("FREELLMPOOL_KEYS_PATH", str(tmp_path / "keys.toml"))

    assert main(["keys", "add", "Hyperbolic", "--value", "secret", "--yes"]) == 3

    assert user_catalog.read_text(encoding="utf-8") == "provider = []\n"
    assert "Could not import provider" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (b'[[provider]]\nid = "sentinel-catalog-value\n', "invalid TOML syntax (line "),
        (b"\xff\xfe not utf-8", "is not valid UTF-8"),
    ],
)
def test_cli_doctor_fails_on_a_malformed_user_provider_catalog(
    content, expected, tmp_path, monkeypatch, capsys
):
    from freellmpool.cli import main

    catalog = tmp_path / "providers.toml"
    catalog.write_bytes(content)
    monkeypatch.setenv("FREELLMPOOL_CONFIG", str(catalog))
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(tmp_path / "config.toml"))
    monkeypatch.setenv("FREELLMPOOL_QUOTA_PATH", str(tmp_path / "quota.json"))
    monkeypatch.setenv("FREELLMPOOL_CACHE_PATH", str(tmp_path / "cache.db"))
    monkeypatch.setenv("FREELLMPOOL_EXTERNAL_CATALOG_PATH", str(tmp_path / "external.json"))

    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "catalog: FAIL" in out
    assert "catalog: ok" not in out
    assert f"user provider catalog {catalog.resolve()}" in out
    assert expected in out
    assert "sentinel-catalog-value" not in out


def test_cli_doctor_fails_on_an_unreadable_user_provider_catalog(tmp_path, monkeypatch, capsys):
    from freellmpool.cli import main

    catalog = tmp_path / "providers.toml"
    catalog.mkdir()  # exists, but cannot be read as a file
    monkeypatch.setenv("FREELLMPOOL_CONFIG", str(catalog))
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(tmp_path / "config.toml"))
    monkeypatch.setenv("FREELLMPOOL_QUOTA_PATH", str(tmp_path / "quota.json"))
    monkeypatch.setenv("FREELLMPOOL_CACHE_PATH", str(tmp_path / "cache.db"))
    monkeypatch.setenv("FREELLMPOOL_EXTERNAL_CATALOG_PATH", str(tmp_path / "external.json"))

    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "catalog: FAIL" in out
    assert "could not be read" in out


def test_cli_conformance_implicit_run_skips_pin_only_models(monkeypatch, capsys, tmp_path):
    """A default run never spends a pin-only (trial-credit) model; --model still can."""
    from freellmpool.cli import main
    from freellmpool.conformance import ConformanceStore

    provider = Provider(
        id="trial",
        label="Trial",
        adapter="openai",
        base_url="https://trial.test/v1",
        auth="none",
        models=(Model("credits", auto=False), Model("free")),
    )
    store = ConformanceStore(tmp_path / "conformance.json")
    probed = []

    def fake_run(provider, model, **kwargs):
        probed.append(model)
        return {"chat": {"status": "pass", "classification": "verified"}}

    monkeypatch.setattr("freellmpool.cli.load_catalog", lambda env=None: [provider])
    monkeypatch.setattr("freellmpool.cli.configured_providers", lambda catalog, env=None: catalog)
    monkeypatch.setattr("freellmpool.cli.ConformanceStore", lambda *_a, **_k: store)
    monkeypatch.setattr("freellmpool.cli.run_target_canaries", fake_run)

    assert main(["conformance", "run", "--features", "chat"]) == 0
    assert main(["conformance", "run", "--features", "chat", "--all-models"]) == 0
    assert probed == ["free", "free"]
    assert main(["conformance", "run", "--features", "chat", "--model", "credits"]) == 0
    assert probed[-1] == "credits"


@pytest.mark.parametrize("batch_size", ("1", "32"))
def test_cli_conformance_records_quota_and_skips_exhausted_targets(
    monkeypatch, capsys, tmp_path, batch_size
):
    """A default run skips a target whose declared daily allowance is used up and
    hands the quota store to the canaries; a named --model reaches the runner,
    which sends nothing while that allowance is used up and says so."""
    from freellmpool.cli import main
    from freellmpool.conformance import ConformanceStore
    from freellmpool.quota import QuotaStore

    spent = Provider(
        id="spent",
        label="Spent",
        adapter="openai",
        base_url="https://spent.test/v1",
        auth="none",
        models=(Model("a"), Model("b")),
        rpd=2,
    )
    fresh = Provider(
        id="fresh",
        label="Fresh",
        adapter="openai",
        base_url="https://fresh.test/v1",
        auth="none",
        models=(Model("c", rpd=5),),
    )
    quota_path = tmp_path / "quota.json"
    monkeypatch.setenv("FREELLMPOOL_QUOTA_PATH", str(quota_path))
    QuotaStore(quota_path, flush_every=1).record("spent", "a", 2)
    monkeypatch.setenv("FREELLMPOOL_QUOTA_FLUSH_EVERY", batch_size)
    monkeypatch.setenv("FREELLMPOOL_QUOTA_FLUSH_INTERVAL", "60")
    store = ConformanceStore(tmp_path / "conformance.json")
    probed = []

    def fake_run(provider, model, **kwargs):
        probed.append((provider.id, model))
        kwargs["quota"].record(provider.id, model)
        return {"chat": {"status": "pass", "classification": "verified"}}

    monkeypatch.setattr("freellmpool.cli.load_catalog", lambda env=None: [spent, fresh])
    monkeypatch.setattr("freellmpool.cli.configured_providers", lambda catalog, env=None: catalog)
    monkeypatch.setattr("freellmpool.cli.ConformanceStore", lambda *_a, **_k: store)
    monkeypatch.setattr("freellmpool.cli.run_target_canaries", fake_run)

    assert main(["conformance", "run", "--features", "chat", "--all-models"]) == 0
    assert probed == [("fresh", "c")]
    assert "skipped 2 model(s) whose declared daily quota is used up" in capsys.readouterr().err
    assert QuotaStore(quota_path).used("fresh", "c") == 1

    import httpx

    from freellmpool import client
    from freellmpool.conformance import run_target_canaries

    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(500)

    transport = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(client, "_client", lambda: transport)
    monkeypatch.setattr("freellmpool.cli.run_target_canaries", run_target_canaries)

    assert main(["conformance", "run", "--features", "chat", "--model", "b"]) == 0
    assert sent == []
    assert QuotaStore(quota_path).used("spent", "b") == 0
    err = capsys.readouterr().err
    assert "spent/b: stopped after 0 of 1 canaries; its daily quota is used up" in err


def test_cli_conformance_evidence_follows_the_cloudflare_account(monkeypatch, capsys, tmp_path):
    """`conformance run` and `models --json` bind evidence to the account id in use."""
    from freellmpool.cli import main

    provider = Provider(
        id="cloudflare",
        label="Cloudflare",
        adapter="cloudflare",
        base_url="https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1",
        auth="none",
        extra_env=("CLOUDFLARE_ACCOUNT_ID",),
        models=(Model("m"),),
    )
    path = tmp_path / "conformance.json"
    monkeypatch.setenv("FREELLMPOOL_CONFORMANCE_FILE", str(path))
    monkeypatch.setenv("FREELLMPOOL_QUOTA_PATH", str(tmp_path / "quota.json"))
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct-1")
    monkeypatch.setattr("freellmpool.cli.load_catalog", lambda env=None: [provider])
    monkeypatch.setattr("freellmpool.cli.configured_providers", lambda catalog, env=None: catalog)
    monkeypatch.setattr(
        "freellmpool.cli.run_target_canaries",
        lambda *_a, **_k: {"tools": {"status": "unsupported", "classification": "unsupported"}},
    )

    assert main(["conformance", "run", "--features", "tools"]) == 0
    capsys.readouterr()

    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct-2")
    assert main(["models", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["capabilities"] == {}
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct-1")
    assert main(["models", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["capabilities"]["tools"]["status"] == "unsupported"



def test_cli_doctor_fails_when_the_user_catalog_cannot_be_inspected(tmp_path, monkeypatch, capsys):
    """A PermissionError from stat() is an unreadable catalog, not an absent one."""
    from pathlib import Path

    from freellmpool.cli import main
    from freellmpool.config import user_catalog_error

    catalog = tmp_path / "providers.toml"
    catalog.write_text("", encoding="utf-8")
    denied = str(catalog.resolve())
    real_stat = Path.stat

    def denied_stat(self, *args, **kwargs):
        if str(self) == denied:
            raise PermissionError(13, "Permission denied")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setenv("FREELLMPOOL_CONFIG", str(catalog))
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(tmp_path / "config.toml"))
    monkeypatch.setenv("FREELLMPOOL_QUOTA_PATH", str(tmp_path / "quota.json"))
    monkeypatch.setenv("FREELLMPOOL_CACHE_PATH", str(tmp_path / "cache.db"))
    monkeypatch.setenv("FREELLMPOOL_EXTERNAL_CATALOG_PATH", str(tmp_path / "external.json"))
    monkeypatch.setattr(Path, "stat", denied_stat)

    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "catalog: FAIL" in out
    assert f"user provider catalog {denied} could not be read" in out

    monkeypatch.setattr(Path, "stat", real_stat)
    catalog.unlink()
    assert user_catalog_error() is None  # a missing optional catalog is still fine


def test_model_example_uses_a_visible_enabled_model(monkeypatch, capsys):
    from freellmpool import cli

    empty = Provider("empty", "Empty", "openai", "https://empty.test", (), auth="none")
    off = Provider(
        "off", "Off", "openai", "https://off.test", (Model("paused", enabled=False),), auth="none",
    )
    ready = Provider("ready", "Ready", "openai", "https://ready.test", (Model("on"),), auth="none")
    monkeypatch.setattr(cli, "_runtime_catalog", lambda env=None: [empty, off, ready])
    for args in ([], ["--providers", "ready"], ["--all"]):
        assert cli.main(["models", *args]) == 0
        assert "ask -m ready/on " in capsys.readouterr().out


def test_provider_lists_strip_spaces_and_reject_an_empty_selection(monkeypatch, capsys, providers):
    import pytest

    from freellmpool import cli

    monkeypatch.setattr(cli, "_runtime_catalog", lambda env=None: providers)
    assert cli.main(["models", "-p", " alpha, beta,alpha ", "--json"]) == 0
    assert {m["provider"] for m in json.loads(capsys.readouterr().out)} == {"alpha", "beta"}
    parser = cli.build_parser()
    for command in (["ask"], ["models"], ["providers", "health"], ["benchmark"], ["conformance", "run"]):
        for value in ("", " , "):
            with pytest.raises(SystemExit) as error:
                parser.parse_args([*command, "--providers", value])
            assert error.value.code == 2


def test_benchmark_prints_filtered_provider_count(monkeypatch, capsys, providers):
    from freellmpool import benchmark, cli
    from freellmpool.router import Pool

    pool = SimpleNamespace(providers=providers)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    seen = []

    def stub(pool, *, providers, **kwargs):
        seen.append(providers)
        return []

    monkeypatch.setattr(benchmark, "benchmark", stub)
    assert cli.main(["benchmark", "-p", "beta, beta"]) == 0
    assert "Benchmarking 1 provider " in capsys.readouterr().err
    assert seen == [["beta"]]


def test_diagnostics_and_capabilities_include_registered_providers(
    monkeypatch, tmp_path, capsys, providers, env, quota,
):
    from freellmpool import cli, config, plugins
    from freellmpool.router import Pool

    builtin, plugin = providers[:2]
    monkeypatch.setattr(cli, "load_catalog", lambda env=None: [builtin])
    monkeypatch.setattr(plugins, "registered_providers", lambda: [plugin])
    pool = Pool([builtin, plugin], env=env, quota=quota)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr(cli, "configured_providers", lambda catalog, env=None: catalog)
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(tmp_path / "config.toml"))
    monkeypatch.setenv("FREELLMPOOL_EXTERNAL_CATALOG_PATH", str(tmp_path / "external.json"))
    assert cli.main(["doctor"]) == 0
    assert "providers: 2/2 configured" in capsys.readouterr().out
    monkeypatch.setattr(config, "load_catalog", lambda: [builtin])
    assert cli.main(["capability", "status"]) == 0
    assert "beta-1" in capsys.readouterr().out


def test_plain_model_inventory_avoids_unused_conformance_lookup(monkeypatch, capsys, providers):
    from freellmpool import cli

    def unexpected(**kwargs):
        raise AssertionError("a plain model listing does not use conformance evidence")

    monkeypatch.setattr(cli, "_runtime_catalog", lambda env=None: providers)
    monkeypatch.setattr(cli, "ConformanceStore", unexpected)
    assert cli.main(["models", "-p", "beta"]) == 0
    assert "beta/beta-1" in capsys.readouterr().out


def test_models_does_not_offer_a_disabled_only_example(monkeypatch, capsys):
    from freellmpool import cli

    provider = Provider(
        "off", "Off", "openai", "https://off.test", (Model("retired", enabled=False),), auth="none",
    )
    monkeypatch.setattr(cli, "_runtime_catalog", lambda env=None: [provider])
    assert cli.main(["models", "--all"]) == 0
    listing = capsys.readouterr().out
    assert "off/retired" in listing
    assert "ask -m" not in listing


@pytest.mark.parametrize("command", [
    ["ask", "Hello"],
    ["tokenmax", "Hello"],
    ["battle", "Hello"],
    ["recipe", "run", "pr-review", "Hello"],
    ["jobs", "add", "Hello"],
])
@pytest.mark.parametrize("option,value", [
    ("--timeout", "nan"), ("--timeout", "inf"), ("--timeout", "0"),
    ("--max-tokens", "0"), ("--max-tokens", "-1"),
])
def test_generation_options_reject_invalid_budgets_before_dispatch(command, option, value, capsys):
    from freellmpool.cli import build_parser

    parser = build_parser()
    with pytest.raises(SystemExit) as error:
        parser.parse_args([*command, option, value])
    assert error.value.code == 2 and option in capsys.readouterr().err
    valid = parser.parse_args([*command, "--max-tokens", "1", "--timeout", "0.125"])
    assert (valid.max_tokens, valid.timeout) == (1, 0.125)


@pytest.mark.parametrize("value", ["nan", "inf"])
def test_ask_rejects_nonfinite_temperature_before_dispatch(value, capsys):
    from freellmpool.cli import build_parser

    parser = build_parser()
    with pytest.raises(SystemExit) as error:
        parser.parse_args(["ask", "Hello", "--temperature", value])
    assert error.value.code == 2 and "--temperature" in capsys.readouterr().err
    assert parser.parse_args(["ask", "Hello", "--temperature", "0"]).temperature == 0.0


@pytest.mark.parametrize("codec", ["cp1252", "ascii"])
def test_help_handles_legacy_redirected_output(codec, monkeypatch):
    import io
    import sys

    from freellmpool.cli import main

    stream = io.TextIOWrapper(io.BytesIO(), encoding=codec)
    monkeypatch.setattr(sys, "stdout", stream)
    with pytest.raises(SystemExit) as done:
        main(["--help"])
    assert done.value.code == 0
    assert sys.stdout is stream and stream.encoding == codec
    stream.flush()
    assert "tokenmax" in stream.buffer.getvalue().decode(codec)


@pytest.mark.parametrize("codec", ["cp1252", "ascii", "utf-8"])
def test_ask_json_remains_parsable_on_legacy_pipes(codec, providers, env, quota, monkeypatch):
    import io
    import sys

    from helpers import make_post, openai_body

    from freellmpool.cli import main
    from freellmpool.router import Pool

    answer = {"greeting": "Café 東京 🌈"}
    text = json.dumps(answer, ensure_ascii=False)
    post = make_post({"": (200, openai_body(text))})
    pool = Pool(providers, env=env, quota=quota, post=post)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    stream = io.TextIOWrapper(io.BytesIO(), encoding=codec)
    monkeypatch.setattr(sys, "stdout", stream)
    assert main(["ask", "hi", "--json"]) == 0
    assert sys.stdout is stream and stream.encoding == codec
    assert len(post.calls) == 1
    stream.flush()
    result = stream.buffer.getvalue().decode(codec)
    assert json.loads(result) == answer
    if codec == "utf-8":
        assert result.strip() == text


@pytest.mark.parametrize("codec", ["cp1252", "cp437", "ascii", "utf-8"])
@pytest.mark.parametrize("label", ["Café", "東京🍵"])
def test_legacy_pipes_preserve_redirected_svg_and_html(codec, label, tmp_path, monkeypatch):
    import html
    import io
    import sys
    from xml.etree import ElementTree

    from freellmpool.artifacts import RunRecordStore
    from freellmpool.cli import main
    from freellmpool.quota import QuotaStore

    monkeypatch.setenv("FREELLMPOOL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("FREELLMPOOL_STATS_PATH", str(tmp_path / "stats.json"))
    monkeypatch.setenv("FREELLMPOOL_QUOTA_PATH", str(tmp_path / "quota.json"))
    QuotaStore().record(label, "m")
    RunRecordStore().append_new(kind="ask", title=label, output=label)

    def export(*args):
        stream = io.TextIOWrapper(io.BytesIO(), encoding=codec)
        monkeypatch.setattr(sys, "stdout", stream)
        assert main(list(args)) == 0
        assert sys.stdout is stream
        stream.flush()
        return stream.buffer.getvalue()

    svg = ElementTree.fromstring(export("badge", "--summary"))
    assert label in "".join(svg.itertext())
    report = export("report", "last", "--html")
    assert label in html.unescape(report.decode("utf-8"))


@pytest.mark.parametrize("argv", [["ask"], ["tokenmax"], ["battle"], ["recipe", "run", "pr-review"]])
@pytest.mark.parametrize("problem", ["closed", "disconnected", "decode"])
def test_unreadable_stdin_fails_before_dispatch(argv, problem, monkeypatch, capsys):
    import io
    import sys

    from freellmpool.cli import main
    from freellmpool.router import Pool

    class Disconnected(io.StringIO):
        def read(self, *args):
            raise OSError("input disconnected")

    if problem == "closed":
        stream = io.StringIO()
        stream.close()
    elif problem == "disconnected":
        stream = Disconnected()
    else:
        stream = io.TextIOWrapper(io.BytesIO("Café".encode()), encoding="ascii")

    monkeypatch.setattr(sys, "stdin", stream)
    monkeypatch.setattr(Pool, "from_default_config", lambda: pytest.fail("unexpected dispatch"))
    assert main(argv) == 3
    output = capsys.readouterr()
    assert "stdin" in output.err and not output.out


def test_badge_export_diagnoses_a_directory_destination(tmp_path, capsys):
    from freellmpool.cli import main

    assert main(["badge", "-o", str(tmp_path)]) == 3
    output = capsys.readouterr()
    assert "badge" in output.err and "wrote" not in output.err
    assert not output.out


def test_cli_names_only_missing_provider_settings(monkeypatch, capsys):
    from freellmpool import capacity, cli, key_inventory
    from freellmpool.models import Model, Provider

    providers = [
        Provider("one", "A", "openai", "https://example.test", (Model("m"),),
                 key_env="DEMO_PROFILE", extra_env=("DEMO_REGION",)),
        Provider("two", "B", "openai", "https://example.test", (Model("m"),),
                 auth="none", extra_env=("DEMO_ZONE",)),
    ]
    env = {"DEMO_PROFILE": "fictional-profile-value"}
    monkeypatch.setattr(cli, "_runtime_catalog", lambda env=None: providers)
    monkeypatch.setattr(cli, "effective_env", lambda: env)
    monkeypatch.setattr(capacity, "effective_env", lambda _: env)
    monkeypatch.setattr(capacity, "load_catalog", lambda **_: providers)
    monkeypatch.setattr(capacity.QuotaStore, "snapshot", lambda _: {})
    monkeypatch.setattr(key_inventory, "load_inventory", lambda *args: [])
    for cmd in (["providers"], ["keys", "checklist", "--target", "3"]):
        assert cli.main(cmd) == 0
        out = capsys.readouterr().out
        assert "set DEMO_REGION" in out and "set DEMO_ZONE" in out
        assert "DEMO_PROFILE" not in out and "create a key" not in out
        assert "fictional-profile-value" not in out
    env.update(DEMO_REGION="demo", DEMO_ZONE="demo")
    assert cli.main(["keys", "checklist", "--target", "3"]) == 0
    out = capsys.readouterr().out
    assert "Only 2/3 healthy providers" in out and "Enough" not in out
    assert cli.main(["keys", "checklist", "--target", "2"]) == 0
    assert "Enough healthy providers: 2/2" in capsys.readouterr().out


def test_proxy_reports_bound_port_and_enabled_models(monkeypatch, capsys):
    from freellmpool import cli, proxy
    from freellmpool.models import Model

    _patch_pool(monkeypatch, [SimpleNamespace(models=[Model("on"), Model("off", enabled=False)])])
    closed = []
    server = SimpleNamespace(
        server_port=42117, serve_forever=lambda: None, server_close=lambda: closed.append(1)
    )
    monkeypatch.setattr(proxy, "serve", lambda pool, **kwargs: server)
    assert cli.main(["proxy", "--port", "0"]) == 0
    err = capsys.readouterr().err
    assert "127.0.0.1:42117/v1" in err and "127.0.0.1:42117/dashboard" in err
    assert "127.0.0.1:0" not in err and "1 models" in err
    assert closed == [1]


def test_proxy_startup_failure_names_port(monkeypatch, capsys):
    from freellmpool import cli, proxy

    _patch_pool(monkeypatch)

    def unavailable(*args, **kwargs):
        raise OSError("Address already in use")

    monkeypatch.setattr(proxy, "serve", unavailable)
    assert cli.main(["proxy", "--port", "9130"]) == 3
    err = capsys.readouterr().err
    assert "127.0.0.1:9130" in err and "Address already in use" in err


def test_proxy_closes_listener_if_startup_display_disconnects(monkeypatch):
    from freellmpool import cli, proxy

    _patch_pool(monkeypatch)
    activity = []

    def fail(*args, **kwargs):
        raise BrokenPipeError("display closed")

    server = SimpleNamespace(
        serve_forever=lambda: activity.append("start"), server_close=lambda: activity.append("close")
    )
    monkeypatch.setattr(proxy, "serve", lambda pool, **kwargs: server)
    monkeypatch.setattr(cli, "print", fail, raising=False)
    assert cli.main(["proxy"]) == 3
    assert activity == ["close"]


@pytest.mark.parametrize("command,port", [("proxy", "-1"), ("proxy", "65536"), ("playground", "0")])
def test_invalid_proxy_ports_are_usage_errors(command, port):
    from freellmpool.cli import build_parser

    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args([command, "--port", port])
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "command",
    [
        "jobs list", "jobs watch", "jobs run --dry-run", "jobs run", "jobs cancel fixture",
        "jobs add --role summarizer demo", "report list", "report last", "report open",
        "report open fixture", "cost show fixture",
    ],
)
def test_cli_reports_unreadable_journals_instead_of_empty_results(
    command, tmp_path, monkeypatch, capsys
):
    import io

    from freellmpool import cli

    path = tmp_path / "log.jsonl"
    path.mkdir()
    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(path))
    monkeypatch.setenv("FREELLMPOOL_RUN_RECORDS_PATH", str(path))
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    monkeypatch.setattr(cli.Pool, "from_default_config", lambda: pytest.fail("unexpected dispatch"))
    assert cli.main(command.split()) == 3
    captured = capsys.readouterr()
    assert not captured.out
    assert "I/O error:" in captured.err and path.name in captured.err


def test_capability_status_counts_the_same_scores_used_for_routing(monkeypatch, capsys):
    from freellmpool import capability, cli

    names = ["Local/Fresh-Cloud", "Qwen/Qwen3.6-27B", "Other/Unknown"]
    catalog = [SimpleNamespace(models=tuple(Model(name) for name in names))]
    # A zero score found by the relaxed core match and a direct score for a
    # model that also has a comparison alias are both measured, not guesses.
    scores = {"freshcloud": 0.0, "qwen3.6-27b": 0.893}
    monkeypatch.setattr(cli, "_runtime_catalog", lambda: catalog)
    monkeypatch.setattr(capability, "capability_table", lambda: scores)
    assert cli.main(["capability", "status"]) == 0
    out = capsys.readouterr().out
    assert "benchmark score: 2/3" in out
    assert "0.000  Local/Fresh-Cloud" in out
    assert "0.893  Qwen/Qwen3.6-27B" in out


@pytest.mark.parametrize(("command", "option"), [
    (["providers", "health"], "--timeout"),
    (["benchmark"], "--timeout"),
    (["catalog", "sync"], "--timeout"),
    (["capability", "sync"], "--timeout"),
    (["capacity", "status", "--refresh"], "--catalog-timeout"),
])
def test_diagnostic_and_sync_timeouts_checked_before_dispatch(command, option, capsys):
    from freellmpool.cli import build_parser

    parser = build_parser()
    for invalid in ("nan", "inf", "0", "-1"):
        with pytest.raises(SystemExit) as error:
            parser.parse_args([*command, option, invalid])
        assert error.value.code == 2 and option in capsys.readouterr().err
    valid = parser.parse_args([*command, option, "0.25"])
    assert getattr(valid, option.removeprefix("--").replace("-", "_")) == 0.25


@pytest.mark.parametrize(
    "text",
    ['```json {"ok": true}```', '```JSON {"ok":\n true}```', '```{"ok":\n true}```'],
)
def test_ask_json_retains_data_on_opening_fence_line(
    text, providers, env, quota, monkeypatch, capsys
):
    import io
    import sys

    from helpers import make_post, openai_body

    from freellmpool.cli import main
    from freellmpool.router import Pool

    post = make_post({"": (200, openai_body(text))})
    pool = Pool(providers, env=env, quota=quota, post=post)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert main(["ask", "hi", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True}


@pytest.mark.parametrize(
    "text",
    [
        '```json {"count":\n42\n```',
        '```json true\nfalse\n```',
        '```{"missing":\n{"wrong": 1}\n```',
    ],
)
def test_strip_fences_does_not_silently_turn_incomplete_data_into_valid_json(text):
    with pytest.raises(json.JSONDecodeError):
        json.loads(_strip_fences(text))


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ('```js\n{"ok": 1}\n```', {"ok": 1}),
        ("```true\n```", True),
        ("```42\n```", 42),
        ("```json\nfalse\n```", False),
        ("```null\n```", None),
    ],
)
def test_strip_fences_keeps_scalars_and_generic_labels(text, value):
    assert json.loads(_strip_fences(text)) == value


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["quota"], "sample::small"),
        (["stats"], "requests:    1"),
        (["badge", "--metric", "requests"], "1 served"),
        (["badge", "--summary"], "sample"),
        (["cost", "show"], "sample/small: used 1/1 today"),
        (["conformance", "status", "--json"], "sample/small"),
        (["conformance", "run", "--providers", "sample", "--features", "chat"], None),
    ],
)
def test_cli_state_matches_the_pool_environment(tmp_path, monkeypatch, capsys, args, expected):
    from helpers import make_post

    from freellmpool.artifacts import RunRecordStore
    from freellmpool.cli import main
    from freellmpool.router import Pool

    # The pool reads environment defaults underneath exported values.
    catalog = tmp_path / "providers.toml"
    catalog.write_text(
        '[[provider]]\nid = "sample"\nauth = "none"\nbase_url = "https://sample.test/v1"\n'
        'models = [{name = "small", rpd = 1}]\n',
        encoding="utf-8",
    )
    config = tmp_path / "config.toml"
    config.write_text(
        "[keys]\n" + "".join(
            f"FREELLMPOOL_{k} = {json.dumps(str(tmp_path / (k + '.json')))}\n"
            for k in ("QUOTA_PATH", "STATS_PATH", "CONFORMANCE_FILE")
        ),
        encoding="utf-8",
    )
    for name in ("HOME", "USERPROFILE", "FREELLMPOOL_DATA_DIR"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("FREELLMPOOL_CONFIG", str(catalog))
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(config))
    pool = Pool.from_default_config(post=make_post({}))
    reply = pool.ask("hello", providers=["sample"])
    pool.flush()
    assert pool.quota.used("sample", "small") == 1
    provider = next(p for p in pool.providers if p.id == "sample")
    pool.conformance.record(provider, "small", "chat", status="pass", classification="verified")
    record = RunRecordStore().append_new(
        kind="ask", title="test", provider_id=reply.provider_id, model=reply.model
    )
    if args[0] == "cost":
        args = [*args, record.run_id]

    def unexpected(*args, **kwargs):
        pytest.fail("a spent target should not be probed")

    monkeypatch.setattr("freellmpool.cli.run_target_canaries", unexpected)
    if expected is None:
        assert main(args) == 3
        assert "daily quota is used up" in capsys.readouterr().err
    else:
        assert main(args) == 0
        assert expected in capsys.readouterr().out


@pytest.mark.parametrize("command", [["providers"], ["models", "-c"], ["models", "-c", "--json"]])
def test_inventory_uses_one_settings_revision(command, monkeypatch, tmp_path, capsys):
    from pathlib import Path

    from freellmpool import cli

    config = tmp_path / "config.toml"
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(config))
    monkeypatch.delenv("FREELLMPOOL_CONFIG", raising=False)

    def contents(name):
        path = tmp_path / (name + ".toml")
        key = "TEST_OFFICE_" + name.upper()
        monkeypatch.delenv(key, raising=False)
        path.write_text(
            f'[[provider]]\nid = "{name}"\nkey_env = "{key}"\n'
            f'base_url = "https://{name}.test/v1"\nmodels = [{{name = "small"}}]\n',
            encoding="utf-8",
        )
        return f'[keys]\nFREELLMPOOL_CONFIG = {json.dumps(str(path))}\n{key} = "sample"\n'

    first, second = contents("east"), contents("west")
    config.write_text(first, encoding="utf-8")
    read = Path.read_bytes
    reads = []

    def refresh(path):
        raw = read(path)
        if path == config:
            reads.append(path)
            if len(reads) == 1:
                config.write_text(second, encoding="utf-8")
        return raw

    monkeypatch.setattr(Path, "read_bytes", refresh)
    for name in ["east", "west"]:
        assert cli.main(command) == 0
        text = capsys.readouterr().out
        if command[0] == "providers":
            assert any(name in line and "[configured]" in line for line in text.splitlines())
        elif "--json" in command:
            assert any(row["provider"] == name and row["configured"] for row in json.loads(text))
        else:
            assert f"{name}/small" in text
    assert reads == [config, config]


@pytest.mark.parametrize("changing", ["config.toml", "providers.toml"])
def test_doctor_reports_one_revision_per_file(changing, tmp_path, monkeypatch, capsys):
    from pathlib import Path

    from freellmpool import cli

    cfg = tmp_path / "config.toml"
    overlay = tmp_path / "providers.toml"
    cfg.write_text('[settings]\nrouting = "legacy"\n', encoding="utf-8")
    overlay.write_text("provider = []\n", encoding="utf-8")
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(cfg))
    monkeypatch.setenv("FREELLMPOOL_CONFIG", str(overlay))
    monkeypatch.setenv("FREELLMPOOL_DATA_DIR", str(tmp_path))
    path = tmp_path / changing
    read = Path.read_bytes
    reads = []

    def replace_after_first(p):
        data = read(p)
        if p == path:
            reads.append(p)
            if len(reads) == 1:
                p.write_text("[invalid\n", encoding="utf-8")
        return data

    monkeypatch.setattr(Path, "read_bytes", replace_after_first)
    assert cli.main(["doctor"]) == 0
    text = capsys.readouterr().out
    assert "config validation: ok" in text and "catalog: ok" in text
    assert cli.main(["doctor"]) == 1
    assert "invalid TOML syntax" in capsys.readouterr().out
    assert reads == [path, path]


@pytest.mark.parametrize("source", ["table", "file-default", "export"])
def test_ask_uses_the_pool_alias_configuration(
    source, tmp_path, providers, env, quota, monkeypatch
):
    from helpers import make_post

    from freellmpool import Pool, cli, router

    path = tmp_path / "config.toml"
    alias = "FREELLMPOOL_ALIAS_PALETTE"
    east = 'palette = "alpha/alpha-small"\n'
    west = 'palette = "beta/beta-1"\n'
    settings = "[aliases]\n" + (east if source == "table" else west)
    if source == "file-default":
        settings += f'[keys]\n{alias} = "alpha/alpha-small"\n'
    path.write_text(settings, encoding="utf-8")
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(path))
    monkeypatch.delenv(alias, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    if source == "export":
        monkeypatch.setenv(alias, "alpha/alpha-small")
    monkeypatch.setattr(router, "load_pool_catalogs", lambda _: (providers[:2], [], []))
    monkeypatch.setattr(cli, "_read_stdin", lambda: "")
    factory = Pool.from_default_config
    post = make_post({})

    def build(cls):
        pool = factory(post=post, quota=quota)
        path.write_text("[aliases]\n" + west, encoding="utf-8")
        return pool

    monkeypatch.setattr(Pool, "from_default_config", classmethod(build))
    for _ in range(2):
        assert cli.main(["ask", "Which shade?", "--model", "palette"]) == 0
    expected = "alpha-small" if source == "export" else "beta-1"
    assert [call["body"]["model"] for call in post.calls] == ["alpha-small", expected]


@pytest.mark.parametrize(
    "args",
    [
        ["catalog", "status", "--limit"],
        ["capability", "status", "--limit"],
        ["capacity", "status", "--external-limit"],
        ["capacity", "status", "--target"],
        ["keys", "status", "--target"],
        ["keys", "checklist", "--target"],
    ],
)
def test_inventory_counts_accept_zero_but_reject_negative_slices(args, capsys):
    from freellmpool.cli import build_parser

    parser = build_parser()
    for count in (0, 1, 15):
        ns = parser.parse_args([*args, str(count)])
        assert getattr(ns, args[-1][2:].replace("-", "_")) == count
    with pytest.raises(SystemExit) as exc:
        parser.parse_args([*args, "-1"])
    assert exc.value.code == 2
    assert args[-1] in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv,unbuffered",
    [
        (["--version"], False),  # argparse exits while the output is buffered
        (["code"], False),  # small writes can fail at interpreter shutdown
        (["jobs", "list"], True),  # must not report a journal error
        (["models", "--json"], True),
    ],
)
def test_console_handles_disconnected_output(argv, unbuffered, tmp_path):
    import os
    import subprocess
    import sys

    env = dict(os.environ, FREELLMPOOL_DATA_DIR=str(tmp_path), PYTHONUNBUFFERED="1" if unbuffered else "")
    reader, writer = os.pipe()
    os.close(reader)
    try:
        p = subprocess.run(
            [sys.executable, "-m", "freellmpool", *argv],
            env=env,
            stdout=writer,
            stderr=subprocess.PIPE,
            timeout=20,
        )
    finally:
        os.close(writer)
    assert p.returncode == 1
    assert p.stderr == b""


@pytest.mark.parametrize("args", [
    ["ask", "Which shade?"],
    ["ask", "Which shade?", "--second-opinion"],
    ["tokenmax", "Which shade?", "--no-synthesize"],
    ["battle", "Which shade?", "--models", "2"],
    ["recipe", "run", "second-opinion", "Which shade?"],
    ["benchmark"],
    ["providers", "health"],
])
def test_embedded_command_publishes_usage_before_return(
    args, tmp_path, providers, env, monkeypatch, capsys,
):
    from helpers import make_post

    from freellmpool import cli, router
    from freellmpool.router import Pool

    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("FREELLMPOOL_QUOTA_PATH", str(tmp_path / "quota.json"))
    monkeypatch.setenv("FREELLMPOOL_STATS_PATH", str(tmp_path / "stats.json"))
    monkeypatch.setenv("FREELLMPOOL_RUN_RECORDS_PATH", str(tmp_path / "runs.jsonl"))
    for name in ("QUOTA", "STATS"):
        monkeypatch.setenv(f"FREELLMPOOL_{name}_FLUSH_INTERVAL", "60")
        monkeypatch.setenv(f"FREELLMPOOL_{name}_FLUSH_EVERY", "32")
    monkeypatch.setattr(cli, "_read_stdin", lambda: "")
    monkeypatch.setattr(router, "load_pool_catalogs", lambda _: (providers[:2], [], []))
    post = make_post({})
    pool = Pool.from_default_config(post=post)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    try:
        assert cli.main(args) == 0
        capsys.readouterr()
        assert post.calls
        assert cli.main(["stats"]) == 0
        stats = capsys.readouterr().out
        assert cli.main(["quota"]) == 0
        rows = capsys.readouterr().out.splitlines()[1:]
        # Diagnostic probes use provider quota but are not served replies.
        served = 0 if args[0] in {"benchmark", "providers"} else len(post.calls)
        assert f"requests:    {served}" in stats
        assert sum(int(row.split()[0]) for row in rows) == len(post.calls)
    finally:
        pool.flush()
