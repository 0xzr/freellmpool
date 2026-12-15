"""`parallel_tool_calls: false` (Anthropic `disable_parallel_tool_use`) means
the client gets at most one tool call, even if the provider sent several."""

from __future__ import annotations

import json
import threading
import urllib.request

import pytest
from helpers import make_post

from freellmpool.proxy import serve
from freellmpool.router import Pool

TWO_CALLS = {
    "choices": [
        {
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "a", "type": "function", "function": {"name": "f", "arguments": "{}"}},
                    {"id": "b", "type": "function", "function": {"name": "g", "arguments": "{}"}},
                ],
            },
            "finish_reason": "tool_calls",
        }
    ]
}
CHAT_TOOLS = [
    {"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}},
    {"type": "function", "function": {"name": "g", "parameters": {"type": "object"}}},
]


def _post_json(base, path, payload):
    req = urllib.request.Request(
        base + path, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req) as response:  # noqa: S310 - local test server
        return json.load(response)


@pytest.fixture
def base(providers, env, quota):
    pool = Pool(providers[:1], quota=quota, env=env, post=make_post({"alpha.test": (200, TWO_CALLS)}))
    httpd = serve(pool, host="127.0.0.1", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


@pytest.mark.parametrize(("parallel", "expected"), [(True, 2), (False, 1)])
def test_chat_parallel_tool_calls(base, parallel, expected):
    body = _post_json(
        base,
        "/v1/chat/completions",
        {
            "model": "auto",
            "tools": CHAT_TOOLS,
            "parallel_tool_calls": parallel,
            "messages": [{"role": "user", "content": "go"}],
        },
    )
    assert len(body["choices"][0]["message"]["tool_calls"]) == expected


def test_responses_parallel_tool_calls_false(base):
    body = _post_json(
        base,
        "/v1/responses",
        {
            "model": "auto",
            "input": "go",
            "parallel_tool_calls": False,
            "tools": [
                {"type": "function", "name": "f", "parameters": {"type": "object"}},
                {"type": "function", "name": "g", "parameters": {"type": "object"}},
            ],
        },
    )
    calls = [item for item in body["output"] if item["type"] == "function_call"]
    assert [c["name"] for c in calls] == ["f"]
    assert body["parallel_tool_calls"] is False


def test_anthropic_disable_parallel_tool_use(base):
    body = _post_json(
        base,
        "/v1/messages",
        {
            "model": "claude-x",
            "max_tokens": 64,
            "tool_choice": {"type": "auto", "disable_parallel_tool_use": True},
            "tools": [
                {"name": "f", "input_schema": {"type": "object"}},
                {"name": "g", "input_schema": {"type": "object"}},
            ],
            "messages": [{"role": "user", "content": "go"}],
        },
    )
    assert [b["name"] for b in body["content"] if b["type"] == "tool_use"] == ["f"]
