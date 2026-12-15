"""Structured output: Responses text.format reaches the provider, and a JSON
request never succeeds with a non-JSON answer."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import pytest
from helpers import make_post, openai_body

from freellmpool.errors import AllProvidersExhausted
from freellmpool.proxy import _responses_response_format, serve
from freellmpool.router import Pool

SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}


@pytest.mark.parametrize(
    ("req", "expected"),
    [
        ({}, None),
        ({"text": {"format": {"type": "text"}}}, None),
        ({"text": {"format": {"type": "json_object"}}}, {"type": "json_object"}),
        (
            {
                "text": {
                    "format": {"type": "json_schema", "name": "a", "schema": SCHEMA, "strict": True}
                }
            },
            {"type": "json_schema", "json_schema": {"name": "a", "schema": SCHEMA, "strict": True}},
        ),
        ({"response_format": {"type": "json_object"}}, {"type": "json_object"}),
    ],
)
def test_responses_text_format_translates_to_response_format(req, expected):
    assert _responses_response_format(req) == expected


@pytest.mark.parametrize(
    "req",
    [
        {"text": "json"},
        {"text": {"format": "json"}},
        {"text": {"format": {"type": "grammar"}}},
        {"text": {"format": {"type": "json_schema", "name": "a"}}},
        {"response_format": "json"},
    ],
)
def test_responses_text_format_rejects_unsupported_shapes(req):
    with pytest.raises(ValueError):
        _responses_response_format(req)


def _serve(pool):
    httpd = serve(pool, host="127.0.0.1", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def _post(base, payload):
    req = urllib.request.Request(
        base + "/v1/responses",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req) as response:  # noqa: S310 - local test server
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_responses_json_schema_reaches_the_provider(providers, env, quota):
    post = make_post({"alpha.test": (200, openai_body('{"ok": true}'))})
    pool = Pool(providers[:1], quota=quota, env=env, post=post)
    httpd, base = _serve(pool)
    try:
        status, body = _post(
            base,
            {
                "model": "auto",
                "input": "answer",
                "text": {"format": {"type": "json_schema", "name": "a", "schema": SCHEMA}},
            },
        )
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert status == 200
    assert body["output_text"] == '{"ok": true}'
    assert post.calls[0]["body"]["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "a", "schema": SCHEMA},
    }


def test_responses_unsupported_format_is_a_400(providers, env, quota):
    post = make_post({})
    pool = Pool(providers[:1], quota=quota, env=env, post=post)
    httpd, base = _serve(pool)
    try:
        status, body = _post(
            base, {"model": "auto", "input": "hi", "text": {"format": {"type": "grammar"}}}
        )
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert status == 400
    assert "text.format" in body["error"]["message"]
    assert post.calls == []


def test_non_json_answer_fails_over_to_a_json_answer(providers, env, quota):
    post = make_post(
        {
            "alpha.test": (200, openai_body("Sure! Here is the JSON you asked for.")),
            "beta.test": (200, openai_body('{"ok": true}')),
        }
    )
    pool = Pool(providers[:2], quota=quota, env=env, post=post)
    reply = pool.chat(
        [{"role": "user", "content": "json"}], response_format={"type": "json_object"}
    )
    assert reply.provider_id == "beta"
    assert reply.text == '{"ok": true}'


def test_fenced_json_answer_is_unwrapped(providers, env, quota):
    post = make_post({"alpha.test": (200, openai_body('```json\n{"ok": true}\n```'))})
    pool = Pool(providers[:1], quota=quota, env=env, post=post)
    reply = pool.chat(
        [{"role": "user", "content": "json"}], response_format={"type": "json_object"}
    )
    assert reply.text == '{"ok": true}'


def test_json_object_mode_needs_an_object(providers, env, quota):
    post = make_post({"alpha.test": (200, openai_body("[1, 2]"))})
    pool = Pool(providers[:1], quota=quota, env=env, post=post)
    with pytest.raises(AllProvidersExhausted, match="not the requested JSON"):
        pool.chat([{"role": "user", "content": "json"}], response_format={"type": "json_object"})


def test_plain_text_mode_keeps_non_json_answers(providers, env, quota):
    post = make_post({"alpha.test": (200, openai_body("plain words"))})
    pool = Pool(providers[:1], quota=quota, env=env, post=post)
    reply = pool.chat([{"role": "user", "content": "hi"}], response_format={"type": "text"})
    assert reply.text == "plain words"


def test_async_non_json_answer_fails_over(providers, env, quota):
    import asyncio

    from freellmpool.aio import AsyncPool
    from freellmpool.client import HTTPResult

    async def apost(url, headers, body, timeout):
        text = "not json" if "alpha.test" in url else '{"ok": true}'
        return HTTPResult(status=200, body=openai_body(text), text="")

    pool = AsyncPool(Pool(providers[:2], quota=quota, env=env, post=make_post({})), apost=apost)
    reply = asyncio.run(
        pool.achat([{"role": "user", "content": "json"}], response_format={"type": "json_object"})
    )
    assert reply.provider_id == "beta"
