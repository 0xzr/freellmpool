"""Adapter behavior: thinking-model handling, header shaping, stream lifecycle."""

from __future__ import annotations

import json

import pytest
from helpers import gemini_body, make_post, openai_body

from freellmpool import client as C
from freellmpool.errors import ProviderHTTPError
from freellmpool.models import Model, Provider

P = Provider(
    id="x",
    label="X",
    adapter="openai",
    base_url="https://x.test/v1",
    key_env="X_KEY",
    models=(Model("zai-glm-4.7"),),
)


@pytest.mark.parametrize(
    ("model", "expected_temperature", "expected_max_output"),
    [
        ("gemini-3.5-flash", 0.7, 128),
        ("gemini-3.6-flash", None, 4096),
        ("gemini-3.7-flash", None, 4096),
    ],
)
def test_gemini_current_generation_config_omits_sampling_and_adds_thinking_headroom(
    model, expected_temperature, expected_max_output
):
    provider = Provider(
        id="gemini",
        label="Gemini",
        adapter="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        key_env="GEMINI_API_KEY",
        models=(Model(model),),
    )
    seen = {}

    def post(url, headers, body, timeout):
        seen.update(body)
        return C.HTTPResult(200, gemini_body("ok"), "")

    C.call(
        provider,
        model,
        [{"role": "user", "content": "hi"}],
        api_key="g",
        env={},
        max_tokens=128,
        temperature=0.7,
        post=post,
    )

    config = seen["generationConfig"]
    assert config["maxOutputTokens"] == expected_max_output
    assert config.get("temperature") == expected_temperature


def test_thinking_model_bumps_max_tokens():
    seen = {}

    def post(url, headers, body, timeout):
        seen.update(body)
        return C.HTTPResult(200, openai_body("ok"), "ok")

    C.call(
        P,
        "zai-glm-4.7",
        [{"role": "user", "content": "hi"}],
        api_key="k",
        env={},
        max_tokens=512,
        post=post,
    )
    assert seen["max_tokens"] >= 4096  # reasoning model got headroom


def test_glm_5_family_gets_reasoning_headroom():
    """GLM-5.3 free answered empty at max_tokens=24 on Kilo and OpenRouter (2026-12-16)."""
    for model in ("z-ai/glm-5.3:free", "zai/glm-5.2", "glm-5.3-flash"):
        assert C.effective_max_tokens(model, 24) == C._THINKING_FLOOR, model
    assert C.effective_max_tokens("z-ai/glm-5.3:free", 24, thinking_floor=False) == 24


def test_thinking_model_floor_can_be_disabled_for_strictly_bounded_canary():
    seen = {}

    def post(url, headers, body, timeout):
        seen.update(body)
        return C.HTTPResult(200, openai_body("ok"), "ok")

    C.call(
        P,
        "zai-glm-4.7",
        [{"role": "user", "content": "hi"}],
        api_key="k",
        env={},
        max_tokens=8,
        enforce_thinking_floor=False,
        post=post,
    )
    assert seen["max_tokens"] == 8


def test_non_thinking_model_keeps_max_tokens():
    seen = {}

    def post(url, headers, body, timeout):
        seen.update(body)
        return C.HTTPResult(200, openai_body("ok"), "ok")

    C.call(
        P,
        "llama-3.1-8b",
        [{"role": "user", "content": "hi"}],
        api_key="k",
        env={},
        max_tokens=512,
        post=post,
    )
    assert seen["max_tokens"] == 512


def test_http_error_preserves_retry_after_for_circuit_breaker():
    def post(url, headers, body, timeout):
        return C.HTTPResult(
            429,
            {"error": {"message": "slow down"}},
            "",
            headers={"Retry-After": "75"},
        )

    with pytest.raises(ProviderHTTPError) as exc_info:
        C.call(
            P,
            "zai-glm-4.7",
            [{"role": "user", "content": "hi"}],
            api_key="k",
            env={},
            max_tokens=512,
            post=post,
        )

    assert exc_info.value.retry_after == 75.0


def test_retry_after_parser_supports_standard_and_legacy_reset_headers(monkeypatch):
    monkeypatch.setattr(C.time, "time", lambda: 1_700_000_000.0)

    assert C._retry_after_seconds({"RateLimit-Reset": "45"}) == 45.0
    assert C._retry_after_seconds({"X-RateLimit-Reset": "1700000075"}) == 75.0
    # Retry-After is authoritative when a provider returns both.
    assert (
        C._retry_after_seconds(
            {"Retry-After": "12", "X-RateLimit-Reset": "1700000075"}
        )
        == 12.0
    )


