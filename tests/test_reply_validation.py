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


def _plugin_pool(providers, env, quota, message, *, text="", finish_reason=None):
    from freellmpool import plugins
    from freellmpool.models import Reply

    def adapter(provider, model, messages, **kwargs):
        return Reply(
            text=text, provider_id=provider.id, model=model, raw={},
            message=message, finish_reason=finish_reason,
        )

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


def test_typed_refusal_is_a_terminal_result_not_malformed_json(providers, env, quota):
    text = "That edition is unavailable."
    body = {"choices": [{"message": {"role": "assistant", "content": None, "refusal": text}}]}
    reply = _chat(providers, env, quota, body, response_format={"type": "json_object"})
    assert reply.text == text and reply.message["refusal"] == text


@pytest.mark.parametrize("adapter", ["sync", "async", "plugin"])
@pytest.mark.parametrize("omitted", [True, False], ids=["missing", "batch-local"])
def test_tool_call_ids_do_not_reuse_a_prior_turn(adapter, providers, env, quota, omitted):
    import asyncio

    from freellmpool import plugins
    from freellmpool.aio import AsyncPool

    body = _tool_body("f", "{}")
    message = body["choices"][0]["message"]
    if omitted:
        del message["tool_calls"][0]["id"]
    post = make_post({"alpha.test": (200, body)})

    async def apost(*args):
        return post(*args)

    history = [{"role": "user", "content": "Check the next value."}]
    seen = set()
    try:
        if adapter == "plugin":
            pool = _plugin_pool(providers, env, quota, message)
        else:
            pool = Pool(providers[:1], quota=quota, env=env, post=post)
        for _ in range(3):
            if adapter == "async":
                reply = asyncio.run(AsyncPool(pool, apost=apost).achat(history, tools=TOOLS))
            else:
                reply = pool.chat(history, tools=TOOLS)
            call_id = reply.message["tool_calls"][0]["id"]
            if not omitted and not seen:
                assert call_id == "c1"
            assert call_id and call_id not in seen
            seen.add(call_id)
            history.extend([
                reply.message,
                {"role": "tool", "tool_call_id": call_id, "content": "next"},
            ])
    finally:
        if adapter == "plugin":
            plugins._reset_for_tests()


@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize(
    "form", ["mixed", "missing_name", "single_object", "absent", "empty", "placeholder", "no_text"]
)
def test_incomplete_provider_tool_batch_is_not_a_success(
    providers, env, quota, async_mode, form
):
    import asyncio

    from freellmpool.aio import AsyncPool

    bad = _tool_body("f", "{}")
    message = bad["choices"][0]["message"]
    message["content"] = "I will check."
    if form in {"placeholder", "no_text"}:
        message["content"] = None
        del bad["choices"][0]["finish_reason"]
        if form == "placeholder":
            message["tool_calls"] = []
        message["tool_calls"].append({"id": "unfinished"})
    elif form == "absent":
        del message["tool_calls"]
    elif form == "empty":
        message["tool_calls"] = []
    elif form == "mixed":
        bad["choices"][0]["finish_reason"] = "stop"
        message["tool_calls"].append({"function": {"arguments": "{}"}})
    elif form == "missing_name":
        del message["tool_calls"][0]["function"]["name"]
    else:
        message["tool_calls"] = message["tool_calls"][0]
    post = make_post({
        "alpha.test": (200, bad),
        "beta.test": (200, _tool_body("g", "{}")),
    })

    async def apost(*args):
        return post(*args)

    pool = Pool(providers[:2], quota=quota, env=env, post=post)
    history = [{"role": "user", "content": "Check both values."}]
    if async_mode:
        reply = asyncio.run(AsyncPool(pool, apost=apost).achat(history, tools=TOOLS))
    else:
        reply = pool.chat(history, tools=TOOLS)
    assert reply.provider_id == "beta"
    assert reply.message["tool_calls"][0]["function"]["name"] == "g"
    assert len(post.calls) == 2


@pytest.mark.parametrize("empty", [None, []])
def test_text_only_provider_reply_can_explicitly_have_no_calls(providers, env, quota, empty):
    body = _text_body("available")
    body["choices"][0]["message"]["tool_calls"] = empty
    reply = _chat(providers, env, quota, body, tools=TOOLS)
    assert reply.text == "available"


@pytest.mark.parametrize("adapter", ["sync", "async", "plugin"])
def test_old_style_function_requests_use_the_same_validation_and_ids(adapter, providers, env, quota):
    import asyncio
    from copy import deepcopy

    from freellmpool import plugins
    from freellmpool.aio import AsyncPool

    body = _text_body("Checking.")
    message = body["choices"][0]["message"]
    message["function_call"] = {"name": "f", "arguments": {"x": 1}}
    body["choices"][0]["finish_reason"] = "function_call"
    original = deepcopy(body)
    post = make_post({"alpha.test": (200, body)})

    async def apost(*args):
        return post(*args)

    history = [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_0", "type": "function", "function": {"name": "f", "arguments": "{}"}}
        ]},
        {"role": "tool", "tool_call_id": "call_0", "content": "sky"},
        {"role": "user", "content": "Next shade?"},
    ]
    try:
        if adapter == "plugin":
            pool = _plugin_pool(providers, env, quota, message)
        else:
            pool = Pool(providers[:1], quota=quota, env=env, post=post)
        if adapter == "async":
            reply = asyncio.run(AsyncPool(pool, apost=apost).achat(history, tools=TOOLS, tool_choice=FORCE_F))
        else:
            reply = pool.chat(history, tools=TOOLS, tool_choice=FORCE_F)
        assert "function_call" not in reply.message
        [call] = reply.message["tool_calls"]
        assert call["id"] and call["id"] != "call_0"
        assert call["type"] == "function"
        assert call["function"]["name"] == "f"
        assert json.loads(call["function"]["arguments"]) == {"x": 1}
        assert body == original
    finally:
        if adapter == "plugin":
            plugins._reset_for_tests()


@pytest.mark.parametrize("form", ["unoffered", "missing", "mixed", "wrong_name", "incomplete"])
def test_function_call_preamble_is_not_a_success(providers, env, quota, form):
    body = _text_body("Checking.")
    choice = body["choices"][0]
    if form != "missing":
        choice["message"]["function_call"] = {"name": "f", "arguments": "{}"}
    if form == "mixed":
        choice["message"]["tool_calls"] = _tool_body("g", "{}")["choices"][0]["message"]["tool_calls"]
    if form == "incomplete":
        choice["message"]["function_call"]["arguments"] = "{"
    choice["finish_reason"] = "stop" if form == "unoffered" else "function_call"
    kwargs = {} if form == "unoffered" else {"tools": TOOLS}
    if form == "wrong_name":
        choice["message"]["function_call"]["name"] = "absent"
    with pytest.raises(AllProvidersExhausted, match="tool call"):
        _chat(providers, env, quota, body, **kwargs)


@pytest.mark.parametrize("mixed", [False, True])
def test_plugin_function_preamble_needs_one_clear_request(providers, env, quota, mixed):
    from freellmpool import plugins

    message = {"role": "assistant", "content": "Checking."}
    if mixed:
        message["function_call"] = {"name": "f", "arguments": "{}"}
        message["tool_calls"] = _tool_body("g", "{}")["choices"][0]["message"]["tool_calls"]
    try:
        pool = _plugin_pool(
            providers, env, quota, message, text=message["content"], finish_reason="function_call"
        )
        with pytest.raises(AllProvidersExhausted, match="tool call"):
            pool.chat([{"role": "user", "content": "Which shade?"}], tools=TOOLS)
    finally:
        plugins._reset_for_tests()
