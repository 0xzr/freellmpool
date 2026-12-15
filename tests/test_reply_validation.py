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
        (_tool_body("f", '{"x": 1}', "length"), {"tools": TOOLS}, "cut off"),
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
