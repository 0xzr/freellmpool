"""A retry deferred after a 503 is dropped once the same account reports that
it is out of credit later in the request (sync and async)."""

from __future__ import annotations

import asyncio
from collections import deque

from helpers import make_post

from freellmpool.aio import AsyncPool
from freellmpool.client import HTTPResult
from freellmpool.errors import AllProvidersExhausted
from freellmpool.router import Pool, _ChatAttempt

RESULTS = {
    "alpha-small": (503, {"error": {"message": "overloaded"}}),
    "alpha-big": (402, {"error": {"message": "Insufficient credits on this account"}}),
    "beta-1": (500, {"error": {"message": "boom"}}),
}


def _rule(url, headers, body):
    return RESULTS[body["model"]]


def _ordered(pool):
    # Pin the attempt plan to the scenario: alpha-small (may defer), alpha-big, beta-1.
    order = ["alpha/alpha-small", "alpha/alpha-big", "beta/beta-1"]

    def queues(targets, verified, *, exact_pin):
        ranked = sorted(targets, key=lambda t: order.index(t.name))
        return deque(_ChatAttempt(t, allow_defer=True) for t in ranked), deque()

    pool._attempt_queues = queues
    return pool


def test_sync_deferred_retry_skips_an_exhausted_account(providers, env, quota):
    post = make_post({"alpha.test": _rule, "beta.test": _rule})
    pool = _ordered(Pool(providers[:2], quota=quota, env=env, post=post))
    try:
        pool.chat([{"role": "user", "content": "hi"}], timeout=5)
    except AllProvidersExhausted:
        pass
    models = [call["body"]["model"] for call in post.calls]
    assert models.count("alpha-small") == 1, models


def test_async_deferred_retry_skips_an_exhausted_account(providers, env, quota):
    seen = []

    async def apost(url, headers, body, timeout):
        seen.append(body["model"])
        status, payload = RESULTS[body["model"]]
        return HTTPResult(status=status, body=payload, text=str(payload))

    sync = _ordered(Pool(providers[:2], quota=quota, env=env, post=make_post({})))
    pool = AsyncPool(sync, apost=apost)
    try:
        asyncio.run(pool.achat([{"role": "user", "content": "hi"}], timeout=5))
    except AllProvidersExhausted:
        pass
    assert seen.count("alpha-small") == 1, seen
