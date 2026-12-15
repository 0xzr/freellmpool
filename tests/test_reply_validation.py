"""A reply only counts as a success when its tool calls can be executed and a
JSON answer is standard JSON; otherwise the router fails over."""

from __future__ import annotations

import json

import pytest
from helpers import make_post

from freellmpool.errors import AllProvidersExhausted
from freellmpool.router import Pool

TOOLS = [
    {"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}},
    {"type": "function", "function": {"name": "g", "parameters": {"type": "object"}}},
]
FORCE_F = {"type": "function", "function": {"name": "f"}}


def _tool_body(name, arguments, finish_reason="tool_calls"):
    call = {"id": "c1", "type": "function", "function": {"name": name, "arguments": arguments}}
    return {
        "choices": [
            {
                "message": {"role": "assistant", "content": None, "tool_calls": [call]},
                "finish_reason": finish_reason,
            }
        ]
    }


def _text_body(text):
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


def _chat(providers, env, quota, body, **kwargs):
    post = make_post({"alpha.test": (200, body)})
    pool = Pool(providers[:1], quota=quota, env=env, post=post)
    return pool.chat([{"role": "user", "content": "go"}], **kwargs)


@pytest.mark.parametrize(
    ("body", "kwargs", "reason"),
    [
        (_tool_body("f", '{"x":'), {"tools": TOOLS}, "not a JSON object"),
        (_tool_body("f", "[]"), {"tools": TOOLS}, "not a JSON object"),
        (_tool_body("f", 3), {"tools": TOOLS}, "not a JSON object"),
        (_tool_body("f", '{"x": NaN}'), {"tools": TOOLS}, "not a JSON object"),
        (_tool_body("g", "{}"), {"tools": TOOLS, "tool_choice": FORCE_F}, "different function"),
        (_tool_body("h", "{}"), {"tools": TOOLS}, "not offered"),
        (_tool_body("f", "{}"), {"tools": TOOLS, "tool_choice": "none"}, "tool_choice is none"),
        (_tool_body("f", "{}"), {}, "without any offered tool"),
        (_tool_body("f", '{"x": 1}', "length"), {"tools": TOOLS}, r"stopped early \(length\)"),
        (
            _tool_body("f", '{"x": 1}', "content_filter"),
            {"tools": TOOLS},
            r"stopped early \(content_filter\)",
        ),
        (
            _tool_body("f", "{}"),
            {"tools": [{}], "response_format": {"type": "json_object"}},
            "not offered",
        ),
        (_text_body('{"a": NaN}'), {"response_format": {"type": "json_object"}}, "requested JSON"),
        (
            _tool_body("f", "{}"),
            {"response_format": {"type": "json_object"}},
            "without any offered tool",
        ),
    ],
)
def test_unusable_replies_fail_over(providers, env, quota, body, kwargs, reason):
    with pytest.raises(AllProvidersExhausted, match=reason):
        _chat(providers, env, quota, body, **kwargs)


def test_valid_forced_tool_call_succeeds(providers, env, quota):
    reply = _chat(
        providers, env, quota, _tool_body("f", '{"x": 1}'), tools=TOOLS, tool_choice=FORCE_F
    )
    [call] = reply.message["tool_calls"]
    assert json.loads(call["function"]["arguments"]) == {"x": 1}


def test_missing_arguments_mean_no_arguments(providers, env, quota):
    reply = _chat(providers, env, quota, _tool_body("f", None), tools=TOOLS)
    assert reply.message["tool_calls"][0]["function"]["arguments"] == "{}"


def _plugin_pool(providers, env, quota, message):
    from freellmpool import plugins
    from freellmpool.models import Reply

    def adapter(provider, model, messages, **kwargs):
        return Reply(text="", provider_id=provider.id, model=model, raw={}, message=message)

    plugins.register_adapter("toolplug", adapter)
    provider = providers[0]
    plugged = type(provider)(**{**provider.__dict__, "adapter": "toolplug"})
    return Pool([plugged], quota=quota, env=env)


def test_plugin_tool_calls_must_be_a_list(providers, env, quota):
    from freellmpool import plugins

    plugins._reset_for_tests()
    try:
        call = {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}
        pool = _plugin_pool(providers, env, quota, {"role": "assistant", "tool_calls": call})
        with pytest.raises(AllProvidersExhausted, match="malformed tool call"):
            pool.chat([{"role": "user", "content": "go"}], tools=TOOLS)
    finally:
        plugins._reset_for_tests()


def test_plugin_tool_calls_are_normalized_for_the_protocol_converters(providers, env, quota):
    from freellmpool import plugins

    plugins._reset_for_tests()
    try:
        call = {"function": {"name": "f", "arguments": {"x": 1}}}
        pool = _plugin_pool(providers, env, quota, {"role": "assistant", "tool_calls": [call]})
        reply = pool.chat([{"role": "user", "content": "go"}], tools=TOOLS)
    finally:
        plugins._reset_for_tests()
    [normalized] = reply.message["tool_calls"]
    assert normalized["type"] == "function"
    assert normalized["id"]
    assert json.loads(normalized["function"]["arguments"]) == {"x": 1}


def test_anthropic_tool_choice_none_forbids_tool_calls():
    from freellmpool.anthropic_shim import request_to_chat

    chat = request_to_chat(
        {
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [{"name": "f", "input_schema": {"type": "object"}}],
            "tool_choice": {"type": "none"},
        }
    )
    assert chat["tool_choice"] == "none"


@pytest.mark.parametrize(
    "tools",
    [
        [{"type": "custom", "function": {"name": "f"}}],
        [{"type": "function", "function": {"name": ["f"]}}],
    ],
)
def test_tool_calls_need_a_valid_function_definition(providers, env, quota, tools):
    with pytest.raises(AllProvidersExhausted, match="not offered"):
        _chat(providers, env, quota, _tool_body("f", "{}"), tools=tools)
