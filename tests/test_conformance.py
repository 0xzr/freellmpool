from __future__ import annotations

import asyncio
import base64
import binascii
import json
import struct
import threading
import urllib.request
import zlib
from pathlib import Path

import pytest
from helpers import make_post, openai_body

import freellmpool.conformance as conformance_module
from freellmpool.aio import AsyncPool
from freellmpool.client import HTTPResult
from freellmpool.conformance import (
    _RED_PIXEL,
    FEATURE_CHAT,
    FEATURE_JSON,
    FEATURE_JSON_SCHEMA,
    FEATURE_RESPONSES,
    FEATURE_STREAMING,
    FEATURE_TOOLS,
    FEATURE_VISION,
    STATUS_PASS,
    STATUS_UNSUPPORTED,
    ConformanceStore,
    classify_canary_exception,
    required_features,
    run_target_canaries,
    validate_canary_result,
)
from freellmpool.errors import NoProvidersConfigured, ProviderHTTPError
from freellmpool.models import Model, Provider, Reply
from freellmpool.proxy import (
    _anthropic_models_payload,
    _openai_models_payload,
    _responses_input_to_messages,
    _status_payload,
    serve,
)
from freellmpool.quota import QuotaStore
from freellmpool.router import Pool


def _provider(provider_id: str, adapter: str = "openai") -> Provider:
    return Provider(
        id=provider_id,
        label=provider_id,
        adapter=adapter,
        base_url=f"https://{provider_id}.test/v1",
        auth="none",
        models=(Model("model-1"),),
    )


def test_store_persists_only_bounded_machine_readable_evidence(tmp_path):
    path = tmp_path / "conformance.json"
    provider = _provider("alpha")
    store = ConformanceStore(path)

    store.record(
        provider,
        "model-1",
        FEATURE_TOOLS,
        status=STATUS_PASS,
        classification="verified",
        verified_at="2026-07-29T12:00:00Z",
    )

    loaded = ConformanceStore(path)
    evidence = loaded.evidence(provider, "model-1")
    assert evidence[FEATURE_TOOLS]["status"] == STATUS_PASS
    assert evidence[FEATURE_TOOLS]["verification_count"] == 1
    serialized = path.read_text(encoding="utf-8")
    assert "response" not in serialized
    assert "prompt" not in serialized
    assert "secret" not in serialized
    assert len(serialized) < 16_384


def test_store_invalidates_evidence_after_adapter_or_model_identity_change(tmp_path):
    path = tmp_path / "conformance.json"
    original = _provider("alpha", "openai")
    store = ConformanceStore(path)
    store.record(
        original,
        "model-1",
        FEATURE_STREAMING,
        status=STATUS_PASS,
        classification="verified",
    )

    changed_adapter = _provider("alpha", "gemini")
    assert store.evidence(changed_adapter, "model-1") == {}
    assert store.evidence(original, "renamed-model") == {}


def test_store_rejects_oversized_or_malformed_state_without_mutating_it(tmp_path):
    path = tmp_path / "conformance.json"
    path.write_text("{" + ("x" * 2_100_000), encoding="utf-8")

    store = ConformanceStore(path)

    assert store.snapshot() == {"version": 1, "targets": {}}
    assert path.stat().st_size > 2_000_000


def test_store_fails_closed_on_deeply_nested_json(tmp_path):
    path = tmp_path / "conformance.json"
    original = ("[" * 10_000) + "0" + ("]" * 10_000)
    path.write_text(original, encoding="utf-8")

    assert ConformanceStore(path).snapshot() == {"version": 1, "targets": {}}
    assert path.read_text(encoding="utf-8") == original


def test_store_evicts_oldest_target_at_bounded_capacity(tmp_path, monkeypatch):
    monkeypatch.setattr(conformance_module, "_MAX_TARGETS", 2)
    store = ConformanceStore(tmp_path / "conformance.json")
    alpha = _provider("alpha")
    beta = _provider("beta")
    gamma = _provider("gamma")
    for provider, stamp in (
        (alpha, "2026-07-29T10:00:00Z"),
        (beta, "2026-07-29T11:00:00Z"),
        (gamma, "2026-07-29T12:00:00Z"),
    ):
        store.record(
            provider,
            "model-1",
            FEATURE_CHAT,
            status=STATUS_PASS,
            classification="verified",
            verified_at=stamp,
        )

    snapshot = store.snapshot()
    assert sorted(snapshot["targets"]) == ["beta/model-1", "gamma/model-1"]
    assert store.evidence(alpha, "model-1") == {}
    assert store.evidence(beta, "model-1")[FEATURE_CHAT]["status"] == STATUS_PASS
    assert store.evidence(gamma, "model-1")[FEATURE_CHAT]["status"] == STATUS_PASS


def test_store_uses_windows_cross_process_lock_when_fcntl_is_unavailable(
    tmp_path, monkeypatch
):
    calls = []

    class FakeMsvcrt:
        LK_LOCK = 1
        LK_UNLCK = 2

        @staticmethod
        def locking(fd, mode, size):
            calls.append((mode, size))

    monkeypatch.setattr(conformance_module, "fcntl", None)
    monkeypatch.setattr(conformance_module, "msvcrt", FakeMsvcrt, raising=False)
    store = ConformanceStore(tmp_path / "conformance.json")

    with store._file_lock():
        assert calls == [(FakeMsvcrt.LK_LOCK, 1)]

    assert calls == [
        (FakeMsvcrt.LK_LOCK, 1),
        (FakeMsvcrt.LK_UNLCK, 1),
    ]


def test_store_fails_closed_without_cross_process_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(conformance_module, "fcntl", None)
    monkeypatch.setattr(conformance_module, "msvcrt", None, raising=False)
    store = ConformanceStore(tmp_path / "conformance.json")

    with pytest.raises(RuntimeError, match="cross-process"):
        store.record(
            _provider("alpha"),
            "model-1",
            FEATURE_CHAT,
            status=STATUS_PASS,
            classification="verified",
        )


def test_required_features_detects_tools_json_stream_and_vision():
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "What is shown?"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
            ],
        }
    ]
    features = required_features(
        messages,
        tools=[{"type": "function", "function": {"name": "answer"}}],
        response_format={"type": "json_object"},
        stream=True,
    )

    assert features == frozenset({"vision", FEATURE_TOOLS, FEATURE_JSON, FEATURE_STREAMING})