def test_stream_http_error_preserves_retry_after():
    def stream_post(url, headers, body, timeout):
        return 429, {"Retry-After": "80"}, iter(("rate limited",))

    with pytest.raises(ProviderHTTPError) as exc_info:
        list(
            C.stream_call(
                P,
                "zai-glm-4.7",
                [{"role": "user", "content": "hi"}],
                api_key="k",
                env={},
                stream_post=stream_post,
            )
        )

    assert exc_info.value.retry_after == 80.0


def test_stream_rejects_clean_truncation_without_done_marker():
    def stream_post(url, headers, body, timeout):
        return 200, iter(
            ('data: {"choices":[{"delta":{"content":"partial"}}]}',)
        )

    stream = C.stream_call(
        P,
        "zai-glm-4.7",
        [{"role": "user", "content": "hi"}],
        api_key="k",
        env={},
        stream_post=stream_post,
    )
    assert next(stream) == "partial"
    with pytest.raises(ProviderHTTPError, match="before.*DONE"):
        next(stream)


def _stream_lines(*lines):
    def stream_post(url, headers, body, timeout):
        return 200, iter(lines)

    return C.stream_call(
        P,
        "zai-glm-4.7",
        [{"role": "user", "content": "hi"}],
        api_key="k",
        env={},
        stream_post=stream_post,
    )


def test_stream_skips_non_object_and_odd_shaped_events():
    stream = _stream_lines(
        "data: 1",
        'data: "keep-alive"',
        "data: []",
        'data: {"choices":["x"]}',
        'data: {"choices":[{"delta":"text"}]}',
        'data: {"choices":[{"delta":{"content":7}}]}',
        'data: {"choices":[{"delta":{"content":"ok"}}]}',
        "data: [DONE]",
    )
    assert list(stream) == ["ok"]


def test_stream_error_event_is_not_returned_as_a_complete_answer():
    stream = _stream_lines(
        'data: {"choices":[{"delta":{"content":"partial"}}]}',
        'data: {"error":{"message":"provider overloaded","code":502}}',
        "data: [DONE]",
    )
    assert next(stream) == "partial"
    with pytest.raises(ProviderHTTPError, match="provider overloaded") as exc_info:
        next(stream)
    assert exc_info.value.retryable


