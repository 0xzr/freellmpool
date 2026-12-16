from __future__ import annotations

from types import SimpleNamespace

import pytest

from freellmpool.mode import (
    WISE_DEFAULT_MAX_TOKENS,
    WISE_DEFAULT_ROUTING,
    default_routing_for_mode,
)
from freellmpool.models import Reply


class _EmptyQuota:
    def snapshot(self):
        return {}


class _FakeAskPool:
    quota = _EmptyQuota()

    def __init__(self, captured, env=None):
        self.captured = captured
        self.env = {"FREELLMPOOL_MODE": "wise"} if env is None else env
        self.providers = []

    def rank_targets(self, messages, **kwargs):
        self.captured["rank_messages"] = messages
        self.captured["rank"] = kwargs
        return []

    def ask(self, prompt, **kwargs):
        self.captured["prompt"] = prompt
        self.captured.update(kwargs)
        return Reply(text="ok", provider_id="fake", model="fake-model", raw={})


def test_default_routing_for_mode_preserves_explicit_choices():
    assert default_routing_for_mode({}, {}) == "fair"
    assert default_routing_for_mode({"FREELLMPOOL_MODE": "wise"}, {}) == "spread"
    assert default_routing_for_mode({}, {"mode": "wise"}) == "spread"
    assert (
        default_routing_for_mode(
            {"FREELLMPOOL_MODE": "wise", "FREELLMPOOL_ROUTING": "fast"}, {}
        )
        == "fast"
    )
    assert default_routing_for_mode({"FREELLMPOOL_MODE": "wise"}, {"routing": "quality"}) == "quality"


def test_wise_ask_applies_lower_defaults(monkeypatch, capsys):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    captured = {}
    monkeypatch.setenv("FREELLMPOOL_MODE", "wise")
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: _FakeAskPool(captured)))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["ask", "hello"]) == 0

    assert captured["max_tokens"] == WISE_DEFAULT_MAX_TOKENS
    assert captured["routing"] == WISE_DEFAULT_ROUTING
    assert capsys.readouterr().out.strip() == "ok"


def test_per_command_mode_enables_wise_defaults(monkeypatch):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    captured = {}
    monkeypatch.delenv("FREELLMPOOL_MODE", raising=False)
    monkeypatch.setattr(
        Pool,
        "from_default_config",
        classmethod(lambda cls: _FakeAskPool(captured, env={})),
    )
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["ask", "hello", "--mode", "wise"]) == 0

    assert captured["max_tokens"] == WISE_DEFAULT_MAX_TOKENS
    assert captured["routing"] == WISE_DEFAULT_ROUTING


def test_config_mode_enables_wise_defaults(monkeypatch):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    captured = {}
    monkeypatch.delenv("FREELLMPOOL_MODE", raising=False)
    monkeypatch.setattr(
        Pool,
        "from_default_config",
        classmethod(lambda cls: _FakeAskPool(captured, env={})),
    )
    monkeypatch.setattr("freellmpool.cli.settings", lambda _env: {"mode": "wise"})
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["ask", "hello"]) == 0

    assert captured["max_tokens"] == WISE_DEFAULT_MAX_TOKENS
    assert captured["routing"] == WISE_DEFAULT_ROUTING


@pytest.mark.parametrize(
    ("argv", "key", "expected"),
    [
        (["ask", "hello", "--max-tokens", "2048"], "max_tokens", 2048),
        (["ask", "hello", "--routing", "fast"], "routing", "fast"),
        (["ask", "hello", "--model", "beta-1"], "model", "beta-1"),
        (["ask", "hello", "--providers", "beta,alpha"], "providers", ["beta", "alpha"]),
    ],
)
def test_wise_ask_explicit_flags_win(monkeypatch, argv, key, expected):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    captured = {}
    monkeypatch.setenv("FREELLMPOOL_MODE", "wise")
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: _FakeAskPool(captured)))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(argv) == 0

    assert captured[key] == expected


def test_wise_ask_role_defaults_win(monkeypatch):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    captured = {}
    monkeypatch.setenv("FREELLMPOOL_MODE", "wise")
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: _FakeAskPool(captured)))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["ask", "hello", "--role", "coder"]) == 0

    assert captured["max_tokens"] == 2048
    assert captured["routing"] == "quality"