def test_plain_text_response_format_does_not_require_json_conformance(tmp_path):
    provider = _provider("alpha")
    store = ConformanceStore(tmp_path / "conformance.json")
    seen = []

    def post(url, headers, body, timeout):
        seen.append(body)
        return HTTPResult(
            status=200,
            body={"choices": [{"message": {"role": "assistant", "content": "ok"}}]},
            text="",
        )

    assert (
        required_features(
            [{"role": "user", "content": "plain"}],
            response_format={"type": "text"},
        )
        == frozenset()
    )
    assert required_features(
        [{"role": "user", "content": "use a tool"}],
        tools=[{"type": "function", "function": {"name": "answer"}}],
        protocol=FEATURE_RESPONSES,
    ) == frozenset({FEATURE_RESPONSES, FEATURE_TOOLS})
    pool = Pool([provider], env={}, post=post, conformance=store)
    reply = pool.chat(
        [{"role": "user", "content": "plain"}],
        response_format={"type": "text"},
    )

    assert reply.provider_id == "alpha"
    assert seen[0]["response_format"] == {"type": "text"}


def test_json_schema_requires_distinct_verified_evidence(tmp_path):
    provider = _provider("alpha")
    store = ConformanceStore(tmp_path / "conformance.json")
    store.record(
        provider,
        "model-1",
        FEATURE_JSON,
        status=STATUS_PASS,
        classification="verified",
    )
    post = make_post({"/chat/completions": (200, openai_body('{"ok": true}'))})
    pool = Pool([provider], env={}, post=post, conformance=store)
    response_format = {
        "type": "json_schema",
        "json_schema": {
            "name": "answer",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {"ok": {"type": "boolean"}},
                "required": ["ok"],
                "additionalProperties": False,
            },
        },
    }

    # JSON-object evidence is not JSON-schema evidence; the target is merely unverified
    # for json_schema (still routable), and an explicit unsupported result removes it.
    assert pool.chat([{"role": "user", "content": "json"}], response_format=response_format).provider_id == "alpha"
    store.record(provider, "model-1", FEATURE_JSON_SCHEMA, status=STATUS_UNSUPPORTED, classification="unsupported")
    calls = len(post.calls)
    with pytest.raises(NoProvidersConfigured):
        pool.chat([{"role": "user", "content": "json"}], response_format=response_format)
    assert len(post.calls) == calls

    store.record(
        provider,
        "model-1",
        FEATURE_JSON_SCHEMA,
        status=STATUS_PASS,
        classification="verified",
    )
    assert (
        pool.chat(
            [{"role": "user", "content": "json"}],
            response_format=response_format,
        ).provider_id
        == "alpha"
    )


def test_async_plain_text_response_format_does_not_require_json_conformance(tmp_path):
    provider = _provider("alpha")
    store = ConformanceStore(tmp_path / "conformance.json")
    seen = []

    async def apost(url, headers, body, timeout):
        seen.append(body)
        return HTTPResult(
            status=200,
            body={"choices": [{"message": {"role": "assistant", "content": "ok"}}]},
            text="",
        )

    pool = AsyncPool(
        Pool(
            [provider],
            env={},
            quota=QuotaStore(path=tmp_path / "quota.json"),
            post=make_post({}),
            conformance=store,
        ),
        apost=apost,
    )
    reply = asyncio.run(
        pool.achat(
            [{"role": "user", "content": "plain"}],
            response_format={"type": "text"},
        )
    )

    assert reply.provider_id == "alpha"
    assert seen[0]["response_format"] == {"type": "text"}


def test_proxy_plain_text_response_format_does_not_require_json_conformance(tmp_path):
    provider = _provider("alpha")
    store = ConformanceStore(tmp_path / "conformance.json")
    seen = []

    def post(url, headers, body, timeout):
        seen.append(body)
        return HTTPResult(
            status=200,
            body={"choices": [{"message": {"role": "assistant", "content": "ok"}}]},
            text="",
        )

    pool = Pool([provider], env={}, post=post, conformance=store)
    httpd = serve(pool, host="127.0.0.1", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    request = urllib.request.Request(
        base + "/v1/chat/completions",
        data=json.dumps(
            {
                "model": "auto",
                "messages": [{"role": "user", "content": "plain"}],
                "response_format": {"type": "text"},
            }
        ).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request) as response:  # noqa: S310 - local fixture
            assert response.status == 200
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert seen[0]["response_format"] == {"type": "text"}


def test_responses_input_image_is_preserved_and_requires_vision():
    image_url = "data:image/png;base64,AA=="
    messages = _responses_input_to_messages(
        {
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "Describe it."},
                        {"type": "input_image", "image_url": image_url},
                    ],
                }
            ]
        }
    )

    assert messages == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Describe it."},
                {"type": "image_url", "image_url": {"url": image_url}},
            ],
        }
    ]
    assert required_features(messages, protocol=FEATURE_RESPONSES) == frozenset(
        {FEATURE_RESPONSES, FEATURE_VISION}
    )


def test_fixed_vision_canary_is_a_valid_red_rgba_png():
    encoded = _RED_PIXEL.removeprefix("data:image/png;base64,")
    raw = base64.b64decode(encoded, validate=True)
    assert raw.startswith(b"\x89PNG\r\n\x1a\n")
    offset = 8
    chunks = {}
    while offset < len(raw):
        length = struct.unpack(">I", raw[offset : offset + 4])[0]
        kind = raw[offset + 4 : offset + 8]
        data = raw[offset + 8 : offset + 8 + length]
        crc = struct.unpack(">I", raw[offset + 8 + length : offset + 12 + length])[0]
        assert binascii.crc32(kind + data) & 0xFFFFFFFF == crc
        chunks.setdefault(kind, b"")
        chunks[kind] += data
        offset += 12 + length

    width, height, depth, color_type, compression, filter_method, interlace = struct.unpack(
        ">IIBBBBB", chunks[b"IHDR"]
    )
    assert (width, height, depth, color_type, compression, filter_method, interlace) == (
        1,
        1,
        8,
        6,
        0,
        0,
        0,
    )
    assert zlib.decompress(chunks[b"IDAT"]) == b"\x00\xff\x00\x00\xff"


def test_router_prefers_only_verified_feature_targets_once_evidence_exists(tmp_path):
    alpha = _provider("alpha")
    beta = _provider("beta")
    store = ConformanceStore(tmp_path / "conformance.json")
    store.record(
        alpha,
        "model-1",
        FEATURE_TOOLS,
        status=STATUS_UNSUPPORTED,
        classification="unsupported",
    )
    store.record(
        beta,
        "model-1",
        FEATURE_TOOLS,
        status=STATUS_PASS,
        classification="verified",
    )
    post = make_post({})
    pool = Pool([alpha, beta], env={}, post=post, conformance=store)

    reply = pool.chat(
        [{"role": "user", "content": "call answer"}],
        tools=[{"type": "function", "function": {"name": "answer", "parameters": {}}}],
    )

    assert reply.provider_id == "beta"
    assert "beta.test" in post.calls[0]["url"]


