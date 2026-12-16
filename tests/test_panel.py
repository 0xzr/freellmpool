from __future__ import annotations

from types import SimpleNamespace

from helpers import make_post, openai_body

from freellmpool.models import Model, Provider
from freellmpool.panel import (
    MAX_MAX_TOKENS,
    MAX_PANEL_COUNT,
    MIN_PANEL_COUNT,
    clamp_max_tokens,
    clamp_panel_count,
    messages_from_prompt,
    render_panel_markdown,
    run_panel,
    select_panel_targets,
)
from freellmpool.router import Pool


def _provider(provider_id: str, *models: str) -> Provider:
    return Provider(
        id=provider_id,
        label=provider_id.title(),
        adapter="openai",
        base_url=f"https://{provider_id}.test/v1",
        auth="none",
        models=tuple(Model(model) for model in models),
    )


def _target(provider_id: str, model: str):
    return SimpleNamespace(provider=SimpleNamespace(id=provider_id), model=model)


class _RankOnlyPool:
    def __init__(self, targets):
        self.targets = targets

    def rank_targets(self, messages, **kwargs):
        self.last_rank_kwargs = kwargs
        return list(self.targets)


def test_clamps_panel_count_and_max_tokens():
    assert clamp_panel_count(0) == MIN_PANEL_COUNT
    assert clamp_panel_count(999) == MAX_PANEL_COUNT
    assert clamp_panel_count("bad") == 3
    assert clamp_max_tokens(0) == 1
    assert clamp_max_tokens(999999) == MAX_MAX_TOKENS
    assert clamp_max_tokens("bad") == 512


def test_run_panel_returns_structured_answer_records(quota):
    providers = [
        _provider("alpha", "llama-3.1-8b"),
        _provider("beta", "qwen3-32b"),
        _provider("gamma", "mistral-7b"),
    ]
    pool = Pool(providers, quota=quota, post=make_post({}))

    result = run_panel(pool, prompt="compare options", n=2)

    assert len(result.answers) == 2
    assert all(answer.ok for answer in result.answers)
    assert all(answer.provider_id and answer.model and answer.label for answer in result.answers)
    assert all(answer.latency_ms >= 0 for answer in result.answers)
    assert len({answer.family for answer in result.answers}) == 2


def test_run_panel_clamps_max_tokens_sent_to_pool(quota):
    providers = [_provider("alpha", "llama-3.1-8b"), _provider("beta", "qwen3-32b")]
    post = make_post({})
    pool = Pool(providers, quota=quota, post=post)

    result = run_panel(pool, prompt="hi", n=2, max_tokens=999999)

    assert result.max_tokens == MAX_MAX_TOKENS
    assert {call["body"]["max_tokens"] for call in post.calls} == {MAX_MAX_TOKENS}


def test_select_panel_targets_avoids_same_family_when_alternative_exists():
    targets = [
        _target("alpha", "llama-3.1-8b"),
        _target("beta", "llama-3.3-70b"),
        _target("gamma", "qwen3-32b"),
    ]

    picks = select_panel_targets(_RankOnlyPool(targets), messages_from_prompt("hi"), n=2)

    assert [(target.provider.id, target.model) for target in picks] == [
        ("alpha", "llama-3.1-8b"),
        ("gamma", "qwen3-32b"),
    ]


def test_select_panel_targets_uses_distinct_providers_when_only_one_family_exists():
    targets = [
        _target("alpha", "llama-3.1-8b"),
        _target("beta", "llama-3.3-70b"),
        _target("gamma", "llama-4-scout-17b"),
    ]

    picks = select_panel_targets(_RankOnlyPool(targets), messages_from_prompt("hi"), n=2)

    assert [target.provider.id for target in picks] == ["alpha", "beta"]


def test_run_panel_preserves_partial_failures(quota):
    providers = [_provider("alpha", "llama-3.1-8b"), _provider("beta", "qwen3-32b")]
    pool = Pool(providers, quota=quota, post=make_post({"beta.test": (500, {"error": "down"})}))

    result = run_panel(pool, prompt="hi", n=2)

    assert len(result.answers) == 2
    assert [answer.ok for answer in result.answers].count(True) == 1
    assert any(answer.error and "HTTP 500" in answer.error for answer in result.answers)


def test_run_panel_synthesis_failure_is_nonfatal(quota):
    providers = [_provider("alpha", "llama-3.1-8b"), _provider("beta", "qwen3-32b")]

    def responder(url, headers, body):
        if "Synthesize the single" in body["messages"][0]["content"]:
            return 500, {"error": "synthesis down"}
        return 200, openai_body("ok")

    pool = Pool(providers, quota=quota, post=make_post({"test": responder}))

    result = run_panel(pool, prompt="hi", n=2, synthesize=True)

    assert len(result.successful_answers) == 2
    assert result.synthesis is not None
    assert result.synthesis.error and "synthesis down" in result.synthesis.error


