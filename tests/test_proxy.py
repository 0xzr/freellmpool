"""OpenAI-compatible proxy: routes, response shape, model parsing."""

from __future__ import annotations

import base64
import hashlib
import json
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from helpers import gemini_body, make_post, make_stream_post, openai_body

from freellmpool import __version__
from freellmpool import proxy as proxy_module
from freellmpool.client import HTTPResult
from freellmpool.errors import AllProvidersExhausted
from freellmpool.proxy import (
    _MAX_BODY,
    _MAX_CONNECTIONS,
    _BoundedThreadingHTTPServer,
    _parse_model,
    make_handler,
    serve,
)
from freellmpool.router import Pool


@pytest.fixture
def server(providers, env, quota):
    post = make_post({})
    pool = Pool(providers, quota=quota, env=env, post=post, stream_post=make_stream_post({}))
    httpd = serve(pool, host="127.0.0.1", port=0)  # port 0 = ephemeral
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    port = httpd.server_address[1]
    yield f"http://127.0.0.1:{port}"
    httpd.shutdown()
    httpd.server_close()


def _post_json(url, payload):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req) as resp:  # noqa: S310 (localhost test)
        return resp.status, json.load(resp)


def test_chat_completions_shape(server, monkeypatch):
    monkeypatch.setattr(proxy_module.time, "time", lambda: 1_700_000_000.875)
    status, body = _post_json(
        server + "/v1/chat/completions",
        {"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert status == 200
    assert body["object"] == "chat.completion"
    assert body["created"] == 1_700_000_000
    assert body["choices"][0]["message"]["content"] == "ok"
    assert "x_freellmpool" in body


@pytest.mark.parametrize(
    ("request_model", "pool_routing"),
    [("agent", "fair"), ("auto", "agent")],
)
def test_effective_agent_route_leaves_client_deadline_margin_for_buffered_and_streaming(
    providers, env, quota, request_model, pool_routing
):
    seen: list[tuple[str, float]] = []

    def post(url, headers, body, timeout):
        seen.append(("buffered", timeout))
        return HTTPResult(200, openai_body("ok"), "ok")

    canned_stream = make_stream_post({})

    def stream_post(url, headers, body, timeout):
        seen.append(("stream", timeout))
        return canned_stream(url, headers, body, timeout)

    pool = Pool(
        providers[:2],
        quota=quota,
        env=env,
        post=post,
        stream_post=stream_post,
        routing=pool_routing,
    )
    httpd, base = _serve(pool)
    try:
        payload = {
            "model": request_model,
            "messages": [{"role": "user", "content": "hi"}],
        }
        assert _post_json(base + "/v1/chat/completions", payload)[0] == 200

        req = urllib.request.Request(
            base + "/v1/chat/completions",
            data=json.dumps({**payload, "stream": True}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as resp:  # noqa: S310 (localhost test)
            assert resp.status == 200
            resp.read()
    finally:
        httpd.shutdown()
        httpd.server_close()

    by_kind = {kind: timeout for kind, timeout in seen}
    assert by_kind["buffered"] == pytest.approx(540.0, abs=0.1)
    assert by_kind["stream"] == pytest.approx(540.0, abs=0.1)


def test_agent_route_enforces_one_overall_failover_budget(providers, env, quota):
    clock = {"now": 0.0}
    seen_timeouts: list[float] = []

    def post(url, headers, body, timeout):
        seen_timeouts.append(timeout)
        clock["now"] += 300.0
        return HTTPResult(503, {"error": "down"}, "down")

    pool = Pool(
        providers[:2],
        quota=quota,
        env=env,
        post=post,
        clock=lambda: clock["now"],
    )
    httpd, base = _serve(pool)
    try:
        req = urllib.request.Request(
            base + "/v1/chat/completions",
            data=json.dumps(
                {
                    "model": "agent",
                    "messages": [{"role": "user", "content": "hi"}],
                }
            ).encode(),
            headers={"Content-Type": "application/json"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req)  # noqa: S310 (localhost test)
        assert exc_info.value.code == 502
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert seen_timeouts == [540.0, 240.0]


def test_agent_stream_fallback_shares_one_overall_budget(providers, env, quota):
    clock = {"now": 0.0}
    seen: list[tuple[str, float]] = []

    def stream_chat(*args, timeout, **kwargs):
        seen.append(("stream", timeout))
        clock["now"] += 300.0
        if False:
            yield None
        raise AllProvidersExhausted([("alpha/alpha-small", "down")])

    def post(url, headers, body, timeout):
        seen.append(("buffered", timeout))
        return HTTPResult(200, openai_body("ok"), "ok")

    pool = Pool(
        providers[:1],
        quota=quota,
        env=env,
        post=post,
        clock=lambda: clock["now"],
        routing="agent",
    )
    pool.stream_chat = stream_chat
    httpd, base = _serve(pool)
    try:
        payload = {
            "model": "auto",
            "stream": True,
            "messages": [{"role": "user", "content": "hi"}],
        }
        req = urllib.request.Request(
            base + "/v1/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as resp:  # noqa: S310 (localhost test)
            assert resp.status == 200
            resp.read()
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert seen == [("stream", 540.0), ("buffered", 240.0)]


@pytest.mark.parametrize("path", ["/v1/responses", "/v1/messages"])
def test_text_protocol_stream_fallback_shares_one_overall_budget(
    providers, env, quota, path
):
    clock = {"now": 0.0}
    seen: list[tuple[str, float]] = []

    def stream_chat(*args, timeout, **kwargs):
        seen.append(("stream", timeout))
        clock["now"] += 300.0
        if False:
            yield None
        raise AllProvidersExhausted([("alpha/alpha-small", "down")])

    def post(url, headers, body, timeout):
        seen.append(("buffered", timeout))
        return HTTPResult(200, openai_body("ok"), "ok")

    pool = Pool(
        providers[:1],
        quota=quota,
        env=env,
        post=post,
        clock=lambda: clock["now"],
        routing="agent",
    )
    pool.stream_chat = stream_chat
    httpd, base = _serve(pool)
    try:
        req = urllib.request.Request(
            base + path,
            data=json.dumps(_stream_request_body(path)).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as response:  # noqa: S310
            assert response.status == 200
            response.read()
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert seen == [("stream", 540.0), ("buffered", 240.0)]


def test_proxy_server_header_uses_package_version(server):
    with urllib.request.urlopen(server + "/v1/models") as resp:  # noqa: S310
        assert f"freellmpool/{__version__}" in resp.headers["Server"]


def test_proxy_listen_backlog_matches_connection_cap():
    assert _BoundedThreadingHTTPServer.request_queue_size == _MAX_CONNECTIONS


def test_proxy_waits_briefly_for_a_connection_slot_before_rejecting(monkeypatch):
    server = object.__new__(_BoundedThreadingHTTPServer)
    server._slots = threading.BoundedSemaphore(1)
    assert server._slots.acquire(blocking=False)
    delegated = []
    rejected = []

    monkeypatch.setattr(
        ThreadingHTTPServer,
        "process_request",
        lambda self, request, address: delegated.append((request, address)),
    )
    server.shutdown_request = lambda request: rejected.append(request)

    request = object()
    started = time.monotonic()
    releaser = threading.Timer(0.05, server._slots.release)
    releaser.start()
    server.process_request(request, ("127.0.0.1", 12345))
    elapsed = time.monotonic() - started
    releaser.join()

    assert elapsed >= 0.04
    assert delegated == [(request, ("127.0.0.1", 12345))]
    assert rejected == []
    server._slots.release()


def test_proxy_still_rejects_when_connection_cap_does_not_clear(monkeypatch):
    class Request:
        def __init__(self):
            self.sent = b""

        def sendall(self, data):
            self.sent += data

    server = object.__new__(_BoundedThreadingHTTPServer)
    server._slots = threading.BoundedSemaphore(1)
    assert server._slots.acquire(blocking=False)
    delegated = []
    rejected = []
    monkeypatch.setattr(
        ThreadingHTTPServer,
        "process_request",
        lambda self, request, address: delegated.append((request, address)),
    )
    server.shutdown_request = lambda request: rejected.append(request)

    request = Request()
    server.process_request(request, ("127.0.0.1", 12345))

    assert delegated == []
    assert rejected == [request]
    assert request.sent.startswith(b"HTTP/1.1 503 Service Unavailable")
    server._slots.release()


def test_concurrent_chat_requests_share_pool_safely(providers, env, quota):
    post = make_post({})
    pool = Pool(providers, quota=quota, env=env, post=post, stream_post=make_stream_post({}))
    httpd = serve(pool, host="127.0.0.1", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        total = 80
        with ThreadPoolExecutor(max_workers=16) as ex:
            results = list(
                ex.map(
                    lambda _: _post_json(
                        base + "/v1/chat/completions",
                        {"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
                    ),
                    range(total),
                )
            )
        assert all(status == 200 for status, _body in results)
        assert pool.stats["requests"] == total
        assert sum(quota.snapshot().values()) == total
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_server_close_flushes_all_batched_telemetry(providers, env, tmp_path):
    from freellmpool.quota import QuotaStore
    from freellmpool.route_health import RouteHealthStore
    from freellmpool.stats import StatsStore

    quota = QuotaStore(path=tmp_path / "quota.json", flush_every=100)
    stats = StatsStore(tmp_path / "stats.json", flush_every=100)
    health = RouteHealthStore(
        path=tmp_path / "health.json",
        success_flush_every=100,
        success_flush_interval=60,
    )
    pool = Pool(
        providers,
        quota=quota,
        env=env,
        post=make_post({}),
        stats_store=stats,
        route_health=health,
    )
    httpd = serve(pool, host="127.0.0.1", port=0)
    pool.ask("hi", providers=["alpha"])
    assert not (tmp_path / "quota.json").exists()
    assert not (tmp_path / "stats.json").exists()
    before_close = RouteHealthStore(path=tmp_path / "health.json").snapshot()
    assert before_close and all(row.successes == 0 for row in before_close.values())
    httpd.server_close()
    httpd.server_close()
    assert QuotaStore(path=tmp_path / "quota.json").snapshot()
    assert StatsStore(tmp_path / "stats.json").snapshot()["requests"] == 1
    assert RouteHealthStore(path=tmp_path / "health.json").snapshot()


def test_models_route(server):
    with urllib.request.urlopen(server + "/v1/models") as resp:  # noqa: S310
        body = json.load(resp)
    ids = {m["id"] for m in body["data"]}
    assert "auto" in ids
    assert any(i.startswith("alpha/") for i in ids)


def test_models_route_accepts_query_string(server):
    with urllib.request.urlopen(server + "/v1/models?limit=100") as resp:  # noqa: S310
        body = json.load(resp)
    assert body["object"] == "list"
    assert any(m["id"] == "auto" for m in body["data"])


def test_anthropic_model_discovery_shape(server):
    req = urllib.request.Request(
        server + "/v1/models?limit=100",
        headers={"anthropic-version": "2023-06-01", "User-Agent": "claude-code"},
    )
    with urllib.request.urlopen(req) as resp:  # noqa: S310
        body = json.load(resp)
    assert body["has_more"] is False
    assert body["data"][0]["type"] == "model"
    assert body["data"][0]["id"] == "auto"
    assert body["data"][0]["display_name"] == "auto"
    ids = {m["id"] for m in body["data"]}
    assert "claude-3-5-haiku-latest" in ids


@pytest.mark.parametrize(
    "headers",
    [
        {"anthropic-version": "2023-06-01"},
        {"User-Agent": "claude-code"},
    ],
)
def test_anthropic_model_discovery_triggers_are_independent(server, headers):
    req = urllib.request.Request(server + "/v1/models?limit=100", headers=headers)
    with urllib.request.urlopen(req) as resp:  # noqa: S310
        body = json.load(resp)
    assert body["has_more"] is False
    assert body["data"][0]["type"] == "model"


def test_openai_model_discovery_ignores_loose_claude_user_agent(server):
    req = urllib.request.Request(
        server + "/v1/models?limit=100",
        headers={"User-Agent": "my-claude-tool"},
    )
    with urllib.request.urlopen(req) as resp:  # noqa: S310
        body = json.load(resp)
    assert body["object"] == "list"
    assert body["data"][0]["object"] == "model"


def test_dashboard(server):
    with urllib.request.urlopen(server + "/dashboard") as resp:  # noqa: S310
        assert resp.status == 200
        assert "text/html" in resp.headers["Content-Type"]
        body = resp.read().decode()
    assert "freellmpool" in body
    assert "Dashboard" in body
    assert "Playground" in body


def test_authenticated_proxy_serves_public_secret_free_unified_shell_with_security_headers(
    providers, env, quota
):
    secret = "never-render-this-proxy-token"
    pool = Pool(providers, quota=quota, env=env, post=make_post({}))
    httpd, base = _serve(pool, api_key=secret)
    try:
        bodies = []
        for path in ("/", "/dashboard", "/playground"):
            with urllib.request.urlopen(base + path) as resp:  # noqa: S310
                assert resp.status == 200
                assert resp.headers["Cache-Control"] == "no-store"
                assert resp.headers["X-Frame-Options"] == "DENY"
                assert resp.headers["Referrer-Policy"] == "no-referrer"
                assert resp.headers["X-Content-Type-Options"] == "nosniff"
                assert resp.headers.get("Set-Cookie") is None
                csp = resp.headers["Content-Security-Policy"]
                assert "default-src 'none'" in csp
                assert "connect-src 'self'" in csp
                assert "frame-ancestors 'none'" in csp
                assert "'unsafe-inline'" not in csp
                bodies.append(resp.read().decode())

        assert bodies[0] == bodies[1] == bodies[2]
        shell = bodies[0]
        style = shell.split("<style>", 1)[1].split("</style>", 1)[0]
        script = shell.split("<script>", 1)[1].split("</script>", 1)[0]
        for source in (style, script):
            digest = base64.b64encode(hashlib.sha256(source.encode()).digest()).decode()
            assert f"'sha256-{digest}'" in csp
        assert secret not in shell
        assert "alpha-small" not in shell
        assert 'id="proxy-token"' in shell
        assert 'type="password"' in shell
        assert 'autocomplete="off"' in shell
        assert "Authorization" in shell
        assert "/v1/status" in shell
        assert "/v1/providers" in shell
        assert "/freellmpool/battle" in shell
        assert "usage / daily quota" in shell
        assert "readiness reason" in shell
        assert "Measured latency and success" in shell
        assert 'id="metrics-rows"' in shell
        for protected_field in ("used_today", "daily_limit", "ewma_ms", "success_rate"):
            assert protected_field in shell
        assert 'id="forget-token"' in shell
        assert "Forget token" in shell
        assert 'id="battle-disclosure"' in shell
        assert "3 model completions" in shell
        assert "provider failover may add attempts" in shell
        assert "let battleInFlight = false;" in shell
        assert "runButton.disabled = true;" in shell
        assert "let refreshPromise = null;" in shell
        assert "let refreshEpoch = -1;" in shell
        assert "refreshPromise && refreshEpoch === epoch" in shell
        assert "tokenInput.value = '';" in shell
        assert "innerHTML" not in shell
        assert "insertAdjacentHTML" not in shell
        assert "localStorage" not in shell
        assert "sessionStorage" not in shell
        assert "document.cookie" not in shell
        assert "URLSearchParams" not in shell
        assert "window." not in shell
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is needed for browser JS test")
def test_unified_shell_browser_state_machine_renders_details_and_prevents_duplicate_work():
    script = json.dumps(proxy_module._BROWSER_SHELL_SCRIPT)
    program = f"""
const vm = require('node:vm');
function check(condition, message) {{ if (!condition) throw new Error(message); }}
class Element {{
  constructor(id = '') {{
    this.id = id; this.hidden = false; this.value = ''; this.textContent = '';
    this.disabled = false; this.children = []; this.listeners = {{}}; this.dataset = {{}};
  }}
  addEventListener(name, callback) {{ this.listeners[name] = callback; }}
  appendChild(child) {{ this.children.push(child); return child; }}
  append(...children) {{ this.children.push(...children); }}
  replaceChildren(...children) {{ this.children = children; }}
  focus() {{}}
}}
const ids = [
  'auth-panel', 'app', 'proxy-token', 'auth-message', 'out', 'run', 'count',
  'requests', 'tokens', 'cache-hits', 'saved', 'healthy', 'models',
  'provider-rows', 'metrics-rows', 'prompt', 'battle-disclosure', 'forget-token',
  'auth-form', 'dashboard-panel', 'playground-panel'
];
const elements = Object.fromEntries(ids.map(id => [id, new Element(id)]));
elements.app.hidden = true; elements['auth-panel'].hidden = true;
elements['playground-panel'].hidden = true; elements.count.value = '3';
const panelButtons = [new Element(), new Element()];
panelButtons[0].dataset.panel = 'dashboard'; panelButtons[1].dataset.panel = 'playground';
const document = {{
  getElementById: id => elements[id] || (elements[id] = new Element(id)),
  createElement: tag => new Element(tag),
  querySelectorAll: selector => selector === '[data-panel]' ? panelButtons : []
}};
const status = {{
  pool: {{requests: 4, prompt_tokens: 8, completion_tokens: 12, cache_hits: 2, usd_saved: 1.25}},
  providers: [{{id: 'alpha', models: [{{name: 'small', ewma_ms: 125,
    success_rate: 0.75, circuit_state: 'closed'}}]}}]
}};
// Provider totals count a shared cap once: two models' own 50/day hints must
// not be summed into 100 when the account allows 50 in total.
const inventory = {{data: [{{id: 'alpha', status: 'ready', ready: true,
  ready_models: 2, enabled_models: 2, cooldown_remaining_s: 0,
  used_today: 45, daily_limit: 50, remaining: 5,
  models: [{{used_today: 30, daily_limit: 50, remaining: 5}},
    {{used_today: 15, daily_limit: 50, remaining: 5}}]}},
  {{id: 'beta', status: 'cooldown', ready: false, enabled_models: 2,
    ready_models: 0, cooldown_remaining_s: 4.3, remaining: 3}},
  {{id: 'gamma', status: 'cooldown', ready: false, enabled_models: 1,
    ready_models: 0, cooldown_remaining_s: 10, remaining: 0}}]}};
const response = payload => ({{status: 200, ok: true, json: async () => payload}});
const payloadFor = path => path.startsWith('/v1/status') ? status
  : path.startsWith('/v1/providers') ? inventory : {{}};
let mode = 'unauthorized';
let blockedRefreshes = [];
let battleResolve;
const calls = [];
async function fetchMock(path, options) {{
  calls.push({{path, authorization: options.headers.get('Authorization')}});
  if (mode === 'unauthorized') return {{status: 401, ok: false, json: async () => ({{}})}};
  if (mode === 'blocked-refresh') {{
    return new Promise(resolve => blockedRefreshes.push({{path, resolve}}));
  }}
  if (mode === 'battle' && path === '/freellmpool/battle') {{
    return new Promise(resolve => {{ battleResolve = resolve; }});
  }}
  return response(payloadFor(path));
}}
let intervalCallback;
const context = {{
  document, location: {{pathname: '/dashboard'}}, Headers, fetch: fetchMock,
  setInterval: callback => {{ intervalCallback = callback; return 1; }}, console
}};
vm.runInNewContext({script}, context);
const settle = () => new Promise(resolve => setImmediate(resolve));
(async () => {{
  await settle(); await settle();
  check(!elements['auth-panel'].hidden && elements.app.hidden, 'initial 401 must prompt');

  mode = 'ready';
  elements['proxy-token'].value = 'secret';
  await elements['auth-form'].listeners.submit({{preventDefault() {{}}}});
  check(elements['proxy-token'].value === '', 'accepted input must be cleared');
  check(elements['auth-panel'].hidden && !elements.app.hidden, 'successful auth must show app');
  const authenticated = calls.slice(-2);
  check(authenticated.every(call => call.authorization === 'Bearer secret'),
    'all dashboard requests must use bearer auth');
  check(elements['provider-rows'].children[0].children.map(cell => cell.textContent).join('|')
    === 'alpha|ready|2/2|45 / 50|2/2 enabled models ready', 'capacity row missing');
  check(elements['provider-rows'].children[1].children[4].textContent === 'cooldown; retry in 5s',
    'round the inventory countdown up to the nearest second');
  check(elements['provider-rows'].children[2].children[4].textContent === 'cooldown; daily quota exhausted',
    'do not promise service when clearing the cooldown cannot restore quota');
  // Ready models are the inventory's ready_models; routing aliases are not counted.
  check(elements.models.textContent === '2', 'ready model count must come from the inventory');
  check(!calls.some(call => call.path.startsWith('/v1/models')), 'model list was fetched');
  check(elements['metrics-rows'].children[0].children.map(cell => cell.textContent).join('|')
    === 'alpha/small|125 ms|75%|closed', 'measured-health row missing');

  mode = 'blocked-refresh';
  const beforeRefresh = calls.length;
  intervalCallback(); intervalCallback();
  check(calls.length - beforeRefresh === 2, 'overlapping refreshes were started');
  for (const pending of blockedRefreshes) pending.resolve(response(payloadFor(pending.path)));
  await settle(); await settle();

  blockedRefreshes = [];
  elements['proxy-token'].value = 'stale';
  const staleSubmit = elements['auth-form'].listeners.submit({{preventDefault() {{}}}});
  await settle();
  check(blockedRefreshes.length === 2, 'first auth epoch did not start one refresh');
  elements['proxy-token'].value = 'fresh';
  const freshSubmit = elements['auth-form'].listeners.submit({{preventDefault() {{}}}});
  await settle();
  check(blockedRefreshes.length === 4, 'new auth epoch reused the stale refresh');
  const staleRequests = blockedRefreshes.slice(0, 2);
  const freshRequests = blockedRefreshes.slice(2);
  for (const pending of staleRequests) pending.resolve({{status: 401, ok: false, json: async () => ({{}})}});
  await staleSubmit;
  check(elements['auth-message'].textContent === 'Checking token...',
    'stale auth rejection displaced the pending replacement token');
  check(calls.slice(-2).every(call => call.authorization === 'Bearer fresh'),
    'pending replacement auth epoch did not retain the fresh bearer token');
  for (const pending of freshRequests) pending.resolve(response(payloadFor(pending.path)));
  await freshSubmit;
  check(elements['auth-panel'].hidden && !elements.app.hidden,
    'stale auth result displaced the accepted replacement token');
  check(elements['auth-message'].textContent !== 'Checking token...',
    'replacement token remained stuck in checking state');
  check(calls.slice(-2).every(call => call.authorization === 'Bearer fresh'),
    'replacement auth epoch did not use the fresh bearer token');

  mode = 'battle';
  elements.prompt.value = 'compare';
  const beforeBattle = calls.length;
  const firstBattle = elements.run.listeners.click();
  const duplicateBattle = elements.run.listeners.click();
  check(calls.length - beforeBattle === 1, 'double click started duplicate battle');
  check(elements.run.disabled, 'Run must be disabled while battle is active');
  battleResolve(response({{answers: [{{label: 'alpha', text: 'ok'}}]}}));
  await Promise.all([firstBattle, duplicateBattle]);
  check(!elements.run.disabled, 'Run must re-enable after battle');

  elements.count.value = '5';
  elements.count.listeners.input();
  check(elements['battle-disclosure'].textContent.includes('5 model completions'),
    'battle disclosure did not update');
  mode = 'unauthorized';
  elements['forget-token'].listeners.click();
  await settle(); await settle();
  check(elements.app.hidden && !elements['auth-panel'].hidden, 'forget must return to auth');
  check(elements['provider-rows'].children.length === 0, 'forget must clear protected data');
  console.log('ok');
}})().catch(error => {{ console.error(error.stack); process.exitCode = 1; }});
"""
    result = subprocess.run(  # noqa: S603
        [shutil.which("node"), "-e", program],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_unified_shell_contract_keeps_data_and_battle_behind_header_auth(
    providers, env, quota
):
    pool = Pool(providers, quota=quota, env=env, post=make_post({}))
    httpd, base = _serve(pool, api_key="secret")
    wrong = {"Authorization": "Bearer wrong"}
    correct = {"Authorization": "Bearer secret"}
    try:
        for path in ("/v1/status", "/v1/providers", "/v1/models?ready=true"):
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(  # noqa: S310
                    urllib.request.Request(base + path, headers=wrong)
                )
            assert exc_info.value.code == 401
            assert "wrong" not in exc_info.value.read().decode()

            with urllib.request.urlopen(  # noqa: S310
                urllib.request.Request(base + path, headers=correct)
            ) as resp:
                assert resp.status == 200
                assert resp.headers["Cache-Control"] == "no-store"
                assert json.load(resp)

        battle = {"prompt": "compare", "n": 2}
        assert _expect_status(base + "/freellmpool/battle", battle, wrong) == 401
        assert _expect_status(base + "/freellmpool/battle", battle, correct) == 200
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_healthz(server):
    with urllib.request.urlopen(server + "/healthz") as resp:  # noqa: S310
        assert resp.status == 200
        assert json.load(resp) == {"status": "ok"}
    with urllib.request.urlopen(server + "/livez/") as resp:  # noqa: S310
        assert resp.status == 200
        assert json.load(resp) == {"status": "ok"}


def test_readyz_and_provider_inventory(server):
    with urllib.request.urlopen(server + "/readyz") as resp:  # noqa: S310
        assert resp.status == 200
        body = json.load(resp)
    assert body["schema_version"] == 1
    assert body["status"] == "ready"
    assert body["reason"] == "ready_providers_available"
    assert body["ready_providers"] == 4
    assert body["total_providers"] == 4

    with urllib.request.urlopen(server + "/v1/providers/") as resp:  # noqa: S310
        providers = json.load(resp)
    assert providers["schema_version"] == 1
    assert providers["object"] == "list"
    alpha = next(item for item in providers["data"] if item["id"] == "alpha")
    assert set(alpha) == {
        "id",
        "configured",
        "ready",
        "status",
        "enabled_models",
        "ready_models",
        "cooldown_remaining_s",
        "used_today",
        "daily_limit",
        "remaining",
        "models",
    }
    assert set(alpha["models"][0]) == {
        "id",
        "name",
        "ready",
        "status",
        "daily_limit",
        "used_today",
        "remaining",
    }
    assert "ALPHA_KEY" not in json.dumps(providers)
    assert "https://alpha.test" not in json.dumps(providers)


@pytest.mark.parametrize("value", ["wat", "", "true&ready=false"])
def test_models_ready_query_rejects_invalid_or_repeated_values(server, value):
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(server + f"/v1/models?ready={value}")  # noqa: S310
    assert exc.value.code == 400
    assert json.load(exc.value)["error"]["type"] == "invalid_request_error"


def test_models_ready_filter_preserves_content_negotiation(providers, env, quota):
    pool = Pool(providers, quota=quota, env=env, post=make_post({}))
    pool._mark_cooldown("alpha", pool._clock())
    pool._mark_cooldown("beta", pool._clock())
    pool._mark_cooldown("gee", pool._clock())
    httpd, base = _serve(pool)
    try:
        with urllib.request.urlopen(base + "/v1/models?ready=1") as resp:  # noqa: S310
            openai_body = json.load(resp)
        ids = {item["id"] for item in openai_body["data"]}
        assert "auto" in ids
        assert "free/free-1" in ids
        assert not any(item.startswith("alpha/") for item in ids)

        req = urllib.request.Request(
            base + "/v1/models/?ready=true",
            headers={"anthropic-version": "2023-06-01"},
        )
        with urllib.request.urlopen(req) as resp:  # noqa: S310
            anthropic_body = json.load(resp)
        assert anthropic_body["data"][0]["type"] == "model"
        anthropic_ids = {item["id"] for item in anthropic_body["data"]}
        assert anthropic_ids == ids
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize("auto_ready", [False, True])
def test_ready_models_list_routing_aliases_only_with_a_ready_automatic_target(
    quota, auto_ready
):
    """A ready pin-only model cannot serve "auto", so readiness-filtered discovery
    must not advertise the routing aliases on its strength alone."""
    from freellmpool.models import Model, Provider
    from freellmpool.routing_modes import PUBLIC_ROUTING_ALIASES

    providers = [
        Provider(
            id="trial",
            label="Trial",
            adapter="openai",
            base_url="https://trial.test/v1",
            auth="none",
            models=(Model("pinned", auto=False),),
        ),
        Provider(
            id="alpha",
            label="Alpha",
            adapter="openai",
            base_url="https://alpha.test/v1",
            key_env="ALPHA_KEY",
            models=(Model("alpha-small"),),
        ),
    ]
    env = {"ALPHA_KEY": "a"} if auto_ready else {}
    pool = Pool(providers, quota=quota, env=env, post=make_post({}))
    httpd, base = _serve(pool)
    try:
        with urllib.request.urlopen(base + "/v1/models?ready=true") as resp:  # noqa: S310
            ids = [item["id"] for item in json.load(resp)["data"]]
        req = urllib.request.Request(
            base + "/v1/models?ready=true", headers={"anthropic-version": "2023-06-01"}
        )
        with urllib.request.urlopen(req) as resp:  # noqa: S310
            anthropic_ids = [item["id"] for item in json.load(resp)["data"]]
    finally:
        httpd.shutdown()
        httpd.server_close()
    if auto_ready:
        assert ids == [*PUBLIC_ROUTING_ALIASES, "trial/pinned", "alpha/alpha-small"]
    else:
        assert ids == ["trial/pinned"]
    assert anthropic_ids == ids


def test_readyz_503_is_public_and_does_not_call_or_mutate(providers, quota):
    def fail_post(*_args, **_kwargs):
        raise AssertionError("readiness must not call upstream")

    pool = Pool(providers[:1], quota=quota, env={}, post=fail_post)
    before_quota = quota.snapshot()
    before_cooldown = pool.cooldown_snapshot(pool._clock())
    httpd, base = _serve(pool, api_key="secret")
    try:
        for path in ("/healthz", "/livez", "/readyz"):
            try:
                response = urllib.request.urlopen(base + path)  # noqa: S310
            except urllib.error.HTTPError as exc:
                response = exc
            with response:
                body = json.load(response)
            if path == "/readyz":
                assert response.status == 503
                assert body["status"] == "not_ready"
                assert body["reason"] == "no_ready_providers"
            else:
                assert response.status == 200

        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(base + "/v1/providers")  # noqa: S310
        assert exc.value.code == 401
        req = urllib.request.Request(
            base + "/v1/providers",
            headers={"x-api-key": "secret"},
        )
        with urllib.request.urlopen(req) as resp:  # noqa: S310
            assert json.load(resp)["data"][0]["status"] == "unconfigured"
        req = urllib.request.Request(
            base + "/v1/models?ready=true",
            headers={"Authorization": "Bearer secret"},
        )
        with urllib.request.urlopen(req) as resp:  # noqa: S310
            assert json.load(resp) == {"object": "list", "data": []}
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert quota.snapshot() == before_quota
    assert pool.cooldown_snapshot(pool._clock()) == before_cooldown


def test_status_requires_auth_while_health_stays_public(providers, env, quota):
    """Monitoring may prove reachability without exposing usage or inventory."""
    pool = Pool(providers, quota=quota, env=env, post=make_post({}))
    httpd, base = _serve(pool, api_key="secret")
    try:
        with urllib.request.urlopen(base + "/healthz") as resp:  # noqa: S310
            assert resp.status == 200
            assert json.load(resp) == {"status": "ok"}

        for path in ("/status", "/v1/status"):
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(base + path)  # noqa: S310
            assert exc.value.code == 401

            req = urllib.request.Request(
                base + path,
                headers={"Authorization": "Bearer secret"},
            )
            with urllib.request.urlopen(req) as resp:  # noqa: S310
                assert resp.status == 200
                body = json.load(resp)
                assert "providers" in body
                assert "lifetime" in body
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_tokenmax_route(server):
    status, body = _post_json(server + "/tokenmax", {"prompt": "hi", "max_models": 3})
    assert status == 200
    assert body["total"] >= 1
    assert isinstance(body["answers"], list)
    assert any(a["text"] == "ok" for a in body["answers"])  # openai-adapter fakes answer "ok"


def test_tokenmax_requires_prompt(server):
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post_json(server + "/tokenmax", {})
    assert exc.value.code == 400


def test_tokenmax_rejects_invalid_max_models(server):
    """A typo'd limit (or an explicit null) is a 400, never a silent fan-out to every
    eligible target."""
    for bad in ("two", True, 0, -1, None):
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post_json(server + "/tokenmax", {"prompt": "hi", "max_models": bad})
        assert exc.value.code == 400
        assert b"max_models must be a positive integer" in exc.value.read()


def test_status_has_tokenmax_field_idle(server):
    with urllib.request.urlopen(server + "/status") as resp:  # noqa: S310
        s = json.load(resp)
    assert s["tokenmax"]["active"] is False  # default snapshot before any run


def test_status_tokenmax_active_during_run(providers, env, quota):
    """A barrier-blocked swarm lets /status observe tokenmax.active live (the signal the
    OpenCode TUI throbs on), then settle to done==total when it finishes."""
    import time

    from helpers import openai_body

    from freellmpool.client import HTTPResult

    release = threading.Event()

    def slow_post(url, headers, json_body, timeout):
        release.wait(2.0)  # hold every fan-out call open until the test releases it
        return HTTPResult(status=200, body=openai_body("ok"), text="ok")

    pool = Pool(providers, quota=quota, env=env, post=slow_post, stream_post=make_stream_post({}))
    httpd = serve(pool, host="127.0.0.1", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        runner = threading.Thread(
            target=lambda: _post_json(base + "/tokenmax", {"prompt": "hi", "max_models": 3}),
            daemon=True,
        )
        runner.start()
        active_seen = False
        for _ in range(100):  # poll until the swarm is in flight
            with urllib.request.urlopen(base + "/status") as resp:  # noqa: S310
                tm = json.load(resp)["tokenmax"]
            if tm.get("active"):
                active_seen = True
                assert tm["total"] == 3
                break
            time.sleep(0.02)
        release.set()
        runner.join(timeout=3)
        assert active_seen, "tokenmax.active was never observable during the run"
        with urllib.request.urlopen(base + "/status") as resp:  # noqa: S310
            tm2 = json.load(resp)["tokenmax"]
        assert tm2["active"] is False
        assert tm2["done"] == tm2["total"] == 3
    finally:
        release.set()
        httpd.shutdown()
        httpd.server_close()


def test_content_parts_flattened(server):
    status, body = _post_json(
        server + "/v1/chat/completions",
        {
            "model": "auto",
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}],
                }
            ],
        },
    )
    assert status == 200


def test_streaming_sse(server):
    req = urllib.request.Request(
        server + "/v1/chat/completions",
        data=json.dumps(
            {"model": "auto", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
        ).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req) as resp:  # noqa: S310
        assert resp.headers["Content-Type"] == "text/event-stream"
        raw = resp.read().decode()
    assert raw.strip().endswith("[DONE]")
    chunks = [
        json.loads(ln[len("data: ") :])
        for ln in raw.splitlines()
        if ln.startswith("data: ") and "[DONE]" not in ln
    ]
    assert all(c["object"] == "chat.completion.chunk" for c in chunks)
    assert chunks[0]["choices"][0]["delta"].get("role") == "assistant"  # role delta first
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"  # stop chunk last
    content = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)
    assert content == "ok"


@pytest.mark.parametrize("options", [{}, {"response_format": {"type": "text"}}])
def test_streaming_counts_tokens(providers, env, quota, options):
    """Streamed responses must accrue token usage (else estimated savings / tokens / tok/s never
    move for streaming clients like OpenCode). Tokens are estimated from the streamed
    text, so /status reflects the stream after it drains."""
    stream = make_stream_post({"alpha": ["Hello there, ", "this is a ", "streamed answer."]})
    pool = Pool(providers, quota=quota, env=env, post=make_post({}), stream_post=stream)
    httpd = serve(pool, host="127.0.0.1", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        req = urllib.request.Request(
            base + "/v1/chat/completions",
            data=json.dumps(
                {
                    "model": "alpha/alpha-small",  # pin the openai-adapter provider
                    **options,
                    "stream": True,
                    "messages": [{"role": "user", "content": "hello there"}],
                }
            ).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as resp:  # noqa: S310
            resp.read()  # drain the whole stream so end-of-stream accounting runs
        assert len(stream.calls) == 1  # explicit plain text must not force buffered replay
        with urllib.request.urlopen(base + "/status") as resp:  # noqa: S310
            pool_stats = json.load(resp)["pool"]
        assert pool_stats["completion_tokens"] > 0  # streamed output is now counted
        assert pool_stats["prompt_tokens"] > 0
    finally:
        httpd.shutdown()
        httpd.server_close()


def _expect_status(url, payload, headers=None):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(req) as resp:  # noqa: S310
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code


def _raw_http(base: str, request: bytes, *, shutdown_write: bool = False) -> bytes:
    parts = urllib.parse.urlsplit(base)
    assert parts.hostname is not None
    assert parts.port is not None
    chunks = []
    with socket.create_connection((parts.hostname, parts.port), timeout=2.0) as sock:
        sock.settimeout(2.0)
        sock.sendall(request)
        if shutdown_write:
            sock.shutdown(socket.SHUT_WR)
        while True:
            try:
                chunk = sock.recv(65536)
            except TimeoutError:
                break
            if not chunk:
                break
            chunks.append(chunk)
    return b"".join(chunks)


def test_malformed_body_returns_400_not_crash(server):
    # non-object body
    assert _expect_status(server + "/v1/chat/completions", [1, 2, 3]) == 400
    # missing messages
    assert _expect_status(server + "/v1/chat/completions", {"model": "auto"}) == 400
    # bad types
    assert (
        _expect_status(
            server + "/v1/chat/completions",
            {"messages": [{"role": "user", "content": "hi"}], "max_tokens": "lots"},
        )
        == 400
    )
    # server still alive afterward
    assert (
        _post_json(
            server + "/v1/chat/completions",
            {"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
        )[0]
        == 200
    )


def test_oversized_json_body_rejected_before_reading_body(server):
    request = (
        b"POST /v1/chat/completions HTTP/1.1\r\n"
        b"Host: 127.0.0.1\r\n"
        b"Content-Type: application/json\r\n"
        + f"Content-Length: {_MAX_BODY + 1}\r\n".encode()
        + b"Connection: close\r\n\r\n"
    )
    raw = _raw_http(server, request)

    assert b" 413 " in raw.splitlines()[0]
    assert (
        _post_json(
            server + "/v1/chat/completions",
            {"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
        )[0]
        == 200
    )


def test_truncated_body_returns_400_and_server_stays_alive(server):
    body = b'{"model":"auto"'
    request = (
        b"POST /v1/chat/completions HTTP/1.1\r\n"
        b"Host: 127.0.0.1\r\n"
        b"Content-Type: application/json\r\n"
        b"Content-Length: 200\r\n"
        b"Connection: close\r\n\r\n"
        + body
    )
    raw = _raw_http(server, request, shutdown_write=True)

    assert b" 400 " in raw.splitlines()[0]
    assert _expect_status(server + "/v1/chat/completions", {"model": "auto"}) == 400


def test_slow_client_body_times_out_without_pin(providers, env, quota):
    pool = Pool(providers, quota=quota, env=env, post=make_post({}), stream_post=make_stream_post({}))
    httpd = serve(pool, host="127.0.0.1", port=0)
    httpd.RequestHandlerClass.timeout = 0.2
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        request = (
            b"POST /v1/chat/completions HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Length: 200\r\n"
            b"Connection: close\r\n\r\n"
        )
        raw = _raw_http(base, request)
        assert b" 400 " in raw.splitlines()[0]
        assert (
            _post_json(
                base + "/v1/chat/completions",
                {"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
            )[0]
            == 200
        )
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_streaming_client_disconnect_closes_upstream_iterator(providers, env, quota):
    class ClosableLines:
        def __init__(self) -> None:
            self.closed = threading.Event()

        def __iter__(self):
            try:
                for _ in range(200):
                    time.sleep(0.002)
                    yield "data: " + json.dumps(
                        {"choices": [{"delta": {"content": "x" * 2048}}]}
                    )
                yield "data: [DONE]"
            finally:
                self.closed.set()

        def close(self) -> None:
            self.closed.set()

    lines = ClosableLines()

    def stream_post(url, headers, body, timeout):
        return 200, lines

    pool = Pool(providers, quota=quota, env=env, post=make_post({}), stream_post=stream_post)
    httpd, base = _serve(pool)
    try:
        payload = json.dumps(
            {"model": "auto", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
        ).encode()
        parts = urllib.parse.urlsplit(base)
        assert parts.hostname is not None
        assert parts.port is not None
        sock = socket.create_connection((parts.hostname, parts.port), timeout=2.0)
        try:
            sock.sendall(
                b"POST /v1/chat/completions HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(payload)}\r\n".encode()
                + b"Connection: close\r\n\r\n"
                + payload
            )
            raw = b""
            deadline = time.monotonic() + 2.0
            while b"data:" not in raw and time.monotonic() < deadline:
                raw += sock.recv(4096)
            assert b"data:" in raw
        finally:
            sock.close()
        assert lines.closed.wait(5.0)
        assert _get_json(base + "/status")[0] == 200
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_shutdown_during_inflight_request_completes_without_deadlock(providers, env, quota):
    started = threading.Event()
    release = threading.Event()

    def blocking_post(url, headers, body, timeout):
        started.set()
        assert release.wait(3.0)
        return HTTPResult(200, openai_body("ok"), "ok")

    pool = Pool(providers, quota=quota, env=env, post=blocking_post, stream_post=make_stream_post({}))
    httpd, base = _serve(pool)
    result: dict[str, object] = {}

    def call_proxy() -> None:
        result["value"] = _post_json(
            base + "/v1/chat/completions",
            {"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
        )

    worker = threading.Thread(target=call_proxy)
    worker.start()
    assert started.wait(2.0)
    stopper = threading.Thread(target=httpd.shutdown)
    stopper.start()
    release.set()
    worker.join(timeout=3.0)
    stopper.join(timeout=3.0)
    httpd.server_close()

    assert not worker.is_alive()
    assert not stopper.is_alive()
    assert result["value"][0] == 200


def test_proxy_auth(providers, env, quota):
    from freellmpool.proxy import serve

    pool = Pool(providers, quota=quota, env=env, post=make_post({}))
    httpd = serve(pool, host="127.0.0.1", port=0, api_key="secret")
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    body = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}
    try:
        assert _expect_status(base + "/v1/chat/completions", body) == 401  # no token
        assert (
            _expect_status(base + "/v1/chat/completions", body, {"Authorization": "Bearer secret"})
            == 200
        )
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize(
    ("upstream_status", "message", "expected_status"),
    [
        (400, "bad embedding input", 400),
        (402, "You have depleted your monthly included credits", 502),
    ],
)
def test_embeddings_classify_upstream_error_status(
    env, quota, upstream_status, message, expected_status
):
    from freellmpool.models import Model, Provider

    embedder = Provider(
        id="embed",
        label="Embed",
        adapter="openai",
        base_url="https://embed.test/v1",
        auth="none",
        models=(Model("emb-1"),),
    )
    post = make_post({"embed.test": (upstream_status, {"error": {"message": message}})})
    pool = Pool([], quota=quota, env=env, post=post, embedders=[embedder])
    httpd, base = _serve(pool)
    try:
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            _post_json(base + "/v1/embeddings", {"model": "auto", "input": ["hello"]})
        assert exc_info.value.code == expected_status
        body = json.load(exc_info.value)
        expected_type = (
            "invalid_request_error" if expected_status == 400 else "all_providers_exhausted"
        )
        assert body["error"]["type"] == expected_type
        assert message in body["error"]["message"]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_responses_shim_nonstream(server):
    status, body = _post_json(
        server + "/v1/responses",
        {"model": "auto", "instructions": "be terse", "input": "hi"},
    )
    assert status == 200
    assert body["object"] == "response"
    assert body["status"] == "completed"
    assert body["output_text"] == "ok"
    assert body["output"][0]["content"][0]["type"] == "output_text"


def test_responses_shim_input_items(server):
    status, body = _post_json(
        server + "/v1/responses",
        {
            "model": "auto",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}],
        },
    )
    assert status == 200
    assert body["output_text"] == "ok"


def _responses_stream_events(raw):
    return [
        json.loads(line.removeprefix("data: "))
        for line in raw.splitlines()
        if line.startswith("data: ")
    ]


def _sse_event_pairs(raw: str) -> list[tuple[str, dict]]:
    pairs = []
    for block in raw.split("\n\n"):
        name = None
        data = None
        for line in block.splitlines():
            if line.startswith("event: "):
                name = line.removeprefix("event: ")
            elif line.startswith("data: "):
                data = json.loads(line.removeprefix("data: "))
        if name is not None and isinstance(data, dict):
            pairs.append((name, data))
    return pairs


def _next_sse_event(response) -> tuple[str, dict] | None:
    name = None
    data_lines = []
    while True:
        raw_line = response.readline()
        if not raw_line:
            return None
        line = raw_line.decode().rstrip("\r\n")
        if not line:
            if name is not None and data_lines:
                return name, json.loads("\n".join(data_lines))
            continue
        if line.startswith("event: "):
            name = line.removeprefix("event: ")
        elif line.startswith("data: "):
            data_lines.append(line.removeprefix("data: "))


def _stream_request_body(path: str) -> dict:
    if path == "/v1/responses":
        return {"model": "auto", "stream": True, "input": "hi"}
    return {
        "model": "claude-test",
        "stream": True,
        "max_tokens": 32,
        "messages": [{"role": "user", "content": "hi"}],
    }


def _delta_text(name: str, data: dict) -> str | None:
    if name == "response.output_text.delta":
        return data["delta"]
    if name == "content_block_delta":
        return data["delta"]["text"]
    return None


@pytest.mark.parametrize(
    ("path", "delta_event", "expected_order"),
    [
        (
            "/v1/responses",
            "response.output_text.delta",
            [
                "response.created",
                "response.in_progress",
                "response.output_item.added",
                "response.content_part.added",
                "response.output_text.delta",
                "response.output_text.delta",
                "response.output_text.done",
                "response.content_part.done",
                "response.output_item.done",
                "response.completed",
            ],
        ),
        (
            "/v1/messages",
            "content_block_delta",
            [
                "message_start",
                "content_block_start",
                "content_block_delta",
                "content_block_delta",
                "content_block_stop",
                "message_delta",
                "message_stop",
            ],
        ),
    ],
)
def test_text_protocol_stream_emits_first_delta_before_upstream_finishes(
    providers, env, quota, path, delta_event, expected_order
):
    waiting_for_second = threading.Event()
    release_second = threading.Event()

    def stream_chat(*args, **kwargs):
        def chunks():
            yield {"provider": "alpha", "model": "alpha-small", "attempts": 1}
            yield "first"
            waiting_for_second.set()
            if not release_second.wait(5.0):
                raise TimeoutError("test did not release second chunk")
            yield "second"

        return chunks()

    pool = Pool(providers[:1], quota=quota, env=env, post=make_post({}))
    pool.stream_chat = stream_chat
    httpd, base = _serve(pool)
    try:
        payload = json.dumps(_stream_request_body(path)).encode()
        req = urllib.request.Request(
            base + path,
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=2.0) as response:  # noqa: S310
            events = []
            while True:
                event = _next_sse_event(response)
                assert event is not None
                events.append(event)
                if event[0] == delta_event:
                    break
            assert _delta_text(*events[-1]) == "first"
            assert waiting_for_second.wait(1.0), "upstream should be blocked before its second chunk"
            release_second.set()
            while (event := _next_sse_event(response)) is not None:
                events.append(event)
    finally:
        release_second.set()
        httpd.shutdown()
        httpd.server_close()

    assert [name for name, _data in events] == expected_order
    assert [_delta_text(name, data) for name, data in events if name == delta_event] == [
        "first",
        "second",
    ]


@pytest.mark.parametrize("path", ["/v1/responses", "/v1/messages"])
def test_text_protocol_stream_client_disconnect_closes_upstream_generator(
    providers, env, quota, path
):
    upstream_closed = threading.Event()

    def stream_chat(*args, **kwargs):
        def chunks():
            try:
                yield {"provider": "alpha", "model": "alpha-small", "attempts": 1}
                while True:
                    yield "x" * 65_536
            finally:
                upstream_closed.set()

        return chunks()

    pool = Pool(providers[:1], quota=quota, env=env, post=make_post({}))
    pool.stream_chat = stream_chat
    httpd, base = _serve(pool)
    try:
        payload = json.dumps(_stream_request_body(path)).encode()
        parts = urllib.parse.urlsplit(base)
        assert parts.hostname is not None
        assert parts.port is not None
        sock = socket.create_connection((parts.hostname, parts.port), timeout=2.0)
        try:
            sock.sendall(
                f"POST {path} HTTP/1.1\r\n".encode()
                + b"Host: 127.0.0.1\r\n"
                + b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(payload)}\r\n".encode()
                + b"Connection: close\r\n\r\n"
                + payload
            )
            raw = b""
            deadline = time.monotonic() + 2.0
            while b"data:" not in raw and time.monotonic() < deadline:
                raw += sock.recv(4096)
            assert b"data:" in raw
        finally:
            sock.close()
        assert upstream_closed.wait(5.0)
        assert _get_json(base + "/status")[0] == 200
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize("path", ["/v1/responses", "/v1/messages"])
def test_text_protocol_stream_can_fail_over_before_downstream_commit(
    providers, env, quota, path
):
    calls = []

    def stream_post(url, headers, body, timeout):
        calls.append(url)
        if "alpha.test" in url:
            return 429, iter(['data: {"error":{"message":"rate limited"}}'])
        lines = [
            'data: {"choices":[{"delta":{"content":"from beta"}}]}',
            "data: [DONE]",
        ]
        return 200, iter(lines)

    pool = Pool(
        providers[:2],
        quota=quota,
        env=env,
        post=make_post({}),
        stream_post=stream_post,
    )
    httpd, base = _serve(pool)
    try:
        req = urllib.request.Request(
            base + path,
            data=json.dumps(_stream_request_body(path)).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as response:  # noqa: S310
            pairs = _sse_event_pairs(response.read().decode())
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert "alpha.test" in calls[0]
    assert any("beta.test" in url for url in calls)
    assert any(_delta_text(name, data) == "from beta" for name, data in pairs)
    assert pairs[-1][0] in {"response.completed", "message_stop"}


@pytest.mark.parametrize(
    ("path", "error_event", "forbidden_terminal"),
    [
        ("/v1/responses", "response.failed", "response.completed"),
        ("/v1/messages", "error", "message_stop"),
    ],
)
def test_text_protocol_stream_failure_after_commit_emits_error_without_success_terminal(
    providers, env, quota, path, error_event, forbidden_terminal
):
    calls = []

    class FailingLines:
        def __iter__(self):
            yield 'data: {"choices":[{"delta":{"content":"partial"}}]}'
            raise RuntimeError("upstream exploded")

        def close(self):
            return None

    def stream_post(url, headers, body, timeout):
        calls.append(url)
        if "alpha.test" in url:
            return 200, FailingLines()
        return 200, iter(
            [
                'data: {"choices":[{"delta":{"content":"should not happen"}}]}',
                "data: [DONE]",
            ]
        )

    pool = Pool(
        providers[:2],
        quota=quota,
        env=env,
        post=make_post({}),
        stream_post=stream_post,
    )
    httpd, base = _serve(pool)
    try:
        req = urllib.request.Request(
            base + path,
            data=json.dumps(_stream_request_body(path)).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as response:  # noqa: S310
            pairs = _sse_event_pairs(response.read().decode())
    finally:
        httpd.shutdown()
        httpd.server_close()

    names = [name for name, _data in pairs]
    assert any(_delta_text(name, data) == "partial" for name, data in pairs)
    assert names[-1] == error_event
    assert forbidden_terminal not in names
    assert len(calls) == 1
    assert "alpha.test" in calls[0]


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (
            "/v1/responses",
            {
                "model": "auto",
                "stream": True,
                "input": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "describe"},
                            {"type": "input_image", "image_url": "data:image/png;base64,eA=="},
                        ],
                    }
                ],
            },
        ),
        (
            "/v1/messages",
            {
                "model": "claude-test",
                "stream": True,
                "max_tokens": 32,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "describe"},
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": "image/png",
                                    "data": "eA==",
                                },
                            },
                        ],
                    }
                ],
            },
        ),
    ],
)
def test_rich_protocol_streams_retain_buffered_compatibility_path(
    providers, env, quota, path, body
):
    stream_calls = []

    def stream_chat(*args, **kwargs):
        stream_calls.append((args, kwargs))
        raise AssertionError("rich requests must not enter live text streaming")

    pool = Pool(providers[:1], quota=quota, env=env, post=make_post({}))
    pool.stream_chat = stream_chat
    httpd, base = _serve(pool)
    try:
        req = urllib.request.Request(
            base + path,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as response:  # noqa: S310
            pairs = _sse_event_pairs(response.read().decode())
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert stream_calls == []
    if path == "/v1/responses":
        assert [name for name, _data in pairs[:2]] == [
            "response.created",
            "response.in_progress",
        ]
    assert pairs[-1][0] in {"response.completed", "message_stop"}


def test_anthropic_tool_stream_retains_buffered_structured_events(providers, env, quota):
    tool_calls = [
        {
            "id": "toolu_1",
            "type": "function",
            "function": {"name": "lookup", "arguments": '{"q":"answer"}'},
        }
    ]
    post = make_post(
        {
            "alpha.test": (
                200,
                {"choices": [{"message": {"content": None, "tool_calls": tool_calls}}]},
            )
        }
    )
    stream_calls = []
    pool = Pool(providers[:1], quota=quota, env=env, post=post)
    pool.stream_chat = lambda *args, **kwargs: stream_calls.append((args, kwargs))
    httpd, base = _serve(pool)
    try:
        body = {
            "model": "claude-test",
            "stream": True,
            "max_tokens": 32,
            "messages": [{"role": "user", "content": "look it up"}],
            "tools": [
                {
                    "name": "lookup",
                    "description": "Look up a value",
                    "input_schema": {"type": "object"},
                }
            ],
        }
        req = urllib.request.Request(
            base + "/v1/messages",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as response:  # noqa: S310
            pairs = _sse_event_pairs(response.read().decode())
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert stream_calls == []
    tool_start = next(
        data for name, data in pairs if name == "content_block_start"
    )
    assert tool_start["content_block"]["type"] == "tool_use"
    assert pairs[-1][0] == "message_stop"


def _assert_responses_stream_accumulates(raw):
    """Replay the SDK's output accumulation invariants over a Responses stream."""

    events = _responses_stream_events(raw)
    assert [event["sequence_number"] for event in events] == list(range(len(events)))
    current = json.loads(json.dumps(events[0]["response"]))
    assert current["output"] == []
    for event in events[1:]:
        kind = event["type"]
        if kind == "response.output_item.added":
            current["output"].append(event["item"])
        elif kind == "response.function_call_arguments.delta":
            item = current["output"][event["output_index"]]
            assert item["id"] == event["item_id"]
            item["arguments"] += event["delta"]
        elif kind == "response.function_call_arguments.done":
            item = current["output"][event["output_index"]]
            assert item["id"] == event["item_id"]
            assert item["arguments"] == event["arguments"]
        elif kind == "response.content_part.added":
            current["output"][event["output_index"]]["content"].append(event["part"])
        elif kind == "response.output_text.delta":
            current["output"][event["output_index"]]["content"][event["content_index"]][
                "text"
            ] += event["delta"]
        elif kind == "response.output_text.done":
            current["output"][event["output_index"]]["content"][event["content_index"]][
                "text"
            ] = event["text"]
        elif kind == "response.content_part.done":
            current["output"][event["output_index"]]["content"][event["content_index"]] = (
                event["part"]
            )
        elif kind == "response.output_item.done":
            current["output"][event["output_index"]] = event["item"]
        elif kind == "response.completed":
            assert current["output"] == event["response"]["output"]
    return events


def test_responses_shim_streaming(server):
    req = urllib.request.Request(
        server + "/v1/responses",
        data=json.dumps({"model": "auto", "stream": True, "input": "hi"}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req) as resp:  # noqa: S310
        raw = resp.read().decode()
    assert "event: response.created" in raw
    assert "event: response.output_text.delta" in raw
    assert "event: response.completed" in raw
    _assert_responses_stream_accumulates(raw)


def test_responses_tools_are_forwarded_and_return_function_call_output(providers, env, quota):
    tool_calls = [
        {
            "id": "call_weather",
            "type": "function",
            "function": {"name": "weather", "arguments": '{"city":"Dublin"}'},
        }
    ]
    post = make_post(
        {
            "alpha.test": (
                200,
                {"choices": [{"message": {"content": None, "tool_calls": tool_calls}}]},
            )
        }
    )
    pool = Pool(providers[:1], quota=quota, env=env, post=post)
    httpd, base = _serve(pool)
    try:
        status, body = _post_json(
            base + "/v1/responses",
            {
                "model": "auto",
                "input": "What is the weather?",
                "tools": [
                    {
                        "type": "function",
                        "name": "weather",
                        "description": "Look up weather",
                        "parameters": {
                            "type": "object",
                            "properties": {"city": {"type": "string"}},
                            "required": ["city"],
                        },
                        "strict": True,
                    }
                ],
                "tool_choice": {"type": "function", "name": "weather"},
            },
        )
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert status == 200
    upstream = post.calls[0]["body"]
    assert upstream["tools"] == [
        {
            "type": "function",
            "function": {
                "name": "weather",
                "description": "Look up weather",
                "parameters": {
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["city"],
                },
                "strict": True,
            },
        }
    ]
    assert upstream["tool_choice"] == {
        "type": "function",
        "function": {"name": "weather"},
    }
    assert body["output_text"] == ""
    assert body["output"] == [
        {
            "type": "function_call",
            "id": "fc-call_weather",
            "call_id": "call_weather",
            "name": "weather",
            "arguments": '{"city":"Dublin"}',
            "status": "completed",
        }
    ]


def test_responses_stream_includes_function_call_events(providers, env, quota):
    tool_calls = [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "lookup", "arguments": '{"q":"answer"}'},
        }
    ]
    post = make_post(
        {
            "alpha.test": (
                200,
                {"choices": [{"message": {"content": None, "tool_calls": tool_calls}}]},
            )
        }
    )
    pool = Pool(providers[:1], quota=quota, env=env, post=post)
    httpd, base = _serve(pool)
    try:
        req = urllib.request.Request(
            base + "/v1/responses",
            data=json.dumps(
                {
                    "model": "auto",
                    "stream": True,
                    "input": "Use the lookup tool",
                    "tools": [
                        {
                            "type": "function",
                            "name": "lookup",
                            "parameters": {"type": "object"},
                        }
                    ],
                }
            ).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as resp:  # noqa: S310
            raw = resp.read().decode()
    finally:
        httpd.shutdown()
        httpd.server_close()

    events = _assert_responses_stream_accumulates(raw)
    arguments_done = next(
        event
        for event in events
        if event["type"] == "response.function_call_arguments.done"
    )
    assert arguments_done["name"] == "lookup"
    assert isinstance(arguments_done["sequence_number"], int)
    completed = next(event for event in events if event["type"] == "response.completed")
    assert completed["response"]["output"][0]["type"] == "function_call"
    assert completed["response"]["output"][0]["call_id"] == "call_1"


def test_responses_function_call_history_translates_to_chat_messages():
    from freellmpool.proxy import _responses_input_to_messages

    assert _responses_input_to_messages(
        {
            "input": [
                {
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "lookup",
                    "arguments": '{"q":"answer"}',
                },
                {
                    "type": "function_call_output",
                    "call_id": "call_1",
                    "output": "42",
                },
            ]
        }
    ) == [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": '{"q":"answer"}'},
                }
            ],
        },
        {"role": "tool", "content": "42", "tool_call_id": "call_1"},
    ]