def test_tools_forwarded_and_tool_calls_preserved():
    tc = [{"id": "call_1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]
    seen = {}

    def post(url, headers, body, timeout):
        seen.update(body)
        return C.HTTPResult(
            200,
            {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": tc}}]},
            "",
        )

    reply = C.call(
        P,
        "some-model",
        [{"role": "user", "content": "hi"}],
        api_key="k",
        env={},
        tools=[{"type": "function", "function": {"name": "f"}}],
        post=post,
    )
    assert "tools" in seen  # forwarded to the provider
    assert reply.message["tool_calls"] == tc  # preserved on the reply
    assert reply.text == ""


def test_response_format_is_forwarded_without_relaxing_token_bound():
    seen = {}

    def post(url, headers, body, timeout):
        seen.update(body)
        return C.HTTPResult(200, openai_body('{"ok":true}'), "")

    reply = C.call(
        P,
        "plain-model",
        [{"role": "user", "content": "json"}],
        api_key="k",
        env={},
        max_tokens=16,
        response_format={"type": "json_object"},
        post=post,
    )

    assert reply.text == '{"ok":true}'
    assert seen["max_tokens"] == 16
    assert seen["response_format"] == {"type": "json_object"}


def test_think_tags_stripped():
    post = make_post({"x.test": (200, openai_body("<think>secret reasoning</think>final answer"))})
    reply = C.call(
        P, "zai-glm-4.7", [{"role": "user", "content": "hi"}], api_key="k", env={}, post=post
    )
    assert reply.text == "final answer"


# ---- streaming connection lifecycle (the real _StreamLines.close path) ----


class _SpyLines:
    """A closeable line iterator that records whether close() was called."""

    def __init__(self, lines):
        self._lines = list(lines)
        self.closed = False

    def __iter__(self):
        yield from self._lines

    def close(self):
        self.closed = True


def _sse(*deltas):
    return [f"data: {json.dumps({'choices': [{'delta': {'content': d}}]})}" for d in deltas] + [
        "data: [DONE]"
    ]


def test_stream_call_closes_on_non_200():
    spy = _SpyLines([])

    def stream_post(url, headers, body, timeout):
        return 500, spy

    gen = C.stream_call(
        P, "m", [{"role": "user", "content": "hi"}], api_key="k", env={}, stream_post=stream_post
    )
    with pytest.raises(ProviderHTTPError):
        next(gen)  # status check happens on first iteration
    assert spy.closed is True  # connection released before the error propagated


def test_stream_call_closes_on_early_break():
    spy = _SpyLines(_sse("a", "b", "c"))

    def stream_post(url, headers, body, timeout):
        return 200, spy

    gen = C.stream_call(
        P, "m", [{"role": "user", "content": "hi"}], api_key="k", env={}, stream_post=stream_post
    )
    assert next(gen) == "a"
    gen.close()  # consumer abandons the stream early
    assert spy.closed is True  # try/finally released the connection


def test_stream_call_closes_on_exhaustion():
    spy = _SpyLines(_sse("x", "y"))

    def stream_post(url, headers, body, timeout):
        return 200, spy

    out = list(
        C.stream_call(
            P,
            "m",
            [{"role": "user", "content": "hi"}],
            api_key="k",
            env={},
            stream_post=stream_post,
        )
    )
    assert out == ["x", "y"]
    assert spy.closed is True


# ---- connection pooling plumbing (no network) ----


def test_shared_client_is_singleton():
    assert C._client() is C._client()  # one pooled client reused across calls


def test_timeout_has_fast_connect():
    to = C._timeout(90.0)
    assert to.read == 90.0 and to.connect == 10.0  # fast-fail connect
    assert C._timeout(3.0).connect == 3.0  # connect never exceeds the overall timeout


class _CM:
    def __init__(self, resp):
        self.resp = resp

    def __enter__(self):
        return self.resp

    def __exit__(self, *args):
        return False


class _Resp:
    def __init__(self, status, body, headers=None):
        self.status_code = status
        self._raw = json.dumps(body).encode()
        self.headers = headers or {}

    def iter_bytes(self):
        yield self._raw


def test_default_post_retries_retryable_status(monkeypatch):
    calls = []

    class Client:
        def stream(self, *args, **kwargs):
            calls.append(1)
            status = 503 if len(calls) == 1 else 200
            return _CM(_Resp(status, openai_body("ok")))

    monkeypatch.setattr(C, "_client", lambda: Client())
    monkeypatch.setattr(C, "_RETRY_BACKOFF_S", 0.0)
    result = C.default_post("https://x.test/v1", {}, {}, 30.0)
    assert result.status == 200
    assert len(calls) == 2


def test_default_post_retries_transport_error(monkeypatch):
    import httpx

    calls = []

    class Client:
        def stream(self, *args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise httpx.ConnectError("temporary")
            return _CM(_Resp(200, openai_body("ok")))

    monkeypatch.setattr(C, "_client", lambda: Client())
    monkeypatch.setattr(C, "_RETRY_BACKOFF_S", 0.0)
    result = C.default_post("https://x.test/v1", {}, {}, 30.0)
    assert result.status == 200
    assert len(calls) == 2


def test_default_post_honors_retry_after(monkeypatch):
    calls = []
    sleeps = []

    class Client:
        def stream(self, *args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                return _CM(_Resp(429, {"error": "slow"}, {"Retry-After": "2"}))
            return _CM(_Resp(200, openai_body("ok")))

    monkeypatch.setattr(C, "_client", lambda: Client())
    monkeypatch.setattr(C.random, "uniform", lambda lo, hi: 0.0)
    monkeypatch.setattr(C.time, "sleep", sleeps.append)
    result = C.default_post("https://x.test/v1", {}, {}, 30.0)
    assert result.status == 200
    assert sleeps == [2.0]
    assert len(calls) == 2


def test_default_post_skips_retry_after_past_timeout(monkeypatch):
    calls = []

    class Client:
        def stream(self, *args, **kwargs):
            calls.append(1)
            return _CM(_Resp(429, {"error": "slow"}, {"Retry-After": "999"}))

    monkeypatch.setattr(C, "_client", lambda: Client())
    monkeypatch.setattr(C.random, "uniform", lambda lo, hi: 0.0)
    result = C.default_post("https://x.test/v1", {}, {}, 0.5)
    assert result.status == 429
    assert len(calls) == 1


def test_default_post_returns_retryable_status_after_retry_sleep_exhausts_deadline(monkeypatch):
    calls = []
    sleeps = []

    class Client:
        def stream(self, *args, **kwargs):
            calls.append(1)
            return _CM(_Resp(429, {"error": "slow"}))

    # Tie virtual time to events rather than the number of deadline checks.
    def clock():
        return 2.0 if sleeps else (0.1 if calls else 0.0)

    monkeypatch.setattr(C, "_client", lambda: Client())
    monkeypatch.setattr(C, "_RETRY_BACKOFF_S", 0.5)
    monkeypatch.setattr(C.random, "uniform", lambda lo, hi: 0.0)
    monkeypatch.setattr(C.time, "monotonic", clock)
    monkeypatch.setattr(C.time, "sleep", sleeps.append)

    result = C.default_post("https://x.test/v1", {}, {}, 1.0)
    assert result.status == 429
    assert sleeps == [0.5]
    assert len(calls) == 1


def test_default_post_does_not_retry_read_error(monkeypatch):
    import httpx

    calls = []

    class Resp:
        status_code = 200
        headers = {}

        def iter_bytes(self):
            raise httpx.ReadError("read failed")
            yield b""  # pragma: no cover

    class Client:
        def stream(self, *args, **kwargs):
            calls.append(1)
            return _CM(Resp())

    monkeypatch.setattr(C, "_client", lambda: Client())
    with pytest.raises(httpx.ReadError):
        C.default_post("https://x.test/v1", {}, {}, 30.0)
    assert len(calls) == 1


def test_client_singleton_under_concurrency():
    import threading as _t

    C._shared = None  # force re-init
    results = []

    def grab():
        results.append(C._client())

    threads = [_t.Thread(target=grab) for _ in range(16)]
    for x in threads:
        x.start()
    for x in threads:
        x.join()
    assert len({id(r) for r in results}) == 1  # all threads got the same client


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        ({"prompt_tokens": "5", "completion_tokens": 2}, (5, 2)),
        ({"prompt_tokens": -1, "completion_tokens": None}, (None, None)),
        ({"prompt_tokens": True, "completion_tokens": 3.0}, (None, 3)),
        ([1, 2], (None, None)),
    ],
)
def test_usage_counters_are_normalized(usage, expected):
    body = {"choices": [{"message": {"content": "hi"}}], "usage": usage}
    reply = C._openai_reply(P, "m", body)
    assert (reply.prompt_tokens, reply.completion_tokens) == expected


def test_gemini_contents_send_inline_images_and_refuse_remote_ones():
    _, contents = C._to_gemini_contents(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "what is this?"},
                    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,QUJD"}},
                ],
            }
        ]
    )
    assert contents[0]["parts"] == [
        {"text": "what is this?"},
        {"inline_data": {"mime_type": "image/jpeg", "data": "QUJD"}},
    ]
    with pytest.raises(ProviderHTTPError) as exc_info:
        C._to_gemini_contents(
            [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://x/y.png"}}]}]
        )
    assert not exc_info.value.retryable
    with pytest.raises(ProviderHTTPError):  # an image part with no URL is not skipped
        C._to_gemini_contents([{"role": "user", "content": [{"type": "image_url", "image_url": {}}]}])
    # Plain text is unchanged, including an empty string.
    assert C._to_gemini_contents([{"role": "user", "content": ""}])[1][0]["parts"] == [{"text": ""}]


@pytest.mark.parametrize(
    "event",
    [
        'data: {"error": {}}',
        'data: {"choices":[{"delta":{},"finish_reason":"error"}]}',
        'data: {"choices":[{"delta":{},"error":{"message":"overloaded"}}]}',
    ],
)
def test_stream_error_events_fail_even_when_empty_or_choice_level(event):
    with pytest.raises(ProviderHTTPError, match="upstream stream error"):
        list(_stream_lines('data: {"choices":[{"delta":{"content":"part"}}]}', event, "data: [DONE]"))


@pytest.mark.parametrize("raw", ["²", "9" * 4301, "12a", " 42 "])
def test_token_count_never_raises_on_digit_like_strings(raw):
    assert C._token_count(raw) == (42 if raw == " 42 " else None)


@pytest.mark.parametrize(
    "body",
    [
        {"choices": [{"message": {"content": "partial"}, "finish_reason": "error"}]},
        {"choices": [{"message": {"content": "partial"}, "error": {"message": "boom"}}]},
        {"choices": [{"message": {"content": "partial"}}], "error": {"message": "boom"}},
    ],
)
def test_buffered_reply_with_an_explicit_error_is_a_retryable_failure(body):
    provider = Provider(
        id="p", label="P", adapter="openai", base_url="https://p.test/v1", auth="none", models=()
    )
    with pytest.raises(ProviderHTTPError) as exc_info:
        C._openai_reply(provider, "m", body)
    assert exc_info.value.retryable


def test_buffered_reply_with_a_null_error_field_is_fine():
    provider = Provider(
        id="p", label="P", adapter="openai", base_url="https://p.test/v1", auth="none", models=()
    )
    body = {"choices": [{"message": {"content": "ok"}, "error": None}], "error": None}
    assert C._openai_reply(provider, "m", body).text == "ok"


def test_tool_call_ids_are_unique_and_types_respected():
    calls = C._valid_tool_calls(
        [
            {"id": "call_1", "type": "function", "function": {"name": "f", "arguments": "{}"}},
            {"type": "function", "function": {"name": "g", "arguments": "{}"}},
            {"id": "call_1", "type": "function", "function": {"name": "h", "arguments": "{}"}},
            {"id": "x", "type": "custom", "function": {"name": "k", "arguments": "{}"}},
        ]
    )
    assert [c["function"]["name"] for c in calls] == ["f", "g", "h"]
    ids = [c["id"] for c in calls]
    assert ids[0] == "call_1"
    assert len(set(ids)) == 3


@pytest.mark.parametrize(
    "source, expected",
    [
        ('    return "café"\n', '    return "café"\n'),
        ("<think>draft</think>\titem\t\r\n", "\titem\t\r\n"),
        (" suffix ", " suffix "),
        ("  \t\n", ""),
        (" <think>draft</think>  ", ""),
    ],
)
def test_buffered_layout_keeps_indentation_but_not_an_empty_answer(source, expected):
    assert C._openai_reply(P, "m", openai_body(source)).text == expected
    assert C._gemini_reply(P, "m", gemini_body(source)).text == expected


def test_gemini_visible_reply_excludes_thought_parts():
    provider = Provider(
        id="gee", label="Example", adapter="gemini", base_url="https://gee.test/v1beta",
        auth="none", models=(Model("sample"),),
    )
    data = gemini_body("ignored")
    data["candidates"][0]["content"]["parts"] = [
        {"thought": True, "text": "draft"},
        {"text": "shown "},
        {"thought": False, "text": "answer"},
    ]
    post = make_post({"gee.test": (200, data)})
    reply = C.call(
        provider, "sample", [{"role": "user", "content": "Hello"}], env={}, api_key=None, post=post,
    )
    assert reply.text == "shown answer"


@pytest.mark.parametrize("parts", [2, "pending", {"text": "pending"}])
def test_malformed_gemini_parts_raise_a_retryable_response_error(parts):
    body = {"candidates": [{"content": {"parts": parts}}]}
    with pytest.raises(ProviderHTTPError) as error:
        C._gemini_reply(P, "m", body)
    assert error.value.status == 502 and error.value.retryable


def test_multiline_stream_frames_keep_consecutive_tokens_and_metadata():
    spy = _SpyLines([
        ": keepalive", "event: message", 'data: {"choices":[',
        'data: {"delta":{"content":"hello"}}]}', "",
        'data: {"choices":[{"delta":{"content":" world"}}]}',
        "data: [DONE]",
    ])
    out = list(C.stream_call(
        P, "m", [{"role": "user", "content": "hi"}], api_key=None, env={},
        stream_post=lambda *_: (200, spy),
    ))
    assert out == ["hello", " world"]
    assert spy.closed


@pytest.mark.parametrize(
    "lines",
    [
        ['data: {"choices":[{"delta":{"content":" wo', ""],
        ["event: error", 'data: {"message":"unavailable"}', ""],
        ["event: error", 'data: {"error":{"code":503,"message":"unavailable"}}', ""],
    ],
)
def test_interrupted_or_failed_event_does_not_become_a_success(lines):
    spy = _SpyLines([
        'data: {"choices":[{"delta":{"content":"hello"}}]}', "",
        *lines, "data: [DONE]",
    ])
    stream = C.stream_call(
        P, "m", [{"role": "user", "content": "hi"}], api_key=None, env={},
        stream_post=lambda *_: (200, spy),
    )
    assert next(stream) == "hello"
    with pytest.raises(ProviderHTTPError):
        next(stream)
    assert spy.closed


@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize("bom", ["", "\ufeff"])
def test_sse_transport_decodes_all_line_endings_and_a_leading_bom(monkeypatch, ending, bom):
    import httpx

    raw = (bom + ending.join([
        'data: {"choices":[{"delta":{"content":"café"}}]}',
        '',
        'data: {"choices":[',
        'data: {"delta":{"content":" world"}}]}',
        '',
        'data: [DONE]',
        '',
    ])).encode()

    class Pieces(httpx.SyncByteStream):
        def __iter__(self):
            for offset in range(len(raw)):
                yield raw[offset:offset + 1]  # Split UTF-8, CRLF pairs and field names.

    def respond(request):
        return httpx.Response(200, stream=Pieces(), headers={"Content-Type": "text/event-stream"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        monkeypatch.setattr(C, "_client", lambda: http)
        stream = C.stream_call(P, "m", [{"role": "user", "content": "hi"}], api_key=None, env={})
        assert list(stream) == ["café", " world"]


@pytest.mark.parametrize(
    ("deltas", "visible"),
    [
        (["<think>draft</think>", "final"], "final"),
        (["<th", "ink>dr", "aft</th", "ink>final"], "final"),
        (["before<think>note</think>after<think>draft</think>!"], "beforeafter!"),
        (["shown", "<think>unfinished"], "shown"),
        (["a <", " b and x <t", "hings>, test<th"], "a < b and x <things>, test<th"),
        (["<<th", "ink>draft</think>", "3"], "<3"),
    ],
)
def test_stream_and_buffered_answers_match_on_split_think_tags(deltas, visible):
    messages = [{"role": "user", "content": "Hello"}]
    post = make_post({"x.test": (200, openai_body("".join(deltas)))})
    reply = C.call(P, "zai-glm-4.7", messages, api_key="k", env={}, post=post)
    streamed = "".join(C.stream_call(
        P, "zai-glm-4.7", messages, api_key="k", env={},
        stream_post=lambda *args: (200, iter(_sse(*deltas))),
    ))
    assert reply.text == visible
    assert streamed == visible


def test_stream_preserves_incremental_text_around_partial_markers():
    lines = _SpyLines(_sse("first<", "think>draft", "</think>second", "third"))
    stream = C.stream_call(
        P, "m", [{"role": "user", "content": "Hello"}], api_key="k", env={},
        stream_post=lambda *args: (200, lines),
    )
    try:
        assert next(stream) == "first"
        assert next(stream) == "second"
        assert next(stream) == "third"
    finally:
        stream.close()
    assert lines.closed


def test_buffered_part_array_keeps_valid_text_when_other_fields_are_not_strings():
    parts = [{"text": "A"}, {"text": 2}, None, {"text": " B"}]
    body = {"choices": [{"message": {"content": parts}}]}
    reply = C._openai_reply(P, "m", body)
    assert reply.text == "A B"


def test_gemini_keeps_labels_next_to_their_inline_images():
    def image(encoded):
        return {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{encoded}"}}

    parts = [
        {"type": "text", "text": "Left: "},
        image("TGVmdA=="),
        {"type": "text", "text": "Right: "},
        image("UmlnaHQ="),
        {"type": "text", "text": "Compare them."},
    ]
    _, contents = C._to_gemini_contents([{"role": "user", "content": parts}])
    assert contents[0]["parts"] == [
        {"text": "Left: "},
        {"inline_data": {"mime_type": "image/png", "data": "TGVmdA=="}},
        {"text": "Right: "},
        {"inline_data": {"mime_type": "image/png", "data": "UmlnaHQ="}},
        {"text": "Compare them."},
    ]


def test_gemini_developer_instructions_are_not_a_separate_user_turn():
    system, contents = C._to_gemini_contents([
        {"role": "system", "content": "Answer briefly."},
        {"role": "developer", "content": "Use metric units."},
        {"role": "user", "content": "How far?"},
    ])
    assert system == {"parts": [{"text": "Answer briefly.\nUse metric units."}]}
    assert contents == [{"role": "user", "parts": [{"text": "How far?"}]}]


@pytest.mark.parametrize(
    ("event", "status"),
    [
        ({"error": {"code": 503, "message": "unavailable"}}, 503),
        ({"type": "error"}, 502),
        ({"choices": [{"error": {"message": "incomplete"}}]}, 502),
    ],
)
def test_inband_stream_error_before_first_delta_closes_transport(event, status):
    spy = _SpyLines([f"data: {json.dumps(event)}", "data: [DONE]"])
    gen = C.stream_call(
        P,
        "m",
        [{"role": "user", "content": "hi"}],
        api_key=None,
        env={},
        stream_post=lambda *_: (200, spy),
    )
    with pytest.raises(ProviderHTTPError) as exc:
        next(gen)
    assert exc.value.status == status
    assert spy.closed


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"choices": [{"finish_reason": "error", "message": {"content": "part"}}]}, 502),
        ({"choices": [{"error": {"code": 503}, "message": {"content": "part"}}]}, 503),
        ({"error": {"code": 400, "message": "unsupported format"}}, 400),
    ],
)
def test_buffered_completion_checks_embedded_errors_before_content(payload, expected):
    with pytest.raises(ProviderHTTPError) as exc:
        C.call(
            P, "m", [{"role": "user", "content": "hi"}],
            api_key=None, env={}, post=lambda *_: C.HTTPResult(200, payload, ""),
        )
    assert exc.value.status == expected