def test_router_preserves_exact_user_pin_even_when_feature_is_unverified(tmp_path):
    alpha = _provider("alpha")
    beta = _provider("beta")
    store = ConformanceStore(tmp_path / "conformance.json")
    store.record(
        beta,
        "model-1",
        FEATURE_TOOLS,
        status=STATUS_PASS,
        classification="verified",
    )
    post = make_post({})
    pool = Pool([alpha, beta], env={}, post=post, conformance=store)

    reply = pool.chat(
        [{"role": "user", "content": "call answer"}],
        model="model-1",
        providers=["alpha"],
        tools=[{"type": "function", "function": {"name": "answer", "parameters": {}}}],
    )

    assert reply.provider_id == "alpha"


def test_async_router_uses_only_verified_tool_targets(tmp_path):
    alpha = _provider("alpha")
    beta = _provider("beta")
    store = ConformanceStore(tmp_path / "conformance.json")
    store.record(
        beta,
        "model-1",
        FEATURE_TOOLS,
        status=STATUS_PASS,
        classification="verified",
    )
    calls = []

    async def apost(url, headers, body, timeout):
        calls.append(url)
        return HTTPResult(
            status=200,
            body={"choices": [{"message": {"role": "assistant", "content": "ok"}}]},
            text="",
        )

    pool = AsyncPool(
        Pool(
            [alpha, beta],
            env={},
            quota=QuotaStore(path=tmp_path / "quota.json"),
            post=make_post({}),
            conformance=store,
        ),
        apost=apost,
    )

    reply = asyncio.run(
        pool.achat(
            [{"role": "user", "content": "call answer"}],
            tools=[{"type": "function", "function": {"name": "answer", "parameters": {}}}],
        )
    )

    assert reply.provider_id == "beta"
    assert calls == ["https://beta.test/v1/chat/completions"]


def test_async_router_forwards_and_gates_structured_protocol_requests(tmp_path):
    alpha = _provider("alpha")
    beta = _provider("beta")
    store = ConformanceStore(tmp_path / "conformance.json")
    for feature in (FEATURE_JSON, FEATURE_RESPONSES):
        store.record(
            beta,
            "model-1",
            feature,
            status=STATUS_PASS,
            classification="verified",
        )
    bodies = []

    async def apost(url, headers, body, timeout):
        bodies.append(body)
        return HTTPResult(
            status=200,
            body={"choices": [{"message": {"role": "assistant", "content": '{"ok":true}'}}]},
            text="",
        )

    pool = AsyncPool(
        Pool(
            [alpha, beta],
            env={},
            quota=QuotaStore(path=tmp_path / "quota.json"),
            post=make_post({}),
            conformance=store,
        ),
        apost=apost,
    )

    reply = asyncio.run(
        pool.achat(
            [{"role": "user", "content": "json"}],
            response_format={"type": "json_object"},
            protocol=FEATURE_RESPONSES,
        )
    )

    assert reply.provider_id == "beta"
    assert bodies[0]["response_format"] == {"type": "json_object"}


def test_router_routes_unverified_feature_requests_and_skips_unsupported(tmp_path):
    """A fresh install has no evidence: tool/agent traffic must still route."""
    alpha = _provider("alpha")
    store = ConformanceStore(tmp_path / "conformance.json")
    post = make_post({})
    pool = Pool([alpha], env={}, post=post, conformance=store)
    tools = [{"type": "function", "function": {"name": "answer", "parameters": {}}}]

    assert pool.chat([{"role": "user", "content": "call answer"}], tools=tools).provider_id == "alpha"
    assert len(post.calls) == 1

    for model in alpha.models:
        store.record(alpha, model.name, FEATURE_TOOLS, status=STATUS_UNSUPPORTED, classification="unsupported")
    with pytest.raises(NoProvidersConfigured):
        pool.chat([{"role": "user", "content": "call answer"}], tools=tools)
    assert len(post.calls) == 1


def test_router_tries_verified_targets_before_unverified(tmp_path):
    alpha, beta = _provider("alpha"), _provider("beta")
    store = ConformanceStore(tmp_path / "conformance.json")
    for model in beta.models:
        store.record(beta, model.name, FEATURE_TOOLS, status=STATUS_PASS, classification="verified")
    pool = Pool([alpha, beta], env={}, post=make_post({}), conformance=store)
    tools = [{"type": "function", "function": {"name": "answer", "parameters": {}}}]

    ranked = pool.rank_targets([{"role": "tool", "tool_call_id": "answer", "content": "42"}])
    assert ranked[0].provider.id == "beta"
    assert {t.provider.id for t in ranked} == {"alpha", "beta"}
    assert pool.chat([{"role": "user", "content": "x"}], tools=tools).provider_id == "beta"


def test_verified_models_come_before_provider_diversity(tmp_path):
    # Provider A has two verified tool models, B one unverified. When A's first
    # model fails, A's second verified model is tried before B (sync and async).
    import dataclasses

    alpha = dataclasses.replace(_provider("alpha"), models=(Model("model-1"), Model("model-2")))
    beta = _provider("beta")
    store = ConformanceStore(tmp_path / "conformance.json")
    for model in alpha.models:
        store.record(alpha, model.name, FEATURE_TOOLS, status=STATUS_PASS, classification="verified")
    tools = [{"type": "function", "function": {"name": "answer", "parameters": {}}}]

    def script():
        seen = []

        def rule(url, headers, body):
            seen.append(body["model"])
            if len(seen) == 1:  # whichever alpha model is tried first fails
                return 400, {"error": {"message": "bad request"}}
            return 200, {"choices": [{"message": {"content": "ok"}}]}

        return {"alpha.test": rule}

    sync_post = make_post(script())
    pool = Pool([alpha, beta], env={}, post=sync_post, conformance=store)
    reply = pool.chat([{"role": "user", "content": "x"}], tools=tools)
    assert reply.provider_id == "alpha"
    assert [c["url"].split("/")[2] for c in sync_post.calls] == ["alpha.test", "alpha.test"]
    assert sync_post.calls[0]["body"]["model"] != reply.model

    async_calls = []
    inner = make_post(script())

    async def apost(url, headers, body, timeout):
        async_calls.append(url)
        return inner(url, headers, body, timeout)

    apool = AsyncPool(Pool([alpha, beta], env={}, conformance=store), apost=apost)
    areply = asyncio.run(apool.achat([{"role": "user", "content": "x"}], tools=tools))
    assert areply.provider_id == "alpha"
    assert len(async_calls) == 2 and all("alpha.test" in url for url in async_calls)


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (ProviderHTTPError(400, "tools unsupported", retryable=True), "unsupported"),
        (ProviderHTTPError(429, "rate limited", retryable=True), "rate_limit"),
        (ProviderHTTPError(503, "down", retryable=True), "availability"),
        (TimeoutError("contains-sensitive-upstream-text"), "timeout"),
    ],
)
def test_canary_failure_classification_is_privacy_safe(exc, expected):
    assert classify_canary_exception(exc) == expected
    assert "sensitive" not in classify_canary_exception(exc)