def test_run_panel_empty_pool_returns_empty_result(quota):
    pool = Pool([], quota=quota)

    result = run_panel(pool, prompt="hi")

    assert result.answers == ()
    assert result.selected_count == 0


def test_render_panel_markdown_includes_answers_and_synthesis(quota):
    providers = [_provider("alpha", "llama-3.1-8b"), _provider("beta", "qwen3-32b")]
    pool = Pool(providers, quota=quota, post=make_post({}))

    result = run_panel(pool, prompt="hi", n=2, synthesize=True)
    out = render_panel_markdown(result, title="freellmpool second opinion panel")

    assert "freellmpool second opinion panel" in out
    assert out.count("###") == 3
    assert "### synthesis" in out


def test_cli_second_opinion_keeps_pins_and_settings_for_synthesis(
    quota, monkeypatch, capsys,
):
    from freellmpool.cli import main

    providers = [
        _provider("alpha", "llama-3.1-8b"),
        _provider("beta", "qwen3-32b"),
    ]
    post = make_post({})
    pool = Pool(providers, env={}, quota=quota, post=post)
    monkeypatch.setattr(Pool, "from_default_config", classmethod(lambda cls: pool))
    monkeypatch.setattr("freellmpool.cli._read_stdin", lambda: "")
    assert main([
        "ask", "Compare these ideas", "--model", "beta/qwen3-32b",
        "--second-opinion", "--synthesize", "--system", "Answer in Spanish.",
        "--max-tokens", "80", "--temperature", "0.45",
    ]) == 0
    assert "### synthesis" in capsys.readouterr().out
    assert len(post.calls) == 2
    assert [call["url"] for call in post.calls] == ["https://beta.test/v1/chat/completions"] * 2
    for call in post.calls:
        body = call["body"]
        assert body["model"] == "qwen3-32b"
        assert body["messages"][0] == {"role": "system", "content": "Answer in Spanish."}
        assert body["max_tokens"] == 80
        assert body["temperature"] == 0.45


def test_panel_synthesis_stays_within_one_shot_provider_selection(quota):
    providers = [
        _provider("alpha", "llama-3.1-8b"),
        _provider("beta", "qwen3-32b", "qwen3-235b-a22b"),
    ]
    post = make_post({})
    pool = Pool(providers, env={}, quota=quota, post=post)
    result = run_panel(
        pool, prompt="Compare", providers=iter(["beta"]), n=2, synthesize=True,
    )
    assert len(result.successful_answers) == 2
    assert result.synthesis is not None and result.synthesis.provider_id == "beta"
    assert len(post.calls) == 3


def test_synthesis_retains_system_and_requested_token_limit(quota):
    post = make_post({})
    pool = Pool([_provider("beta", "small-1", "small-2")], env={}, quota=quota, post=post)
    run_panel(
        pool, prompt="Compare", system="Use plain language.", n=2,
        synthesize=True, max_tokens=80,
    )
    assert len(post.calls) == 3
    synthesis = post.calls[-1]["body"]
    assert synthesis["max_tokens"] == 80
    assert synthesis["messages"][0] == {"role": "system", "content": "Use plain language."}


def test_panel_synthesis_keeps_conversation_without_repeating_the_question(quota):
    post = make_post({})
    pool = Pool([_provider("alpha", "chat")], env={}, quota=quota, post=post)
    history = [
        {"role": "system", "content": "Reply in Spanish."},
        {"role": "user", "content": "Clouds or trees?"},
        {"role": "assistant", "content": "Trees."},
        {"role": "user", "content": "Why that choice?"},
    ]
    run_panel(pool, prompt="Why that choice?", messages=history, synthesize=True)
    synthesis = post.calls[-1]["body"]["messages"]
    assert synthesis[:-1] == history[:-1]
    assert synthesis[-1]["content"].count("Why that choice?") == 1
    assert history[-1]["content"] == "Why that choice?"


def test_panel_does_not_spend_slots_on_known_short_contexts(quota):
    from dataclasses import replace

    providers = [
        replace(_provider("alpha", "small"), models=(Model("small", context=258),)),
        _provider("beta", "medium"),
        _provider("gamma", "large"),
    ]
    post = make_post({})
    pool = Pool(providers, env={}, quota=quota, post=post)
    # The 12-character prompt estimates to 3 tokens. Exactly 258 should fit.
    panel = run_panel(pool, prompt="Compare now!", routing="legacy", n=2, max_tokens=256)
    assert {a.provider_id for a in panel.successful_answers} == {"beta", "gamma"}
    assert len(post.calls) == 2
    fits = pool.rank_targets(
        messages_from_prompt("Compare now!"), routing="legacy", max_tokens=255,
    )
    assert "alpha" in {t.provider.id for t in fits}