@pytest.mark.parametrize("kind", ["chat", "stream", "gemini", "gemini-candidate", "embed", "transcribe"])
def test_embedded_failure_beats_partial_result_and_keeps_backoff(kind):
    from dataclasses import replace

    error = {"code": 503, "type": "service_busy", "message": "temporarily unavailable"}
    headers = {"Retry-After": "35"}
    result = C.HTTPResult(200, {"error": error}, "", headers)
    kwargs = {"api_key": None, "env": {}, "post": lambda *_: result}
    messages = [{"role": "user", "content": "hi"}]
    with pytest.raises(ProviderHTTPError) as caught:
        if kind == "stream":
            event = {"choices": [{"error": error, "delta": {"content": "partial"}}]}
            spy = _SpyLines([f"data: {json.dumps(event)}", "data: [DONE]"])
            list(C.stream_call(
                P, "m", messages, api_key=None, env={},
                stream_post=lambda *_: (200, headers, spy),
            ))
        elif kind == "chat":
            result.body["choices"] = [{"message": {"content": "partial"}}]
            C.call(P, "m", messages, **kwargs)
        elif kind.startswith("gemini"):
            candidate = {"content": {"parts": [{"text": "partial"}]}}
            if kind == "gemini-candidate":
                candidate["error"] = result.body.pop("error")
            result.body["candidates"] = [candidate]
            C.call(replace(P, adapter="gemini"), "gemini-2.5-flash", messages, **kwargs)
        elif kind == "embed":
            result.body["data"] = [{"index": 0, "embedding": [0.2, 0.3]}]
            C.embed(P, "m", ["hi"], **kwargs)
        else:
            result.body["text"] = "partial"
            C.transcribe(P, "m", b"local sample", "sample.wav", **kwargs)
    assert caught.value.status == 503 and caught.value.retryable
    assert caught.value.retry_after == 35 and caught.value.error_type == "service_busy"
    if kind == "stream":
        assert spy.closed