def test_wise_exhausted_declared_quota_fails_before_provider_call(
    providers, env, quota, monkeypatch, capsys
):
    from helpers import make_post

    from freellmpool.cli import main
    from freellmpool.router import Pool

    quota.record("alpha", "alpha-small", 2)
    post = make_post({})
    pool = Pool(
        providers,
        quota=quota,
        env={**env, "FREELLMPOOL_MODE": "wise"},
        post=post,
    )
    monkeypatch.setenv("FREELLMPOOL_MODE", "wise")
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["ask", "hello"]) == 4

    assert post.calls == []
    assert "declared local free quota is exhausted" in capsys.readouterr().err


def test_wise_ask_narrows_to_exact_declared_headroom_target(providers, env, quota, monkeypatch):
    from helpers import make_post

    from freellmpool.cli import main
    from freellmpool.router import Pool

    post = make_post({"alpha.test": (500, {})})
    pool = Pool(
        providers,
        quota=quota,
        env={**env, "FREELLMPOOL_MODE": "wise"},
        post=post,
    )
    monkeypatch.setenv("FREELLMPOOL_MODE", "wise")
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["ask", "hello"]) == 4

    assert len(post.calls) == 1
    assert post.calls[0]["body"]["model"] == "alpha-small"


def test_wise_explicit_provider_can_override_exhausted_declared_quota(
    providers, env, quota, monkeypatch
):
    from helpers import make_post

    from freellmpool.cli import main
    from freellmpool.router import Pool

    quota.record("alpha", "alpha-small", 2)
    post = make_post({})
    pool = Pool(
        providers,
        quota=quota,
        env={**env, "FREELLMPOOL_MODE": "wise"},
        post=post,
    )
    monkeypatch.setenv("FREELLMPOOL_MODE", "wise")
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["ask", "hello", "--providers", "beta"]) == 0

    assert len(post.calls) == 1
    assert "beta.test" in post.calls[0]["url"]


def test_quota_wise_status_reports_headroom_and_recommendation(
    providers, env, quota, monkeypatch, capsys
):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    quota.record("alpha", "alpha-small", 1)
    pool = Pool(providers, quota=quota, env={**env, "FREELLMPOOL_MODE": "wise"})
    monkeypatch.setenv("FREELLMPOOL_MODE", "wise")
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))

    assert main(["quota-wise", "status"]) == 0

    out = capsys.readouterr().out
    assert "local headroom" in out
    assert "recommended mode:" in out
    assert "alpha" in out


def test_quota_wise_status_honors_config_mode(providers, env, quota, monkeypatch, capsys):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    pool = Pool(providers, quota=quota, env=env)
    monkeypatch.delenv("FREELLMPOOL_MODE", raising=False)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli.settings", lambda _env: {"mode": "wise"})

    assert main(["quota-wise", "status"]) == 0

    assert "active mode:      wise" in capsys.readouterr().out


def test_tokenmax_config_mode_uses_wise_routing(monkeypatch, capsys):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    captured = {}
    target = SimpleNamespace(provider=SimpleNamespace(id="alpha"), model="alpha-small", rpd=0)

    class FakePool:
        env = {}
        providers = [SimpleNamespace(id="alpha")]
        quota = _EmptyQuota()

    def fake_select_targets(
        pool, messages, max_models=None, *, routing=None, max_tokens=None, quota_snapshot=None,
    ):
        captured["routing"] = routing
        return [target], 1

    def fake_fan_out(pool, messages, picks, **kwargs):
        return [("alpha/alpha-small", "ok")], []

    monkeypatch.delenv("FREELLMPOOL_MODE", raising=False)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: FakePool()))
    monkeypatch.setattr("freellmpool.cli.settings", lambda _env: {"mode": "wise"})
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")
    monkeypatch.setattr("freellmpool.tokenmax.select_targets", fake_select_targets)
    monkeypatch.setattr("freellmpool.tokenmax.fan_out", fake_fan_out)

    assert main(["tokenmax", "hello", "--no-synthesize"]) == 0

    assert captured["routing"] == WISE_DEFAULT_ROUTING
    assert "TOKENMAX" in capsys.readouterr().out