def test_tool_canary_rejects_semantically_wrong_arguments():
    reply = Reply(
        text="",
        provider_id="alpha",
        model="model-1",
        raw={},
        message={
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "record_number", "arguments": '{"number": 8}'},
                }
            ]
        },
    )

    assert validate_canary_result(FEATURE_TOOLS, reply) == "semantic_mismatch"


def test_json_canary_rejects_valid_json_with_wrong_semantics():
    reply = Reply(
        text='{"ok": false}',
        provider_id="alpha",
        model="model-1",
        raw={},
    )

    assert validate_canary_result(FEATURE_JSON, reply) == "semantic_mismatch"


def test_chat_canary_accepts_normalized_exact_result():
    reply = Reply(text="  OK. \n", provider_id="alpha", model="model-1", raw={})

    assert validate_canary_result(FEATURE_CHAT, reply) == "verified"


def test_vision_canary_requires_the_exact_expected_color_word():
    reply = Reply(
        text="The image is not red",
        provider_id="alpha",
        model="model-1",
        raw={},
    )

    assert validate_canary_result(FEATURE_VISION, reply) == "semantic_mismatch"
    reply.text = "red"
    assert validate_canary_result(FEATURE_VISION, reply) == "verified"


def test_state_json_never_contains_provider_response_or_exception_text(tmp_path):
    provider = _provider("alpha")
    path = tmp_path / "conformance.json"
    store = ConformanceStore(path)
    store.record(
        provider,
        "model-1",
        FEATURE_JSON,
        status="fail",
        classification="semantic_mismatch",
    )

    parsed = json.loads(path.read_text(encoding="utf-8"))
    feature = parsed["targets"]["alpha/model-1"]["features"][FEATURE_JSON]
    assert set(feature) == {
        "status",
        "classification",
        "verified_at",
        "verification_count",
    }


def test_protocol_conformance_operator_contract_is_documented():
    root = Path(__file__).resolve().parents[1]
    doc = (root / "docs" / "PROTOCOL_CONFORMANCE.md").read_text(encoding="utf-8")
    readme = (root / "README.md").read_text(encoding="utf-8")
    contributing = (root / "CONTRIBUTING.md").read_text(encoding="utf-8")

    for phrase in (
        "freellmpool conformance run",
        "freellmpool conformance status",
        "explicitly pinned",
        "FREELLMPOOL_CONFORMANCE_FILE",
        "FREELLMPOOL_CONFORMANCE_KEYS_JSON",
        "16",
        "never",
    ):
        assert phrase in doc
    assert "docs/PROTOCOL_CONFORMANCE.md" in readme
    assert "docs/PROTOCOL_CONFORMANCE.md" in contributing


def test_default_pool_honors_programmatic_conformance_path(tmp_path, monkeypatch):
    path = tmp_path / "custom-conformance.json"
    monkeypatch.delenv("FREELLMPOOL_CONFORMANCE_FILE", raising=False)

    pool = Pool.from_default_config(
        env={"FREELLMPOOL_CONFORMANCE_FILE": str(path)}
    )

    assert pool.conformance is not None
    assert pool.conformance.path == path


def test_status_and_model_payloads_expose_feature_evidence(tmp_path):
    provider = _provider("alpha")
    store = ConformanceStore(tmp_path / "conformance.json")
    store.record(
        provider,
        "model-1",
        FEATURE_STREAMING,
        status=STATUS_PASS,
        classification="verified",
    )
    pool = Pool([provider], env={}, post=make_post({}), conformance=store)

    status = _status_payload(pool, [])
    model_status = status["providers"][0]["models"][0]
    assert model_status["capabilities"][FEATURE_STREAMING]["status"] == STATUS_PASS
    assert model_status["verified_features"] == [FEATURE_STREAMING]

    models = _openai_models_payload(pool)
    target = next(row for row in models["data"] if row["id"] == "alpha/model-1")
    assert target["capabilities"][FEATURE_STREAMING]["status"] == STATUS_PASS
    assert target["verified_features"] == [FEATURE_STREAMING]

    anthropic = _anthropic_models_payload(pool)
    anthropic_target = next(
        row for row in anthropic["data"] if row["id"] == "alpha/model-1"
    )
    assert anthropic_target["capabilities"][FEATURE_STREAMING]["status"] == STATUS_PASS
    assert anthropic_target["verified_features"] == [FEATURE_STREAMING]


def test_verified_target_filter_reads_one_snapshot(tmp_path, monkeypatch):
    providers = [_provider("alpha"), _provider("beta")]
    store = ConformanceStore(tmp_path / "conformance.json")
    for provider in providers:
        store.record(
            provider,
            "model-1",
            FEATURE_TOOLS,
            status=STATUS_PASS,
            classification="verified",
        )
    pool = Pool(providers, env={}, post=make_post({}), conformance=store)
    original_snapshot = store.snapshot
    calls = 0

    def counted_snapshot():
        nonlocal calls
        calls += 1
        return original_snapshot()

    monkeypatch.setattr(store, "snapshot", counted_snapshot)

    assert len(store.verified_targets(pool._all_targets(), [FEATURE_TOOLS])) == 2
    assert calls == 1


def test_proxy_forwards_response_format_and_preserves_serving_provenance(tmp_path):
    provider = _provider("alpha")
    store = ConformanceStore(tmp_path / "conformance.json")
    store.record(
        provider,
        "model-1",
        FEATURE_JSON,
        status=STATUS_PASS,
        classification="verified",
    )
    seen = {}

    def post(url, headers, body, timeout):
        seen.update(body)
        return HTTPResult(
            status=200,
            body={
                "choices": [{"message": {"role": "assistant", "content": '{"ok":true}'}}],
                "usage": {},
            },
            text="",
        )

    pool = Pool([provider], env={}, post=post, conformance=store)
    httpd = serve(pool, host="127.0.0.1", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    payload = {
        "model": "auto",
        "messages": [{"role": "user", "content": "json"}],
        "response_format": {"type": "json_object"},
        "max_tokens": 16,
    }
    request = urllib.request.Request(
        base + "/v1/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request) as response:  # noqa: S310 - local fixture
            body = json.load(response)
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert seen["response_format"] == {"type": "json_object"}
    assert body["model"] == "alpha/model-1"


def test_canary_runner_uses_only_fixed_bounded_synthetic_requests():
    provider = _provider("alpha")
    calls = []

    def call_fn(provider, model, messages, **kwargs):
        calls.append({"messages": messages, **kwargs})
        if kwargs.get("tools"):
            return Reply(
                text="",
                provider_id=provider.id,
                model=model,
                raw={},
                message={
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {
                                "name": "record_number",
                                "arguments": '{"number":7}',
                            },
                        }
                    ]
                },
            )
        if kwargs.get("response_format"):
            return Reply(text='{"ok":true}', provider_id=provider.id, model=model, raw={})
        return Reply(text="OK", provider_id=provider.id, model=model, raw={})

    def stream_fn(provider, model, messages, **kwargs):
        calls.append({"messages": messages, "stream": True, **kwargs})
        yield "O"
        yield "K"

    results = run_target_canaries(
        provider,
        "model-1",
        env={},
        features=(
            "chat",
            "streaming",
            "tools",
            "json",
            "responses",
            "anthropic_messages",
        ),
        timeout=12,
        call_fn=call_fn,
        stream_fn=stream_fn,
    )

    assert all(row == {"status": STATUS_PASS, "classification": "verified"} for row in results.values())
    assert len(calls) == 6
    assert all(call["max_tokens"] <= 16 for call in calls)
    assert all(call["enforce_thinking_floor"] is False for call in calls if "stream" not in call)
    serialized = json.dumps(calls)
    assert "AUDIT_REPORT" not in serialized
    assert "repository" not in serialized.casefold()
    assert "user content" not in serialized.casefold()