@pytest.mark.parametrize("kind", ["json", "empty", "multipart", "stream"])
def test_transport_includes_wait_for_end_of_response_in_deadline(monkeypatch, kind):
    now = 0.0
    closed = []

    class Response(_Resp):
        def iter_bytes(self):
            nonlocal now
            if kind != "empty":
                yield self._raw
            # The last chunk arrived in time but the response did not finish.
            now = 1.2

        def iter_text(self):
            nonlocal now
            yield "data: [DONE]"
            now = 1.2

    class Context(_CM):
        def __exit__(self, *args):
            closed.append(True)

    class Client:
        def stream(self, *args, **kwargs):
            return Context(Response(200, {"text": "blue"}))

    monkeypatch.setattr(C, "_client", lambda: Client())
    monkeypatch.setattr(C.time, "monotonic", lambda: now)
    url = "https://x.test/v1"
    with pytest.raises(ProviderHTTPError, match="deadline") as exc:
        if kind == "stream":
            _, _, lines = C.default_stream_post(url, {}, {}, 1.0)
            list(lines)
        elif kind == "multipart":
            C.default_multipart_post(url, {}, {}, {}, 1.0)
        else:
            C.default_post(url, {}, {}, 1.0)
    assert exc.value.status == 504 and exc.value.retryable
    assert closed == [True]


