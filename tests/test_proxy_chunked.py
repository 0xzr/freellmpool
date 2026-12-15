"""A chunked request body is refused, never read as an empty body."""

from __future__ import annotations

import http.client
import json
import threading

import pytest
from helpers import make_post, make_stream_post

from freellmpool.proxy import serve
from freellmpool.router import Pool


@pytest.mark.parametrize("route", ["/v1/messages/count_tokens", "/v1/chat/completions"])
def test_chunked_body_is_refused_with_411(providers, env, quota, route):
    pool = Pool(providers, quota=quota, env=env, post=make_post({}), stream_post=make_stream_post({}))
    httpd = serve(pool, host="127.0.0.1", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    body = json.dumps({"model": "auto", "messages": [{"role": "user", "content": "x" * 120}]}).encode()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
        conn.request(
            "POST",
            route,
            body=iter([body]),
            headers={"Content-Type": "application/json", "Transfer-Encoding": "chunked"},
            encode_chunked=True,
        )
        response = conn.getresponse()
        status, payload = response.status, json.loads(response.read())
        conn.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert status == 411
    assert "Content-Length" in json.dumps(payload)
