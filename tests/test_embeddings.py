"""Pooled embeddings: catalog, client.embed, Pool.embed, proxy route."""

from __future__ import annotations

import pytest

from freellmpool import client as C
from freellmpool.config import configured_embedders, load_embedders
from freellmpool.errors import AllProvidersExhausted, NoProvidersConfigured
from freellmpool.models import Model, Provider
from freellmpool.router import Pool


def _embedder(eid: str, key_env: str) -> Provider:
    return Provider(
        id=eid,
        label=eid,
        adapter="openai",
        base_url=f"https://{eid}.test/v1",
        key_env=key_env,
        models=(Model("emb-1"),),
    )


def _embed_body(dim: int = 3):
    return {"data": [{"embedding": [0.1] * dim}], "usage": {"prompt_tokens": 4}}


def test_embedder_catalog_loads():
    cat = load_embedders()
    ids = {e.id for e in cat}
    assert {"cohere", "cloudflare"} <= ids
    assert "github" not in ids
    for e in cat:
        assert e.base_url.startswith("https://")
        assert e.models


def test_configured_embedders_filter():
    cat = load_embedders()
    got = {e.id for e in configured_embedders(cat, {"COHERE_API_KEY": "x"})}
    # exactly cohere (keyed, key present) + ovh (keyless → always configured); no other keyed
    # embedder (cloudflare/mistral/nvidia) should leak in on just COHERE_API_KEY.
    assert got == {"cohere", "ovh"}
    # keyless-only: with no keys at all, only keyless embedders are configured.
    assert {e.id for e in configured_embedders(cat, {})} == {"ovh"}


def test_client_embed_shape():
    def post(url, headers, body, timeout):
        assert url.endswith("/embeddings")
        assert body["input"] == ["a", "b"]
        return C.HTTPResult(200, {"data": [{"embedding": [1, 2]}, {"embedding": [3, 4]}]}, "")

    e = _embedder("x", "X_KEY")
    reply = C.embed(e, "emb-1", ["a", "b"], api_key="k", env={}, post=post)
    assert reply.vectors == [[1, 2], [3, 4]]
    assert reply.provider_id == "x"


def test_client_embed_supplies_nvidia_input_type():
    def post(url, headers, body, timeout):
        assert body["input_type"] == "query"
        return C.HTTPResult(200, _embed_body(), "")

    e = _embedder("nvidia", "NVIDIA_API_KEY")
    C.embed(e, "nvidia/llama-nemotron-embed-1b-v2", ["a"], api_key="k", env={}, post=post)


def test_pool_embed_failover():
    def post(url, headers, body, timeout):
        if "alpha.test" in url:
            return C.HTTPResult(429, {"error": {"message": "rl"}}, "")
        return C.HTTPResult(200, _embed_body(), "")

    embedders = [_embedder("alpha", "A_KEY"), _embedder("beta", "B_KEY")]
    pool = Pool([], env={"A_KEY": "a", "B_KEY": "b"}, post=post, embedders=embedders)
    reply = pool.embed("hello")
    assert reply.provider_id == "beta"  # alpha 429 → failover
    assert len(reply.vectors) == 1


def test_pool_embed_skips_disabled_models():
    seen = []

    def post(url, headers, body, timeout):
        seen.append(body["model"])
        return C.HTTPResult(200, _embed_body(), "")

    emb = _embedder("alpha", "A_KEY")
    emb = Provider(**{**emb.__dict__, "models": (Model("retired", enabled=False), Model("working"))})
    reply = Pool([], env={"A_KEY": "a"}, post=post, embedders=[emb]).embed("hello")
    assert reply.model == "working"
    assert seen == ["working"]


def test_pool_embed_no_embedders_raises():
    pool = Pool([], env={}, embedders=[])
    with pytest.raises(NoProvidersConfigured):
        pool.embed("hi")


def test_pool_embed_all_models_disabled_raises_no_providers():
    emb = _embedder("alpha", "A_KEY")
    emb = Provider(**{**emb.__dict__, "models": (Model("retired", enabled=False),)})
    pool = Pool([], env={"A_KEY": "a"}, embedders=[emb])
    with pytest.raises(NoProvidersConfigured):
        pool.embed("hi")


def test_pool_embed_all_fail_raises():
    def post(url, headers, body, timeout):
        return C.HTTPResult(500, {}, "")

    pool = Pool([], env={"A_KEY": "a"}, post=post, embedders=[_embedder("alpha", "A_KEY")])
    with pytest.raises(AllProvidersExhausted) as exc_info:
        pool.embed("hi")
    assert exc_info.value.client_status is None


@pytest.mark.parametrize(
    ("status", "message", "expected_client_status"),
    [
        (400, "bad embedding input", 400),
        (402, "You have depleted your monthly included credits", None),
    ],
)
def test_pool_embed_classifies_nonretryable_error(status, message, expected_client_status):
    def post(url, headers, body, timeout):
        return C.HTTPResult(status, {"error": {"message": message}}, "")

    pool = Pool([], env={"A_KEY": "a"}, post=post, embedders=[_embedder("alpha", "A_KEY")])
    with pytest.raises(AllProvidersExhausted) as exc_info:
        pool.embed("hi")

    assert exc_info.value.client_status == expected_client_status
    if expected_client_status is not None:
        assert message in (exc_info.value.client_message or "")