@pytest.mark.parametrize("invalid", ["NaN", "inf", "-Infinity", "-1", "N/A"])
def test_invalid_wait_hint_never_masks_a_valid_server_delay(invalid):
    fields = ("Retry-After", "RateLimit-Reset", "X-RateLimit-Reset")
    for name in fields:
        assert C._retry_after_seconds({name: invalid}) is None
    for first, second in zip(fields[:-1], fields[1:], strict=True):
        assert C._retry_after_seconds({first: invalid, second: "73"}) == 73.0


def test_wait_hint_preserves_dates_fractional_delays_and_explicit_zero(monkeypatch):
    from email.utils import formatdate

    now = 1_700_000_000.0
    monkeypatch.setattr(C.time, "time", lambda: now)
    for delta in (55, -2):
        when = formatdate(now + delta, usegmt=True)
        assert C._retry_after_seconds({"rEtRy-AfTeR": when}) == max(0, delta)
    assert C._retry_after_seconds({"Retry-After": "0", "RateLimit-Reset": "45"}) == 0.0
    assert C._retry_after_seconds({"X-RateLimit-Reset": "8.75"}) == 8.75


@pytest.mark.parametrize("as_part", [False, True])
def test_prior_assistant_metadata_gemini(as_part):
    text = "I cannot see the object."
    refusal = {"content": None, "refusal": text}
    if as_part:
        refusal = {"content": [{"type": "refusal", "refusal": text}]}
    _, contents = C._to_gemini_contents([{"role": "assistant", **refusal}])
    assert contents == [{"role": "model", "parts": [{"text": text}]}]