def test_tokenmax_mode_normal_overrides_wise_env_routing(monkeypatch):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    captured = {}
    target = SimpleNamespace(provider=SimpleNamespace(id="alpha"), model="alpha-small", rpd=0)

    class FakePool:
        env = {"FREELLMPOOL_MODE": "wise"}
        providers = [SimpleNamespace(id="alpha")]
        quota = _EmptyQuota()

    def fake_select_targets(
        pool, messages, max_models=None, *, routing=None, max_tokens=None, quota_snapshot=None,
    ):
        captured["routing"] = routing
        return [target], 1

    def fake_fan_out(pool, messages, picks, **kwargs):
        return [("alpha/alpha-small", "ok")], []

    monkeypatch.setenv("FREELLMPOOL_MODE", "wise")
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: FakePool()))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")
    monkeypatch.setattr("freellmpool.tokenmax.select_targets", fake_select_targets)
    monkeypatch.setattr("freellmpool.tokenmax.fan_out", fake_fan_out)

    assert main(["tokenmax", "hello", "--mode", "normal", "--no-synthesize"]) == 0

    assert captured["routing"] == "fair"


def test_wise_tokenmax_prefers_declared_headroom(providers, env, quota, monkeypatch, capsys):
    from helpers import make_post

    from freellmpool.cli import main
    from freellmpool.router import Pool

    post = make_post({})
    pool = Pool(providers, quota=quota, env={**env, "FREELLMPOOL_MODE": "wise"}, post=post)
    monkeypatch.setenv("FREELLMPOOL_MODE", "wise")
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["tokenmax", "hello", "--no-synthesize"]) == 0

    assert "TOKENMAX — 1 models" in capsys.readouterr().out
    assert len(post.calls) == 1
    assert "alpha.test" in post.calls[0]["url"]


def test_wise_tokenmax_synthesis_uses_declared_headroom(providers, env, quota, monkeypatch, capsys):
    from helpers import make_post

    from freellmpool.cli import main
    from freellmpool.router import Pool

    post = make_post({})
    pool = Pool(providers, quota=quota, env={**env, "FREELLMPOOL_MODE": "wise"}, post=post)
    monkeypatch.setenv("FREELLMPOOL_MODE", "wise")
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["tokenmax", "hello"]) == 0

    assert "SYNTHESIS" in capsys.readouterr().out
    assert [call["body"]["model"] for call in post.calls] == ["alpha-small", "alpha-small"]


def test_wise_tokenmax_skips_synthesis_when_declared_headroom_is_spent(
    providers, env, quota, monkeypatch, capsys
):
    from helpers import make_post

    from freellmpool.cli import main
    from freellmpool.router import Pool

    quota.record("alpha", "alpha-small", 1)
    post = make_post({})
    pool = Pool(providers, quota=quota, env={**env, "FREELLMPOOL_MODE": "wise"}, post=post)
    monkeypatch.setenv("FREELLMPOOL_MODE", "wise")
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["tokenmax", "hello"]) == 0

    assert len(post.calls) == 1
    assert "synthesis skipped" in capsys.readouterr().err


def test_wise_tokenmax_noninteractive_expensive_fanout_fails(
    quota, monkeypatch, capsys
):
    from helpers import make_post

    from freellmpool.cli import main
    from freellmpool.models import Model, Provider
    from freellmpool.router import Pool

    providers = [
        Provider(
            id="unknown",
            label="Unknown",
            adapter="openai",
            base_url="https://unknown.test/v1",
            auth="none",
            models=tuple(Model(f"m{i}", rpd=0) for i in range(4)),
        )
    ]
    post = make_post({})
    pool = Pool(providers, quota=quota, env={"FREELLMPOOL_MODE": "wise"}, post=post)
    monkeypatch.setenv("FREELLMPOOL_MODE", "wise")
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["tokenmax", "hello", "--max-models", "4", "--no-synthesize"]) == 4

    assert post.calls == []
    assert "wise mode refuses tokenmax fan-out" in capsys.readouterr().err


