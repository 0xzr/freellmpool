"""Context-window awareness: estimation, error parsing, and routing behavior."""

from __future__ import annotations

import asyncio

import pytest
from helpers import make_post, openai_body

from freellmpool.context import context_limit_from_error, estimate_input_tokens
from freellmpool.errors import AllProvidersExhausted, ContextWindowExceeded
from freellmpool.models import Model, Provider
from freellmpool.router import Pool


def _provider(pid, host, *models):
    return Provider(
        id=pid,
        label=pid,
        adapter="openai",
        base_url=f"https://{host}/v1",
        auth="none",
        models=tuple(models),
    )


def _ctx_error(message):
    return lambda url, headers, body: (400, {"error": {"message": message}})


# --------------------------------------------------------------------------- #
# Unit: error parsing
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "status,message,expected",
    [
        (
            400,
            "This model's maximum context length is 4096 tokens. However, you "
            "requested 5000 tokens.",
            (True, 4096),
        ),
        (413, "context window of 128,000 tokens exceeded", (True, 128000)),
        (400, "context window limit: 8,192 tokens", (True, 8192)),
        (400, "context window size is 512 tokens", (True, 512)),
        (400, "maximum context length for this model is 4096 tokens", (True, 4096)),
        (400, "maximum context length exceeded; requested 4096 tokens", (True, None)),
        (413, "context window exceeded by 256 tokens", (True, None)),
        (400, "context window too small: message contains 4,096 tokens", (True, None)),
        (400, "context length exceeded", (True, None)),
        (400, "context_length_exceeded", (True, None)),
        (500, "context_length_exceeded", (False, None)),
        (400, "prompt is too long", (True, None)),
        (400, "Please reduce the length of the messages.", (True, None)),
        (400, "invalid 'temperature': must be <= 2", (False, None)),
        (400, "tool description string too long", (False, None)),
        (400, "you requested 5000 tokens", (False, None)),  # not a context phrase
        (500, "maximum context length is 4096 tokens", (False, None)),  # wrong status
    ],
)
def test_context_limit_from_error(status, message, expected):
    assert context_limit_from_error(status, message) == expected


# --------------------------------------------------------------------------- #
# Unit: estimation
# --------------------------------------------------------------------------- #
def test_estimate_counts_string_content():
    assert estimate_input_tokens([{"role": "user", "content": "x" * 100}]) == 25


def test_estimate_handles_multimodal_and_none_and_tools():
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "y" * 40}, {"type": "image"}]},
        {"role": "assistant", "content": None},  # must not crash
    ]
    tools = [{"type": "function", "function": {"name": "f"}}]
    est = estimate_input_tokens(messages, tools)
    assert est >= 10  # 40 chars of text + serialized tools, // 4-ish


# --------------------------------------------------------------------------- #
# Routing
# --------------------------------------------------------------------------- #
def test_all_too_small_raises_context_window_exceeded():
    small = _provider("small", "small.test", Model("m"))
    post = make_post({"small.test": _ctx_error("maximum context length is 4096 tokens")})
    pool = Pool([small], post=post)
    with pytest.raises(ContextWindowExceeded) as ei:
        pool.chat([{"role": "user", "content": "hello"}])
    assert isinstance(ei.value, AllProvidersExhausted)  # back-compat
    assert "tokens" in str(ei.value)
    assert pool._ctx_limits["small/m"][0] == 4096  # learned the limit


def test_declared_context_skips_smaller_routes_to_bigger():
    small = _provider("small", "small.test", Model("s", context=2048))
    big = _provider("big", "big.test", Model("b", context=128000))
    post = make_post({"big.test": (200, openai_body("hi from big"))})  # small would 200 too
    pool = Pool([small, big], post=post)
    # needed = est + max_tokens; ~8000 chars -> est 2000, +1024 = 3024  (>2048, <128000)
    reply = pool.chat([{"role": "user", "content": "w" * 8000}], max_tokens=1024)
    assert reply.provider_id == "big"
    assert all("small.test" not in c["url"] for c in post.calls)  # small never called


