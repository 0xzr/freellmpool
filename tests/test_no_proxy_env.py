"""Provider clients survive NO_PROXY entries that httpx can't parse (#158).

httpx refuses to build any client when NO_PROXY holds a bracketed IPv6
address such as "[::1]", so every provider call used to fail before it was
sent. Found by @ujjwalD16 while re-testing #155.
"""

from __future__ import annotations

import asyncio
import logging

import httpx
import pytest

from freellmpool import client
from freellmpool.aio import AsyncPool
from freellmpool.router import Pool

PROXY_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "REQUEST_METHOD",
)
LIMITS = httpx.Limits(max_keepalive_connections=2, max_connections=4)


@pytest.fixture(autouse=True)
def clean_proxy_env(monkeypatch):
    for name in PROXY_VARS:
        monkeypatch.delenv(name, raising=False)


def build(**options):
    return client._http_client(
        httpx.Client, httpx.HTTPTransport, limits=LIMITS, follow_redirects=False, **options
    )


def direct(http_client, url):
    """True when ``url`` bypasses every proxy."""
    return http_client._transport_for_url(httpx.URL(url)) is http_client._transport


def test_a_bracketed_ipv6_entry_no_longer_breaks_the_shared_client(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "localhost,[::1]")
    with pytest.raises(httpx.InvalidURL):  # what httpx does on its own
        httpx.Client()
    monkeypatch.setattr(client, "_shared", None)
    shared = client._client()
    try:
        assert shared.follow_redirects is False
        assert shared.headers["User-Agent"] == client._USER_AGENT
    finally:
        shared.close()


def test_the_async_client_survives_the_same_entry(monkeypatch, providers, env, quota):
    monkeypatch.setenv("NO_PROXY", "[::1]")
    pool = AsyncPool(Pool(providers, quota=quota, env=env))

    async def build_and_close():
        aclient = await pool._client_obj()
        assert aclient.follow_redirects is False
        await pool.aclose()

    asyncio.run(build_and_close())


def test_normalized_routing_bypasses_and_proxies_the_right_hosts(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("NO_PROXY", "[::1],[fd00::5]:8443,internal.example,10.1.2.3")
    with build() as http_client:
        assert direct(http_client, "https://[::1]:8080/v1")
        assert direct(http_client, "https://[fd00::5]:8443/v1")
        assert not direct(http_client, "https://[fd00::5]:9000/v1")
        assert direct(http_client, "https://api.internal.example/v1")
        assert direct(http_client, "https://10.1.2.3/v1")
        assert not direct(http_client, "https://api.groq.com/openai/v1")


def proxy_of(mount):
    """The proxy a mount sends traffic through, or None for a direct route."""
    if mount is None:
        return None
    url = mount._pool._proxy_url
    return (url.scheme, url.host, url.port)


def test_the_fallback_matches_httpx_for_every_entry_httpx_accepts(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "proxy-http.invalid:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy-https.invalid:3129")
    monkeypatch.setenv("ALL_PROXY", "http://proxy-all.invalid:3130")
    monkeypatch.setenv(
        "NO_PROXY",
        "localhost,.internal.example,*.corp,10.0.0.0/8,::1,fe80::1%eth0,"
        "http://plain.example,localhost:8080",
    )
    with httpx.Client() as reference:
        expected = {pattern.pattern: proxy_of(mount) for pattern, mount in reference._mounts.items()}
    mounts = client._environment_proxy_mounts(httpx.HTTPTransport, LIMITS)
    assert {key: proxy_of(mount) for key, mount in mounts.items()} == expected
    assert expected["http://"] == (b"http", b"proxy-http.invalid", 3128)
    assert expected["https://"] == (b"http", b"proxy-https.invalid", 3129)
    assert expected["all://"] == (b"http", b"proxy-all.invalid", 3130)


def test_working_environments_keep_httpx_own_client(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "localhost,::1")
    calls = []

    def factory(**options):
        calls.append(sorted(options))
        return httpx.Client(**options)

    with client._http_client(factory, httpx.HTTPTransport, limits=LIMITS):
        pass
    assert calls == [["limits"]]


def test_an_entry_httpx_cannot_match_is_skipped_and_named(monkeypatch, caplog):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("NO_PROXY", "fd00::/8,[::1]")
    with caplog.at_level(logging.WARNING, logger="freellmpool"), build() as http_client:
        assert direct(http_client, "https://[::1]/v1")
        assert not direct(http_client, "https://[fd00::1]/v1")
    assert "fd00::/8" in caplog.text
    assert "[::1]" not in caplog.text


def test_no_proxy_star_still_turns_every_proxy_off(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("NO_PROXY", "[::1],*")
    with build() as http_client:
        assert direct(http_client, "https://api.groq.com/openai/v1")


def test_a_non_ascii_host_is_matched_exactly(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("NO_PROXY", "bücher.example")
    with pytest.raises(httpx.InvalidURL):  # what httpx does on its own
        httpx.Client()
    with build() as http_client:
        assert direct(http_client, "https://bücher.example/v1")
        assert direct(http_client, "https://xn--bcher-kva.example/v1")
        assert not direct(http_client, "https://example.org/v1")


@pytest.mark.parametrize(
    ("entry", "key"),
    [
        ("[::1]", "all://[::1]"),
        ("[::1]:8080", "all://[::1]:8080"),
        ("[fe80::1%eth0]", "all://[fe80::1%eth0]"),
        ("::1", "all://[::1]"),
        ("127.0.0.1", "all://127.0.0.1"),
        ("LocalHost", "all://LocalHost"),
        ("example.com", "all://*example.com"),
        (".bücher.example", "all://bücher.example"),
        ("fd00::/8", None),
    ],
)
def test_no_proxy_entry_patterns(entry, key):
    assert client._no_proxy_key(entry) == key