def test_tool_id_repair_respects_history_and_explicit_correlation():
    history = [
        {"role": "assistant", "tool_calls": [{"id": "call_0"}, {"id": "call_1"}]},
        {"role": "tool", "tool_call_id": "call_2", "content": "earlier result"},
    ]
    function = {"name": "f", "arguments": "{}"}
    calls = C._valid_tool_calls(
        [{"function": function}, {"function": function, "id": "call_3"},
         {"function": function, "id": "call_3"}],
        history=history,
    )
    assert calls[1]["id"] == "call_3"
    assert len({call["id"] for call in calls} | {"call_0", "call_1", "call_2"}) == 6


def test_repeated_explicit_tool_ids_do_not_steal_history_or_a_later_id():
    history = [
        {"role": "assistant", "tool_calls": [{"id": "batch-id"}]},
        {"role": "tool", "tool_call_id": "call_0", "content": "previous"},
    ]
    raw = [{"id": key, "function": {"name": "f"}} for key in ("batch-id", "call_0", "call_1")]
    calls = C._valid_tool_calls(raw, history=history)
    assert [call["id"] for call in calls] == ["call_2", "call_3", "call_1"]
    assert [call["id"] for call in raw] == ["batch-id", "call_0", "call_1"]


@pytest.mark.parametrize("after", ["blue", "<", "  sky", "🟦 "])
def test_stream_keeps_indentation_before_visible_text(after):
    import json

    parts = [" ", "\t", "\n  ", after]
    lines = ["data: " + json.dumps({"choices": [{"delta": {"content": d}}]}) for d in parts]
    assert "".join(_stream_lines(*lines, "data: [DONE]")) == "".join(parts)