def test_learns_from_error_then_skips_on_repeat():
    a = _provider("a", "a.test", Model("a1"))
    post = make_post({"a.test": _ctx_error("maximum context length is 4096 tokens")})
    pool = Pool([a], post=post)
    big_msg = [{"role": "user", "content": "z" * 24000}]  # est 6000, needed ~7024 > 4096
    with pytest.raises(ContextWindowExceeded):
        pool.chat(big_msg)
    assert len(post.calls) == 1 and pool._ctx_limits["a/a1"][0] == 4096
    # Second oversized request: a/a1 is now skipped proactively (not called again).
    with pytest.raises(ContextWindowExceeded):
        pool.chat(big_msg)
    assert len(post.calls) == 1


def test_non_context_400_stays_plain_exhausted():
    p = _provider("p", "p.test", Model("m"))
    post = make_post({"p.test": _ctx_error("invalid 'temperature'")})
    pool = Pool([p], post=post)
    with pytest.raises(AllProvidersExhausted) as ei:
        pool.chat([{"role": "user", "content": "hi"}])
    assert not isinstance(ei.value, ContextWindowExceeded)


def test_mixed_failure_not_reported_as_context():
    a = _provider("a", "a.test", Model("m"))
    b = _provider("b", "b.test", Model("m"))
    post = make_post(
        {
            "a.test": _ctx_error("maximum context length is 4096 tokens"),
            "b.test": lambda u, h, bd: (500, {"error": {"message": "server error"}}),
        }
    )
    pool = Pool([a, b], post=post)
    with pytest.raises(AllProvidersExhausted) as ei:
        pool.chat([{"role": "user", "content": "hi"}])
    assert not isinstance(ei.value, ContextWindowExceeded)  # a 500 also happened


def test_context_plus_429_stays_generic_exhausted():
    # A rate-limited provider might have fit — don't claim the input is too long.
    a = _provider("a", "a.test", Model("m"))
    b = _provider("b", "b.test", Model("m"))
    post = make_post(
        {
            "a.test": _ctx_error("maximum context length is 4096 tokens"),
            "b.test": lambda u, h, bd: (429, {"error": {"message": "rate limited"}}),
        }
    )
    pool = Pool([a, b], post=post)
    with pytest.raises(AllProvidersExhausted) as ei:
        pool.chat([{"role": "user", "content": "hi"}])
    assert not isinstance(ei.value, ContextWindowExceeded)


def test_learned_limit_beats_larger_declared_context():
    # declared 128k, but the provider reveals a real 4k cap -> the tighter wins.
    a = _provider("a", "a.test", Model("m", context=128000))
    post = make_post({"a.test": _ctx_error("maximum context length is 4096 tokens")})
    pool = Pool([a], post=post)
    big = [{"role": "user", "content": "z" * 24000}]  # needed ~7024: < 128000 but > 4096
    with pytest.raises(ContextWindowExceeded):
        pool.chat(big)
    assert pool._ctx_limits["a/m"][0] == 4096
    with pytest.raises(ContextWindowExceeded):
        pool.chat(big)
    assert len(post.calls) == 1  # second request skipped a/m proactively (learned 4k)


def test_config_parses_context_field(tmp_path):
    from freellmpool.config import load_catalog

    path = tmp_path / "providers.toml"
    path.write_text(
        "[[provider]]\n"
        'id = "p"\n'
        'label = "P"\n'
        'adapter = "openai"\n'
        'base_url = "https://p.test/v1"\n'
        'auth = "none"\n'
        'models = [{ name = "m", context = 8192 }, { name = "n" }]\n'
    )
    p = next(pr for pr in load_catalog(path=path) if pr.id == "p")
    assert p.model("m").context == 8192
    assert p.model("n").context is None


def test_async_parity_raises_context_window_exceeded():
    from freellmpool import AsyncPool

    small = _provider("small", "small.test", Model("m"))
    sync = make_post({"small.test": _ctx_error("maximum context length is 4096 tokens")})

    async def apost(url, headers, body, timeout):
        return sync(url, headers, body, timeout)

    async def run():
        async with AsyncPool(Pool([small]), apost=apost) as pool:
            with pytest.raises(ContextWindowExceeded):
                await pool.achat([{"role": "user", "content": "hi"}])

    asyncio.run(run())


