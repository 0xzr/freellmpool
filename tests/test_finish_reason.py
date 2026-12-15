"""Cut-off answers are reported as cut off, never as a normal stop."""

from __future__ import annotations

import json
import threading
import urllib.request

import pytest
from helpers import make_post, openai_body

from freellmpool.cache import Cache
from freellmpool.client import _gemini_reply, _openai_reply, stream_call
from freellmpool.proxy import serve
from freellmpool.router import Pool


def _truncated_body(reason: str = "length") -> dict:
    body = openai_body("partial answer")
    body["choices"][0]["finish_reason"] = reason
    return body


def _truncated_stream_post(url, headers, body, timeout):
    lines = [
        'data: {"choices":[{"delta":{"content":"partial"},"finish_reason":null}]}',
        'data: {"choices":[{"delta":{},"finish_reason":"length"}]}',
        "data: [DONE]",
    ]
    return 200, iter(lines)


def _serve(pool):
    httpd = serve(pool, host="127.0.0.1", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def _post(base, path, payload):
    req = urllib.request.Request(
        base + path,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req) as response:  # noqa: S310 - local test server
        return response.read().decode()


def _events(raw: str) -> list[tuple[str | None, dict]]:
    events = []
    for block in raw.split("\n\n"):
        name = None
        for line in block.splitlines():
            if line.startswith("event: "):
                name = line.removeprefix("event: ")
            elif line.startswith("data: ") and line != "data: [DONE]":
                events.append((name, json.loads(line.removeprefix("data: "))))
    return events


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("length", "length"), ("content_filter", "content_filter"), ("stop", None), (None, None)],
)
def test_openai_reply_keeps_early_finish(providers, raw, expected):
    body = openai_body("x")
    body["choices"][0]["finish_reason"] = raw
    assert _openai_reply(providers[0], "m", body).finish_reason == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("MAX_TOKENS", "length"), ("SAFETY", "content_filter"), ("STOP", None)],
)
def test_gemini_reply_maps_early_finish(providers, raw, expected):
    body = {"candidates": [{"content": {"parts": [{"text": "x"}]}, "finishReason": raw}]}
    assert _gemini_reply(providers[2], "m", body).finish_reason == expected


def test_stream_call_reports_early_finish(providers, env):
    outcome: dict = {}
    chunks = list(
        stream_call(
            providers[0],
            "alpha-small",
            [{"role": "user", "content": "hi"}],
            api_key="a",
            env=env,
            stream_post=_truncated_stream_post,
            outcome=outcome,
        )
    )
    assert chunks == ["partial"]
    assert outcome == {"finish_reason": "length"}


def test_stream_chat_meta_gains_finish_reason_after_drain(providers, env, quota):
    pool = Pool(providers[:1], quota=quota, env=env, stream_post=_truncated_stream_post)
    gen = pool.stream_chat([{"role": "user", "content": "hi"}])
    meta = next(gen)
    assert "finish_reason" not in meta
    assert list(gen) == ["partial"]
    assert meta["finish_reason"] == "length"


def test_truncated_reply_is_not_cached(providers, env, quota, tmp_path):
    post = make_post({"alpha.test": (200, _truncated_body())})
    cache = Cache(ttl=999.0, path=tmp_path / "c.db")
    pool = Pool(providers[:1], quota=quota, env=env, post=post, cache=cache)

    first = pool.ask("hello")
    second = pool.ask("hello")

    assert first.finish_reason == "length"
    assert not second.cached
    assert len(post.calls) == 2


@pytest.mark.parametrize(
    ("path", "payload", "check"),
    [
        (
            "/v1/chat/completions",
            {"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
            lambda body: body["choices"][0]["finish_reason"] == "length",
        ),
        (
            "/v1/messages",
            {"model": "claude-x", "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]},
            lambda body: body["stop_reason"] == "max_tokens",
        ),
        (
            "/v1/responses",
            {"model": "auto", "input": "hi"},
            lambda body: (
                body["status"] == "incomplete"
                and body["incomplete_details"] == {"reason": "max_output_tokens"}
                and body["output"][0]["status"] == "incomplete"
            ),
        ),
    ],
)
def test_buffered_protocols_report_truncation(providers, env, quota, path, payload, check):
    pool = Pool(
        providers[:1],
        quota=quota,
        env=env,
        post=make_post({"alpha.test": (200, _truncated_body())}),
    )
    httpd, base = _serve(pool)
    try:
        body = json.loads(_post(base, path, payload))
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert check(body)


def test_buffered_anthropic_content_filter_is_a_refusal(providers, env, quota):
    post = make_post({"alpha.test": (200, _truncated_body("content_filter"))})
    pool = Pool(providers[:1], quota=quota, env=env, post=post)
    httpd, base = _serve(pool)
    try:
        body = json.loads(
            _post(
                base,
                "/v1/messages",
                {
                    "model": "claude-x",
                    "max_tokens": 8,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
        )
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert body["stop_reason"] == "refusal"


@pytest.mark.parametrize(
    ("path", "payload", "check"),
    [
        (
            "/v1/chat/completions",
            {"model": "auto", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
            lambda events: events[-1][1]["choices"][0]["finish_reason"] == "length",
        ),
        (
            "/v1/messages",
            {
                "model": "claude-x",
                "stream": True,
                "max_tokens": 8,
                "messages": [{"role": "user", "content": "hi"}],
            },
            lambda events: (
                next(d for n, d in events if n == "message_delta")["delta"]["stop_reason"]
                == "max_tokens"
            ),
        ),
        (
            "/v1/responses",
            {"model": "auto", "stream": True, "input": "hi"},
            lambda events: (
                events[-1][0] == "response.incomplete"
                and events[-1][1]["response"]["incomplete_details"]
                == {"reason": "max_output_tokens"}
                and not any(n == "response.completed" for n, _ in events)
            ),
        ),
    ],
)
def test_streamed_protocols_report_truncation(providers, env, quota, path, payload, check):
    pool = Pool(providers[:1], quota=quota, env=env, stream_post=_truncated_stream_post)
    httpd, base = _serve(pool)
    try:
        events = _events(_post(base, path, payload))
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert check(events)