def test_canary_runner_classifies_unsupported_without_serializing_error_text():
    provider = _provider("alpha")

    def call_fn(*args, **kwargs):
        raise ProviderHTTPError(
            400,
            "tools unsupported SECRET_SHOULD_NOT_LEAK",
            retryable=True,
        )

    results = run_target_canaries(
        provider,
        "model-1",
        env={},
        features=(FEATURE_TOOLS,),
        call_fn=call_fn,
    )

    assert results == {
        FEATURE_TOOLS: {
            "status": STATUS_UNSUPPORTED,
            "classification": "unsupported",
        }
    }
    assert "SECRET_SHOULD_NOT_LEAK" not in json.dumps(results)


def test_canary_runner_rejects_unknown_or_excessive_feature_matrix():
    provider = _provider("alpha")
    with pytest.raises(ValueError, match="unknown"):
        run_target_canaries(provider, "model-1", env={}, features=("bogus",))
    with pytest.raises(ValueError, match="at most"):
        run_target_canaries(
            provider,
            "model-1",
            env={},
            features=("chat",) * 20,
        )


def test_live_protocol_stream_skips_routes_unsupported_for_that_protocol(tmp_path):
    from helpers import make_stream_post

    alpha = _provider("alpha")
    store = ConformanceStore(tmp_path / "conformance.json")
    store.record(alpha, "model-1", FEATURE_STREAMING, status=STATUS_PASS, classification="verified")
    store.record(
        alpha, "model-1", FEATURE_RESPONSES, status=STATUS_UNSUPPORTED, classification="unsupported"
    )
    pool = Pool([alpha], env={}, conformance=store, stream_post=make_stream_post({}))
    messages = [{"role": "user", "content": "x"}]

    with pytest.raises(NoProvidersConfigured):
        next(pool.stream_chat(messages, protocol=FEATURE_RESPONSES))
    assert next(pool.stream_chat(messages))["provider"] == "alpha"


def test_canary_answers_count_against_model_and_shared_provider_quota(tmp_path):
    """Every answered canary is recorded like a routed request, including one that
    fails validation; a refused request spends nothing."""
    from freellmpool.mode import target_remaining
    from freellmpool.router import Target

    provider = Provider(
        id="shared",
        label="shared",
        adapter="openai",
        base_url="https://shared.test/v1",
        auth="none",
        models=(Model("model-1"), Model("model-2")),
        rpd=50,
    )

    def call_fn(provider, model, messages, **kwargs):
        if kwargs.get("tools"):
            raise ProviderHTTPError(400, "tools unsupported", retryable=False)
        if kwargs.get("response_format"):
            return Reply(text="not json", provider_id=provider.id, model=model, raw={})
        return Reply(text="OK", provider_id=provider.id, model=model, raw={})

    def stream_fn(provider, model, messages, **kwargs):
        yield "OK"

    quota = QuotaStore(tmp_path / "quota.json")
    results = run_target_canaries(
        provider,
        "model-1",
        env={},
        features=(FEATURE_CHAT, FEATURE_STREAMING, FEATURE_TOOLS, FEATURE_JSON),
        call_fn=call_fn,
        stream_fn=stream_fn,
        quota=quota,
    )

    assert results[FEATURE_JSON]["classification"] == "malformed_json"
    assert results[FEATURE_TOOLS]["status"] == STATUS_UNSUPPORTED
    assert quota.used("shared", "model-1") == 3
    other = Target(provider, "model-2", 0)
    assert target_remaining(other, QuotaStore(tmp_path / "quota.json").snapshot()) == 47


def _cloudflare_provider() -> Provider:
    return Provider(
        id="cloudflare",
        label="Cloudflare",
        adapter="cloudflare",
        base_url="https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1",
        key_env="CLOUDFLARE_API_TOKEN",
        extra_env=("CLOUDFLARE_ACCOUNT_ID",),
        models=(Model("m"),),
    )


def test_evidence_is_bound_to_the_effective_endpoint(tmp_path):
    """One Cloudflare account's `unsupported` result must not exclude another
    account, and evidence saved under the old, account-less identity is not reused."""
    from freellmpool.conformance import target_fingerprint
    from freellmpool.router import Target

    provider = _cloudflare_provider()
    target = Target(provider, "m", 0)
    path = tmp_path / "conformance.json"
    first = ConformanceStore(path, env={"CLOUDFLARE_ACCOUNT_ID": "acct-1"})
    first.record(provider, "m", FEATURE_TOOLS, status=STATUS_UNSUPPORTED, classification="unsupported")
    assert first.eligible_targets([target], {FEATURE_TOOLS}) == []

    second = ConformanceStore(path, env={"CLOUDFLARE_ACCOUNT_ID": "acct-2"})
    assert second.evidence(provider, "m") == {}
    assert second.eligible_targets([target], {FEATURE_TOOLS}) == [target]

    legacy = tmp_path / "legacy.json"
    ConformanceStore(legacy).record(
        provider, "m", FEATURE_TOOLS, status=STATUS_UNSUPPORTED, classification="unsupported"
    )
    assert ConformanceStore(legacy, env={"CLOUDFLARE_ACCOUNT_ID": "acct-1"}).evidence(provider, "m") == {}

    # An endpoint without an account template keeps one identity either way.
    plain = _provider("alpha")
    assert target_fingerprint(plain, "model-1", env={}) == target_fingerprint(plain, "model-1")


