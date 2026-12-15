"""Replaying Responses tool calls must give chat providers a valid sequence."""

from __future__ import annotations

from freellmpool.proxy import _responses_input_to_messages


def _call(call_id: str, name: str) -> dict:
    return {"type": "function_call", "call_id": call_id, "name": name, "arguments": "{}"}


def _output(call_id: str, text: str) -> dict:
    return {"type": "function_call_output", "call_id": call_id, "output": text}


def test_parallel_function_calls_become_one_assistant_turn():
    messages = _responses_input_to_messages(
        {
            "input": [
                {"role": "user", "content": "weather in two cities"},
                _call("a", "weather"),
                _call("b", "weather"),
                _output("a", "sunny"),
                _output("b", "rain"),
            ]
        }
    )
    assert [m["role"] for m in messages] == ["user", "assistant", "tool", "tool"]
    assert [c["id"] for c in messages[1]["tool_calls"]] == ["a", "b"]
    assert [m["tool_call_id"] for m in messages[2:]] == ["a", "b"]


def test_sequential_calls_stay_separate_turns():
    messages = _responses_input_to_messages(
        {
            "input": [
                {"role": "user", "content": "go"},
                _call("a", "first"),
                _output("a", "one"),
                _call("b", "second"),
                _output("b", "two"),
            ]
        }
    )
    assert [m["role"] for m in messages] == ["user", "assistant", "tool", "assistant", "tool"]
    assert [c["id"] for c in messages[1]["tool_calls"]] == ["a"]
    assert [c["id"] for c in messages[3]["tool_calls"]] == ["b"]


def test_a_call_after_a_plain_assistant_message_starts_its_own_turn():
    messages = _responses_input_to_messages(
        {
            "input": [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "hello"},
                _call("a", "lookup"),
                _output("a", "found"),
            ]
        }
    )
    assert [m["role"] for m in messages] == ["user", "assistant", "assistant", "tool"]
    assert "tool_calls" not in messages[1]


def test_multipart_function_output_keeps_its_text():
    messages = _responses_input_to_messages(
        {
            "input": [
                {"role": "user", "content": "go"},
                _call("a", "first"),
                _call("b", "second"),
                {
                    "type": "function_call_output",
                    "call_id": "a",
                    "output": [{"type": "input_text", "text": "res"}, {"type": "input_text", "text": "ult"}],
                },
                _output("b", "done"),
            ]
        }
    )
    tools = [m for m in messages if m["role"] == "tool"]
    assert [(m["tool_call_id"], m["content"]) for m in tools] == [("a", "result"), ("b", "done")]


def test_non_text_function_output_is_refused_not_dropped():
    import pytest

    with pytest.raises(ValueError, match="must be text"):
        _responses_input_to_messages(
            {
                "input": [
                    _call("a", "shot"),
                    {
                        "type": "function_call_output",
                        "call_id": "a",
                        "output": [{"type": "input_image", "image_url": "data:image/png;base64,AA"}],
                    },
                ]
            }
        )


def test_chat_tools_must_be_named_function_tools(providers, env, quota):
    import json
    import threading
    import urllib.error
    import urllib.request

    import pytest
    from helpers import make_post

    from freellmpool.proxy import serve
    from freellmpool.router import Pool

    pool = Pool(providers[:1], quota=quota, env=env, post=make_post({}))
    httpd = serve(pool, host="127.0.0.1", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        for tools in ([{"type": "custom", "function": {"name": "f"}}], [{"type": "function"}], "f"):
            req = urllib.request.Request(
                base + "/v1/chat/completions",
                data=json.dumps(
                    {"model": "auto", "tools": tools, "messages": [{"role": "user", "content": "hi"}]}
                ).encode(),
                headers={"Content-Type": "application/json"},
            )
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(req)  # noqa: S310 - local test server
            assert exc_info.value.code == 400
    finally:
        httpd.shutdown()
        httpd.server_close()
