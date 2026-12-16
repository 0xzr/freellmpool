from __future__ import annotations

from helpers import make_post

from freellmpool.healthcheck import HealthRow, render_health_table, run_healthcheck
from freellmpool.models import Model, Provider
from freellmpool.router import Pool


def test_render_health_table_empty():
    assert render_health_table([]) == "No configured providers to check."


def test_render_health_table_rows():
    text = render_health_table([HealthRow("demo/model", "ok", 12.0, "responded")])
    assert "demo/model" in text
    assert "ok" in text
    assert "1/1 providers ok" in text


def test_run_healthcheck_success(quota, monkeypatch):
    from freellmpool import benchmark

    provider = Provider(
        id="demo",
        label="Demo",
        adapter="openai",
        base_url="https://example.test/v1",
        auth="none",
        models=(Model("model"),),
    )
    monkeypatch.setattr(benchmark, "discover_openai_models", lambda *args, **kwargs: ["model"])

    pool = Pool([provider], quota=quota, post=make_post({}))
    rows = run_healthcheck(pool, timeout=1)
    assert len(rows) == 1
    assert rows[0].ok
    assert rows[0].target == "demo/model"
    assert quota.snapshot()["demo::model"] == 1  # the probe spent a request


def test_run_healthcheck_never_probes_an_uncatalogued_live_model(quota, monkeypatch):
    """A stale catalog makes the provider not probeable; it never picks some other
    live model (the alphabetically first one could be paid or unvetted)."""
    from freellmpool import benchmark

    provider = Provider(
        id="hugging_face",
        label="Hugging Face",
        adapter="openai",
        base_url="https://router.huggingface.co/v1",
        auth="none",
        models=(Model("meta-llama/Meta-Llama-3.1-8B-Instruct"),),
    )
    post = make_post({})

    monkeypatch.setattr(
        benchmark,
        "discover_openai_models",
        lambda *args, **kwargs: ["Qwen/Qwen3-Coder-30B-A3B-Instruct"],
    )

    rows = run_healthcheck(Pool([provider], quota=quota, post=post), timeout=1)

    assert rows[0].status == "skipped"
    assert rows[0].target == "hugging_face"
    assert rows[0].note == "not probeable: no automatic catalog model is listed by /models"
    assert post.calls == []


def test_run_healthcheck_never_probes_a_disabled_model(quota, monkeypatch):
    """Without discovery, a provider whose catalog models are all disabled is reported
    as not probeable instead of being sent to its first (disabled) model."""
    from freellmpool import benchmark

    def no_discovery(*args, **kwargs):
        raise ValueError("discovery unavailable")

    provider = Provider(
        id="demo",
        label="Demo",
        adapter="openai",
        base_url="https://example.test/v1",
        auth="none",
        models=(Model("retired", enabled=False),),
    )
    post = make_post({})
    monkeypatch.setattr(benchmark, "discover_openai_models", no_discovery)

    rows = run_healthcheck(Pool([provider], quota=quota, post=post), timeout=1)

    assert [(row.target, row.status, row.note) for row in rows] == [
        ("demo", "skipped", "not probeable: no automatic catalog model (pin one with -m)")
    ]
    assert post.calls == []
    assert "0/0 providers ok" in render_health_table(rows)


def test_run_healthcheck_never_spends_a_pin_only_model_implicitly(quota, monkeypatch):
    """A pin-only (``auto = false``) model, such as Cerebras's trial-credit
    gpt-oss-120b, is skipped without ``-m``; an automatic one is probed instead,
    and ``-m`` still probes the pinned model."""
    from freellmpool import benchmark

    def provider(provider_id, *models):
        return Provider(
            id=provider_id,
            label=provider_id,
            adapter="openai",
            base_url=f"https://{provider_id}.test/v1",
            auth="none",
            models=models,
        )

    cerebras = provider("cerebras", Model("gpt-oss-120b", auto=False))
    mixed = provider("mixed", Model("pin-only", auto=False), Model("free"))
    post = make_post({})
    monkeypatch.setattr(
        benchmark, "discover_openai_models", lambda *a, **k: ["gpt-oss-120b", "pin-only", "free"]
    )
    pool = Pool([cerebras, mixed], quota=quota, post=post)

    rows = {row.target: row for row in run_healthcheck(pool, timeout=1)}

    assert rows["cerebras"].status == "skipped"
    assert rows["mixed/free"].ok
    assert [call["body"]["model"] for call in post.calls] == ["free"]
    assert "cerebras::gpt-oss-120b" not in quota.snapshot()

    pinned = run_healthcheck(pool, model="gpt-oss-120b", providers=["cerebras"], timeout=1)
    assert [(row.target, row.status) for row in pinned] == [("cerebras/gpt-oss-120b", "ok")]


def test_run_healthcheck_keeps_its_tiny_budget_for_reasoning_models(quota, monkeypatch):
    """No 4096-token thinking floor on a health probe; a reply cut off by the 8-token
    limit before any text still shows the route answers."""
    from freellmpool import benchmark

    provider = Provider(
        id="demo",
        label="Demo",
        adapter="openai",
        base_url="https://example.test/v1",
        auth="none",
        models=(Model("gpt-oss-120b"),),
    )
    cut_off = {
        "choices": [
            {"message": {"role": "assistant", "content": ""}, "finish_reason": "length"}
        ],
        "usage": {"prompt_tokens": 3, "completion_tokens": 8},
    }
    post = make_post({"example.test": (200, cut_off)})
    monkeypatch.setattr(
        benchmark, "discover_openai_models", lambda *args, **kwargs: ["gpt-oss-120b"]
    )

    rows = run_healthcheck(Pool([provider], quota=quota, post=post), timeout=1)

    assert [call["body"]["max_tokens"] for call in post.calls] == [8]
    assert rows[0].ok
    assert rows[0].target == "demo/gpt-oss-120b"