def test_proxy_returns_413_without_calling_a_route_known_to_be_too_small():
    import json as _json
    import threading
    import urllib.error
    import urllib.request

    from freellmpool.proxy import serve

    small = _provider("small", "small.test", Model("m"))
    post = make_post({"small.test": _ctx_error("maximum context length is 4096 tokens")})

    def stream_post(url, headers, body, timeout):
        return 400, iter(['{"error":{"message":"maximum context length is 4096 tokens"}}'])

    pool = Pool([small], post=post, stream_post=stream_post)
    httpd = serve(pool, host="127.0.0.1", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"

    def call(payload):
        req = urllib.request.Request(
            base + "/v1/chat/completions",
            data=_json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req) as resp:  # noqa: S310 (localhost test)
                return resp.status, _json.load(resp)
        except urllib.error.HTTPError as e:
            return e.code, _json.load(e)

    long_prompt = "word " * 5000  # ~6000 tokens, over the 4096 the provider reports
    try:
        status, body = call({"model": "auto", "messages": [{"role": "user", "content": long_prompt}]})
        assert status == 413
        assert body["error"]["type"] == "context_length_exceeded"

        # Streaming path: still 413. The buffered fallback skips the route whose
        # limit it just learned, so it makes no further provider call.
        post.calls.clear()
        status, body = call(
            {"model": "auto", "stream": True, "messages": [{"role": "user", "content": long_prompt}]}
        )
        assert status == 413
        assert body["error"]["type"] == "context_length_exceeded"
        assert post.calls == []
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_streaming_context_error_raises_context_window_exceeded():
    p = _provider("p", "p.test", Model("m"))

    def stream_post(url, headers, body, timeout):
        # non-200 with a context error body (drained by stream_call)
        return 400, iter(['{"error":{"message":"maximum context length is 4096 tokens"}}'])

    pool = Pool([p], stream_post=stream_post)
    gen = pool.stream_chat([{"role": "user", "content": "hi"}])
    with pytest.raises(ContextWindowExceeded):
        next(gen)


def _needs_key(pid, host):
    return Provider(
        id=pid,
        label=pid,
        adapter="openai",
        base_url=f"https://{host}/v1",
        key_env="NEEDKEY",
        models=(Model("m"),),
    )


def test_missing_key_suppresses_context_claim_sync():
    # An unconfigured provider isn't evidence the input is too long -> stay generic.
    needkey = _needs_key("needkey", "needkey.test")
    small = _provider("small", "small.test", Model("m"))
    post = make_post({"small.test": _ctx_error("maximum context length is 4096 tokens")})
    pool = Pool([needkey, small], env={}, post=post)
    with pytest.raises(AllProvidersExhausted) as ei:
        pool.chat([{"role": "user", "content": "hi"}])
    assert not isinstance(ei.value, ContextWindowExceeded)


def test_missing_key_suppresses_context_claim_async():
    from freellmpool import AsyncPool

    needkey = _needs_key("needkey", "needkey.test")
    small = _provider("small", "small.test", Model("m"))
    sync = make_post({"small.test": _ctx_error("maximum context length is 4096 tokens")})

    async def apost(url, headers, body, timeout):
        return sync(url, headers, body, timeout)

    async def run():
        async with AsyncPool(Pool([needkey, small], env={}), apost=apost) as pool:
            with pytest.raises(AllProvidersExhausted) as ei:
                await pool.achat([{"role": "user", "content": "hi"}])
            assert not isinstance(ei.value, ContextWindowExceeded)

    asyncio.run(run())


def test_missing_key_suppresses_context_claim_stream():
    needkey = _needs_key("needkey", "needkey.test")
    small = _provider("small", "small.test", Model("m"))

    def stream_post(url, headers, body, timeout):
        return 400, iter(['{"error":{"message":"maximum context length is 4096 tokens"}}'])

    pool = Pool([needkey, small], env={}, stream_post=stream_post)
    gen = pool.stream_chat([{"role": "user", "content": "hi"}])
    with pytest.raises(AllProvidersExhausted) as ei:
        next(gen)
    assert not isinstance(ei.value, ContextWindowExceeded)


def test_stream_error_drain_is_bounded():
    # An unbounded/huge error body must not be read in full (would hang here).
    from freellmpool.client import stream_call
    from freellmpool.errors import ProviderHTTPError

    consumed = {"n": 0}

    def infinite(url, headers, body, timeout):
        def gen():
            while True:
                consumed["n"] += 1
                yield "x" * 50

        return 400, gen()

    p = _provider("p", "p.test", Model("m"))
    g = stream_call(
        p, "m", [{"role": "user", "content": "hi"}], api_key=None, env={}, stream_post=infinite
    )
    with pytest.raises(ProviderHTTPError) as ei:
        next(g)
    # ~500 bytes / 50 per chunk -> ~10 chunks: a positive, bounded read (not 0, not infinite).
    assert 0 < consumed["n"] <= 20
    assert "x" in str(ei.value)  # the drained prefix reached the error message


_LONG = "word " * 5000


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/v1/chat/completions", {"model": "auto", "stream": True, "messages": [{"role": "user", "content": _LONG}]}),
        ("/v1/responses", {"model": "auto", "stream": True, "input": _LONG}),
        (
            "/v1/messages",
            {"model": "claude-x", "stream": True, "max_tokens": 64, "messages": [{"role": "user", "content": _LONG}]},
        ),
    ],
)
def test_streamed_request_uses_a_larger_route_that_cannot_stream(path, payload):
    """Only the small route can stream; the Gemini route is big enough but
    buffered-only. A streamed request must reach it instead of returning 413."""
    import json as _json
    import threading
    import urllib.request

    from helpers import gemini_body

    from freellmpool.proxy import serve

    small = _provider("small", "small.test", Model("m", context=1000))
    big = Provider(
        id="big",
        label="big",
        adapter="gemini",
        base_url="https://big.test/v1beta",
        auth="none",
        models=(Model("g", context=1_000_000),),
    )
    post = make_post({"big.test": (200, gemini_body("from the big route"))})
    stream_calls = []

    def stream_post(url, headers, body, timeout):
        stream_calls.append(url)
        return 400, iter(['{"error":{"message":"unexpected"}}'])

    pool = Pool([small, big], post=post, stream_post=stream_post)
    httpd = serve(pool, host="127.0.0.1", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        req = urllib.request.Request(
            base + path,
            data=_json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as resp:  # noqa: S310 (localhost test)
            status, body = resp.status, resp.read().decode()
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert status == 200
    assert "from the big route" in body
    assert stream_calls == []  # the small route was skipped on its declared size


def test_prior_assistant_metadata_estimate():
    import json

    text = "x" * 40
    messages = [
        {"role": "assistant", "content": None, "refusal": text},
        {"role": "assistant", "content": [{"type": "refusal", "refusal": text}]},
    ]
    assert estimate_input_tokens(messages) == 20
    call = {"name": "lookup", "arguments": json.dumps({"item": "a" * 80})}
    legacy = {"role": "assistant", "content": None, "function_call": call}
    assert estimate_input_tokens([legacy]) == len(json.dumps(call)) // 4


def test_requested_size_is_not_learned_as_a_model_limit():
    p = _provider("p", "p.test", Model("m"))
    replies = iter([
        (400, {"error": {"message": "maximum context length exceeded; requested 4096 tokens"}}),
        (200, openai_body("fits")),
    ])
    post = make_post({"p.test": lambda *_: next(replies)})
    pool = Pool([p], post=post)
    messages = [{"role": "user", "content": "x" * 16384}]
    with pytest.raises(ContextWindowExceeded):
        pool.chat(messages, max_tokens=6144)
    # Same prompt, smaller completion: no capacity was stated, so try it.
    assert pool.chat(messages, max_tokens=64).text == "fits"
    assert len(post.calls) == 2


@pytest.mark.parametrize("mode", ["chat", "stream", "async"])
@pytest.mark.parametrize("field", ["type", "code"])
@pytest.mark.parametrize("status", [400, 413])
def test_structured_context_overflow_survives_generic_description(mode, field, status):
    import json

    from freellmpool import AsyncPool

    p = _provider("p", "p.test", Model("m"))
    error = {"type": "invalid_request_error", "message": "This request does not fit."}
    error[field] = "context_length_exceeded"
    response = {"error": error}
    post = make_post({"p.test": (status, response)})

    def stream_post(*_):
        return status, iter([json.dumps(response)])

    pool = Pool([p], post=post, stream_post=stream_post)
    messages = [{"role": "user", "content": "hi"}]

    async def run():
        async def apost(url, headers, body, timeout):
            return post(url, headers, body, timeout)

        async with AsyncPool(pool, apost=apost) as client:
            await client.achat(messages)

    with pytest.raises(ContextWindowExceeded):
        if mode == "stream":
            next(pool.stream_chat(messages))
        elif mode == "async":
            asyncio.run(run())
        else:
            pool.chat(messages)
    assert not pool._ctx_limits  # The code alone cannot tell us a window size.


@pytest.mark.parametrize("kind", ["tools", "history"])
def test_context_counts_tool_characters_not_ascii_escapes(kind):
    import json

    def request(word):
        messages = [{"role": "user", "content": "list"}]
        if kind == "tools":
            tool = {"type": "function", "function": {"name": "catalog", "description": word * 640}}
            return messages, [tool]
        args = json.dumps({"item": word * 640}, ensure_ascii=False)
        call = {"type": "function", "id": "c", "function": {"name": "catalog", "arguments": args}}
        messages.extend([
            {"role": "assistant", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "c", "content": "ok"},
        ])
        return messages, None

    messages, tools = request("café")
    post = make_post({})
    pool = Pool([_provider("p", "p.test", Model("m", context=1024))], post=post)
    assert pool.chat(messages, tools=tools, max_tokens=32).text == "ok"
    assert estimate_input_tokens(messages, tools) == estimate_input_tokens(*request("cafe"))


def test_tool_arguments_returned_as_objects_still_fit_the_followup():
    def reply(url, headers, body):
        if len(body["messages"]) == 1:
            call = {"type": "function", "id": "c", "function": {
                "name": "catalog", "arguments": {"item": "café" * 640},
            }}
            message = {"role": "assistant", "content": None, "tool_calls": [call]}
            return 200, {"choices": [{"message": message, "finish_reason": "tool_calls"}]}
        return 200, openai_body("done")

    post = make_post({"p.test": reply})
    pool = Pool([_provider("p", "p.test", Model("m", context=1024))], post=post)
    messages = [{"role": "user", "content": "list"}]
    tool = {"type": "function", "function": {"name": "catalog", "parameters": {"type": "object"}}}
    first = pool.chat(messages, tools=[tool], max_tokens=32)
    messages.extend([first.message, {"role": "tool", "tool_call_id": "c", "content": "ok"}])
    assert pool.chat(messages, tools=[tool], max_tokens=32).text == "done"


@pytest.mark.parametrize("mode", ["chat", "async", "stream"])
@pytest.mark.parametrize("fits", [True, False])
def test_provider_attempt_count_excludes_context_skips(mode, fits, quota):
    from helpers import make_stream_post

    from freellmpool.aio import AsyncPool

    providers = [_provider("small", "small.test", Model("s", context=64))]
    if fits:
        providers.append(_provider("large", "large.test", Model("b", context=8192)))
    post = make_post({})
    stream = make_stream_post()
    events = []
    pool = Pool(
        providers, env={}, quota=quota, post=post, stream_post=stream, on_event=events.append,
    )
    messages = [{"role": "user", "content": "hello"}]

    def send():
        if mode == "stream":
            gen = pool.stream_chat(messages, max_tokens=128)
            first = next(gen)
            assert "".join(gen) == "ok"
            return first["attempts"]
        if mode == "async":
            return asyncio.run(AsyncPool(pool).achat(messages, max_tokens=128)).attempts
        return pool.chat(messages, max_tokens=128).attempts

    if fits:
        assert send() == 1
    else:
        with pytest.raises(ContextWindowExceeded) as exc:
            send()
        assert "small/s" in str(exc.value.attempts)
    sent = len(post.calls) + len(stream.calls)
    assert sent == int(fits)
    assert sum(e["event"] == "context_skip" for e in events) == 1
    assert [e["n"] for e in events if e["event"] == "attempt"] == list(range(1, sent + 1))
    assert events[-1]["event"] == ("success" if fits else "exhausted")
    assert events[-1]["attempts"] == sent
