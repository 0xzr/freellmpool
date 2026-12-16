"""Public provider filters must select the same IDs on every dispatch path."""
from __future__ import annotations

import asyncio
from urllib.parse import urlsplit

import pytest
from helpers import make_stream_post, openai_body

from freellmpool import AsyncPool, Pool, benchmark
from freellmpool.client import HTTPResult
from freellmpool.errors import NoProvidersConfigured
from freellmpool.models import Model, Provider
from freellmpool.panel import run_panel


@pytest.mark.parametrize("surface", ["rank", "sync", "async", "stream", "embed", "audio", "panel", "bench"])
@pytest.mark.parametrize(
    "selection,expected",
    [([], []), ((), []), ("alpha", ["alpha"]), ([" alpha "], ["alpha"])],
)
def test_provider_filter_consistency(surface, selection, expected, monkeypatch, quota):
    # Both a short ID and a longer ID exist. "alpha" means a single provider,
    # never a sequence of five one-character IDs.
    catalog = [
        Provider(
            id=name, label=name, adapter="openai", base_url=f"https://{name}.test/v1",
            models=(Model("small"),), auth="none",
        )
        for name in ("a", "alpha")
    ]
    seen = []
    messages = [{"role": "user", "content": "Hi"}]

    def observe(url):
        seen.append(urlsplit(url).hostname.split(".", 1)[0])

    def post(url, headers, body, timeout):
        observe(url)
        payload = (
            {"data": [{"index": 0, "embedding": [0.25]}]}
            if url.endswith("/embeddings") else openai_body("hello")
        )
        return HTTPResult(200, payload, "")

    async def apost(*args):
        return post(*args)

    def stream_post(url, *args):
        observe(url)
        return make_stream_post({})(url, *args)

    def multipart(url, headers, files, data, timeout):
        observe(url)
        return HTTPResult(200, {"text": "hello"}, "")

    pool = Pool(
        catalog, env={}, quota=quota, embedders=catalog, transcribers=catalog,
        post=post, stream_post=stream_post, transcribe_post=multipart,
    )
    monkeypatch.setattr(benchmark, "discover_openai_models", lambda *args, **kwargs: ["small"])
    if surface == "rank":
        targets = pool.rank_targets(messages, providers=selection)
        assert [target.provider.id for target in targets] == expected
        assert not seen
        return

    try:
        if surface == "sync":
            pool.ask("Hi", providers=selection)
        elif surface == "async":
            asyncio.run(AsyncPool(pool, apost=apost).achat(messages, providers=selection))
        elif surface == "stream":
            list(pool.stream_chat(messages, providers=selection))
        elif surface == "embed":
            pool.embed("hello", providers=selection)
        elif surface == "audio":
            pool.transcribe(b"sample", "note.wav", providers=selection)
        elif surface == "panel":
            run_panel(pool, prompt="Hi", providers=selection)
        else:
            benchmark.benchmark(pool, providers=selection)
    except NoProvidersConfigured:
        assert not expected
    assert seen == expected


def test_empty_provider_selection_stays_empty_through_alias_and_cache(providers, quota, env, tmp_path):
    from helpers import make_post

    from freellmpool.cache import Cache
    from freellmpool.config import resolve_model_selection

    assert resolve_model_selection("alpha/alpha-small", [], {"alpha"}) == ([], "alpha/alpha-small")
    cache = Cache(ttl=60, path=tmp_path / "cache.sqlite")
    post = make_post({})
    pool = Pool(providers[:1], quota=quota, env=env, post=post, cache=cache)
    assert pool.ask("hello").provider_id == "alpha"
    for selection in ([], iter(())):
        with pytest.raises(NoProvidersConfigured):
            pool.ask("hello", providers=selection)
    assert len(post.calls) == 1
