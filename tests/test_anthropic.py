"""Anthropic Messages shim: translation + proxy route."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import pytest
from helpers import make_post, make_stream_post

from freellmpool.anthropic_shim import (
    estimate_tokens,
    reply_to_message,
    reply_to_sse,
    request_to_chat,
)
from freellmpool.config import resolve_alias
from freellmpool.models import Reply
from freellmpool.router import Pool


def test_claude_models_alias_to_auto():
    assert resolve_alias("claude-3-5-haiku-20241022", {}) == "auto"  # in default map
    # prefix fallback: an unknown future claude name still routes to a free model
    assert resolve_alias("claude-opus-5-20260101", {}) == "auto"
    assert resolve_alias("gpt-6-turbo", {}) == "auto"  # unknown gpt-* too
    assert resolve_alias("llama-3.3-70b", {}) == "llama-3.3-70b"  # non-frontier passes through


def test_request_to_chat_text_and_system():
    body = {
        "model": "claude-3-5-sonnet",
        "max_tokens": 50,
        "system": "be terse",
        "messages": [{"role": "user", "content": "hi"}],
    }
    chat = request_to_chat(body)
    assert chat["messages"][0] == {"role": "system", "content": "be terse"}
    assert chat["messages"][1] == {"role": "user", "content": "hi"}
    assert chat["max_tokens"] == 50


def test_request_to_chat_tools_and_tool_result():
    body = {
        "model": "claude-3-5-sonnet",
        "max_tokens": 10,
        "tools": [{"name": "get_weather", "description": "w", "input_schema": {"type": "object"}}],
        "tool_choice": {"type": "any"},
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "weather?"}]},
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tu_1",
                        "name": "get_weather",
                        "input": {"city": "Paris"},
                    }
                ],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "sunny"}],
            },
        ],
    }
    chat = request_to_chat(body)
    assert chat["tools"][0]["function"]["name"] == "get_weather"
    assert chat["tool_choice"] == "required"
    # assistant tool_use → openai tool_calls
    asst = [m for m in chat["messages"] if m["role"] == "assistant"][0]
    assert asst["tool_calls"][0]["function"]["name"] == "get_weather"
    # tool_result → openai tool message
    tool = [m for m in chat["messages"] if m["role"] == "tool"][0]
    assert tool["tool_call_id"] == "tu_1" and tool["content"] == "sunny"


def test_reply_to_message_text():
    r = Reply(text="hello", provider_id="groq", model="m", raw={})
    msg = reply_to_message(r, "claude-3-5-sonnet")
    assert msg["type"] == "message"
    assert msg["content"][0] == {"type": "text", "text": "hello"}
    assert msg["stop_reason"] == "end_turn"


def test_reply_to_message_tool_use():
    tc = [{"id": "tu_1", "type": "function", "function": {"name": "f", "arguments": '{"x": 1}'}}]
    r = Reply(text="", provider_id="groq", model="m", raw={}, message={"tool_calls": tc})
    msg = reply_to_message(r, "claude-3-5-sonnet")
    assert msg["stop_reason"] == "tool_use"
    block = msg["content"][0]
    assert block["type"] == "tool_use" and block["name"] == "f" and block["input"] == {"x": 1}


def test_reply_to_sse_sequence():
    r = Reply(text="hi", provider_id="groq", model="m", raw={})
    events = list(reply_to_sse(r, "claude-3-5-sonnet"))
    types = [e.split("\n", 1)[0].removeprefix("event: ") for e in events]
    # exact Anthropic ordering (a reordered sequence would break Claude Code)
    assert types == [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
    ]
    # the text delta carries the reply
    delta = json.loads(events[2].split("data: ", 1)[1])
    assert delta["delta"] == {"type": "text_delta", "text": "hi"}


def test_request_to_chat_robust_to_malformed():
    # hostile/odd inputs must not raise (would 500 a thread)
    body = {
        "model": "claude-3-5-sonnet",
        "max_tokens": "lots",  # not a number
        "temperature": "hot",
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": None}]},  # null text
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "x", "content": None}],
            },
        ],
    }
    chat = request_to_chat(body)
    assert chat["max_tokens"] == 1024  # fell back to default
    assert chat["temperature"] == 0.0


def test_estimate_tokens():
    assert estimate_tokens({"messages": [{"role": "user", "content": "x" * 40}]}) >= 1


def _post(url, payload, headers=None):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    with urllib.request.urlopen(req) as resp:  # noqa: S310
        return resp.status, json.load(resp)


def test_proxy_messages_route(providers, env, quota):
    from freellmpool.proxy import serve

    pool = Pool(
        providers, quota=quota, env=env, post=make_post({}), stream_post=make_stream_post({})
    )
    httpd = serve(pool, host="127.0.0.1", port=0)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        status, body = _post(
            base + "/v1/messages",
            {
                "model": "claude-3-5-sonnet-20241022",
                "max_tokens": 20,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert status == 200
        assert body["type"] == "message"
        assert body["content"][0]["text"] == "ok"
        assert body["role"] == "assistant"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_proxy_messages_preserves_upstream_client_error_status(providers, env, quota):
    from freellmpool.proxy import serve

    pool = Pool(
        providers[:2],
        quota=quota,
        env=env,
        post=make_post({"test": (400, {"error": {"message": "bad request"}})}),
    )
    httpd = serve(pool, host="127.0.0.1", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            _post(
                base + "/v1/messages",
                {
                    "model": "auto",
                    "max_tokens": 20,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
        assert exc_info.value.code == 400
        body = json.load(exc_info.value)
        assert body["error"]["type"] == "invalid_request_error"
        assert "bad request" in body["error"]["message"]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_proxy_messages_tool_use(providers, env, quota):
    from freellmpool.proxy import serve

    tc = [
        {
            "id": "tu_1",
            "type": "function",
            "function": {"name": "get_weather", "arguments": '{"city": "Paris"}'},
        }
    ]
    post = make_post(
        {
            "alpha.test": (
                200,
                {
                    "choices": [
                        {"message": {"role": "assistant", "content": None, "tool_calls": tc}}
                    ]
                },
            )
        }
    )
    pool = Pool(providers, quota=quota, env=env, post=post)
    httpd = serve(pool, host="127.0.0.1", port=0)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        status, body = _post(
            base + "/v1/messages",
            {
                "model": "alpha",  # pin to the tool-returning backend
                "max_tokens": 100,
                "tools": [
                    {"name": "get_weather", "description": "w", "input_schema": {"type": "object"}}
                ],
                "messages": [{"role": "user", "content": "weather in Paris?"}],
            },
        )
        assert status == 200
        assert body["stop_reason"] == "tool_use"
        block = body["content"][0]
        assert block["type"] == "tool_use"
        assert block["name"] == "get_weather"
        assert block["input"] == {"city": "Paris"}
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_tool_result_precedes_follow_up_text_in_the_same_user_turn():
    from freellmpool.anthropic_shim import request_to_chat

    chat = request_to_chat(
        {
            "messages": [
                {"role": "user", "content": "weather?"},
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "t1", "name": "w", "input": {}}],
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "t1", "content": "sunny"},
                        {"type": "text", "text": "and tomorrow?"},
                    ],
                },
            ]
        }
    )
    roles = [m["role"] for m in chat["messages"]]
    assert roles == ["user", "assistant", "tool", "user"]
    assert chat["messages"][2]["tool_call_id"] == "t1"


def test_image_blocks_are_kept_and_mark_the_request_as_vision():
    from freellmpool.anthropic_shim import request_to_chat
    from freellmpool.conformance import FEATURE_VISION, required_features

    chat = request_to_chat(
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"},
                        },
                        {"type": "text", "text": "describe this"},
                    ],
                }
            ]
        }
    )
    (message,) = chat["messages"]
    assert message["content"] == [
        {"type": "text", "text": "describe this"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
    ]
    assert FEATURE_VISION in required_features(chat["messages"])


def test_tool_result_images_are_kept_after_the_tool_results():
    from freellmpool.anthropic_shim import request_to_chat
    from freellmpool.conformance import FEATURE_VISION, required_features

    chat = request_to_chat(
        {
            "messages": [
                {"role": "user", "content": "take a screenshot"},
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "t1", "name": "shot", "input": {}}],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "t1",
                            "content": [
                                {
                                    "type": "image",
                                    "source": {
                                        "type": "base64",
                                        "media_type": "image/png",
                                        "data": "AAAA",
                                    },
                                }
                            ],
                        }
                    ],
                },
            ]
        }
    )
    roles = [m["role"] for m in chat["messages"]]
    assert roles == ["user", "assistant", "tool", "user"]
    tool, follow_up = chat["messages"][2], chat["messages"][3]
    assert tool["tool_call_id"] == "t1"
    assert "image" in tool["content"]
    assert follow_up["content"] == [
        {"type": "text", "text": "Images returned by tool call t1:"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
    ]
    assert FEATURE_VISION in required_features(chat["messages"])


def test_tool_result_text_is_unchanged_without_images():
    from freellmpool.anthropic_shim import request_to_chat

    chat = request_to_chat(
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "t1",
                            "content": [{"type": "text", "text": "42"}],
                        }
                    ],
                }
            ]
        }
    )
    assert chat["messages"] == [{"role": "tool", "tool_call_id": "t1", "content": "42"}]


@pytest.mark.parametrize("route", ["/v1/messages", "/v1/messages/count_tokens"])
def test_unsupported_image_source_is_a_400_not_a_silent_drop(providers, env, quota, route):
    from freellmpool.proxy import serve

    pool = Pool(
        providers, quota=quota, env=env, post=make_post({}), stream_post=make_stream_post({})
    )
    httpd = serve(pool, host="127.0.0.1", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            _post(
                base + route,
                {
                    "model": "claude-x",
                    "max_tokens": 20,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "image", "source": {"type": "file", "file_id": "file_1"}},
                                {"type": "text", "text": "what is this?"},
                            ],
                        }
                    ],
                },
            )
        status, body = exc_info.value.code, json.load(exc_info.value)
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert status == 400
    assert body["type"] == "error"
    assert "image source" in body["error"]["message"]


def _image_block(data):
    return {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}


def test_parallel_tool_result_images_keep_their_call():
    from freellmpool.anthropic_shim import request_to_chat

    def results(a_images, b_images):
        chat = request_to_chat(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": "a", "content": a_images},
                            {"type": "tool_result", "tool_use_id": "b", "content": b_images},
                        ],
                    }
                ]
            }
        )
        return chat["messages"]

    one_two = results([_image_block("1"), _image_block("2")], [_image_block("3")])
    one = results([_image_block("1")], [_image_block("2"), _image_block("3")])
    assert one_two != one
    labels = [p["text"] for p in one_two[-1]["content"] if p["type"] == "text"]
    assert labels == ["Images returned by tool call a:", "Images returned by tool call b:"]
    assert "2 image(s)" in one_two[0]["content"] and "1 image(s)" in one_two[1]["content"]


def test_explicit_message_id_and_fresh_missing_tool_ids():
    call = {"type": "function", "function": {"name": "size", "arguments": "{}"}}
    reply = Reply(
        text="", provider_id="alpha", model="m", raw={},
        message={"tool_calls": [call, call, {**call, "id": "existing"}]},
    )
    msg = reply_to_message(reply, "m", msg_id="provided")
    assert msg["id"] == "provided"
    ids = [block["id"] for block in msg["content"]]
    assert len(set(ids)) == 3
    assert ids[-1] == "existing"
    first_event = next(reply_to_sse(reply, "m", msg_id="provided"))
    assert json.loads(first_event.split("data: ", 1)[1])["message"]["id"] == "provided"


def test_messages_keep_interleaved_image_labels_in_place():
    first = {"type": "text", "text": "Left: "}
    second = {"type": "text", "text": "Right: "}
    last = {"type": "text", "text": "Compare them."}
    blocks = [first, _image_block("TGVmdA=="), second, _image_block("UmlnaHQ="), last]
    chat = request_to_chat({"messages": [{"role": "user", "content": blocks}]})
    assert chat["messages"][0]["content"] == [
        first,
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,TGVmdA=="}},
        second,
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,UmlnaHQ="}},
        last,
    ]


@pytest.mark.parametrize("temperature", ["nan", "inf", "-Infinity"])
def test_messages_nonfinite_temperature_uses_existing_default(temperature):
    options = request_to_chat({"temperature": temperature, "max_tokens": "17"})
    assert options["temperature"] == 0.0
    assert options["max_tokens"] == 17
    json.dumps(options, allow_nan=False)


def test_messages_nonfinite_budget_falls_back_independently():
    options = request_to_chat({"temperature": "0.5", "max_tokens": float("inf")})
    assert options["max_tokens"] == 1024
    assert options["temperature"] == 0.5


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"is_error": True, "content": "no match"}, "[tool error]\nno match"),
        ({"status": "failed", "content": [{"type": "text", "text": "no match"}]},
         "[tool error]\nno match"),
        ({"is_error": True}, "[tool error]"),
        ({"is_error": False, "content": "ok"}, "ok"),
        ({"status": "completed", "content": "ok"}, "ok"),
    ],
)
def test_tool_outcome_survives_translation_on_the_right_call(fields, expected):
    blocks = [
        {"type": "tool_result", "tool_use_id": "first", **fields},
        {"type": "tool_result", "tool_use_id": "second", "content": "blue"},
        {"type": "text", "text": "Which lookup worked?"},
    ]
    body = {"messages": [{"role": "user", "content": blocks}]}
    assert request_to_chat(body)["messages"] == [
        {"role": "tool", "tool_call_id": "first", "content": expected},
        {"role": "tool", "tool_call_id": "second", "content": "blue"},
        {"role": "user", "content": "Which lookup worked?"},
    ]


@pytest.mark.parametrize(
    "fields",
    [
        {"status": "running"},
        {"status": "failed", "is_error": True},
        {"is_error": "false"},
        {"status": "unknown"},
    ],
)
def test_unrepresentable_tool_outcomes_are_not_treated_as_complete(fields):
    block = {"type": "tool_result", "tool_use_id": "first", **fields}
    body = {"messages": [{"role": "user", "content": [block]}]}
    with pytest.raises(ValueError, match="tool_result"):
        request_to_chat(body)
    with pytest.raises(ValueError, match="tool_result"):
        estimate_tokens(body)


def test_count_includes_client_schema_but_not_unused_server_tools():
    client = {"name": "palette", "description": "blue" * 500, "input_schema": {"type": "object"}}
    body = {"messages": [{"role": "user", "content": "hi"}], "tools": [client]}
    expected = (2 + len(json.dumps(request_to_chat(body)["tools"]))) // 4
    assert estimate_tokens(body) == expected >= 500
    body["tools"].append({"type": "web_search_20250305", "name": "web_search"})
    assert estimate_tokens(body) == expected


def test_count_includes_assistant_call_arguments_and_text():
    call = {"type": "tool_use", "id": "a", "name": "palette", "input": {"note": "blue" * 500}}
    result = {"type": "tool_result", "tool_use_id": "a", "content": "ok"}
    body = {
        "system": "test",
        "messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": [call]},
            {"role": "user", "content": [result]},
        ],
    }
    calls = request_to_chat(body)["messages"][2]["tool_calls"]
    assert estimate_tokens(body) == (8 + len(json.dumps(calls))) // 4 >= 500


def test_count_uses_caption_not_encoded_image_bytes_for_text_window():
    source = {"type": "base64", "media_type": "image/png", "data": "YWFh" * 80}
    image = {"type": "image", "source": source}
    caption = {"type": "text", "text": "describe"}
    assert estimate_tokens({"messages": [{"role": "user", "content": [image, caption]}]}) == 2
    assert estimate_tokens({"messages": [{"role": "user", "content": "hi"}]}) == 1


def test_estimate_keeps_tool_input_as_unicode_when_translating_history():
    def body(word):
        return {"messages": [
            {"role": "user", "content": "list"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "name": "catalog", "id": "c", "input": {"item": word * 640}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "c", "content": "ok"},
            ]},
        ]}

    assert estimate_tokens(body("café")) == estimate_tokens(body("cafe"))