def test_wise_tokenmax_draws_down_a_shared_provider_allowance(quota, monkeypatch, capsys):
    """With 1 of a shared 50/day left, wise mode picks one model there, then moves on."""
    from helpers import make_post

    from freellmpool.cli import main
    from freellmpool.models import Model, Provider
    from freellmpool.router import Pool

    providers = [
        Provider(
            id="shared",
            label="Shared",
            adapter="openai",
            base_url="https://shared.test/v1",
            auth="none",
            models=tuple(Model(f"s{i}", rpd=50) for i in range(3)),
            rpd=50,
        ),
        Provider(
            id="other",
            label="Other",
            adapter="openai",
            base_url="https://other.test/v1",
            auth="none",
            models=(Model("o1", rpd=10),),
        ),
    ]
    quota.record("shared", "s0", 49)
    post = make_post({})
    pool = Pool(providers, quota=quota, env={"FREELLMPOOL_MODE": "wise"}, post=post)
    monkeypatch.setenv("FREELLMPOOL_MODE", "wise")
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["tokenmax", "hello", "--max-models", "3", "--no-synthesize"]) == 0

    hosts = [call["url"].split("/")[2] for call in post.calls]
    assert sorted(hosts) == ["other.test", "shared.test"]  # not 2-3 calls to "shared"
    assert sum(quota.snapshot().get(f"shared::s{i}", 0) for i in range(3)) == 50


def _shared_pool(quota, *, other_rpd=None):
    """Three models sharing one 50/day provider allowance (OpenRouter-style), plus an
    optional second provider with its own per-model cap."""
    from helpers import make_post

    from freellmpool.models import Model, Provider
    from freellmpool.router import Pool

    providers = [
        Provider(
            id="shared",
            label="Shared",
            adapter="openai",
            base_url="https://shared.test/v1",
            auth="none",
            models=tuple(Model(f"s{i}", rpd=50) for i in range(3)),
            rpd=50,
        )
    ]
    if other_rpd is not None:
        providers.append(
            Provider(
                id="other",
                label="Other",
                adapter="openai",
                base_url="https://other.test/v1",
                auth="none",
                models=(Model("o1", rpd=other_rpd),),
            )
        )
    post = make_post({})
    return Pool(providers, quota=quota, env={"FREELLMPOOL_MODE": "wise"}, post=post), post


def _shared_used(quota):
    return sum(quota.snapshot().get(f"shared::s{i}", 0) for i in range(3))


def test_wise_second_opinion_draws_down_a_shared_provider_allowance(quota, monkeypatch, capsys):
    """49 of a shared 50/day used: the wise panel asks one model there, not all three."""
    from freellmpool.cli import main
    from freellmpool.router import Pool

    quota.record("shared", "s0", 49)
    pool, post = _shared_pool(quota)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["ask", "hello", "--mode", "wise", "--second-opinion", "--opinions", "3"]) == 0

    assert len(post.calls) == 1
    assert _shared_used(quota) == 50


def test_wise_second_opinion_rechecks_headroom_before_synthesis(quota, monkeypatch, capsys):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    quota.record("shared", "s0", 49)
    pool, post = _shared_pool(quota, other_rpd=1)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    argv = ["ask", "hello", "--mode", "wise", "--second-opinion", "--opinions", "3", "--synthesize"]
    assert main(argv) == 0

    hosts = sorted(call["url"].split("/")[2] for call in post.calls)
    assert hosts == ["other.test", "shared.test"]  # the panel only; no synthesis call
    assert _shared_used(quota) == 50
    assert "skipped: declared local free quota is exhausted" in capsys.readouterr().out


def test_wise_second_opinion_refuses_when_declared_quota_is_exhausted(
    quota, monkeypatch, capsys
):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    quota.record("shared", "s0", 50)
    pool, post = _shared_pool(quota)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["ask", "hello", "--mode", "wise", "--second-opinion"]) == 4

    assert post.calls == []
    assert "declared local free quota is exhausted" in capsys.readouterr().err


