from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

from freellmpool.models import Reply

ROOT = Path(__file__).resolve().parents[1]


def _load_vetter():
    path = ROOT / "scripts" / "vet_catalog.py"
    spec = importlib.util.spec_from_file_location("vet_catalog", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _provider(provider_id: str):
    return SimpleNamespace(
        id=provider_id,
        adapter="openai",
        base_url="https://example.test/v1",
        api_key=lambda env: None,
    )


def test_discovery_filters_paid_aggregator_routes(monkeypatch) -> None:
    vetter = _load_vetter()
    monkeypatch.setattr(
        vetter,
        "_http_get",
        lambda url, headers: {
            "data": [
                {"id": "vendor/paid"},
                {"id": "vendor/model:free"},
                {"id": "openrouter/free"},
                {"id": "kilo-auto/free"},
                {"id": "hy3-free"},
            ]
        },
    )

    assert vetter.list_live_models(_provider("kilo"), {}) == [
        "vendor/model:free",
        "openrouter/free",
        "kilo-auto/free",
    ]
    assert vetter.list_live_models(_provider("opencode"), {}) == ["hy3-free"]


def test_vaaya_discovery_keeps_only_free_suffix_routes(monkeypatch) -> None:
    vetter = _load_vetter()
    monkeypatch.setattr(
        vetter,
        "_http_get",
        lambda url, headers: {
            "data": [
                {"id": "vaaya/free"},
                {"id": "vaaya/best"},
                {"id": "vendor/paid"},
                {"id": "openai/gpt-oss-120b:free"},
                {"id": "hexgrad/kokoro-82m:free"},
                {"id": "openai/whisper-large-v3-turbo:free"},
            ]
        },
    )

    ids = vetter.list_live_models(_provider("vaaya"), {})

    assert ids == [
        "openai/gpt-oss-120b:free",
        "hexgrad/kokoro-82m:free",
        "openai/whisper-large-v3-turbo:free",
    ]
    assert [i for i in ids if vetter._looks_chat(i)] == ["openai/gpt-oss-120b:free"]


def test_requesty_discovery_keeps_zero_priced_chat_routes(monkeypatch) -> None:
    vetter = _load_vetter()
    monkeypatch.setattr(
        vetter,
        "_http_get",
        lambda url, headers: {
            "data": [
                {"id": "vendor/paid", "api": "chat", "input_price": 1e-06, "output_price": 2e-06},
                {"id": "vendor/free", "api": "chat", "input_price": 0, "output_price": 0},
                {"id": "vendor/embed", "api": "embedding", "input_price": 0, "output_price": 0},
                {"id": "vendor/unpriced", "api": "chat"},
            ]
        },
    )

    assert vetter.list_live_models(_provider("requesty"), {}) == ["vendor/free"]


def test_pollinations_discovery_includes_canonical_name_and_aliases(monkeypatch) -> None:
    vetter = _load_vetter()
    monkeypatch.setattr(
        vetter,
        "_http_get",
        lambda url, headers: [
            {
                "name": "openai-fast",
                "aliases": ["openai", "gpt-oss", "bad`alias", 42],
            }
        ],
    )

    assert vetter.list_live_models(_provider("pollinations"), {}) == [
        "gpt-oss",
        "openai",
        "openai-fast",
    ]


def test_ping_model_rejects_empty_http_success(monkeypatch) -> None:
    vetter = _load_vetter()
    calls = 0

    def empty_call(*args, **kwargs):
        nonlocal calls
        calls += 1
        return Reply("", "demo", "model", {})

    monkeypatch.setattr(vetter.flp_client, "call", empty_call)
    monkeypatch.setattr(vetter.time, "sleep", lambda seconds: None)

    result = vetter.ping_model(_provider("demo"), "model", {}, timeout=1.0)

    assert calls == 3
    assert result["ok"] is False
    assert result["status"] == 200
    assert result["classification"] == "empty"


def test_failure_classification_recognizes_retired_models() -> None:
    vetter = _load_vetter()

    assert vetter._classify(410, "model reached end of life") == "dead"
    assert vetter._classify(400, "The model `old` has been decommissioned") == "dead"
    assert vetter._classify(400, "Unsupported model (model=old)") == "dead"
    assert vetter._classify(400, "Unknown model: old") == "dead"
    assert vetter._classify(402, "payment method required") == "other"


def test_failure_classification_keeps_account_parameter_and_transient_failures_unconfirmed():
    vetter = _load_vetter()

    assert vetter._classify(429, "model not found") == "rate_limited"
    assert vetter._classify(402, "This model is no longer included in your plan") == "other"
    assert vetter._classify(400, "temperature is not supported for this model") == "other"
    assert vetter._classify(400, "Model 'old' is currently unavailable") == "other"
    assert vetter._classify(503, "model not found") == "server_error"


def test_failure_classification_needs_model_specific_removal_evidence():
    vetter = _load_vetter()

    # Endpoint, account and parameter errors are not the model being retired.
    data_policy = "HTTP 404: No endpoints found that match your data policy"
    assert vetter._classify(404, data_policy, "vendor/m:free") == "other"
    assert vetter._classify(400, "HTTP 400: The requested project does not exist", "m") == "other"
    assert vetter._classify(422, "HTTP 422: invalid model parameter: top_p", "m") == "other"
    assert vetter._classify(410, "HTTP 410: Gone", "m") == "other"
    assert vetter._classify(404, "HTTP 404: application not found", "ppl") == "other"
    # Wording about the model itself, or a 404/410 naming it, is.
    assert vetter._classify(404, "HTTP 404: The model `old` does not exist", "old") == "dead"
    assert vetter._classify(422, "HTTP 422: model old has been removed", "old") == "dead"
    assert vetter._classify(400, "HTTP 400: Model gemma-2.0 is deprecated", "gemma-2.0") == "dead"
    gemini = "HTTP 404: models/gemini-1.0-pro is not found for API version v1beta"
    assert vetter._classify(404, gemini, "gemini-1.0-pro") == "dead"
    assert vetter._classify(404, "HTTP 404: No endpoints found for vendor/m:free", "vendor/m:free") == "dead"


def test_ping_model_passes_the_model_to_the_classifier(monkeypatch) -> None:
    from freellmpool.errors import ProviderHTTPError

    vetter = _load_vetter()

    def gone(*args, **kwargs):
        raise ProviderHTTPError(404, "no endpoints found for demo-model", retryable=False)

    monkeypatch.setattr(vetter.flp_client, "call", gone)
    monkeypatch.setattr(vetter.time, "sleep", lambda seconds: None)

    result = vetter.ping_model(_provider("demo"), "demo-model", {}, timeout=1.0)

    assert result["classification"] == "dead"


def test_unlisted_model_is_confirmed_gone_only_on_removal_evidence():
    vetter = _load_vetter()

    def failed(status, error, classification):
        return {
            "ok": False,
            "was_enabled": True,
            "status": status,
            "error": error,
            "classification": classification,
        }

    report = {
        "providers": {
            "p": {
                "live_count": 1,
                "new_models": [],
                "removed_models": ["gone", "limited"],
                "models": {
                    "gone": failed(404, "model not found", "dead"),
                    "limited": failed(429, "slow down", "rate_limited"),
                },
            }
        }
    }

    text = vetter.summarize(report)

    assert "p/gone  (confirmed gone [dead])" in text
    assert "p/limited  (unconfirmed [rate_limited]" in text
    assert "confirmed gone [rate_limited]" not in text


def test_non_chat_detection_catches_safety_and_reward_models() -> None:
    vetter = _load_vetter()

    assert not vetter._looks_chat("nvidia/nemotron-3.5-content-safety")
    assert not vetter._looks_chat("nvidia/nemotron-4-340b-reward")
    assert not vetter._looks_chat("cohere-transcribe-03-2026")
    assert not vetter._looks_chat("google/diffusiongemma-26b-a4b-it")
    assert not vetter._looks_chat("nvidia/ising-calibration-1-35b-a3b")
    assert not vetter._looks_chat("ppl")


def test_failure_classification_ignores_policy_plan_access_and_parameter_errors():
    vetter = _load_vetter()
    model = "vendor/m:free"

    policy = "HTTP 404: No endpoints found for vendor/m:free that match your data policy"
    assert vetter._classify(404, policy, model) == "other"
    plan = "HTTP 404: Model vendor/m:free is not available on this plan"
    assert vetter._classify(404, plan, model) == "other"
    assert vetter._classify(400, "HTTP 400: Unsupported model settings: top_p", model) == "other"
    access = "HTTP 404: You do not have access to model vendor/m:free"
    assert vetter._classify(404, access, model) == "other"
    account = "HTTP 404: Model vendor/m:free is not available for your account"
    assert vetter._classify(404, account, model) == "other"
    paused = "HTTP 404: Model vendor/m:free is temporarily unavailable"
    assert vetter._classify(404, paused, model) == "other"
    upkeep = "HTTP 404: Model vendor/m:free is unavailable during maintenance, please retry in 10 minutes"
    assert vetter._classify(404, upkeep, model) == "other"
    # Retirement that applies to every account is still retirement.
    for scope in ("all accounts", "every account", "any account"):
        retired = f"HTTP 410: Model vendor/m:free has been permanently retired for {scope}"
        assert vetter._classify(410, retired, model) == "dead", scope
    # The standard OpenAI-style unknown-model answer still confirms removal.
    gone = "HTTP 404: The model `old` does not exist or you do not have access to it."
    assert vetter._classify(404, gone, "old") == "dead"
    # A word inside the model's own name is not an excuse.
    assert vetter._classify(404, "HTTP 404: model plan-7b has been removed", "plan-7b") == "dead"
