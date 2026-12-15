"""Cross-site and DNS-rebinding protection for a keyless local proxy."""

from __future__ import annotations

import http.client
import json
import threading

import pytest
from helpers import make_post, make_stream_post

from freellmpool.proxy import _cross_site_reason, serve
from freellmpool.router import Pool

CHAT = json.dumps({"model": "auto", "messages": [{"role": "user", "content": "hi"}]})


def _start(providers, env, quota, api_key=None):
    pool = Pool(providers, quota=quota, env=env, post=make_post({}), stream_post=make_stream_post({}))
    httpd = serve(pool, host="127.0.0.1", port=0, api_key=api_key)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


@pytest.fixture
def keyless(providers, env, quota, monkeypatch):
    monkeypatch.delenv("FREELLMPOOL_PROXY_KEY", raising=False)
    monkeypatch.delenv("FREELLMPOOL_ALLOWED_HOSTS", raising=False)
    httpd = _start(providers, env, quota)
    yield httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()


def _request(port, method, path, headers, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
    for name, value in headers.items():
        conn.putheader(name, value)
    payload = body.encode() if body is not None else b""
    if body is not None:
        conn.putheader("Content-Length", str(len(payload)))
    conn.endheaders(payload or None)
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return resp.status, data


def test_native_clients_on_loopback_are_unaffected(keyless):
    status, _ = _request(keyless, "POST", "/v1/chat/completions",
                         {"Host": f"127.0.0.1:{keyless}", "Content-Type": "application/json"}, CHAT)
    assert status == 200
    status, _ = _request(keyless, "GET", "/v1/models", {"Host": f"localhost:{keyless}"})
    assert status == 200


BROWSER_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"


def test_dns_rebinding_host_is_blocked(keyless):
    # A rebound page fetches same-origin, so it carries no Origin on GET; the
    # browser still identifies itself through fetch metadata or its user agent.
    for marker in ({"User-Agent": BROWSER_UA}, {"Sec-Fetch-Site": "same-origin"}):
        headers = {"Host": f"rebind.attacker.example:{keyless}", **marker}
        status, data = _request(keyless, "GET", "/status", headers)
        assert status == 403, marker
        assert b"forbidden_origin" in data


def test_native_client_may_use_a_dotted_host_name(keyless):
    for host in ("freellmpool.ai.svc", "box.tail1234.ts.net", "llm.internal.example.com"):
        headers = {"Host": f"{host}:{keyless}", "User-Agent": "OpenAI/Python 2.8.0"}
        assert _request(keyless, "GET", "/v1/models", headers)[0] == 200, host


def test_cross_site_simple_post_is_blocked(keyless):
    headers = {
        "Host": f"127.0.0.1:{keyless}",
        "Origin": "https://evil.example",
        "Content-Type": "text/plain",
    }
    status, _ = _request(keyless, "POST", "/v1/chat/completions", headers, CHAT)
    assert status == 403


def test_null_origin_and_cross_site_fetch_metadata_are_blocked(keyless):
    base = {"Host": f"127.0.0.1:{keyless}", "Content-Type": "text/plain"}
    assert _request(keyless, "POST", "/v1/chat/completions", {**base, "Origin": "null"}, CHAT)[0] == 403
    assert (
        _request(keyless, "POST", "/v1/chat/completions", {**base, "Sec-Fetch-Site": "cross-site"}, CHAT)[0]
        == 403
    )


def test_local_browser_pages_are_allowed(keyless):
    for origin in ("http://localhost:3000", "http://127.0.0.1:8080", "http://192.168.1.20:3000"):
        headers = {"Host": f"127.0.0.1:{keyless}", "Origin": origin, "Content-Type": "application/json"}
        assert _request(keyless, "POST", "/v1/chat/completions", headers, CHAT)[0] == 200, origin


def test_allowed_hosts_env_opt_in(keyless, monkeypatch):
    monkeypatch.setenv("FREELLMPOOL_ALLOWED_HOSTS", "llm.example.org")
    headers = {"Host": "llm.example.org", "User-Agent": BROWSER_UA}
    assert _request(keyless, "GET", "/v1/models", headers)[0] == 200
    headers["Host"] = "other.example.org"
    assert _request(keyless, "GET", "/v1/models", headers)[0] == 403


def test_proxy_key_keeps_existing_behavior(providers, env, quota, monkeypatch):
    monkeypatch.delenv("FREELLMPOOL_ALLOWED_HOSTS", raising=False)
    httpd = _start(providers, env, quota, api_key="s3cret")
    try:
        port = httpd.server_address[1]
        headers = {"Host": "box.tail1234.ts.net", "Authorization": "Bearer s3cret"}
        assert _request(port, "GET", "/v1/models", headers)[0] == 200
        assert _request(port, "GET", "/v1/models", {"Host": "box.tail1234.ts.net"})[0] == 401
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize(
    ("headers", "blocked"),
    [
        ({"Host": "freellmpool:8080"}, False),  # docker compose service name
        ({"Host": "[::1]:8080"}, False),
        ({"Host": "203.0.113.7:8080"}, False),  # an IP literal cannot be rebound
        ({"Host": "printer.local"}, False),
        ({"Host": "evil.example.com", "Sec-Fetch-Site": "same-origin"}, True),
        ({"Host": "evil.example.com", "User-Agent": "Mozilla/5.0"}, True),
        ({"Host": "evil.example.com"}, False),  # native client, not a browser
        ({"Host": "127.0.0.1", "Origin": "http://93.184.215.14"}, True),  # public page
        ({"Host": "127.0.0.1", "Origin": "vscode-webview://abc123"}, False),
    ],
)
def test_cross_site_reason_matrix(headers, blocked, monkeypatch):
    monkeypatch.delenv("FREELLMPOOL_ALLOWED_HOSTS", raising=False)
    assert (_cross_site_reason(headers) is not None) is blocked


def test_cross_site_link_navigation_get_is_allowed_but_post_is_not():
    nav = {"Host": "127.0.0.1:8080", "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"}
    assert _cross_site_reason(nav, navigation_ok=True) is None
    # A cross-site form POST is also a navigation, but it would spend quota.
    assert _cross_site_reason(nav) == "cross-site browser request"
    fetch = {"Host": "127.0.0.1:8080", "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "no-cors"}
    assert _cross_site_reason(fetch, navigation_ok=True) == "cross-site browser request"
    # DNS rebinding still fails on Host even when the request is a navigation.
    rebound = dict(nav, Host="evil.example.com:8080")
    assert _cross_site_reason(rebound, navigation_ok=True) is not None
