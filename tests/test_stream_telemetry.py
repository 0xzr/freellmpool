"""An interrupted stream is one failure everywhere: no success event and no
entry in the proxy's recently served list."""

from __future__ import annotations

import json
import threading
import urllib.request

import pytest

from freellmpool.proxy import serve
from freellmpool.router import Pool


def _broken_stream_post(url, headers, body, timeout):
    lines = [
        'data: {"choices":[{"delta":{"content":"partial"}}]}',
        'data: {"error":{"message":"upstream died"}}',
        "data: [DONE]",
    ]
    return 200, iter(lines)


def test_interrupted_stream_emits_no_success_event(providers, env, quota):
    events = []
    pool = Pool(
        providers[:1],
        quota=quota,
        env=env,
        stream_post=_broken_stream_post,
        on_event=lambda event: events.append(event["event"]),
    )
    gen = pool.stream_chat([{"role": "user", "content": "hi"}])
    with pytest.raises(Exception, match="upstream stream error"):
        list(gen)
    assert "success" not in events
    assert "error" in events


def test_completed_stream_emits_success_once(providers, env, quota):
    events = []

    def ok_stream(url, headers, body, timeout):
        return 200, iter(['data: {"choices":[{"delta":{"content":"hi"}}]}', "data: [DONE]"])

    pool = Pool(
        providers[:1],
        quota=quota,
        env=env,
        stream_post=ok_stream,
        on_event=lambda event: events.append(event["event"]),
    )
    list(pool.stream_chat([{"role": "user", "content": "hi"}]))
    assert events.count("success") == 1


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/v1/chat/completions", {"model": "auto", "stream": True, "messages": [{"role": "user", "content": "hi"}]}),
        ("/v1/responses", {"model": "auto", "stream": True, "input": "hi"}),
        (
            "/v1/messages",
            {"model": "claude-x", "stream": True, "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]},
        ),
    ],
)
def test_interrupted_stream_is_not_listed_as_served(providers, env, quota, path, payload):
    pool = Pool(providers[:1], quota=quota, env=env, stream_post=_broken_stream_post)
    httpd = serve(pool, host="127.0.0.1", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        req = urllib.request.Request(
            base + path, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req) as response:  # noqa: S310 - local test server
            response.read()
        with urllib.request.urlopen(base + "/status") as response:  # noqa: S310
            recent = json.load(response)["recent"]
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert recent == []


def test_chat_stream_falls_back_to_buffered_when_nothing_can_stream(providers, env, quota):
    """Gemini-adapter targets cannot stream; a streamed chat request still gets
    the buffered answer, the same as Responses and Messages do."""
    from helpers import gemini_body

    from freellmpool.client import HTTPResult

    gemini_only = [p for p in providers if p.adapter == "gemini"]
    assert gemini_only

    def post(url, headers, body, timeout):
        return HTTPResult(200, gemini_body("buffered hello"), "")

    pool = Pool(gemini_only, quota=quota, env=env, post=post)
    httpd = serve(pool, host="127.0.0.1", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    payload = {"model": "auto", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
    try:
        req = urllib.request.Request(
            base + "/v1/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as response:  # noqa: S310 - local test server
            status = response.status
            body = response.read().decode()
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert status == 200
    assert "buffered hello" in body
    assert body.rstrip().endswith("data: [DONE]")


@pytest.mark.parametrize("adapter", ["openai", "custom-shape"])
def test_plugin_adapters_are_never_streamed_natively(providers, env, quota, adapter):
    """A registered adapter (even one replacing "openai") has no native stream:
    the streaming planner leaves it to the buffered path instead of sending
    OpenAI SSE requests to its endpoint."""
    import dataclasses

    from freellmpool import plugins
    from freellmpool.errors import NoProvidersConfigured
    from freellmpool.models import Reply

    native_calls = []

    def stream_post(url, headers, body, timeout):
        native_calls.append(url)
        return 200, iter(['data: {"choices":[{"delta":{"content":"native"}}]}', "data: [DONE]"])

    plugins._reset_for_tests()
    try:
        plugins.register_adapter(
            adapter,
            lambda provider, model, messages, **kw: Reply(
                text="from-plugin", provider_id=provider.id, model=model, raw={}
            ),
        )
        plugged = dataclasses.replace(providers[0], adapter=adapter)
        pool = Pool([plugged], quota=quota, env=env, stream_post=stream_post)
        with pytest.raises(NoProvidersConfigured):
            next(pool.stream_chat([{"role": "user", "content": "hi"}]))
        assert native_calls == []
        assert pool.chat([{"role": "user", "content": "hi"}]).text == "from-plugin"
    finally:
        plugins._reset_for_tests()


_TOOL = {"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}
_ANTHROPIC_TOOL = {"name": "f", "input_schema": {"type": "object"}}


@pytest.mark.parametrize(
    ("path", "payload", "generator"),
    [
        (
            "/v1/chat/completions",
            {"model": "auto", "stream": True, "tools": [_TOOL], "messages": [{"role": "user", "content": "hi"}]},
            "_sse_chunks",
        ),
        (
            "/v1/responses",
            {
                "model": "auto",
                "stream": True,
                "tools": [{"type": "function", "name": "f", "parameters": {"type": "object"}}],
                "input": "hi",
            },
            "_responses_sse_events",
        ),
        (
            "/v1/messages",
            {
                "model": "claude-x",
                "stream": True,
                "max_tokens": 8,
                "tools": [_ANTHROPIC_TOOL],
                "messages": [{"role": "user", "content": "hi"}],
            },
            "reply_to_sse",
        ),
    ],
)
@pytest.mark.parametrize("delivered", [True, False])
def test_buffered_sse_replay_is_listed_only_when_delivered(
    providers, env, quota, monkeypatch, path, payload, generator, delivered
):
    """Tool requests resolve fully, then replay as SSE. A replay that breaks
    off (client gone, encoder error) must not appear in /status recent."""
    from helpers import make_post

    import freellmpool.proxy as proxy_module

    if not delivered:
        original = getattr(proxy_module, generator)

        def broken(*args, **kwargs):
            blocks = original(*args, **kwargs)
            yield next(iter(blocks))
            raise BrokenPipeError("client went away")

        monkeypatch.setattr(proxy_module, generator, broken)

    pool = Pool(providers[:1], quota=quota, env=env, post=make_post({}))
    httpd = serve(pool, host="127.0.0.1", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        req = urllib.request.Request(
            base + path, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req) as response:  # noqa: S310 - local test server
            response.read()
        with urllib.request.urlopen(base + "/status") as response:  # noqa: S310
            recent = json.load(response)["recent"]
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert len(recent) == (1 if delivered else 0)


@pytest.mark.parametrize("when", ["first", "late"])
@pytest.mark.parametrize("form", ["tools", "function", "tools_terminal", "function_terminal"])
def test_text_stream_must_not_report_a_function_request_as_an_answer(
    providers, env, quota, form, when
):
    from dataclasses import replace

    from freellmpool.errors import ProviderHTTPError

    attempts = []

    def streamed(url, headers, body, timeout):
        attempts.append(url)

        def event(delta, finish=None):
            return "data: " + json.dumps({"choices": [{"delta": delta, "finish_reason": finish}]})

        if "beta.test" in url:
            return 200, iter([event({"content": "blue"}, "stop"), "data: [DONE]"])
        lines = [event({"content": "Checking."})] if when == "late" else []
        delta = {} if lines else {"content": "Checking."}
        function = {"name": "palette", "arguments": "{}"}
        if form == "tools":
            delta["tool_calls"] = [{"index": 0, "type": "function", "function": function}]
        elif form == "function":
            delta["function_call"] = function
        finish = {"tools_terminal": "tool_calls", "function_terminal": "function_call"}.get(form)
        return 200, iter([*lines, event(delta, finish), "data: [DONE]"])

    targets = [replace(p, models=p.models[:1]) for p in providers[:2]]
    events = []
    pool = Pool(
        targets, quota=quota, env=env, stream_post=streamed, on_event=lambda e: events.append(e["event"])
    )
    stream = pool.stream_chat([{"role": "user", "content": "Which shade?"}])
    if when == "first":
        assert next(stream)["provider"] == "beta"
        assert list(stream) == ["blue"]
        assert len(attempts) == 2
    else:
        assert next(stream)["provider"] == "alpha"
        assert next(stream) == "Checking."
        with pytest.raises(ProviderHTTPError, match="tool call"):
            list(stream)
        assert len(attempts) == 1
    # The first delivered byte incurs quota even on interruption.
    assert pool.stats_snapshot()["requests"] == 1
    assert events.count("success") == (1 if when == "first" else 0)