def test_evidence_from_the_16_token_canary_no_longer_excludes_a_reasoning_model(tmp_path):
    """An `unsupported` row a reasoning model got from the old 16-token canary
    (stored under the plain target fingerprint) is not read, so the route is
    eligible again without a rerun; other models keep their evidence."""
    from freellmpool.conformance import target_fingerprint
    from freellmpool.router import Target

    provider = Provider(
        id="groq",
        label="groq",
        adapter="openai",
        base_url="https://groq.test/v1",
        auth="none",
        models=(Model("openai/gpt-oss-120b"), Model("llama-3.3-70b")),
    )
    path = tmp_path / "conformance.json"
    row = {
        "status": STATUS_UNSUPPORTED,
        "classification": "unsupported",
        "verified_at": "2026-12-15T00:00:00Z",
        "verification_count": 1,
    }
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "targets": {
                    f"groq/{model}": {
                        "fingerprint": target_fingerprint(provider, model),
                        "features": {FEATURE_TOOLS: row},
                    }
                    for model in ("openai/gpt-oss-120b", "llama-3.3-70b")
                },
            }
        ),
        encoding="utf-8",
    )
    store = ConformanceStore(path)
    reasoning = Target(provider, "openai/gpt-oss-120b", 0)
    plain = Target(provider, "llama-3.3-70b", 0)

    assert store.evidence(provider, "openai/gpt-oss-120b") == {}
    assert store.eligible_targets([reasoning, plain], {FEATURE_TOOLS}) == [reasoning]

    store.record(
        provider, "openai/gpt-oss-120b", FEATURE_TOOLS, status=STATUS_PASS, classification="verified"
    )
    assert store.evidence(provider, "openai/gpt-oss-120b")[FEATURE_TOOLS]["status"] == STATUS_PASS


def test_streaming_canary_sends_its_exact_budget_to_a_reasoning_model(monkeypatch):
    """The streamed canary sends the same bounded reasoning budget as the
    buffered ones, not the 4,096-token floor routed requests get."""
    import httpx

    from freellmpool import client

    sent: list[dict] = []

    def handler(request):
        sent.append(json.loads(request.content))
        sse = b'data: {"choices":[{"delta":{"content":"OK"}}]}\n\ndata: [DONE]\n\n'
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse)

    transport = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(client, "_client", lambda: transport)
    provider = Provider(
        id="groq",
        label="groq",
        adapter="openai",
        base_url="https://groq.test/v1",
        auth="none",
        models=(Model("openai/gpt-oss-120b"),),
    )
    results = run_target_canaries(
        provider,
        "openai/gpt-oss-120b",
        env={},
        features=(FEATURE_STREAMING,),
        call_fn=lambda *args, **kwargs: None,  # unused; the stream is the default one
    )

    assert results[FEATURE_STREAMING]["status"] == STATUS_PASS
    assert [body["max_tokens"] for body in sent] == [512]
    assert 512 < client._THINKING_FLOOR


def test_reasoning_model_canaries_get_room_to_answer():
    """16 output tokens is all reasoning for gpt-oss: the reply comes back empty
    and Groq answers the forced tool call with 400 tool_use_failed, which was
    recorded as unsupported. Every buffered canary now sends 512 to a reasoning
    model and still never applies the routed-request floor."""
    provider = _provider("alpha")
    budgets: list[tuple[str, int, bool]] = []

    def call_fn(provider, model, messages, **kwargs):
        budgets.append((model, kwargs["max_tokens"], kwargs["enforce_thinking_floor"]))
        if kwargs["max_tokens"] < 64:
            # What a reasoning model does with a tiny budget.
            raise ProviderHTTPError(400, "tool_use_failed", retryable=False)
        if kwargs.get("tools"):
            return Reply(
                text="",
                provider_id=provider.id,
                model=model,
                raw={},
                message={
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {"name": "record_number", "arguments": '{"number":7}'},
                        }
                    ]
                },
            )
        return Reply(text="OK", provider_id=provider.id, model=model, raw={})

    results = run_target_canaries(
        provider,
        "openai/gpt-oss-120b",
        env={},
        features=("chat", "tools"),
        call_fn=call_fn,
        stream_fn=lambda *args, **kwargs: iter(()),
    )

    assert results["tools"] == {"status": STATUS_PASS, "classification": "verified"}
    assert results["chat"]["status"] == STATUS_PASS
    assert budgets == [
        ("openai/gpt-oss-120b", 512, False),
        ("openai/gpt-oss-120b", 512, False),
    ]


def test_an_injected_stream_callable_keeps_its_signature():
    """A stream callable written against stream_call's earlier signature (no
    enforce_thinking_floor) still runs."""
    seen: list[int] = []

    def stream_fn(provider, model, messages, *, api_key, env, max_tokens, temperature, timeout):
        seen.append(max_tokens)
        yield "OK"

    results = run_target_canaries(
        _provider("alpha"),
        "model-1",
        env={},
        features=(FEATURE_STREAMING,),
        call_fn=lambda *args, **kwargs: None,
        stream_fn=stream_fn,
    )

    assert results[FEATURE_STREAMING]["status"] == STATUS_PASS
    assert seen == [16]


def test_a_run_stops_once_the_shared_daily_allowance_is_used_up(tmp_path):
    """With 49 of OpenRouter's shared 50 used, a matrix spends the last one and
    stops; the skipped features keep whatever evidence they had."""
    provider = Provider(
        id="openrouter",
        label="openrouter",
        adapter="openai",
        base_url="https://openrouter.test/v1",
        auth="none",
        models=(Model("model-1:free"), Model("model-2:free")),
        rpd=50,
    )
    quota = QuotaStore(tmp_path / "quota.json")
    for _ in range(49):
        quota.record("openrouter", "model-2:free")
    calls: list[str] = []

    def call_fn(provider, model, messages, **kwargs):
        calls.append(model)
        return Reply(text="OK", provider_id=provider.id, model=model, raw={})

    def stream_fn(provider, model, messages, **kwargs):
        calls.append(model)
        yield "OK"

    results = run_target_canaries(
        provider,
        "model-1:free",
        env={},
        features=(FEATURE_CHAT, FEATURE_STREAMING, FEATURE_TOOLS, FEATURE_JSON),
        call_fn=call_fn,
        stream_fn=stream_fn,
        quota=quota,
    )

    assert calls == ["model-1:free"]
    assert list(results) == [FEATURE_CHAT]
    assert quota.used("openrouter", "model-1:free") == 1


def test_a_pool_reads_an_env_less_store_under_its_own_account(tmp_path):
    """A store passed to Pool without an environment reads evidence recorded for
    the pool's Cloudflare account, and stays unbound for other pools."""
    from freellmpool.router import Target

    provider = _cloudflare_provider()
    target = Target(provider, "m", 0)
    path = tmp_path / "conformance.json"
    ConformanceStore(path, env={"CLOUDFLARE_ACCOUNT_ID": "acct-1"}).record(
        provider, "m", FEATURE_TOOLS, status=STATUS_UNSUPPORTED, classification="unsupported"
    )
    shared = ConformanceStore(path)

    same = Pool([provider], env={"CLOUDFLARE_ACCOUNT_ID": "acct-1"}, conformance=shared)
    other = Pool([provider], env={"CLOUDFLARE_ACCOUNT_ID": "acct-2"}, conformance=shared)

    assert same.conformance is not None and other.conformance is not None
    assert same.conformance.eligible_targets([target], {FEATURE_TOOLS}) == []
    assert other.conformance.eligible_targets([target], {FEATURE_TOOLS}) == [target]
    assert shared.env is None
    bound = ConformanceStore(path, env={"CLOUDFLARE_ACCOUNT_ID": "acct-1"})
    assert Pool([provider], env={}, conformance=bound).conformance is bound