def test_panel_uses_learned_windows_but_keeps_all_too_small_diagnostics(quota):
    providers = [_provider(name, name) for name in ("alpha", "beta", "gamma")]
    post = make_post({})
    pool = Pool(providers, env={}, quota=quota, post=post)
    pool._learn_context_limit("alpha/alpha", 1024)
    panel = run_panel(pool, prompt="Compare", routing="legacy", n=2, max_tokens=2048)
    assert {a.provider_id for a in panel.successful_answers} == {"beta", "gamma"}
    pinned = run_panel(
        pool, prompt="Compare", providers=["alpha"], model="alpha", max_tokens=2048,
    )
    assert len(pinned.answers) == 1
    assert "ContextWindowExceeded" in pinned.answers[0].error
    assert len(post.calls) == 2


def test_panel_quality_ranking_accounts_for_long_requested_answer(quota, monkeypatch):
    scores = {"small": 0.35, "medium": 0.45, "large": 0.55}
    monkeypatch.setattr("freellmpool.router.model_capability", lambda model, table: scores[model])
    pool = Pool(
        [_provider(model, model) for model in scores], env={}, quota=quota, post=make_post({}),
    )
    panel = run_panel(pool, prompt="Compare", routing="quality", n=2, max_tokens=2048)
    assert [a.model for a in panel.successful_answers] == ["medium", "large"]


def test_wise_panel_checks_declared_quota_before_context_fit(quota):
    from dataclasses import replace

    short = replace(_provider("short"), models=(Model("short", rpd=2, context=128),))
    wide = replace(_provider("wide"), models=(Model("wide", rpd=2, context=8192),))
    unknown = _provider("unknown", "unknown")
    post = make_post({})
    pool = Pool([short, unknown, wide], env={}, quota=quota, post=post)
    options = dict(prompt="Compare", n=2, max_tokens=256, routing="legacy", synthesize=True)
    panel = run_panel(pool, quota_snapshot=quota.snapshot(), **options)
    assert [a.provider_id for a in panel.successful_answers] == ["wide"]
    assert panel.synthesis and panel.synthesis.provider_id == "wide"
    assert len(post.calls) == 2
    assert all(call["body"]["model"] == "wide" for call in post.calls)
    # The remaining declared option cannot fit; never broaden to unknown.
    again = run_panel(pool, quota_snapshot=quota.snapshot(), **options)
    assert not again.successful_answers
    assert len(post.calls) == 2


def test_panel_requires_boolean_before_any_transport(providers, env, quota):
    import pytest

    post = make_post({})
    pool = Pool(providers[:2], quota=quota, env=env, post=post)
    with pytest.raises(ValueError, match="synthesize"):
        run_panel(pool, prompt="Compare two colors", n=2, synthesize="false")
    assert post.calls == []


def test_early_stops_are_visible_on_both_answer_and_synthesis(quota):
    from freellmpool.battle import battle_to_dict

    finishes = iter(("length", "content_filter"))

    def rule(url, headers, body):
        response = openai_body("partial draft")
        response["choices"][0]["finish_reason"] = next(finishes)
        return 200, response

    post = make_post({"demo.test": rule})
    pool = Pool([_provider("demo", "fixture")], quota=quota, env={}, post=post)
    result = run_panel(pool, prompt="Review this", n=2, synthesize=True)
    assert len(post.calls) == 2
    assert "incomplete (length)" in post.calls[1]["body"]["messages"][-1]["content"]
    [answer] = result.successful_answers
    assert answer.text == "partial draft" and answer.label == "demo/fixture"
    assert result.synthesis and result.synthesis.text == "partial draft"
    payload = battle_to_dict(result)
    assert payload["answers"][0]["finish_reason"] == "length"
    assert payload["synthesis"]["finish_reason"] == "content_filter"
    for text in (payload["markdown"], render_panel_markdown(result)):
        assert "incomplete (length)" in text and "incomplete (content_filter)" in text
        assert text.count("partial draft") == 2


def test_single_eligible_panel_member_does_not_need_a_worker(quota, monkeypatch):
    import threading

    def no_threads(self):
        raise RuntimeError("no worker threads available")

    post = make_post({})
    pool = Pool([_provider("demo", "small")], env={}, quota=quota, post=post)
    monkeypatch.setattr(threading.Thread, "start", no_threads)
    result = run_panel(pool, prompt="compare options", n=3)
    assert len(result.successful_answers) == len(post.calls) == 1