@pytest.mark.parametrize("model", ["auto", "gpt-4o-mini"])
def test_wise_second_opinion_treats_an_automatic_model_as_unpinned(
    model, quota, monkeypatch, capsys
):
    """`--model auto` (or an alias for it) selects the same targets as no model, so the
    panel still draws down a shared allowance instead of overspending it."""
    from freellmpool.cli import main
    from freellmpool.router import Pool

    quota.record("shared", "s0", 49)
    pool, post = _shared_pool(quota)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    argv = ["ask", "hello", "--mode", "wise", "--second-opinion", "--opinions", "3"]
    assert main([*argv, "--model", model]) == 0

    assert len(post.calls) == 1
    assert _shared_used(quota) == 50


@pytest.mark.parametrize("model", ["auto", "gpt-4o-mini"])
def test_wise_ask_treats_an_automatic_model_as_unpinned(model, quota, monkeypatch, capsys):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    quota.record("shared", "s0", 50)
    pool, post = _shared_pool(quota)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["ask", "hello", "--mode", "wise", "--model", model]) == 4

    assert post.calls == []
    assert "declared local free quota is exhausted" in capsys.readouterr().err


def test_wise_ask_with_a_pinned_model_can_override_exhausted_declared_quota(
    quota, monkeypatch, capsys
):
    from freellmpool.cli import main
    from freellmpool.router import Pool

    quota.record("shared", "s0", 50)
    pool, post = _shared_pool(quota)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")

    assert main(["ask", "hello", "--mode", "wise", "--model", "shared/s1"]) == 0

    assert len(post.calls) == 1
    assert post.calls[0]["body"]["model"] == "s1"


def _window_pool(providers, env, quota, monkeypatch, *, small=32, other_rpd=10, fail=False):
    from dataclasses import replace

    from helpers import make_post

    from freellmpool.models import Model
    from freellmpool.router import Pool

    models = (Model("small", context=small, rpd=10), Model("large", context=8192, rpd=other_rpd))
    post = make_post({"alpha.test": (503, {})} if fail else {})
    pool = Pool([replace(providers[0], models=models)], env=env, quota=quota, post=post)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")
    return pool, post


@pytest.mark.parametrize("command", ["ask", "tokenmax"])
@pytest.mark.parametrize("other_rpd", [0, 10])
def test_wise_output_budget_prefers_fitting_declared_model_only(
    providers, env, quota, monkeypatch, command, other_rpd,
):
    from freellmpool.cli import main

    _, post = _window_pool(providers, env, quota, monkeypatch, other_rpd=other_rpd)
    args = [command, "Hello", "--mode", "wise", "--max-tokens", "100"]
    if command == "tokenmax":
        args.extend(["--max-models", "1", "--no-synthesize"])
    result = main(args)
    if other_rpd:
        assert result == 0
        assert [c["body"]["model"] for c in post.calls] == ["large"]
    else:
        assert result == 4
        assert not post.calls


def test_tokenmax_synthesis_keeps_system_and_uses_its_own_output_budget(
    providers, env, quota, monkeypatch, capsys,
):
    from freellmpool.cli import main

    _, post = _window_pool(providers, env, quota, monkeypatch, small=512)
    args = [
        "tokenmax", "Hello", "--mode", "wise", "--max-models", "1",
        "--max-tokens", "100", "--system", "Answer in French.",
    ]
    assert main(args) == 0
    assert "SYNTHESIS" in capsys.readouterr().out
    assert [c["body"]["model"] for c in post.calls] == ["small", "large"]
    for call in post.calls:
        assert call["body"]["messages"][0] == {"role": "system", "content": "Answer in French."}


@pytest.mark.parametrize("fail", [False, True])
def test_tokenmax_uses_output_budget_and_reports_no_answer_in_cli_and_mcp(
    providers, env, quota, monkeypatch, fail,
):
    from freellmpool.cli import main
    from freellmpool.mcp_server import handle_message

    pool, post = _window_pool(providers, env, quota, monkeypatch, fail=fail)
    args = ["tokenmax", "Hello", "--max-models", "1", "--max-tokens", "100", "--no-synthesize"]
    assert main(args) == (4 if fail else 0)
    message = {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {
            "name": "tokenmax", "arguments": {"prompt": "Hello", "max_models": 1, "max_tokens": 100},
        },
    }
    result = handle_message(pool, message)["result"]
    assert bool(result.get("isError")) == fail
    if fail:
        assert "Synthesize" not in result["content"][0]["text"]
    assert [c["body"]["model"] for c in post.calls] == ["large", "large"]