def test_responses_rejects_non_function_tools_instead_of_silently_dropping(server):
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        _post_json(
            server + "/v1/responses",
            {
                "model": "auto",
                "input": "search",
                "tools": [{"type": "web_search_preview"}],
            },
        )
    assert exc_info.value.code == 400
    assert json.load(exc_info.value)["error"]["type"] == "invalid_request_error"


def test_responses_missing_input_400(server):
    assert _expect_status(server + "/v1/responses", {"model": "auto"}) == 400


def test_proxy_alias_routes(server):
    # an OpenAI model name the pool doesn't have still routes (alias → auto)
    status, body = _post_json(
        server + "/v1/chat/completions",
        {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert status == 200
    assert body["choices"][0]["message"]["content"] == "ok"


def test_proxy_observability_headers(server):
    req = urllib.request.Request(
        server + "/v1/chat/completions",
        data=json.dumps(
            {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}
        ).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req) as resp:  # noqa: S310
        assert resp.headers.get("X-Freellmpool-Provider")
        assert resp.headers.get("X-Freellmpool-Model")
        assert resp.headers.get("X-Freellmpool-Attempts")


def test_proxy_tool_calls_passthrough(providers, env, quota):
    tc = [{"id": "c", "type": "function", "function": {"name": "f", "arguments": "{}"}}]
    post = make_post(
        {
            "alpha.test": (
                200,
                {
                    "choices": [
                        {"message": {"role": "assistant", "content": None, "tool_calls": tc}}
                    ]
                },
            )
        }
    )
    pool = Pool(providers, quota=quota, env=env, post=post)
    httpd = serve(pool, host="127.0.0.1", port=0)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        _, body = _post_json(
            base + "/v1/chat/completions",
            {
                "model": "alpha",
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [{"type": "function", "function": {"name": "f"}}],
            },
        )
        assert body["choices"][0]["finish_reason"] == "tool_calls"
        assert body["choices"][0]["message"]["tool_calls"] == tc
    finally:
        httpd.shutdown()
        httpd.server_close()


def _serve(pool, api_key=None):
    httpd = serve(pool, host="127.0.0.1", port=0, api_key=api_key)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def test_auth_required_on_all_post_routes(providers, env, quota):
    pool = Pool(
        providers, quota=quota, env=env, post=make_post({}), stream_post=make_stream_post({})
    )
    httpd, base = _serve(pool, api_key="secret")
    routes = {
        "/v1/chat/completions": {"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
        "/v1/embeddings": {"model": "auto", "input": ["x"]},
        "/v1/responses": {"model": "auto", "input": "hi"},
        "/v1/messages": {
            "model": "claude",
            "max_tokens": 10,
            "messages": [{"role": "user", "content": "hi"}],
        },
        "/v1/messages/count_tokens": {"messages": [{"role": "user", "content": "hi"}]},
    }
    try:
        for path, body in routes.items():
            assert _expect_status(base + path, body) == 401, f"{path} unauth should be 401"
            got = _expect_status(base + path, body, {"Authorization": "Bearer secret"})
            assert got != 401, f"{path} with key should not be 401 (got {got})"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_anthropic_messages_route_accepts_query_string(server):
    status, body = _post_json(
        server + "/v1/messages?beta=true",
        {
            "model": "claude-3-5-sonnet",
            "max_tokens": 10,
            "messages": [{"role": "user", "content": "hi"}],
        },
    )
    assert status == 200
    assert body["type"] == "message"


def test_gemini_adapter_via_proxy(providers, env, quota):
    # 'gee' is a gemini-adapter provider; routing model="gee" must use the gemini body shape
    post = make_post({"gee.test": (200, gemini_body("hi from gemini"))})
    pool = Pool(providers, quota=quota, env=env, post=post)
    httpd, base = _serve(pool)
    try:
        status, body = _post_json(
            base + "/v1/chat/completions",
            {"model": "gee", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert status == 200
        assert body["choices"][0]["message"]["content"] == "hi from gemini"
        gee_call = next(c for c in post.calls if "gee.test" in c["url"])
        assert "contents" in gee_call["body"]  # gemini shape, not OpenAI
    finally:
        httpd.shutdown()
        httpd.server_close()


def _catalog(**models):
    from freellmpool.models import Model, Provider

    return [
        Provider(
            id=pid,
            label=pid,
            adapter="openai",
            base_url=f"https://{pid}.test/v1",
            auth="none",
            models=tuple(Model(name) for name in names),
        )
        for pid, names in models.items()
    ]


def test_parse_model():
    ids = _catalog(groq=["llama-3.1-8b"], cerebras=[])
    assert _parse_model("auto", ids) == (None, None)
    assert _parse_model("", ids) == (None, None)
    assert _parse_model("groq", ids) == (["groq"], None)
    assert _parse_model("groq/llama-3.1-8b", ids) == (["groq"], "llama-3.1-8b")
    assert _parse_model("llama-3.3-70b", ids) == (None, "llama-3.3-70b")
    # catalog model names with '/' whose prefix isn't a provider id stay whole
    assert _parse_model("openai/gpt-oss-120b", ids) == (None, "openai/gpt-oss-120b")
    assert _parse_model("qwen/qwen3-coder:free", ids) == (None, "qwen/qwen3-coder:free")


def test_parse_model_keeps_a_model_name_that_starts_with_its_provider_id():
    """NVIDIA names its own models ``nvidia/...``: the bare catalog name must
    select that model instead of being split into provider + remainder."""
    catalog = _catalog(
        nvidia=["nvidia/llama-nemotron-embed-vl-1b-v2", "meta/llama-3.3-70b-instruct"],
        openrouter=["nvidia/nemotron-nano-9b-v2:free"],
    )
    bare = "nvidia/llama-nemotron-embed-vl-1b-v2"
    assert _parse_model(bare, catalog) == (None, bare)
    assert _parse_model(f"nvidia/{bare}", catalog) == (["nvidia"], bare)
    assert _parse_model("nvidia/meta/llama-3.3-70b-instruct", catalog) == (
        ["nvidia"],
        "meta/llama-3.3-70b-instruct",
    )
    # another provider's model that happens to start with "nvidia/"
    assert _parse_model("nvidia/nemotron-nano-9b-v2:free", catalog) == (
        None,
        "nvidia/nemotron-nano-9b-v2:free",
    )
    # an unknown model under a provider prefix is still a pin (the router says why)
    assert _parse_model("nvidia/not-a-model", catalog) == (["nvidia"], "not-a-model")


def test_embeddings_accept_the_bare_nvidia_model_name(quota):
    from freellmpool.models import Model, Provider

    nvidia = Provider(
        id="nvidia",
        label="NVIDIA",
        adapter="openai",
        base_url="https://nvidia.test/v1",
        auth="none",
        models=(Model("nvidia/llama-nemotron-embed-vl-1b-v2"),),
    )
    post = make_post({"nvidia.test": (200, {"data": [{"index": 0, "embedding": [0.5, 0.25]}]})})
    pool = Pool([], quota=quota, env={}, post=post, embedders=[nvidia])
    httpd, base = _serve(pool)
    try:
        status, body = _post_json(
            base + "/v1/embeddings",
            {"model": "nvidia/llama-nemotron-embed-vl-1b-v2", "input": "hi"},
        )
        assert status == 200
        assert body["data"][0]["embedding"] == [0.5, 0.25]
        assert post.calls[0]["body"]["model"] == "nvidia/llama-nemotron-embed-vl-1b-v2"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_data_routes_stay_gated_while_secret_free_shell_is_public(providers, env, quota):
    from freellmpool.proxy import serve

    pool = Pool(providers, quota=quota, env=env, post=make_post({}))
    httpd = serve(pool, host="127.0.0.1", port=0, api_key="secret")
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        with urllib.request.urlopen(base + "/dashboard") as response:  # noqa: S310
            assert response.status == 200
            assert "secret" not in response.read().decode()

        req = urllib.request.Request(base + "/v1/models")
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req)  # noqa: S310
        assert exc_info.value.code == 401
        # healthz stays open
        with urllib.request.urlopen(base + "/healthz") as r:  # noqa: S310
            assert r.status == 200
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_streaming_request_with_tools_carries_tool_calls(providers, env, quota):
    # stream:true + tools uses the buffered SSE path; tool_calls must survive.
    tc = [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]
    post = make_post(
        {"alpha.test": (200, {"choices": [{"message": {"content": None, "tool_calls": tc}}]})}
    )
    pool = Pool(providers, quota=quota, env=env, post=post)
    httpd, base = _serve(pool)
    try:
        req = urllib.request.Request(
            base + "/v1/chat/completions",
            data=json.dumps(
                {
                    "model": "alpha",
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                    "tools": [{"type": "function", "function": {"name": "f"}}],
                }
            ).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as resp:  # noqa: S310
            raw = resp.read().decode()
        chunks = [
            json.loads(ln[len("data: ") :])
            for ln in raw.splitlines()
            if ln.startswith("data: ") and "[DONE]" not in ln
        ]
        tc_deltas = [c for c in chunks if c["choices"][0]["delta"].get("tool_calls")]
        assert tc_deltas, "no tool_calls delta emitted"
        streamed = tc_deltas[0]["choices"][0]["delta"]["tool_calls"]
        assert streamed[0]["index"] == 0  # OpenAI streaming requires per-call index
        assert streamed[0]["id"] == "c1"
        assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_messages_empty_returns_anthropic_shaped_400(server):
    code = _expect_status(server + "/v1/messages", {"model": "claude", "messages": []})
    assert code == 400


def test_messages_empty_error_envelope_is_anthropic(providers, env, quota):
    pool = Pool(providers, quota=quota, env=env, post=make_post({}))
    httpd, base = _serve(pool)
    try:
        req = urllib.request.Request(
            base + "/v1/messages",
            data=json.dumps({"model": "claude", "messages": []}).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            urllib.request.urlopen(req)  # noqa: S310
            raise AssertionError("expected 400")
        except urllib.error.HTTPError as e:
            body = json.load(e)
        assert body["type"] == "error"  # Anthropic envelope, not OpenAI
        assert body["error"]["type"] == "invalid_request_error"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_null_assistant_content_not_stringified():
    # OpenAI sends content:null on assistant tool-call turns; it must not become "None"
    from freellmpool.proxy import _normalize_messages

    out = _normalize_messages([{"role": "assistant", "content": None, "tool_calls": [{"id": "x"}]}])
    assert out[0]["content"] == ""
    assert out[0]["tool_calls"] == [{"id": "x"}]


def test_multimodal_content_is_preserved_for_vision_routing():
    from freellmpool.proxy import _normalize_messages

    content = [
        {"type": "text", "text": "What color is this?"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
    ]

    assert _normalize_messages([{"role": "user", "content": content}]) == [
        {"role": "user", "content": content}
    ]


# ---- JSON /status endpoint + per-request routing control ----


def _get_json(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req) as resp:  # noqa: S310 (localhost test)
        return resp.status, json.load(resp)


def test_status_endpoint_shape(server):
    status, body = _get_json(server + "/status")
    assert status == 200
    assert "routing" in body
    for k in ("requests", "prompt_tokens", "completion_tokens", "cache_hits", "usd_saved"):
        assert k in body["pool"]
    assert isinstance(body["providers"], list) and body["providers"]
    p = body["providers"][0]
    assert {"id", "configured", "cooldown_remaining_s", "models"} <= set(p)
    assert isinstance(body["recent"], list)


def test_status_v1_alias(server):
    assert _get_json(server + "/v1/status")[0] == 200


def test_status_records_served_target(server):
    _post_json(
        server + "/v1/chat/completions",
        {"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
    )
    _, body = _get_json(server + "/status")
    assert body["recent"], "expected a recent entry after a chat"
    assert {"provider", "model", "attempts", "ts"} <= set(body["recent"][0])
    assert body["pool"]["requests"] >= 1


def test_models_route_includes_routing_aliases(server):
    with urllib.request.urlopen(server + "/v1/models") as resp:  # noqa: S310
        ids = {m["id"] for m in json.load(resp)["data"]}
    assert {"auto", "agent", "fast", "quality", "fair", "spread"} <= ids


def test_spread_alias_routes(server):
    # bare + provider-qualified aliases all route and serve (incl. freellmpool/auto, which
    # must NOT be treated as a literal provider filter → 503)
    for name in (
        "agent",
        "freellmpool/agent",
        "spread",
        "freellmpool/spread",
        "freellmpool/auto",
        "auto",
    ):
        status, body = _post_json(
            server + "/v1/chat/completions",
            {"model": name, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert status == 200, name
        assert body["choices"][0]["message"]["content"] == "ok", name
        assert "x_freellmpool" in body


def test_model_name_is_treated_as_routing_keyword(server):
    # "fast" is a routing keyword, not a literal model id → served as auto + fast routing
    status, body = _post_json(
        server + "/v1/chat/completions",
        {"model": "fast", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert status == 200
    assert "x_freellmpool" in body


def test_header_routing_override_accepted(server):
    status, body = _post_json_with_headers(
        server + "/v1/chat/completions",
        {"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
        {"X-Freellmpool-Routing": "fast"},
    )
    assert status == 200
    assert "x_freellmpool" in body


def test_task_hint_header_and_body_extension_are_validated(server):
    payload = {
        "model": "quality",
        "messages": [{"role": "user", "content": "read this"}],
    }
    status, _body = _post_json_with_headers(
        server + "/v1/chat/completions",
        payload,
        {"X-Freellmpool-Task": "grounded-reading"},
    )
    assert status == 200

    with pytest.raises(urllib.error.HTTPError) as exc_info:
        _post_json(
            server + "/v1/chat/completions",
            {**payload, "task": "not-a-model-name"},
        )
    assert exc_info.value.code == 400
    body = json.load(exc_info.value)
    assert body["error"]["type"] == "invalid_request_error"


def test_parse_multipart_form_unit():
    from freellmpool.proxy import _parse_multipart_form

    ct = "multipart/form-data; boundary=XB"
    body = (
        b'--XB\r\nContent-Disposition: form-data; name="model"\r\n\r\nm1\r\n'
        b'--XB\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n'
        b"Content-Type: audio/wav\r\n\r\nAUDIO\x00\x01\r\n--XB--\r\n"
    )
    f = _parse_multipart_form(ct, body)
    assert f["model"] == "m1"
    assert f["file"] == ("a.wav", b"AUDIO\x00\x01")  # binary bytes preserved


def test_parse_multipart_form_binary_safe_embedded_boundary():
    # Audio bytes that contain "--XB" (NOT preceded by CRLF) must NOT be treated as a
    # delimiter — the payload must survive intact.
    from freellmpool.proxy import _parse_multipart_form

    audio = b"PRE--XB-and-more\x00\xff"
    ct = "multipart/form-data; boundary=XB"
    body = (
        b'--XB\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n\r\n'
        + audio
        + b"\r\n--XB--\r\n"
    )
    f = _parse_multipart_form(ct, body)
    assert f["file"] == ("a.wav", audio)


def test_parse_multipart_form_filename_not_mistaken_for_name():
    # A part with ONLY filename= (no name=) must NOT be parsed as a named field — the `name`
    # inside `filename=` must not match the name= parameter.
    from freellmpool.proxy import _parse_multipart_form

    ct = "multipart/form-data; boundary=XB"
    body = (
        b'--XB\r\nContent-Disposition: form-data; filename="file"\r\n\r\nDATA\r\n'
        b'--XB\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n\r\nAUDIO\r\n'
        b"--XB--\r\n"
    )
    f = _parse_multipart_form(ct, body)
    # the real file part wins; the no-name part is skipped (not stored under "file")
    assert f["file"] == ("a.wav", b"AUDIO")


def test_parse_multipart_form_missing_closing_boundary_raises():
    from freellmpool.proxy import _parse_multipart_form

    ct = "multipart/form-data; boundary=XB"
    # no trailing "--XB--"
    body = b'--XB\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n\r\nAUDIO'
    with pytest.raises(ValueError, match="closing"):
        _parse_multipart_form(ct, body)


def _multipart_audio(boundary, audio, model="whisper-large-v3-turbo", with_file=True):
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="model"\r\n\r\n{model}\r\n'.encode()
    ]
    if with_file:
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n'
            f"Content-Type: audio/wav\r\n\r\n".encode()
            + audio
            + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts)


def _transcribe_server(providers, env, quota, text="the transcript", status=200):
    from freellmpool.client import HTTPResult
    from freellmpool.models import Model, Provider

    tr = [
        Provider(
            id="groq",
            label="Groq",
            adapter="openai",
            base_url="https://api.groq.com/openai/v1",
            key_env="GROQ_API_KEY",
            models=(Model("whisper-large-v3-turbo"),),
        )
    ]

    def fake_mp(url, headers, files, data, timeout):
        assert url.endswith("/audio/transcriptions")
        assert files["file"][0] == "a.wav"
        body = {"text": text} if status == 200 else {"error": {"message": text}}
        return HTTPResult(status=status, body=body, text=text)

    pool = Pool(
        providers,
        quota=quota,
        env={**env, "GROQ_API_KEY": "x"},
        post=make_post({}),
        stream_post=make_stream_post({}),
        transcribers=tr,
        transcribe_post=fake_mp,
    )
    httpd = serve(pool, host="127.0.0.1", port=0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def test_audio_transcription_route(providers, env, quota):
    httpd, base = _transcribe_server(providers, env, quota)
    try:
        body = _multipart_audio("BOUND1", b"RIFF\x00fakeaudio")
        req = urllib.request.Request(
            base + "/v1/audio/transcriptions",
            data=body,
            headers={"Content-Type": "multipart/form-data; boundary=BOUND1"},
        )
        with urllib.request.urlopen(req) as resp:  # noqa: S310
            d = json.load(resp)
        assert d["text"] == "the transcript"
        assert d["x_freellmpool"]["provider"] == "groq"
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize(
    ("upstream_status", "message", "expected_status"),
    [
        (400, "bad audio input", 400),
        (402, "You have depleted your monthly included credits", 502),
    ],
)
def test_audio_transcription_classifies_upstream_error_status(
    providers, env, quota, upstream_status, message, expected_status
):
    httpd, base = _transcribe_server(providers, env, quota, text=message, status=upstream_status)
    try:
        body = _multipart_audio("BOUND1", b"RIFF\x00fakeaudio")
        req = urllib.request.Request(
            base + "/v1/audio/transcriptions",
            data=body,
            headers={"Content-Type": "multipart/form-data; boundary=BOUND1"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req)  # noqa: S310
        assert exc_info.value.code == expected_status
        payload = json.load(exc_info.value)
        expected_type = (
            "invalid_request_error" if expected_status == 400 else "all_providers_exhausted"
        )
        assert payload["error"]["type"] == expected_type
        assert message in payload["error"]["message"]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_audio_transcription_missing_file_400(providers, env, quota):
    httpd, base = _transcribe_server(providers, env, quota)
    try:
        body = _multipart_audio("BOUND1", b"", with_file=False)
        req = urllib.request.Request(
            base + "/v1/audio/transcriptions",
            data=body,
            headers={"Content-Type": "multipart/form-data; boundary=BOUND1"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req)  # noqa: S310
        assert exc.value.code == 400
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_audio_transcription_unsupported_format_400(providers, env, quota):
    # srt/vtt aren't accepted upstream — the proxy must reject them with 400, not 502.
    httpd, base = _transcribe_server(providers, env, quota)
    try:
        b = "BOUND1"
        body = (
            f'--{b}\r\nContent-Disposition: form-data; name="model"\r\n\r\nwhisper-large-v3-turbo\r\n'
            f'--{b}\r\nContent-Disposition: form-data; name="response_format"\r\n\r\nsrt\r\n'
            f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n'
            f"Content-Type: audio/wav\r\n\r\n".encode()
            + b"RIFF\x00fake"
            + f"\r\n--{b}--\r\n".encode()
        )
        req = urllib.request.Request(
            base + "/v1/audio/transcriptions",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={b}"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req)  # noqa: S310
        assert exc.value.code == 400
    finally:
        httpd.shutdown()
        httpd.server_close()


def _post_json_with_headers(url, payload, headers):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", **headers},
    )
    with urllib.request.urlopen(req) as resp:  # noqa: S310 (localhost test)
        return resp.status, json.load(resp)


# ---- shareable SVG badge / summary + lifetime stats ----


def test_badge_svg_route(server):
    with urllib.request.urlopen(server + "/badge.svg") as resp:  # noqa: S310
        assert resp.status == 200
        assert resp.headers.get("Content-Type", "").startswith("image/svg+xml")
        body = resp.read().decode()
    assert body.startswith("<svg")
    assert "freellmpool" in body


def test_summary_svg_route(server):
    with urllib.request.urlopen(server + "/summary.svg") as resp:  # noqa: S310
        assert resp.status == 200
        body = resp.read().decode()
    assert "<svg" in body


def test_status_has_lifetime_block(server):
    status, body = _get_json(server + "/status")
    assert status == 200
    assert "lifetime" in body
    for k in (
        "requests",
        "prompt_tokens",
        "completion_tokens",
        "cache_hits",
        "usd_saved",
        "first_seen",
    ):
        assert k in body["lifetime"]


def test_badge_requires_auth_when_keyed(providers, env, quota, monkeypatch):
    monkeypatch.delenv("FREELLMPOOL_PUBLIC_BADGE", raising=False)
    pool = Pool(
        providers, quota=quota, env=env, post=make_post({}), stream_post=make_stream_post({})
    )
    httpd, base = _serve(pool, api_key="secret")
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(base + "/badge.svg")  # noqa: S310
        assert exc.value.code == 401
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_badge_public_when_opted_in(providers, env, quota, monkeypatch):
    monkeypatch.setenv("FREELLMPOOL_PUBLIC_BADGE", "1")
    pool = Pool(
        providers, quota=quota, env=env, post=make_post({}), stream_post=make_stream_post({})
    )
    httpd, base = _serve(pool, api_key="secret")
    try:
        with urllib.request.urlopen(base + "/badge.svg") as resp:  # noqa: S310
            assert resp.status == 200  # public despite the proxy key
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_max_completion_tokens_reaches_buffered_chat_and_responses(providers, env, quota):
    post = make_post({})
    pool = Pool(providers[:1], quota=quota, env=env, post=post)
    httpd, base = _serve(pool)
    try:
        status, _ = _post_json(
            base + "/v1/chat/completions",
            {
                "model": "auto",
                "max_completion_tokens": 37,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert status == 200
        status, _ = _post_json(
            base + "/v1/responses",
            {"model": "auto", "max_completion_tokens": 38, "input": "hi"},
        )
        assert status == 200
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert [call["body"]["max_tokens"] for call in post.calls] == [37, 38]


def test_max_completion_tokens_reaches_live_stream(providers, env, quota):
    stream_post = make_stream_post({})
    pool = Pool(providers[:1], quota=quota, env=env, stream_post=stream_post)
    httpd, base = _serve(pool)
    try:
        req = urllib.request.Request(
            base + "/v1/chat/completions",
            data=json.dumps(
                {
                    "model": "auto",
                    "stream": True,
                    "max_completion_tokens": 39,
                    "messages": [{"role": "user", "content": "hi"}],
                }
            ).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as resp:  # noqa: S310
            assert resp.status == 200
            resp.read()
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert stream_post.calls[0]["body"]["max_tokens"] == 39


def test_max_completion_tokens_reaches_battle_and_tokenmax(providers, env, quota):
    post = make_post({})
    pool = Pool(providers[:2], quota=quota, env=env, post=post)
    httpd, base = _serve(pool)
    try:
        status, _ = _post_json(
            base + "/freellmpool/battle",
            {"prompt": "compare", "n": 2, "max_completion_tokens": 40},
        )
        assert status == 200
        battle_calls = list(post.calls)
        post.calls.clear()
        status, _ = _post_json(
            base + "/tokenmax",
            {"prompt": "compare", "max_models": 1, "max_completion_tokens": 41},
        )
        assert status == 200
        tokenmax_calls = list(post.calls)
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert battle_calls
    assert {call["body"]["max_tokens"] for call in battle_calls} == {40}
    assert tokenmax_calls
    assert {call["body"]["max_tokens"] for call in tokenmax_calls} == {41}


@pytest.mark.parametrize("requested", [{"bad": "model"}, ["bad"], 123, None])
def test_parse_model_rejects_non_string_input(requested):
    assert _parse_model(requested, _catalog(groq=[])) == (None, None)


def test_live_stream_records_real_failover_attempts(providers, env, quota):
    stream_post = make_stream_post(
        {"alpha.test": (500, []), "beta.test": (200, ["ok"])}
    )
    pool = Pool(providers[:2], quota=quota, env=env, stream_post=stream_post)
    httpd, base = _serve(pool)
    try:
        req = urllib.request.Request(
            base + "/v1/chat/completions",
            data=json.dumps(
                {
                    "model": "auto",
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                }
            ).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as resp:  # noqa: S310
            resp.read()
        _, status = _get_json(base + "/status")
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert status["recent"][0]["provider"] == "beta"
    assert status["recent"][0]["attempts"] == len(stream_post.calls)
    assert status["recent"][0]["attempts"] > 1


def test_handler_logs_but_does_not_double_write_after_response_start(
    providers, env, quota, caplog
):
    pool = Pool(providers[:1], quota=quota, env=env, post=make_post({}))
    handler_type = make_handler(pool)
    handler = object.__new__(handler_type)
    handler._response_started = True
    errors = []

    def boom():
        handler._response_started = True
        raise RuntimeError("after headers")

    handler._do_get = boom
    handler._error = lambda *args: errors.append(args)

    with caplog.at_level("ERROR", logger="freellmpool.proxy"):
        handler.do_GET()

    assert errors == []
    assert "unexpected GET handler failure" in caplog.text


def test_header_flush_failure_is_committed_and_closes_connection(
    providers, env, quota, monkeypatch
):
    pool = Pool(providers[:1], quota=quota, env=env, post=make_post({}))
    handler_type = make_handler(pool)
    handler = object.__new__(handler_type)
    handler._response_started = False
    handler.close_connection = False
    errors = []

    def fail_during_flush(_handler):
        raise OSError("socket failed after a partial header write")

    monkeypatch.setattr(BaseHTTPRequestHandler, "end_headers", fail_during_flush)
    handler._do_get = handler.end_headers
    handler._error = lambda *args: errors.append(args)

    handler.do_GET()

    assert handler._response_started is True
    assert handler.close_connection is True
    assert errors == []


def test_handler_still_sends_redacted_500_before_response_start(providers, env, quota):
    pool = Pool(providers[:1], quota=quota, env=env, post=make_post({}))
    handler_type = make_handler(pool)
    handler = object.__new__(handler_type)
    handler._response_started = False
    errors = []

    def boom():
        raise RuntimeError("before headers")

    handler._do_post = boom
    handler._error = lambda *args: errors.append(args)
    handler.do_POST()

    assert errors == [(500, "internal error: RuntimeError", "internal_error")]


@pytest.mark.parametrize("with_tools", [False, True])
def test_chat_sse_chunks_include_integer_created_timestamp(
    providers, env, quota, with_tools
):
    post = make_post({})
    stream_post = make_stream_post({})
    pool = Pool(
        providers[:1],
        quota=quota,
        env=env,
        post=post,
        stream_post=stream_post,
    )
    httpd, base = _serve(pool)
    try:
        payload = {
            "model": "auto",
            "stream": True,
            "messages": [{"role": "user", "content": "hi"}],
        }
        if with_tools:
            payload["tools"] = [{"type": "function", "function": {"name": "f"}}]
        req = urllib.request.Request(
            base + "/v1/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as resp:  # noqa: S310
            raw = resp.read().decode()
    finally:
        httpd.shutdown()
        httpd.server_close()

    chunks = [
        json.loads(line.removeprefix("data: "))
        for line in raw.splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]
    assert chunks
    assert all(isinstance(chunk["created"], int) for chunk in chunks)
    assert len({chunk["created"] for chunk in chunks}) == 1


def test_responses_output_round_trips_into_the_next_request():
    from freellmpool.models import Reply
    from freellmpool.proxy import _responses_input_to_messages, _to_responses_object

    previous = _to_responses_object(
        Reply(text="The answer is 42.", provider_id="p", model="m", raw={})
    )
    messages = _responses_input_to_messages(
        {
            "input": [
                {"role": "user", "content": "What is the answer?"},
                *previous["output"],
                {"type": "reasoning", "summary": [], "encrypted_content": "opaque"},
                {"role": "user", "content": [{"type": "input_text", "text": "Why?"}]},
            ]
        }
    )

    assert messages == [
        {"role": "user", "content": "What is the answer?"},
        {"role": "assistant", "content": [{"type": "text", "text": "The answer is 42."}]},
        {"role": "user", "content": [{"type": "text", "text": "Why?"}]},
    ]


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/messages", "/v1/responses"])
def test_a_catalog_model_named_like_a_frontier_model_is_not_rerouted(quota, path):
    """``gpt-oss-120b`` is a real catalog model; the generic ``gpt-`` fallback
    to automatic routing must not answer it with another model."""
    catalog = _catalog(ovh=["Meta-Llama-3_3-70B-Instruct", "gpt-oss-120b"], other=["m"])
    post = make_post({})
    pool = Pool(catalog, quota=quota, env={}, post=post)
    httpd, base = _serve(pool)
    try:
        payload = {"model": "gpt-oss-120b", "max_tokens": 64}
        if path == "/v1/responses":
            payload["input"] = "hi"
        else:
            payload["messages"] = [{"role": "user", "content": "hi"}]
        status, _body = _post_json(base + path, payload)
        assert status == 200
        assert [call["body"]["model"] for call in post.calls] == ["gpt-oss-120b"]
        assert "ovh.test" in post.calls[0]["url"]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_audio_transcription_verbose_json_keeps_the_provider_fields(providers, env, quota):
    from freellmpool.client import HTTPResult
    from freellmpool.models import Model, Provider

    verbose = {
        "task": "transcribe",
        "language": "english",
        "duration": 1.5,
        "text": "hi there",
        "segments": [{"id": 0, "start": 0.0, "end": 1.5, "text": "hi there"}],
    }

    def fake_mp(url, headers, files, data, timeout):
        assert data["response_format"] == "verbose_json"
        return HTTPResult(status=200, body=verbose, text="")

    tr = Provider(
        id="groq",
        label="Groq",
        adapter="openai",
        base_url="https://api.groq.com/openai/v1",
        key_env="GROQ_API_KEY",
        models=(Model("whisper-large-v3-turbo"),),
    )
    pool = Pool(
        providers,
        quota=quota,
        env={**env, "GROQ_API_KEY": "x"},
        transcribers=[tr],
        transcribe_post=fake_mp,
    )
    httpd, base = _serve(pool)
    try:
        body = _multipart_audio("BOUND9", b"RIFF\x00fakeaudio")
        body = body.replace(
            b"--BOUND9--",
            b'--BOUND9\r\nContent-Disposition: form-data; name="response_format"\r\n\r\n'
            b"verbose_json\r\n--BOUND9--",
        )
        req = urllib.request.Request(
            base + "/v1/audio/transcriptions",
            data=body,
            headers={"Content-Type": "multipart/form-data; boundary=BOUND9"},
        )
        with urllib.request.urlopen(req) as resp:  # noqa: S310
            d = json.load(resp)
        assert d["text"] == "hi there"
        assert d["language"] == "english" and d["duration"] == 1.5
        assert d["segments"] == verbose["segments"]
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize("route", ["chat/completions", "responses", "messages"])
def test_new_id_each_turn_but_stable_within_a_stream(server, route):
    endpoint = server + "/v1/" + route
    ids, message_ids = [], []
    for mode in ("plain", "live", "buffered"):
        for _ in range(2):
            body = {"model": "alpha/alpha-small", "max_tokens": 32, "stream": mode != "plain"}
            if route == "responses":
                body["input"] = "Hello"
                if mode == "buffered":
                    body["tools"] = [
                        {"type": "function", "name": "size", "parameters": {"type": "object"}}
                    ]
            else:
                body["messages"] = [{"role": "user", "content": "Hello"}]
                if mode == "buffered" and route == "chat/completions":
                    body["tools"] = [
                        {"type": "function", "function": {
                            "name": "size", "parameters": {"type": "object"},
                        }}
                    ]
                if mode == "buffered" and route == "messages":
                    body["tools"] = [{"name": "size", "input_schema": {"type": "object"}}]
            if mode == "plain":
                _, output = _post_json(endpoint, body)
                ids.append(output["id"])
                if route == "responses":
                    message_ids.append(output["output"][0]["id"])
                continue

            request = urllib.request.Request(
                endpoint, data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(request) as response:  # noqa: S310 (local proxy)
                raw = response.read().decode()
            if route == "chat/completions":
                stream_ids = {
                    json.loads(line[6:])["id"] for line in raw.splitlines()
                    if line.startswith("data: {")
                }
            elif route == "messages":
                stream_ids = {
                    event["message"]["id"] for name, event in _sse_event_pairs(raw)
                    if name == "message_start"
                }
            else:
                events = _responses_stream_events(raw)
                stream_ids = {e["response"]["id"] for e in events if "response" in e}
                item_id = events[-1]["response"]["output"][0]["id"]
                assert {e["item_id"] for e in events if "item_id" in e} == {item_id}
                message_ids.append(item_id)
            assert len(stream_ids) == 1
            ids.extend(stream_ids)
    assert len(set(ids)) == 6
    if route == "responses":
        assert len(set(message_ids)) == 6


@pytest.mark.parametrize("mode", ["plain", "buffered", "fallback", "unreported"])
def test_chat_usage_opt_in_appends_a_single_empty_choices_event(providers, env, quota, mode):
    sent = []
    usage = {"prompt_tokens": 27, "completion_tokens": 15}
    answer = '{"text":"sample"}' if mode == "buffered" else "sample"
    post = make_post({"alpha.test": (200, {**openai_body(answer), "usage": usage})})

    def stream_post(url, headers, body, timeout):
        sent.append(body)
        if mode == "fallback":
            return 500, iter([])
        lines = ['data: {"choices":[{"delta":{"content":"sample"}}]}']
        if mode != "unreported":
            lines.append('data: ' + json.dumps({"choices": [], "usage": usage}))
        return 200, iter([*lines, "data: [DONE]"])

    pool = Pool(providers[:1], env=env, quota=quota, post=post, stream_post=stream_post)
    httpd, base = _serve(pool)
    try:
        body = {
            "model": "alpha/alpha-small", "messages": [{"role": "user", "content": "Hi"}],
            "stream": True, "stream_options": {"include_usage": True},
        }
        if mode == "buffered":
            body["response_format"] = {"type": "json_object"}
        req = urllib.request.Request(
            base + "/v1/chat/completions", data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as response:  # noqa: S310 (local proxy)
            raw = response.read().decode()
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert raw.rstrip().endswith("data: [DONE]")
    chunks = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: {")]
    assert chunks[-1]["choices"] == []
    assert all(c["choices"] and c["usage"] is None for c in chunks[:-1])
    assert chunks[-2]["choices"][0]["finish_reason"] == "stop"
    assert len({(c["id"], c["created"], c["model"]) for c in chunks}) == 1
    if mode == "unreported":
        assert chunks[-1]["x_freellmpool"]["usage_estimated"] is True
        assert chunks[-1]["usage"]["completion_tokens"] == 1
    else:
        assert chunks[-1]["usage"] == {**usage, "total_tokens": 42}
    if mode == "buffered":
        assert not sent
    else:
        assert sent[0]["stream_options"] == {"include_usage": True}


@pytest.mark.parametrize("route", ["responses", "messages"])
def test_compatibility_streams_honor_late_usage(providers, env, quota, route):
    def stream_post(*args):
        return 200, iter([
            'data: {"choices":[{"delta":{"content":"sample"}}]}',
            'data: {"choices":[],"usage":{"prompt_tokens":27,"completion_tokens":15}}',
            'data: [DONE]',
        ])

    pool = Pool(providers[:1], env=env, quota=quota, stream_post=stream_post)
    httpd, base = _serve(pool)
    try:
        path = "/v1/" + route
        req = urllib.request.Request(
            base + path, data=json.dumps(_stream_request_body(path)).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as response:  # noqa: S310 (local proxy)
            raw = response.read().decode()
    finally:
        httpd.shutdown()
        httpd.server_close()
    if route == "responses":
        usage = _responses_stream_events(raw)[-1]["response"]["usage"]
        assert usage["total_tokens"] == 42
    else:
        usage = next(p["usage"] for k, p in _sse_event_pairs(raw) if k == "message_delta")
    assert (usage["input_tokens"], usage["output_tokens"]) == (27, 15)


def test_messages_stream_does_not_retain_delivered_deltas(providers, env, quota):
    import gc
    import weakref

    class Delta(str):
        pass

    refs = []

    def deltas():
        for _ in range(32):
            part = Delta("abcd")
            refs.append(weakref.ref(part))
            yield part
        gc.collect()
        assert sum(ref() is not None for ref in refs) <= 2

    pool = Pool(providers[:1], env=env, quota=quota)
    handler = object.__new__(make_handler(pool))
    handler._open_text_stream = lambda *args, **kwargs: (deltas(), {})
    handler._send_event_stream_headers = lambda: None
    counts = []

    def capture(name, payload):
        if name == "message_delta":
            counts.append(payload["usage"]["output_tokens"])

    handler._write_named_sse = capture
    body = _stream_request_body("/v1/messages")
    assert handler._stream_messages_text(
        body, proxy_module.request_to_chat(body), "demo", deadline=pool._clock() + 5,
    )
    assert counts == [32]


def test_proxy_preserves_typed_refusals_in_each_protocol(providers, env, quota):
    text = "That edition is unavailable."
    message = {"role": "assistant", "content": None, "refusal": text}
    post = make_post({"beta.test": (200, {
        "choices": [{"message": message, "finish_reason": "stop"}],
    })})
    requests = []

    def stream_post(*args):
        requests.append(args)
        event = {"choices": [{"delta": {"refusal": text}, "finish_reason": "stop"}]}
        return 200, iter(["data: " + json.dumps(event), "data: [DONE]"])

    def stream(route, body):
        req = urllib.request.Request(
            base + route,
            data=json.dumps({**body, "stream": True}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as response:  # noqa: S310
            return response.read().decode()

    pool = Pool(providers[1:2], env=env, quota=quota, post=post, stream_post=stream_post)
    httpd, base = _serve(pool)
    prompt = "Which editions are available?"
    chat = {"model": "auto", "max_tokens": 32, "messages": [{"role": "user", "content": prompt}]}
    responses = {"model": "auto", "input": prompt}
    try:
        _, result = _post_json(base + "/v1/chat/completions", chat)
        assert result["choices"][0]["message"] == message
        chunks = stream("/v1/chat/completions", chat).split("data: [DONE]")[0]
        events = _responses_stream_events(chunks)
        assert events[1]["choices"][0]["delta"] == {"refusal": text}

        _, result = _post_json(base + "/v1/responses", responses)
        part = {"type": "refusal", "refusal": text}
        assert result["output"][0]["content"] == [part]
        assert result["output_text"] == ""
        events = _responses_stream_events(stream("/v1/responses", responses))
        assert [e["delta"] for e in events if e["type"] == "response.refusal.delta"] == [text]
        assert [e["refusal"] for e in events if e["type"] == "response.refusal.done"] == [text]
        assert events[-1]["response"]["output"][0]["content"] == [part]

        _, result = _post_json(base + "/v1/messages", chat)
        assert result["stop_reason"] == "refusal"
        events = _responses_stream_events(stream("/v1/messages", chat))
        assert events[-2]["delta"]["stop_reason"] == "refusal"
        assert len(post.calls) == 3 and len(requests) == 3
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_tokenmax_request_budget_is_applied_before_the_model_limit(providers, env, quota):
    from dataclasses import replace

    from freellmpool.models import Model

    provider = replace(
        providers[0], models=(Model("short", context=64), Model("long", context=4096)),
    )
    post = make_post({})
    pool = Pool([provider], quota=quota, env=env, post=post)
    httpd, base = _serve(pool)
    try:
        status, _ = _post_json(
            base + "/tokenmax",
            {"prompt": "compare", "max_models": 1, "max_completion_tokens": 100},
        )
        assert status == 200
        assert [call["body"]["model"] for call in post.calls] == ["long"]
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("kind", ["json_schema", "json_object"])
def test_responses_forwards_structured_output_and_reports_the_format(
    providers, env, quota, kind, stream,
):
    fmt = {"type": kind}
    expected = {"type": kind}
    if kind == "json_schema":
        schema = {
            "name": "answer",
            "description": "A number",
            "schema": {
                "type": "object", "properties": {"number": {"type": "integer"}},
                "required": ["number"], "additionalProperties": False,
            },
            "strict": True,
        }
        fmt.update(schema)
        expected["json_schema"] = schema
    post = make_post({"alpha.test": (200, openai_body('{"number":42}'))})
    pool = Pool(providers[:1], env=env, quota=quota, post=post)
    httpd, base = _serve(pool)
    try:
        payload = {"input": "Give me a number", "text": {"format": fmt}, "stream": stream}
        request = urllib.request.Request(
            base + "/v1/responses", data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request) as response:  # noqa: S310 (local proxy)
            raw = response.read().decode()
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert len(post.calls) == 1
    assert post.calls[0]["body"]["response_format"] == expected
    if stream:
        events = _assert_responses_stream_accumulates(raw)
        assert events[0]["response"]["text"]["format"] == fmt
        result = events[-1]["response"]
    else:
        result = json.loads(raw)
    assert result["text"]["format"] == fmt
    assert json.loads(result["output_text"]) == {"number": 42}


@pytest.mark.parametrize("reason", ["length", "content_filter"])
def test_responses_buffered_stream_only_marks_the_terminal_snapshot_incomplete(
    providers, env, quota, reason,
):
    schema = {"name": "answer", "schema": {"type": "object"}, "strict": False}
    chat_shape = {"type": "json_schema", "json_schema": schema}
    upstream = openai_body("{}")
    upstream["choices"][0]["finish_reason"] = reason
    post = make_post({"alpha.test": (200, upstream)})
    httpd, base = _serve(Pool(providers[:1], env=env, quota=quota, post=post))
    try:
        request = urllib.request.Request(
            base + "/v1/responses",
            data=json.dumps({
                "input": "Return JSON", "stream": True, "response_format": chat_shape,
            }).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request) as response:  # noqa: S310 (local proxy)
            events = [
                json.loads(line[6:]) for line in response.read().decode().splitlines()
                if line.startswith("data: {")
            ]
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert len(post.calls) == 1
    assert post.calls[0]["body"]["response_format"] == chat_shape
    snapshots = [event["response"] for event in events if "response" in event]
    assert [r["status"] for r in snapshots] == ["in_progress", "in_progress", "incomplete"]
    assert all(r["incomplete_details"] is None for r in snapshots[:-1])
    expected = "max_output_tokens" if reason == "length" else "content_filter"
    assert snapshots[-1]["incomplete_details"] == {"reason": expected}
    assert all(r["text"]["format"] == {"type": "json_schema", **schema} for r in snapshots)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "path,body",
    [
        ("/v1/chat/completions", {"messages": [{"role": "user", "content": "hi"}]}),
        ("/v1/responses", {"input": "hi"}),
    ],
)
@pytest.mark.parametrize(
    "field,value",
    [
        ("max_tokens", 0),
        ("max_completion_tokens", -5),
        ("max_output_tokens", 1.5),
        ("max_tokens", True),
        ("temperature", "nan"),
        ("temperature", False),
    ],
)
def test_invalid_openai_budget_never_dispatches(providers, env, quota, stream, path, body, field, value):
    post = make_post({})
    stream_post = make_stream_post({})
    pool = Pool(providers[:1], quota=quota, env=env, post=post, stream_post=stream_post)
    httpd, base = _serve(pool)
    try:
        payload = {**body, "model": "auto", "stream": stream, field: value}
        req = urllib.request.Request(
            base + path,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with pytest.raises(urllib.error.HTTPError) as raised:
            with urllib.request.urlopen(req) as resp:  # noqa: S310
                resp.read()
        with raised.value as error:
            assert error.code == 400
            detail = json.load(error)["error"]
            assert detail["type"] == "invalid_request_error"
            assert field in detail["message"]
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert post.calls == stream_post.calls == []


def test_openai_generation_defaults_and_legacy_numeric_strings(providers, env, quota):
    post = make_post({})
    pool = Pool(providers[:1], quota=quota, env=env, post=post)
    httpd, base = _serve(pool)
    try:
        for fields in [
            {"max_tokens": None, "max_completion_tokens": "22", "temperature": "0.25"},
            {"max_output_tokens": 1.0, "temperature": None},
            {},
        ]:
            assert _post_json(base + "/v1/responses", {"input": "hi", **fields})[0] == 200
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert [(c["body"]["max_tokens"], c["body"]["temperature"]) for c in post.calls] == [
        (22, 0.25), (1, 0.0), (1024, 0.0)
    ]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("use_tools", [False, True])
def test_responses_snapshots_describe_the_accepted_request(providers, env, quota, stream, use_tools):
    call = {"id": "call_1", "type": "function", "function": {"name": "greet", "arguments": "{}"}}
    tool_reply = {"choices": [{"message": {"content": None, "tool_calls": [call]}}]}
    post = make_post({"alpha.test": (200, tool_reply)} if use_tools else {})
    stream_post = make_stream_post({})
    pool = Pool(providers[:1], quota=quota, env=env, post=post, stream_post=stream_post)
    httpd, base = _serve(pool)
    meta = {"trace": "local-demo"}
    function = {"name": "greet", "parameters": {"type": "object"}, "strict": False}
    payload = {
        "input": "Hi", "instructions": "Reply briefly", "stream": stream,
        "max_completion_tokens": "32", "temperature": "0.25", "metadata": meta,
        "parallel_tool_calls": False,
    }
    if use_tools:
        payload.update(
            tools=[{"type": "function", "function": function}],
            tool_choice={"type": "function", "function": {"name": "greet"}},
        )
    try:
        req = urllib.request.Request(
            base + "/v1/responses",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as response:  # noqa: S310 (local proxy)
            if stream:
                events = _responses_stream_events(response.read().decode())
                snapshots = [event["response"] for event in events if "response" in event]
            else:
                snapshots = [json.load(response)]
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert len(snapshots) == (3 if stream else 1)
    for obj in snapshots:
        assert obj["instructions"] == "Reply briefly"
        assert obj["metadata"] == meta
        assert obj["max_output_tokens"] == 32 and obj["temperature"] == 0.25
        assert obj["parallel_tool_calls"] is False
        assert obj["tools"] == ([{"type": "function", **function}] if use_tools else [])
        assert obj["tool_choice"] == ({"type": "function", "name": "greet"} if use_tools else "auto")

    calls = stream_post.calls if stream and not use_tools else post.calls
    assert len(calls) == 1
    body = calls[0]["body"]
    assert "metadata" not in body
    assert body["max_tokens"] == 32 and body["temperature"] == 0.25
    assert body["messages"][0] == {"role": "system", "content": "Reply briefly"}


@pytest.mark.parametrize("filename", ["Café du jour.wav", "東京 音声.wav", "ordinary.wav"])
def test_transcription_preserves_httpx_upload_names(filename):
    import httpx

    audio = b"sample"
    request = httpx.Request(
        "POST", "https://audio.example.test/v1/audio/transcriptions",
        files={"file": (filename, audio, "audio/wav")}, data={"language": "fr"},
    )
    form = proxy_module._parse_multipart_form(request.headers["Content-Type"], request.read())
    assert form == {"file": (filename, audio), "language": "fr"}


def test_transcription_keeps_legacy_latin1_upload_names():
    filename = "Café.wav"
    body = (
        f'--sample\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        '\r\naudio\r\n--sample--\r\n'
    ).encode("latin-1")
    parsed = proxy_module._parse_multipart_form("multipart/form-data; boundary=sample", body)
    assert parsed["file"] == (filename, b"audio")


@pytest.mark.parametrize(("flag", "calls"), [
    ("false", 0), (1, 0), (False, 2), (True, 3),
])
def test_proxy_synthesis_requires_an_explicit_boolean(providers, env, quota, flag, calls):
    post = make_post({})
    pool = Pool(providers[:2], quota=quota, env=env, post=post)
    httpd, base = _serve(pool)
    try:
        status = _expect_status(
            base + "/freellmpool/battle",
            {"prompt": "Compare two colors", "n": 2, "synthesize": flag},
        )
        assert len(post.calls) == calls
        assert status == (200 if calls else 400)
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/responses", "/v1/messages"])
def test_nonboolean_stream_does_not_switch_protocol_or_dispatch(providers, env, quota, path):
    post = make_post({})
    stream_post = make_stream_post()
    pool = Pool(providers[:1], quota=quota, env=env, post=post, stream_post=stream_post)
    httpd, base = _serve(pool)
    try:
        body = {**_stream_request_body(path), "model": "auto"}
        cases = [{"stream": val} for val in ("false", "true", 0, 1)]
        if path == "/v1/chat/completions":
            cases += [
                {"stream_options": "usage"}, {"stream_options": {"include_usage": "false"}},
            ]
        statuses = [_expect_status(base + path, {**body, **case}) for case in cases]
        assert statuses == [400] * len(cases)
        assert post.calls == stream_post.calls == []
        assert _expect_status(base + path, {**body, "stream": False}) == 200
        assert _expect_status(base + path, {**body, "stream": True}) == 200
        assert len(post.calls) == len(stream_post.calls) == 1
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize("view", ["status", "readiness", "empty"])
def test_proxy_views_use_one_consistent_health_snapshot(
    view, monkeypatch, providers, env, quota, tmp_path
):
    from freellmpool.route_health import HealthRecord, RouteHealthStore

    health = RouteHealthStore(path=tmp_path / "health.json", clock=lambda: 100.0)
    pool = Pool([providers[1]], env=env, quota=quota, route_health=health)
    blocked = HealthRecord(state="open", open_until=160.0, updated_at=90.0)
    first = {"beta/*": blocked} if view == "status" else {}
    if view == "readiness":
        first["beta/beta-1"] = blocked
    reads = []

    def changing_snapshot():
        reads.append(True)
        if len(reads) == 1:
            return first
        # The only model was unavailable before the update, the whole
        # provider is unavailable after it. Neither snapshot is ready.
        return {"beta/*": blocked} if view == "readiness" else {}

    monkeypatch.setattr(health, "snapshot", changing_snapshot)
    if view == "status":
        [row] = proxy_module._status_payload(pool, [])["providers"]
        assert row["circuit_state"] == "open"
        assert row["cooldown_remaining_s"] == 60.0
    else:
        [provider] = proxy_module._readiness_snapshot(pool).providers
        assert provider.ready is (view == "empty")
    assert len(reads) == 1


@pytest.mark.parametrize("endpoint", ["chat/completions", "responses", "messages", "embeddings"])
def test_non_string_model_is_not_an_automatic_selection(providers, env, quota, endpoint):
    post = make_post({})
    stream_post = make_stream_post()
    pool = Pool(
        providers[:1], quota=quota, env=env, post=post, stream_post=stream_post,
        embedders=providers[:1],
    )
    httpd, base = _serve(pool)
    try:
        path = "/v1/" + endpoint
        body = {"input": "hello"} if endpoint == "embeddings" else _stream_request_body(path)
        modes = (False,) if endpoint == "embeddings" else (False, True)
        for stream in modes:
            for value in (False, 0, [], {}, ["alpha"]):
                request = {**body, "model": value, "stream": stream}
                assert _expect_status(base + path, request) == 400
        assert post.calls == stream_post.calls == []
        if endpoint == "messages":
            assert _expect_status(base + path, {**body, "stream": False, "model": None}) == 200
            assert len(post.calls) == 1
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("field", ["refusal", "function_call"])
def test_prior_assistant_metadata_replay(stream, field, providers, env, quota):
    post = make_post({})
    stream_post = make_stream_post()
    pool = Pool(providers[:1], quota=quota, env=env, post=post, stream_post=stream_post)
    messages = [{"role": "user", "content": "What color?"}]
    if field == "function_call":
        value = {"name": "get_color", "arguments": '{"item":"ocean"}'}
        messages.append({"role": "assistant", "content": None, field: value})
        messages.append({"role": "function", "name": "get_color", "content": "blue"})
    else:
        value = "I cannot see the object."
        messages.append({"role": "assistant", "content": None, field: value})
    messages.append({"role": "user", "content": "Thanks."})
    httpd, base = _serve(pool)
    try:
        body = {"model": "auto", "stream": stream, "messages": messages}
        assert _expect_status(base + "/v1/chat/completions", body) == 200
        forwarded = (stream_post if stream else post).calls[0]["body"]["messages"]
        assert forwarded[1][field] == value
        assert forwarded[2:] == messages[2:]
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize("stream", [False, True])
def test_chat_choice_count_requires_one_result_before_dispatch(stream, providers, env, quota):
    post = make_post({})
    stream_post = make_stream_post()
    pool = Pool(providers[:1], quota=quota, env=env, post=post, stream_post=stream_post)
    httpd, base = _serve(pool)
    url = base + "/v1/chat/completions"
    body = {"model": "auto", "stream": stream, "messages": [{"role": "user", "content": "hi"}]}
    try:
        for count in (2, 0, -1, True, False, 1.5, "1"):
            assert _expect_status(url, {**body, "n": count}) == 400
        assert post.calls == stream_post.calls == []
        for count in (1, None):
            assert _expect_status(url, {**body, "n": count}) == 200
        assert len((stream_post if stream else post).calls) == 2
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize(
    ("provider_id", "model_name"),
    [("local", "日本語/要約モデル"), ("翻訳", "multilingual-v2"), ("local", "français")],
)
def test_proxy_returns_chat_for_international_catalog_names(provider_id, model_name, quota):
    from freellmpool.models import Model, Provider

    provider = Provider(
        id=provider_id, label="Local text", adapter="openai", base_url="https://local.test",
        models=(Model(model_name),), auth="none",
    )
    post = make_post({})
    pool = Pool([provider], quota=quota, env={}, post=post)
    httpd = serve(pool, host="127.0.0.1", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        qualified = f"{provider_id}/{model_name}"
        req = urllib.request.Request(
            f"http://127.0.0.1:{httpd.server_port}/v1/chat/completions",
            data=json.dumps({
                "model": qualified, "messages": [{"role": "user", "content": "Hello"}],
            }).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5) as response:  # noqa: S310 - loopback
            assert json.load(response)["model"] == qualified
            assert urllib.parse.unquote(response.headers["X-Freellmpool-Provider"]) == provider_id
            assert urllib.parse.unquote(response.headers["X-Freellmpool-Model"]) == model_name
        assert [call["body"]["model"] for call in post.calls] == [model_name]
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize("route", ["chat/completions", "responses", "messages"])
@pytest.mark.parametrize(
    ("reported", "expected"),
    [({}, (1, 1)), ({"completion_tokens": 0}, (1, 0)), ({"prompt_tokens": 7}, (7, 1))],
)
def test_short_stream_usage_matches_session_counts(providers, env, quota, route, reported, expected):
    def stream_post(*args):
        return 200, iter([
            'data: {"choices":[{"delta":{"content":"OK"}}]}',
            "data: " + json.dumps({"choices": [], "usage": reported}),
            "data: [DONE]",
        ])

    pool = Pool(providers[:1], env=env, quota=quota, stream_post=stream_post)
    httpd, base = _serve(pool)
    try:
        path = "/v1/" + route
        body = {"model": "auto", "stream": True}
        if route == "responses":
            body["input"] = "Hi"
        else:
            body.update(messages=[{"role": "user", "content": "Hi"}], max_tokens=12)
        if route == "chat/completions":
            body["stream_options"] = {"include_usage": True}
        req = urllib.request.Request(
            base + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5) as response:  # noqa: S310 - loopback
            raw = response.read().decode()
    finally:
        httpd.shutdown()
        httpd.server_close()
    if route == "chat/completions":
        chunks = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: {")]
        usage = chunks[-1]["usage"]
        assert (usage["prompt_tokens"], usage["completion_tokens"]) == expected
    else:
        if route == "responses":
            result = _responses_stream_events(raw)[-1]["response"]
            usage = result["usage"]
            assert usage["total_tokens"] == sum(expected)
            assert usage["input_tokens_details"] == {"cached_tokens": 0, "cache_write_tokens": 0}
            assert usage["output_tokens_details"] == {"reasoning_tokens": 0}
            assert result["x_freellmpool"]["usage_estimated"] is True
        else:
            usage = next(p["usage"] for k, p in _sse_event_pairs(raw) if k == "message_delta")
        assert (usage.get("input_tokens"), usage["output_tokens"]) == expected
    stats = pool.stats_snapshot()
    assert (stats["prompt_tokens"], stats["completion_tokens"]) == expected


@pytest.mark.parametrize("route", ["chat/completions", "responses"])
@pytest.mark.parametrize("mode", ["direct", "buffered", "live"])
def test_usage_details_survive_json_and_split_streams(providers, env, quota, route, mode):
    first_usage = {"prompt_tokens": 18, "prompt_tokens_details": {"cached_tokens": 6}}
    late_usage = {
        "completion_tokens": 7,
        "prompt_tokens_details": {"cache_write_tokens": 2, "text_tokens": 10, "other": 12},
        "completion_tokens_details": {"reasoning_tokens": 4, "audio_tokens": 0, "text_tokens": -1},
    }
    full = {**first_usage, **late_usage}
    full["prompt_tokens_details"] = {**late_usage["prompt_tokens_details"], "cached_tokens": 6}
    answer = '{"color":"blue"}'
    post = make_post({"alpha.test": (200, {**openai_body(answer), "usage": full})})

    def stream_post(*args):
        return 200, iter([
            "data: " + json.dumps({"choices": [{"delta": {"content": answer}}], "usage": first_usage}),
            "data: " + json.dumps({"choices": [], "usage": late_usage}),
            "data: [DONE]",
        ])

    pool = Pool(providers[:1], env=env, quota=quota, post=post, stream_post=stream_post)
    httpd, base = _serve(pool)
    try:
        path = "/v1/" + route
        body = _stream_request_body(path)
        body["model"] = "auto"
        body["stream"] = mode != "direct"
        if route == "chat/completions":
            if body["stream"]:
                body["stream_options"] = {"include_usage": True}
            if mode == "buffered":
                body["response_format"] = {"type": "json_object"}
        elif mode == "buffered":
            body["text"] = {"format": {"type": "json_object"}}
        req = urllib.request.Request(
            base + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req) as response:  # noqa: S310 (local proxy)
            raw = response.read().decode()
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert len(post.calls) == int(mode != "live")
    if mode == "direct":
        usage = json.loads(raw)["usage"]
    elif route == "responses":
        usage = _responses_stream_events(raw)[-1]["response"]["usage"]
    else:
        usage = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: {")][-1]["usage"]
    assert usage["total_tokens"] == 25
    if route == "responses":
        assert usage["input_tokens_details"] == {"cached_tokens": 6, "cache_write_tokens": 2}
        assert usage["output_tokens_details"] == {"reasoning_tokens": 4}
    else:
        assert usage["prompt_tokens_details"] == {"cached_tokens": 6, "cache_write_tokens": 2, "text_tokens": 10}
        assert usage["completion_tokens_details"] == {"reasoning_tokens": 4, "audio_tokens": 0}
    assert pool.stats_snapshot()["completion_tokens"] == 7