def test_client_embed_reorders_rows_by_index_and_checks_the_count():
    from freellmpool.errors import ProviderHTTPError

    def post_with(data):
        def post(url, headers, body, timeout):
            return C.HTTPResult(200, {"data": data}, "")

        return post

    e = _embedder("x", "X_KEY")
    out_of_order = [{"index": 1, "embedding": [3, 4]}, {"index": 0, "embedding": [1, 2]}]
    reply = C.embed(e, "emb-1", ["a", "b"], api_key="k", env={}, post=post_with(out_of_order))
    assert reply.vectors == [[1, 2], [3, 4]]

    for bad in (
        [{"index": 0, "embedding": [1, 2]}],  # one vector missing
        [{"index": 0, "embedding": [1]}, {"index": 0, "embedding": [2]}],  # duplicate index
    ):
        with pytest.raises(ProviderHTTPError):
            C.embed(e, "emb-1", ["a", "b"], api_key="k", env={}, post=post_with(bad))


def test_pool_embed_exact_pin_may_use_a_disabled_row():
    emb = _embedder("alpha", "A_KEY")
    emb = Provider(**{**emb.__dict__, "models": (Model("paid-only", enabled=False),)})

    def post(url, headers, body, timeout):
        return C.HTTPResult(200, _embed_body(), "")

    pool = Pool([], env={"A_KEY": "a"}, post=post, embedders=[emb])
    assert pool.embed("hi", model="paid-only", providers=["alpha"]).model == "paid-only"
    with pytest.raises(NoProvidersConfigured):
        pool.embed("hi", model="paid-only")  # not an exact provider pin


@pytest.mark.parametrize(
    "data",
    [
        [{"embedding": [None, "abc"]}, {"embedding": [1.0, 2.0]}],  # not numbers
        [{"embedding": [1.0, True]}, {"embedding": [1.0, 2.0]}],  # booleans are not numbers
        [{"embedding": [1.0, float("nan")]}, {"embedding": [1.0, 2.0]}],  # not finite
        [{"embedding": [1.0, float("-inf")]}, {"embedding": [1.0, 2.0]}],
        [{"embedding": [1.0, 10**350]}, {"embedding": [1.0, 2.0]}],  # exceeds float64
        [{"embedding": [1.0, -1e39]}, {"embedding": [1.0, 2.0]}],
        [{"embedding": [1.0, 1e39]}, {"embedding": [1.0, 2.0]}],  # does not fit float32
        [{"embedding": [1.0, 2.0]}, {"embedding": [1.0]}],  # different lengths
        [{"embedding": [1.0, 2.0]}, {"embedding": []}],  # empty
    ],
)
def test_client_embed_rejects_malformed_vectors(data):
    """A provider's 200 with unusable vectors is a failed provider (retryable),
    never an answer handed to the caller."""
    from freellmpool.errors import ProviderHTTPError

    def post(url, headers, body, timeout):
        return C.HTTPResult(200, {"data": data}, "")

    with pytest.raises(ProviderHTTPError) as exc_info:
        C.embed(_embedder("x", "X_KEY"), "emb-1", ["a", "b"], api_key="k", env={}, post=post)
    assert exc_info.value.retryable


def test_client_embed_retains_precision_and_converts_integer_coordinates():
    numbers = [0, -1, -0.0, 0.1234567890123456, -C._FLOAT32_MAX, C._FLOAT32_MAX]

    def post(*_):
        return C.HTTPResult(200, {"data": [{"embedding": numbers}]}, "")

    reply = C.embed(_embedder("x", "X_KEY"), "emb-1", ["x"], api_key="k", env={}, post=post)
    assert reply.vectors == [numbers]
    assert all(type(number) is float for number in reply.vectors[0])
    assert reply.vectors[0][2].hex() == (-0.0).hex()


def test_pool_embed_fails_over_past_malformed_vectors():
    def post(url, headers, body, timeout):
        if "bad.test" in url:
            return C.HTTPResult(200, {"data": [{"embedding": [None, "abc"]}]}, "")
        return C.HTTPResult(200, {"data": [{"embedding": [1, 2]}]}, "")

    embedders = [_embedder("bad", "A_KEY"), _embedder("good", "B_KEY")]
    reply = Pool([], env={"A_KEY": "a", "B_KEY": "b"}, post=post, embedders=embedders).embed("x")
    assert reply.provider_id == "good"
    assert reply.vectors == [[1.0, 2.0]]


def _proxy_embed(payload):
    import json
    import threading
    import urllib.error
    import urllib.request

    from freellmpool.proxy import serve

    calls = []

    def post(url, headers, body, timeout):
        calls.append(body)
        return C.HTTPResult(200, {"data": [{"index": 0, "embedding": [0.5, -0.25]}]}, "")

    pool = Pool([], env={"X_KEY": "k"}, post=post, embedders=[_embedder("x", "X_KEY")])
    httpd = serve(pool, host="127.0.0.1", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{httpd.server_address[1]}/v1/embeddings",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req) as resp:  # noqa: S310 (localhost test)
                return resp.status, json.load(resp), calls
        except urllib.error.HTTPError as exc:
            return exc.code, json.load(exc), calls
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_proxy_embeddings_base64_is_little_endian_float32():
    """The OpenAI SDK asks for base64 by default and decodes float32."""
    import base64
    import struct

    status, body, _calls = _proxy_embed({"input": "hi", "encoding_format": "base64"})
    assert status == 200
    packed = base64.b64decode(body["data"][0]["embedding"])
    assert list(struct.unpack("<2f", packed)) == [0.5, -0.25]

    status, body, _calls = _proxy_embed({"input": "hi", "encoding_format": None})
    assert status == 200 and body["data"][0]["embedding"] == [0.5, -0.25]


@pytest.mark.parametrize(
    "extra",
    [{"encoding_format": "int8"}, {"encoding_format": 1}, {"dimensions": 1}],
)
def test_proxy_embeddings_reject_unsupported_options_before_dispatch(extra):
    status, body, calls = _proxy_embed({"input": "hi", **extra})
    assert status == 400
    assert body["error"]["type"] == "invalid_request_error"
    assert calls == []