@pytest.mark.parametrize("console", ["buffered", "closed", "missing", "lost_on_flush"])
def test_wise_mode_never_waits_on_an_invisible_prompt(monkeypatch, quota, console):
    import io
    import sys

    from helpers import make_post

    from freellmpool.cli import main
    from freellmpool.models import Model, Provider
    from freellmpool.router import Pool

    seen = []

    class Output(io.StringIO):
        visible = ""

        def flush(self):
            if console == "lost_on_flush":
                raise BrokenPipeError("console closed")
            self.visible = self.getvalue()

    class Input(io.StringIO):
        def isatty(self):
            return True

        def readline(self):
            seen.append(output.visible)
            return "n\n"

    output = Output()
    if console == "closed":
        output.close()
    provider = Provider(
        id="local", label="Local", adapter="openai", base_url="https://local.test/v1",
        auth="none", models=tuple(Model(f"model-{i}") for i in range(4)),
    )
    post = make_post({})
    pool = Pool([provider], quota=quota, env={"FREELLMPOOL_MODE": "wise"}, post=post)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setenv("FREELLMPOOL_MODE", "wise")
    out = io.StringIO()
    with monkeypatch.context() as context:
        context.setattr(sys, "stdin", Input())
        context.setattr(sys, "stdout", out)
        context.setattr(sys, "stderr", None if console == "missing" else output)
        assert main(["tokenmax", "hello", "--max-models", "4", "--no-synthesize"]) == 4
    assert post.calls == [] and out.getvalue() == ""
    if console == "buffered":
        assert len(seen) == 1 and "Continue?" in seen[0]
    else:
        assert seen == []


@pytest.mark.parametrize(("response", "accepted"), [
    ("y\n", True), (" YES \n", True), ("n\n", False), ("", False), (None, False),
])
def test_wise_prompt_only_accepts_an_interactive_yes(response, accepted):
    import io

    from freellmpool.mode import confirm_expensive_operation

    class Terminal(io.StringIO):
        def isatty(self):
            return True

    stdin = Terminal(response or "")
    if response is None:
        stdin.close()
    assert confirm_expensive_operation("preview", stdin=stdin, stderr=io.StringIO()) is accepted


@pytest.mark.parametrize(
    "routing,flags,wanted",
    [
        ("fast", ["--mode", "wise"], ["delta"]),
        ("fast", ["--mode", "wise", "--second-opinion"], ["alpha", "delta"]),
        ("fair", ["--routing", "auto", "--second-opinion"], ["beta", "gamma"]),
        ("fair", ["--routing", "auto", "--role", "second-opinion"], ["beta", "gamma"]),
        ("fast", ["--mode", "wise", "--routing", "fair"], ["beta"]),
    ],
)
def test_cli_ask_respects_configured_routes_and_explicit_auto(
    routing, flags, wanted, quota, monkeypatch
):
    from helpers import make_post

    from freellmpool import Model, Pool, Provider
    from freellmpool.cli import main

    samples = [("alpha", 21, 10), ("beta", 0, 400), ("gamma", 1, 200), ("delta", 40, 5)]
    catalog = [
        Provider(
            key, key, "openai", f"https://{key}.test/v1", auth="none",
            models=(Model(f"model-{key}", rpd=1000),),
        )
        for key, _, _ in samples
    ]
    post = make_post({})
    env = {"FREELLMPOOL_ROUTING": routing}
    pool = Pool(catalog, quota=quota, env=env, post=post, routing=routing)
    for key, used, latency in samples:
        if used:
            quota.record(key, f"model-{key}", used)
        pool.metrics.record_success(f"{key}/model-{key}", latency)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")
    assert main(["ask", "Colors", "--opinions", "2", "--max-tokens", "200", *flags]) == 0
    assert sorted(c["body"]["model"] for c in post.calls) == [f"model-{key}" for key in wanted]


