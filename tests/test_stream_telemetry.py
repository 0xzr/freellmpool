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