@pytest.mark.parametrize(
    "historical",
    [
        {"role": "assistant", "content": "", "tool_calls": [{"type": "function"}]},
        {"role": "tool", "tool_call_id": "sample", "content": "4"},
        {"role": "assistant", "function_call": {"name": "size", "arguments": "{}"}},
        {"role": "function", "name": "size", "content": "4"},
    ],
)
def test_tool_history_and_visual_input_both_require_evidence(historical):
    image = {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "sample"}}]}
    for messages in ([historical, image], [image, historical]):
        assert required_features(iter(messages)) == frozenset({FEATURE_TOOLS, FEATURE_VISION})


def test_router_carries_tool_requirements_into_follow_up_turns(tmp_path):
    alpha, beta = _provider("alpha"), _provider("beta")
    store = ConformanceStore(tmp_path / "conformance.json")
    store.record(beta, "model-1", FEATURE_TOOLS, status=STATUS_PASS, classification="verified")
    pool = Pool([alpha, beta], env={}, post=make_post({}), conformance=store)
    messages = [
        {"role": "user", "content": "What size?"},
        {"role": "assistant", "content": "", "tool_calls": [{
            "id": "sample", "type": "function", "function": {"name": "size", "arguments": "{}"},
        }]},
        {"role": "tool", "tool_call_id": "sample", "content": "4"},
    ]
    assert [t.provider.id for t in pool.rank_targets(messages)] == ["beta", "alpha"]
    assert pool.chat(messages).provider_id == "beta"
    store.record(alpha, "model-1", FEATURE_TOOLS, status=STATUS_UNSUPPORTED, classification="unsupported")
    assert [t.provider.id for t in pool.rank_targets(messages)] == ["beta"]
    assert pool.chat(messages, providers=["alpha"], model="model-1").provider_id == "alpha"


def test_evidence_snapshot_reuses_reads_but_not_caller_mutations(tmp_path, monkeypatch):
    provider = _provider("alpha")
    path = tmp_path / "features.json"
    store = ConformanceStore(path)
    kwargs = {"status": STATUS_PASS, "classification": "verified"}
    store.record(provider, "model-1", FEATURE_CHAT, **kwargs)
    original_load = store._load
    reads = []

    def tracked(**options):
        reads.append(options)
        return original_load(**options)

    monkeypatch.setattr(store, "_load", tracked)
    first = store.snapshot()
    first["targets"]["alpha/model-1"]["features"][FEATURE_CHAT]["status"] = "fail"
    first["targets"].clear()
    second = store.snapshot()
    assert store.passes(provider, "model-1", [FEATURE_CHAT])
    assert len(reads) == 1
    assert second["targets"]["alpha/model-1"]["features"][FEATURE_CHAT]["status"] == STATUS_PASS

    external = ConformanceStore(path)
    external.record(provider, "model-1", FEATURE_TOOLS, **kwargs)
    assert store.passes(provider, "model-1", [FEATURE_TOOLS])
    path.unlink()
    assert store.snapshot()["targets"] == {}