@pytest.mark.parametrize("mode", ["normal", "wise"])
def test_cli_uses_the_pool_factory_mode_snapshot(tmp_path, monkeypatch, capsys, mode):
    from freellmpool import Pool
    from freellmpool.cli import main

    path = tmp_path / "settings.toml"
    env = {"FREELLMPOOL_CONFIG_FILE": str(path)}
    path.write_text(f'[settings]\nmode="{mode}"\n', encoding="utf-8")
    original = Pool.from_default_config
    pool = original(env=env)
    other = "normal" if mode == "wise" else "wise"
    path.write_text(f'[settings]\nmode="{other}"\n', encoding="utf-8")
    saved = [pool, original(env=env)]
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: saved.pop(0)))
    for wanted in (mode, other):
        assert main(["quota-wise", "status"]) == 0
        assert f"active mode:      {wanted}" in capsys.readouterr().out


def test_mcp_status_honors_file_mode_and_environment_precedence(tmp_path):
    from freellmpool import Pool
    from freellmpool.mcp_server import handle_message

    path = tmp_path / "settings.toml"
    path.write_text('[settings]\nmode="wise"\n', encoding="utf-8")
    request = {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "free_llm_quota_wise"},
    }
    env = {"FREELLMPOOL_CONFIG_FILE": str(path)}
    for mode in ["wise", "normal"]:
        if mode == "normal":
            env["FREELLMPOOL_MODE"] = mode
        result = handle_message(Pool.from_default_config(env=env), request)["result"]
        assert f"active mode:      {mode}" in result["content"][0]["text"]


@pytest.mark.parametrize(
    ("args", "limit_option"),
    [
        (["ask", "hello", "--second-opinion"], "--opinions"),
        (["ask", "hello", "--role", "second-opinion"], "--opinions"),
        (["battle", "hello"], "--models"),
        (["recipe", "run", "second-opinion", "hello"], "--opinions"),
    ],
)
def test_wise_cli_panels_confirm_the_actual_width_before_dispatch(
    quota, monkeypatch, capsys, args, limit_option
):
    import io

    from freellmpool import Pool, cli

    pool, post = _shared_pool(quota, other_rpd=10)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    command = [*args, limit_option, "5"]
    assert cli.main(command) == 4
    assert not post.calls
    output = capsys.readouterr()
    assert "--yes" in output.err and limit_option in output.err
    assert "4 models" in output.err and not output.out
    assert cli.main([*command, "--yes"]) == 0
    assert len(post.calls) == 4
    assert _shared_used(quota) == 3


@pytest.mark.parametrize(
    "args",
    [
        ["battle", "hello", "--models", "5"],
        ["recipe", "run", "second-opinion", "hello", "--opinions", "5"],
    ],
)
def test_wise_comparisons_only_use_available_declared_slots(quota, monkeypatch, args):
    import io

    from freellmpool import Pool, cli

    quota.record("shared", "s0", 49)
    pool, post = _shared_pool(quota, other_rpd=10)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert cli.main(args) == 0
    assert len(post.calls) == 2 and _shared_used(quota) == 50


@pytest.mark.parametrize("args", [["battle", "hello"], ["recipe", "run", "second-opinion", "hello"]])
def test_wise_confirmation_does_not_enlarge_a_panel_allowance(quota, monkeypatch, capsys, args):
    from freellmpool import Pool, cli

    quota.record("shared", "s0", 50)
    pool, post = _shared_pool(quota)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr(cli, "_read_stdin", lambda: "")
    assert cli.main([*args, "--yes"]) != 0
    assert "quota" in capsys.readouterr().err
    assert not post.calls


