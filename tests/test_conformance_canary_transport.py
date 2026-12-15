"""The built-in canary dispatcher must send at most one request per target and feature."""

from __future__ import annotations

from typing import Any

import pytest

from freellmpool import client
from freellmpool.conformance import (
    FEATURE_CHAT,
    FEATURE_JSON,
    FEATURE_TOOLS,
    STATUS_UNAVAILABLE,
    run_target_canaries,
)
from freellmpool.errors import ProviderHTTPError
from freellmpool.models import Model, Provider, Reply


def _provider() -> Provider:
    return Provider(
        id="alpha",
        label="alpha",
        adapter="openai",
        base_url="https://alpha.test/v1",
        auth="none",
        models=(Model("model-1"),),
    )


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Answer every network attempt with a retryable 503 and record its URL."""
    attempts: list[str] = []

    def post_once(url: str, *args: Any, **kwargs: Any) -> client.HTTPResult:
        attempts.append(url)
        return client.HTTPResult(status=503, body={}, text="unavailable")

    monkeypatch.setattr(client, "_post_once", post_once)
    monkeypatch.setattr(client, "_retry_delay", lambda *args: 0.0)
    return attempts


def test_default_canary_dispatcher_does_not_retry_a_503(wire):
    features = (FEATURE_CHAT, FEATURE_JSON, FEATURE_TOOLS)
    results = run_target_canaries(_provider(), "model-1", env={}, features=features)

    assert len(wire) == len(features)
    assert all(row["status"] == STATUS_UNAVAILABLE for row in results.values())
    assert all(row["classification"] == "availability" for row in results.values())


def test_ordinary_calls_keep_the_transport_retry(wire):
    with pytest.raises(ProviderHTTPError):
        client.call(
            _provider(), "model-1", [{"role": "user", "content": "x"}], api_key=None, env={}
        )
    assert len(wire) == client._MAX_TRANSPORT_ATTEMPTS > 1


def test_injected_canary_callable_keeps_its_own_transport():
    seen: list[dict[str, Any]] = []

    def call_fn(provider: Provider, model: str, messages: Any, **kwargs: Any) -> Reply:
        seen.append(kwargs)
        return Reply(text="OK", provider_id=provider.id, model=model, raw={})

    run_target_canaries(_provider(), "model-1", env={}, features=(FEATURE_CHAT,), call_fn=call_fn)

    assert len(seen) == 1
    assert "post" not in seen[0]
