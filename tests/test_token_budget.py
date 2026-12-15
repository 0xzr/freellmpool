"""One request has one completion budget whichever path serves it: buffered,
streamed, async, and the router's context-window check all add the same
reasoning-model headroom."""

from __future__ import annotations

import asyncio

from helpers import make_post, make_stream_post

from freellmpool import client as C
from freellmpool.aio import AsyncPool
from freellmpool.models import Model, Provider
from freellmpool.router import Pool

MSG = [{"role": "user", "content": "hi"}]


def _provider(model: str, context: int | None = None) -> Provider:
    return Provider(
        id="groq",
        label="Groq",
        adapter="openai",
        base_url="https://groq.test/v1",
        auth="none",
        models=(Model(model, context=context),),
    )


def test_effective_max_tokens():
    assert C.effective_max_tokens("openai/gpt-oss-120b", 16) == C._THINKING_FLOOR
    assert C.effective_max_tokens("openai/gpt-oss-120b", 16, thinking_floor=False) == 16
    assert C.effective_max_tokens("openai/gpt-oss-120b", 9000) == 9000
    assert C.effective_max_tokens("llama-3.1-8b-instant", 16) == 16


def test_buffered_streamed_and_async_send_the_same_budget(quota):
    prov = _provider("openai/gpt-oss-120b")
    post = make_post({})
    stream_post = make_stream_post({})
    pool = Pool([prov], quota=quota, env={}, post=post, stream_post=stream_post)

    pool.chat(MSG, max_tokens=16)
    "".join(part for part in pool.stream_chat(MSG, max_tokens=16) if isinstance(part, str))

    sent = []

    async def apost(url, headers, body, timeout):
        sent.append(body["max_tokens"])
        return C.HTTPResult(200, {"choices": [{"message": {"content": "ok"}}]}, "")

    asyncio.run(AsyncPool(Pool([prov], quota=quota, env={}), apost=apost).achat(MSG, max_tokens=16))

    assert post.calls[0]["body"]["max_tokens"] == C._THINKING_FLOOR
    assert stream_post.calls[0]["body"]["max_tokens"] == C._THINKING_FLOOR
    assert sent == [C._THINKING_FLOOR]


def test_context_check_counts_the_reasoning_headroom(quota):
    """A 3,000-token window cannot hold the 4,096-token budget a reasoning model
    really gets, so the route is skipped before a call, on both paths."""
    from freellmpool.errors import ContextWindowExceeded

    prov = _provider("openai/gpt-oss-120b", context=3000)
    post = make_post({})
    stream_post = make_stream_post({})
    pool = Pool([prov], quota=quota, env={}, post=post, stream_post=stream_post)
    for run in (
        lambda: pool.chat(MSG, max_tokens=16),
        lambda: list(pool.stream_chat(MSG, max_tokens=16)),
    ):
        try:
            run()
        except ContextWindowExceeded:
            pass
        else:  # pragma: no cover - the assertion below explains the failure
            raise AssertionError("expected the too-small route to be skipped")
    assert post.calls == [] and stream_post.calls == []