@pytest.mark.parametrize("remaining", [0, 1])
def test_wise_single_recipe_observes_shared_allowance(quota, monkeypatch, capsys, remaining):
    from freellmpool import Pool, cli

    quota.record("shared", "s0", 50 - remaining)
    pool, post = _shared_pool(quota)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr(cli, "_read_stdin", lambda: "")
    rc = cli.main(["recipe", "run", "pr-review", "Review this change", "--max-tokens", "144"])
    assert len(post.calls) == remaining
    if remaining:
        assert rc == 0 and post.calls[0]["body"]["max_tokens"] == 144
    else:
        assert rc != 0 and "quota" in capsys.readouterr().err


def test_wise_single_recipe_chooses_a_target_with_declared_room(quota, monkeypatch):
    from freellmpool import Pool, cli

    quota.record("shared", "s0", 50)
    pool, post = _shared_pool(quota, other_rpd=1)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr(cli, "_read_stdin", lambda: "")
    assert cli.main(["recipe", "run", "pr-review", "Review this change"]) == 0
    assert [c["body"]["model"] for c in post.calls] == ["o1"]


@pytest.mark.parametrize(
    "options",
    [[], ["--role", "cheap"], ["--recipe", "pr-review"], ["--recipe", "second-opinion"]],
)
def test_wise_job_stops_on_shared_exhaustion_and_is_retryable(
    quota, tmp_path, monkeypatch, capsys, options
):
    from freellmpool import Pool, cli
    from freellmpool.jobs import JobStore

    monkeypatch.setenv("FREELLMPOOL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(tmp_path / "jobs.jsonl"))
    quota.record("shared", "s0", 50)
    pool, post = _shared_pool(quota)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    assert cli.main(["jobs", "add", *options, "Check this change"]) == 0
    assert cli.main(["jobs", "add", "A later question"]) == 0
    assert cli.main(["jobs", "run", "--max-failures", "1"]) == 4
    assert "quota" in capsys.readouterr().out and not post.calls
    first, later = JobStore().pending()
    assert later.attempt == 0
    assert first.status == "pending"
    assert cli.main(["jobs", "list", "--status", "pending"]) == 0
    pending = capsys.readouterr().out
    assert pending.index(first.job_id) < pending.index(later.job_id)
    assert cli.main(["jobs", "watch"]) == 0
    assert "running" not in capsys.readouterr().out

    # A subsequent run sees one newly available model and can finish the
    # same job, with only one dispatch even if it requests a panel.
    pool, post = _shared_pool(quota, other_rpd=1)
    assert cli.main(["jobs", "run", "--limit", "1"]) == 0
    assert [call["body"]["model"] for call in post.calls] == ["o1"]
    finished = JobStore().get(first.job_id)
    assert finished.status == "completed"
    assert not finished.attempt_metadata["resumed"]
    assert [job.job_id for job in JobStore().pending()] == [later.job_id]


@pytest.mark.parametrize("explicit", [False, True])
def test_wise_queue_uses_ask_default_unless_explicit(quota, tmp_path, monkeypatch, explicit):
    from freellmpool import Pool, cli

    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(tmp_path / "jobs.jsonl"))
    pool, post = _shared_pool(quota)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    options = ["--max-tokens", "144"] if explicit else []
    assert cli.main(["jobs", "add", "Hello", *options]) == 0
    assert cli.main(["jobs", "run"]) == 0
    assert post.calls[0]["body"]["max_tokens"] == (144 if explicit else WISE_DEFAULT_MAX_TOKENS)


def test_cancellation_wins_over_a_wise_queue_pause(quota, tmp_path, monkeypatch, capsys):
    from freellmpool import Pool, cli
    from freellmpool.jobs import JobStore

    monkeypatch.setenv("FREELLMPOOL_JOBS_PATH", str(tmp_path / "jobs.jsonl"))
    quota.record("shared", "s0", 50)
    pool, post = _shared_pool(quota)
    assert cli.main(["jobs", "add", "Check this change"]) == 0
    [job] = JobStore().pending()

    def factory(cls):
        JobStore().cancel(job.job_id)
        return pool

    monkeypatch.setattr(Pool, "from_default_config", classmethod(factory))
    assert cli.main(["jobs", "run"]) == 0
    assert "cancelled: 1" in capsys.readouterr().out
    assert JobStore().get(job.job_id).status == "cancelled"
    assert not post.calls