def test_run_healthcheck_falls_back_to_catalog_model_when_discovery_is_empty(quota, monkeypatch):
    from freellmpool import benchmark

    provider = Provider(
        id="demo",
        label="Demo",
        adapter="openai",
        base_url="https://example.test/v1",
        auth="none",
        models=(Model("catalog-model"),),
    )
    post = make_post({})

    monkeypatch.setattr(
        benchmark,
        "discover_openai_models",
        lambda *args, **kwargs: [],
    )

    rows = run_healthcheck(Pool([provider], quota=quota, post=post), timeout=1)

    assert rows[0].ok
    assert rows[0].target == "demo/catalog-model"
    assert post.calls[0]["body"]["model"] == "catalog-model"


def test_run_healthcheck_does_not_post_pinned_model_missing_from_discovery(quota, monkeypatch):
    from freellmpool import benchmark

    provider = Provider(
        id="demo",
        label="Demo",
        adapter="openai",
        base_url="https://example.test/v1",
        auth="none",
        models=(Model("stale"),),
    )
    post = make_post({})

    monkeypatch.setattr(
        benchmark,
        "discover_openai_models",
        lambda *args, **kwargs: ["live"],
    )

    rows = run_healthcheck(Pool([provider], quota=quota, post=post), model="stale", timeout=1)

    assert not rows[0].ok
    assert rows[0].target == "demo/stale"
    assert rows[0].note == "model not listed by /models: stale"
    assert post.calls == []


def test_run_healthcheck_failure_and_rate_limit(monkeypatch):
    from freellmpool import healthcheck

    class FakeRow:
        def __init__(self, target: str, error: str):
            self.target = target
            self.ok = False
            self.latency_ms = None
            self.tokens = None
            self.error = error

    monkeypatch.setattr(
        healthcheck,
        "benchmark",
        lambda *args, **kwargs: [
            FakeRow("demo/a", "429 Too Many Requests"),
            FakeRow("demo/b", "500 Internal Error"),
        ],
    )

    rows = run_healthcheck(Pool([]), timeout=1)

    assert [row.status for row in rows] == ["rate_limited", "fail"]
    assert not rows[0].ok
    assert not rows[1].ok


def test_run_healthcheck_notes_for_tokens_and_empty_tokens(monkeypatch):
    from freellmpool import healthcheck

    class FakeRow:
        def __init__(self, target: str, tokens):
            self.target = target
            self.ok = True
            self.latency_ms = 10.0
            self.tokens = tokens
            self.error = None

    monkeypatch.setattr(
        healthcheck,
        "benchmark",
        lambda *args, **kwargs: [FakeRow("demo/a", 123), FakeRow("demo/b", None)],
    )

    text = render_health_table(run_healthcheck(Pool([]), timeout=1))

    assert "123 tok" in text
    assert "responded" in text


def test_render_health_table_uses_first_error_line_and_truncates_note():
    first_line = "X" * 90
    text = render_health_table([HealthRow("demo/model", "fail", None, first_line + "\nsecond")])

    assert "second" not in text
    assert "X" * 80 in text
    assert "X" * 81 not in text


def test_rate_limit_label_uses_status_not_numbers_in_the_note(quota, monkeypatch):
    from freellmpool import benchmark

    monkeypatch.setattr(benchmark, "discover_openai_models", lambda *args, **kwargs: ["small"])
    results = {
        "invalid": (400, "requested 429 tokens but fewer are available"),
        "temporary": (503, "request 14292 temporarily unavailable"),
        "busy": (429, "try again later"),
    }
    providers = [
        Provider(
            id=name, label=name, adapter="openai", auth="none",
            base_url=f"https://{name}.test/v1", models=(Model("small"),),
        )
        for name in results
    ]
    post = make_post({
        f"{name}.test": (code, {"error": {"message": note}})
        for name, (code, note) in results.items()
    })
    rows = run_healthcheck(Pool(providers, quota=quota, post=post, env={}), timeout=1)
    assert {row.target: row.status for row in rows} == {
        "invalid/small": "fail", "temporary/small": "fail", "busy/small": "rate_limited",
    }


def test_health_discovery_uses_the_same_account_as_chat(quota, monkeypatch):
    from freellmpool import benchmark

    provider = Provider(
        id="demo",
        label="Demo",
        adapter="openai",
        base_url="https://demo.test/accounts/{account_id}/v1",
        auth="none",
        models=(Model("retired"), Model("current")),
    )
    actual = "https://demo.test/accounts/north/v1"

    def discover(base_url, **kwargs):
        if base_url != actual:
            raise ValueError("account not found")
        return ["current"]

    monkeypatch.setattr(benchmark, "discover_openai_models", discover)
    post = make_post({})
    pool = Pool([provider], env={"CLOUDFLARE_ACCOUNT_ID": "north"}, quota=quota, post=post)
    [row] = run_healthcheck(pool, timeout=1)
    assert row.target == "demo/current"
    assert post.calls[0]["url"] == actual + "/chat/completions"
    assert quota.snapshot() == {"demo::current": 1}
