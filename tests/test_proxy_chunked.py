"""A chunked request body is refused, never read as an empty body."""

from __future__ import annotations

import http.client
import json
import threading
import time

import pytest
from helpers import make_post, make_stream_post

from freellmpool.proxy import serve
from freellmpool.router import Pool


def _post_chunked(providers, env, quota, route, chunks):
    """POST a chunked body and return the proxy's status and JSON reply."""
    pool = Pool(providers, quota=quota, env=env, post=make_post({}), stream_post=make_stream_post({}))
    httpd = serve(pool, host="127.0.0.1", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
        try:
            conn.request(
                "POST",
                route,
                body=chunks,
                headers={"Content-Type": "application/json", "Transfer-Encoding": "chunked"},
                encode_chunked=True,
            )
        except (BrokenPipeError, ConnectionResetError):
            # The proxy answers 411 without reading the body and closes. When
            # that beats the upload, sending fails but the reply is still there.
            pass
        response = conn.getresponse()
        status, payload = response.status, json.loads(response.read())
        conn.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
    return status, payload


@pytest.mark.parametrize("route", ["/v1/messages/count_tokens", "/v1/chat/completions"])
def test_chunked_body_is_refused_with_411(providers, env, quota, route):
    body = json.dumps({"model": "auto", "messages": [{"role": "user", "content": "x" * 120}]}).encode()
    status, payload = _post_chunked(providers, env, quota, route, iter([body]))
    assert status == 411
    assert "Content-Length" in json.dumps(payload)


def test_the_411_is_readable_when_the_proxy_closes_mid_upload(providers, env, quota):
    body = json.dumps({"model": "auto", "messages": [{"role": "user", "content": "x"}]}).encode()

    def slow_chunks():
        yield body[:20]
        time.sleep(0.2)  # the proxy answers and closes during this pause
        yield from [body] * 50

    status, payload = _post_chunked(providers, env, quota, "/v1/chat/completions", slow_chunks())
    assert status == 411
    assert "Content-Length" in json.dumps(payload)