@pytest.mark.parametrize("indent", [None, 2])
@pytest.mark.parametrize(
    "message, finish, expected",
    [
        ({"content": "café"}, "stop", "café"),
        ({"content": [{"type": "text", "text": "part"}]}, "length", "part"),
        ({"refusal": "Not available."}, "stop", "Not available."),
    ],
)
def test_stream_accepts_a_single_buffered_json_answer(indent, message, finish, expected):
    usage = {"prompt_tokens": 11, "completion_tokens": 6}
    body = {"choices": [{"message": message, "finish_reason": finish}], "usage": usage}
    raw = "\ufeff" + json.dumps(body, indent=indent, ensure_ascii=False)
    outcome = {}
    stream = C.stream_call(
        P, "m", [{"role": "user", "content": "hello"}], api_key=None, env={},
        stream_post=lambda *_: (200, {"Content-Type": "application/json; charset=utf-8"}, raw.splitlines()),
        outcome=outcome,
    )

    assert list(stream) == [expected]
    assert outcome["usage"] == usage
    assert outcome.get("finish_reason") == ("length" if finish == "length" else None)
    assert bool(outcome.get("refusal")) == ("refusal" in message)


def test_json_media_type_does_not_make_a_partial_event_stream_complete():
    lines = ['data: {"choices":[{"delta":{"content":"part"}}]}']
    stream = C.stream_call(
        P, "m", [{"role": "user", "content": "hello"}], api_key=None, env={},
        stream_post=lambda *_: (200, {"content-type": "application/json"}, lines),
    )
    assert next(stream) == "part"
    with pytest.raises(ProviderHTTPError, match="before.*DONE"):
        next(stream)
