from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN_MODULE = Path(__file__).resolve().parents[1] / "llm_freellmpool.py"
STABLE_TARGET = "groq/openai/gpt-oss-20b"


@pytest.fixture()
def plugin(monkeypatch):
    fake_llm = types.ModuleType("llm")

    class Model:
        pass

    class Options:
        pass

    fake_llm.Model = Model
    fake_llm.Options = Options
    fake_llm.hookimpl = lambda function: function
    monkeypatch.setitem(sys.modules, "llm", fake_llm)

    spec = importlib.util.spec_from_file_location("llm_freellmpool_under_test", PLUGIN_MODULE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def test_register_models_registers_the_expected_non_streaming_model(plugin) -> None:
    registered = []

    plugin.register_models(registered.append)

    assert len(registered) == 1
    model = registered[0]
    assert isinstance(model, plugin.llm.Model)
    assert model.model_id == "freellmpool"
    assert model.can_stream is False
    assert issubclass(model.Options, plugin.llm.Options)


def test_execute_rebuilds_conversation_and_routes_an_explicit_model(plugin, monkeypatch) -> None:
    calls = []

    class FakePool:
        @classmethod
        def from_default_config(cls):
            return cls()

        def chat(self, messages, *, model, providers):
            calls.append({"messages": messages, "model": model, "providers": providers})
            return SimpleNamespace(
                text="mocked answer",
                provider_id="groq",
                model="openai/gpt-oss-20b",
            )

    monkeypatch.setattr(plugin, "Pool", FakePool)
    previous = SimpleNamespace(
        prompt=SimpleNamespace(prompt="Earlier question"),
        text=lambda: "Earlier answer",
    )
    prompt = SimpleNamespace(
        system="Be concise",
        prompt="Current question",
        options=SimpleNamespace(target=STABLE_TARGET),
    )
    response = SimpleNamespace(response_json=None)

    chunks = list(
        plugin.Freellmpool().execute(
            prompt,
            stream=False,
            response=response,
            conversation=SimpleNamespace(responses=[previous]),
        )
    )

    assert chunks == ["mocked answer"]
    assert calls == [
        {
            "messages": [
                {"role": "system", "content": "Be concise"},
                {"role": "user", "content": "Earlier question"},
                {"role": "assistant", "content": "Earlier answer"},
                {"role": "user", "content": "Current question"},
            ],
            "model": "openai/gpt-oss-20b",
            "providers": ["groq"],
        }
    ]
    assert response.response_json == {
        "provider": "groq",
        "model": "openai/gpt-oss-20b",
    }


def test_execute_leaves_auto_routing_unpinned(plugin, monkeypatch) -> None:
    calls = []

    class FakePool:
        @classmethod
        def from_default_config(cls):
            return cls()

        def chat(self, messages, *, model, providers):
            calls.append((messages, model, providers))
            return SimpleNamespace(text="auto answer", provider_id="keyless", model="model")

    monkeypatch.setattr(plugin, "Pool", FakePool)
    prompt = SimpleNamespace(
        system=None,
        prompt="Hello",
        options=SimpleNamespace(target="auto"),
    )

    assert list(
        plugin.Freellmpool().execute(
            prompt,
            stream=False,
            response=SimpleNamespace(response_json=None),
            conversation=None,
        )
    ) == ["auto answer"]
    assert calls == [([{"role": "user", "content": "Hello"}], None, None)]


def test_execute_flushes_before_returning_to_a_long_lived_client(plugin, monkeypatch):
    events = []

    class ShortLivedPool:
        def chat(self, messages, **kwargs):
            events.append("chat")
            return SimpleNamespace(text="ok", provider_id="alpha", model="m")

        def flush(self):
            events.append("flush")

    monkeypatch.setattr(plugin.Pool, "from_default_config", staticmethod(ShortLivedPool))
    prompt = SimpleNamespace(prompt="Hello", system=None, options=SimpleNamespace(target="auto"))
    response = SimpleNamespace()
    replies = plugin.Freellmpool().execute(prompt, False, response, None)
    assert next(replies) == "ok"
    assert events == ["chat", "flush"]


@pytest.mark.parametrize("outcome", ["exception", "length", "content_filter"])
def test_execute_flushes_failures_and_never_yields_a_blank_answer(plugin, monkeypatch, outcome):
    events = []
    monkeypatch.setattr(plugin.llm, "ModelError", ValueError, raising=False)

    class ShortLivedPool:
        def chat(self, messages, **kwargs):
            if outcome == "exception":
                raise ValueError("exception")
            return SimpleNamespace(text="", provider_id="alpha", model="m", finish_reason=outcome)

        def flush(self):
            events.append("flush")

    monkeypatch.setattr(plugin.Pool, "from_default_config", staticmethod(ShortLivedPool))
    prompt = SimpleNamespace(prompt="Hello", system=None, options=SimpleNamespace(target="auto"))
    with pytest.raises(ValueError, match=outcome):
        list(plugin.Freellmpool().execute(prompt, False, SimpleNamespace(), None))
    assert events == ["flush"]


@pytest.mark.parametrize(
    ("tokens", "reason", "cached", "expected"),
    [
        ((12, 0), None, False, [{"input": 12, "output": 0}]),
        ((None, 2), "length", False, [{"input": None, "output": 2}]),
        ((1, None), "content_filter", False, [{"input": 1, "output": None}]),
        ((False, -1), None, False, []),
        ((12, 3), None, True, []),
    ],
)
def test_execute_preserves_usage_and_early_finish(
    plugin, monkeypatch, tokens, reason, cached, expected
):
    reply = SimpleNamespace(
        text="visible answer",
        provider_id="alpha",
        model="m",
        prompt_tokens=tokens[0],
        completion_tokens=tokens[1],
        finish_reason=reason,
        cached=cached,
    )
    pool = SimpleNamespace(chat=lambda messages, **kwargs: reply)
    monkeypatch.setattr(plugin.Pool, "from_default_config", staticmethod(lambda: pool))
    prompt = SimpleNamespace(prompt="Hello", system=None, options=SimpleNamespace(target="auto"))
    usage = []
    response = SimpleNamespace(set_usage=lambda **values: usage.append(values))
    assert list(plugin.Freellmpool().execute(prompt, False, response, None)) == ["visible answer"]
    assert usage == expected
    metadata = {"provider": "alpha", "model": "m"}
    if reason:
        metadata["finish_reason"] = reason
    assert response.response_json == metadata


@pytest.fixture()
def llm_parts(plugin, monkeypatch):
    # Current llm uses typed message parts; older releases have prompt strings only.
    parts = types.ModuleType("llm.parts")

    class TextPart:
        def __init__(self, text):
            self.text = text

    class ReasoningPart:
        def __init__(self, text):
            self.text = text

    parts.TextPart = TextPart
    parts.ReasoningPart = ReasoningPart
    monkeypatch.setitem(sys.modules, "llm.parts", parts)
    monkeypatch.setattr(plugin.llm, "ModelError", ValueError, raising=False)
    return parts


@pytest.mark.parametrize("new_text", ["", "Next"])
def test_execute_passes_the_authoritative_message_chain_once(
    plugin, monkeypatch, llm_parts, new_text
):
    calls = []
    text = llm_parts.TextPart

    def chat(messages, **kwargs):
        calls.append(messages)
        return SimpleNamespace(text="ok", provider_id="alpha", model="m")

    monkeypatch.setattr(
        plugin.Pool, "from_default_config", staticmethod(lambda: SimpleNamespace(chat=chat))
    )
    prompt = SimpleNamespace(
        prompt=new_text,
        system=None,
        options=SimpleNamespace(target="auto"),
        messages=[
            SimpleNamespace(role="system", parts=[text("Concise")]),
            SimpleNamespace(role="user", parts=[text("Fir"), text("st")]),
            SimpleNamespace(
                role="assistant", parts=[llm_parts.ReasoningPart("not visible"), text("Answer")]
            ),
            SimpleNamespace(role="user", parts=[text("Next")]),
        ],
    )
    prev = SimpleNamespace(prompt=SimpleNamespace(prompt="Old"), text=lambda: "Earlier")
    conversation = SimpleNamespace(responses=[prev]) if new_text else None
    reply = plugin.Freellmpool().execute(prompt, False, SimpleNamespace(), conversation)
    assert list(reply) == ["ok"]
    assert calls == [
        [
            {"role": "system", "content": "Concise"},
            {"role": "user", "content": "First"},
            {"role": "assistant", "content": "Answer"},
            {"role": "user", "content": "Next"},
        ]
    ]


@pytest.mark.parametrize("role", ["tool", "user"])
def test_execute_does_not_silently_drop_unsupported_message_parts(
    plugin, monkeypatch, llm_parts, role
):
    def unexpected_request():
        pytest.fail("unsupported history should be rejected before creating a pool")

    monkeypatch.setattr(plugin.Pool, "from_default_config", staticmethod(unexpected_request))
    prompt = SimpleNamespace(messages=[SimpleNamespace(role=role, parts=[object()])])
    with pytest.raises(ValueError, match="text"):
        list(plugin.Freellmpool().execute(prompt, False, SimpleNamespace(), None))