def test_evidence_read_recovers_after_transient_failure_without_a_file_change(tmp_path, monkeypatch):
    provider = _provider("alpha")
    path = tmp_path / "features.json"
    store = ConformanceStore(path)
    store.record(provider, "model-1", FEATURE_CHAT, status=STATUS_PASS, classification="verified")
    open_file = Path.open
    attempts = 0

    def flaky(file, mode="r", *args, **kwargs):
        nonlocal attempts
        if file == path and mode == "r":
            attempts += 1
            if attempts == 1:
                raise OSError("temporarily unavailable")
        return open_file(file, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", flaky)
    assert not store.passes(provider, "model-1", [FEATURE_CHAT])
    assert store.passes(provider, "model-1", [FEATURE_CHAT])


def test_cli_records_a_target_in_one_atomic_save(tmp_path, monkeypatch):
    from freellmpool import cli

    provider = _provider("alpha")
    store = ConformanceStore(tmp_path / "features.json")
    save = store._save
    saved = []

    def tracked(state):
        saved.append(state)
        save(state)

    def results(*args, **kwargs):
        return {
            f: {"status": STATUS_PASS, "classification": "verified"} for f in kwargs["features"]
        }

    monkeypatch.setattr(cli, "_runtime_catalog", lambda: [provider])
    monkeypatch.setattr(cli, "_conformance_env", lambda catalog: {})
    monkeypatch.setattr(cli, "ConformanceStore", lambda **kwargs: store)
    monkeypatch.setattr(cli, "run_target_canaries", results)
    monkeypatch.setattr(store, "_save", tracked)
    for _ in range(2):
        assert cli.main(["conformance", "run", "--features", "chat,tools,streaming"]) == 0
    assert len(saved) == 2
    evidence = store.evidence(provider, "model-1")
    assert set(evidence) == {FEATURE_CHAT, FEATURE_TOOLS, FEATURE_STREAMING}
    assert all(row["verification_count"] == 2 for row in evidence.values())


def test_record_many_validates_every_result_before_mutating_the_store(tmp_path):
    store = ConformanceStore(tmp_path / "features.json")
    provider = _provider("alpha")
    result = {"status": STATUS_PASS, "classification": "verified"}
    store.record_many(provider, "model-1", {FEATURE_CHAT: result})
    original = store.path.read_bytes()
    with pytest.raises(ValueError, match="classification"):
        store.record_many(
            provider, "model-1",
            {FEATURE_CHAT: result, FEATURE_TOOLS: {**result, "classification": ""}},
        )
    assert store.path.read_bytes() == original
    assert store.evidence(provider, "model-1")[FEATURE_CHAT]["verification_count"] == 1


@pytest.mark.parametrize(
    "stored",
    [
        '{"version":2,"targets":{}}', '{"version":true,"targets":{}}',
        '{"version":1,"targets":', '{"version":1,"targets":[]}', '[]',
    ],
)
def test_evidence_updates_preserve_future_and_interrupted_files(tmp_path, stored):
    path = tmp_path / "conformance.json"
    path.write_text(stored, encoding="utf-8")
    store = ConformanceStore(path)
    assert store.snapshot()["targets"] == {}
    with pytest.raises(OSError):
        store.record(
            _provider("alpha"), "model-1", FEATURE_CHAT,
            status=STATUS_PASS, classification="verified",
        )
    assert path.read_text(encoding="utf-8") == stored


def test_cli_conformance_store_failure_stops_before_next_target(tmp_path, monkeypatch, capsys):
    from freellmpool import cli

    store = ConformanceStore(tmp_path / "conformance.json")
    calls = []

    def canned(provider, model, **kwargs):
        calls.append(provider.id)
        return {FEATURE_CHAT: {"status": STATUS_PASS, "classification": "verified"}}

    def unavailable(state):
        raise OSError("temporary write failure")

    monkeypatch.setattr(cli, "_runtime_catalog", lambda: [_provider("alpha"), _provider("beta")])
    monkeypatch.setattr(cli, "_conformance_env", lambda catalog: {})
    monkeypatch.setattr(cli, "ConformanceStore", lambda **kwargs: store)
    monkeypatch.setattr(cli, "run_target_canaries", canned)
    monkeypatch.setattr(store, "_save", unavailable)
    code = cli.main(["conformance", "run", "--features", "chat", "--json"])
    assert code != 0
    output = capsys.readouterr()
    assert "evidence" in output.err
    assert not output.out
    assert calls == ["alpha"]


def test_store_cannot_replace_an_over_budget_history(tmp_path, monkeypatch):
    store = ConformanceStore(tmp_path / "history.json")
    data = b'{"version": 1, "targets": {}}\n' + b' ' * 2048
    store.path.write_bytes(data)
    monkeypatch.setattr(conformance_module, "_MAX_BYTES", len(data) - 1)
    with pytest.raises(OSError):
        store.record(
            _provider("alpha"), "model-1", FEATURE_CHAT,
            status=STATUS_PASS, classification="verified",
        )
    assert store.path.read_bytes() == data


def test_cli_skips_checks_when_existing_conformance_data_cannot_be_updated(
    tmp_path, monkeypatch, capsys,
):
    from freellmpool import cli

    path = tmp_path / "history.json"
    previous = b'{"version":2,"targets":{"future":{}}}'
    path.write_bytes(previous)
    calls = []

    def fake(provider, model, **kwargs):
        calls.append(provider.id)
        return {FEATURE_CHAT: {"status": STATUS_PASS, "classification": "verified"}}

    monkeypatch.setattr(cli, "_runtime_catalog", lambda: [_provider("alpha")])
    monkeypatch.setattr(
        cli, "_conformance_env", lambda catalog: {"FREELLMPOOL_CONFORMANCE_FILE": str(path)},
    )
    monkeypatch.setattr(cli, "run_target_canaries", fake)
    code = cli.main(["conformance", "run", "--features", "chat", "--json"])
    output = capsys.readouterr()
    assert calls == []
    assert code != 0 and not output.out and "evidence" in output.err
    assert path.read_bytes() == previous


@pytest.mark.parametrize("mode", ["rank", "sync", "async", "stream"])
def test_routing_uses_one_snapshot_and_one_lookup_per_candidate(tmp_path, monkeypatch, mode):
    from helpers import make_stream_post

    alpha, beta, gamma = (_provider(name) for name in ("alpha", "beta", "gamma"))
    store = ConformanceStore(tmp_path / "conformance.json", env={})
    for feature in (FEATURE_TOOLS, FEATURE_STREAMING):
        store.record(beta, "model-1", feature, status=STATUS_PASS, classification="verified")
        store.record(
            gamma, "model-1", feature, status=STATUS_UNSUPPORTED, classification="unsupported"
        )
    post = make_post({})
    pool = Pool(
        [alpha, beta, gamma], env={}, quota=QuotaStore(tmp_path / "quota.json"),
        conformance=store, post=post, stream_post=make_stream_post(),
    )
    reads = []
    original_snapshot = store.snapshot
    original_evidence = store.evidence

    def snapshot():
        reads.append("snapshot")
        return original_snapshot()

    def evidence(provider, model, *, snapshot):
        reads.append(provider.id)
        return original_evidence(provider, model, snapshot=snapshot)

    async def apost(*args):
        return post(*args)

    monkeypatch.setattr(store, "snapshot", snapshot)
    monkeypatch.setattr(store, "evidence", evidence)
    messages = [{"role": "tool", "tool_call_id": "answer", "content": "42"}]
    if mode == "rank":
        assert [t.provider.id for t in pool.rank_targets(messages)] == ["beta", "alpha"]
    elif mode == "sync":
        assert pool.chat(messages).provider_id == "beta"
    elif mode == "async":
        assert asyncio.run(AsyncPool(pool, apost=apost).achat(messages)).provider_id == "beta"
    else:
        meta, *chunks = pool.stream_chat(messages)
        assert meta["provider"] == "beta" and chunks == ["ok"]
    assert reads == ["snapshot", "alpha", "beta", "gamma"]


@pytest.mark.parametrize("feature", [FEATURE_JSON, FEATURE_JSON_SCHEMA])
@pytest.mark.parametrize(
    ("text", "classification"),
    [
        ('{"ok": 1}', "semantic_mismatch"),
        ('{"ok": 1.0}', "semantic_mismatch"),
        ('{"ok": true, "note": "ok"}', "semantic_mismatch"),
        ('{"ok": true}', "verified"),
    ],
)
def test_json_canary_requires_the_exact_boolean_object(feature, text, classification):
    reply = Reply(text=text, provider_id="alpha", model="model-1", raw={})
    assert validate_canary_result(feature, reply) == classification


def test_utf8_signature_keeps_verification_history_readable_and_updatable(tmp_path):
    path = tmp_path / "evidence.json"
    p = _provider("alpha")
    store = ConformanceStore(path)
    store.record(p, "model-1", FEATURE_TOOLS, status=STATUS_PASS, classification="verified")
    path.write_text(path.read_text(encoding="utf-8"), encoding="utf-8-sig")
    reopened = ConformanceStore(path)
    assert reopened.evidence(p, "model-1")[FEATURE_TOOLS]["verification_count"] == 1
    reopened.record(p, "model-1", FEATURE_TOOLS, status=STATUS_PASS, classification="verified")
    assert ConformanceStore(path).evidence(p, "model-1")[FEATURE_TOOLS]["verification_count"] == 2


def test_buffered_answer_uses_quota_but_is_not_streaming_evidence(tmp_path, monkeypatch):
    import httpx

    from freellmpool import client
    from freellmpool.quota import QuotaStore

    quota = QuotaStore(path=tmp_path / "usage.json")
    provider = _provider("alpha")
    sent = []

    def reply(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=openai_body("OK"))

    with httpx.Client(transport=httpx.MockTransport(reply)) as transport:
        monkeypatch.setattr(client, "_client", lambda: transport)
        result = run_target_canaries(
            provider, "model-1", env={}, features=(FEATURE_STREAMING,), quota=quota,
        )

    assert len(sent) == 1 and sent[0]["stream"] is True
    assert quota.snapshot() == {"alpha::model-1": 1}
    assert result[FEATURE_STREAMING] == {"status": "fail", "classification": "semantic_mismatch"}
