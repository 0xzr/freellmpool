"""A forced or required tool choice must name an offered tool on every protocol,
streamed or not; Anthropic server tools are never turned into functions; and a
live Responses stream reports the request's ``parallel_tool_calls``."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import pytest
from helpers import make_post, make_stream_post

from freellmpool.anthropic_shim import request_to_chat
from freellmpool.proxy import serve
from freellmpool.router import Pool

CLIENT_TOOL = {"name": "read_file", "input_schema": {"type": "object"}}
WEB_SEARCH = {"type": "web_search_20250305", "name": "web_search", "max_uses": 3}


@pytest.fixture
def server(providers, env, quota):
    post = make_post({})
    stream_post = make_stream_post({})
    pool = Pool(providers[:1], quota=quota, env=env, post=post, stream_post=stream_post)
    httpd = serve(pool, host="127.0.0.1", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", post, stream_post
    httpd.shutdown()
    httpd.server_close()


def _post(base, path, payload):
    req = urllib.request.Request(
        base + path, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req) as response:  # noqa: S310 - local test server
            return response.status, response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def test_server_tools_next_to_client_tools_are_left_out():
    chat = request_to_chat(
        {"messages": [{"role": "user", "content": "hi"}], "tools": [CLIENT_TOOL, WEB_SEARCH]}
    )
    assert [t["function"]["name"] for t in chat["tools"]] == ["read_file"]


@pytest.mark.parametrize(
    ("tools", "message"),
    [
        ([WEB_SEARCH], "server tools"),
        ([{"input_schema": {"type": "object"}}], "non-empty 'name'"),
        (["read_file"], "array of tool objects"),
        ([{"name": "f", "input_schema": ["x"]}], "'input_schema' must be an object"),
    ],
)
def test_unusable_anthropic_tools_are_refused(tools, message):
    with pytest.raises(ValueError, match=message):
        request_to_chat({"messages": [{"role": "user", "content": "hi"}], "tools": tools})


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("path", "payload"),
    [
        (
            "/v1/chat/completions",
            {"messages": [{"role": "user", "content": "hi"}], "tool_choice": "required"},
        ),
        (
            "/v1/chat/completions",
            {
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [{"type": "function", "function": {"name": "f"}}],
                "tool_choice": {"type": "function", "function": {"name": "g"}},
            },
        ),
        (
            "/v1/chat/completions",
            {
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [{"type": "function", "function": {"name": "f"}}],
                "tool_choice": {"type": "function", "function": {}},
            },
        ),
        (
            "/v1/messages",
            {
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [CLIENT_TOOL, WEB_SEARCH],
                "tool_choice": {"type": "tool", "name": "web_search"},
            },
        ),
        (
            "/v1/messages",
            {
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [CLIENT_TOOL],
                "tool_choice": {"type": "tool"},
            },
        ),
        (
            "/v1/messages",
            {
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "hi"}],
                "tool_choice": {"type": "any"},
            },
        ),
        (
            "/v1/responses",
            {
                "input": "hi",
                "tools": [{"type": "function", "name": "f"}],
                "tool_choice": {"type": "function", "name": "g"},
            },
        ),
    ],
)
def test_a_tool_choice_no_offered_tool_can_meet_is_a_400(server, path, payload, stream):
    base, post, stream_post = server
    status, body = _post(base, path, {"model": "auto", "stream": stream, **payload})
    assert status == 400, body
    assert "tool" in json.loads(body)["error"]["message"]
    assert post.calls == [] and stream_post.calls == []


@pytest.mark.parametrize("parallel", [True, False])
def test_live_responses_stream_reports_parallel_tool_calls(server, parallel):
    base, _post_calls, stream_post = server
    status, body = _post(
        base,
        "/v1/responses",
        {"model": "auto", "input": "hi", "stream": True, "parallel_tool_calls": parallel},
    )
    assert status == 200
    assert stream_post.calls, "expected the live text stream"
    snapshots = [
        json.loads(line[len("data: ") :])["response"]
        for line in body.splitlines()
        if line.startswith("data: ") and '"response"' in line
    ]
    assert snapshots
    assert {snapshot["parallel_tool_calls"] for snapshot in snapshots} == {parallel}
