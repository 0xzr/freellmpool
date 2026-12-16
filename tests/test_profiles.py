from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from freellmpool.cli import main
from freellmpool.profiles import (
    PROFILES,
    DoctorCheck,
    Profile,
    compatible_profiles,
    profile_with_base_url,
    resolve_profile_for_role,
)


def test_builtin_profiles_cover_supported_agents():
    expected = {
        "metaswarm",
        "opencode",
        "codex",
        "cline",
        "cursor",
        "claude",
        "aider",
        "continue",
        "hermes",
    }
    assert expected.issubset(PROFILES)
    for profile in PROFILES.values():
        assert profile.client_kind in {"openai", "anthropic", "mcp", "shell"}
        assert profile.cost_class in {"free", "metered", "paid"}
        assert profile.base_url
        assert profile.model_family
        assert profile.config_snippets


def test_profile_show_metaswarm_includes_tailnet_and_paid_lane_caveats(capsys):
    assert main(["profile", "show", "metaswarm"]) == 0
    out = capsys.readouterr().out
    assert "Profile: metaswarm" in out
    assert "cost_class:     free" in out
    assert "model_family:   auto" in out
    assert "Tailnet remote agent" in out
    assert "freellmpool tailnet connect" in out
    assert "codex-escalation" in out
    assert "opus-final-review" in out
    assert "user-owned paid" in out


def test_profile_list_surfaces_cost_and_kind(capsys):
    assert main(["profile", "list"]) == 0
    out = capsys.readouterr().out
    assert "name" in out
    assert "kind" in out
    assert "cost" in out
    assert "opencode" in out
    assert "metaswarm" in out


def test_profile_install_prints_quickstart_and_snippets(capsys):
    assert main(["profile", "install", "opencode"]) == 0
    out = capsys.readouterr().out
    assert "freellmpool proxy --port 8080" in out
    assert "Terminal 1" in out
    assert "keep the proxy running" in out
    assert "Terminal 2" in out
    assert "configure and launch" in out
    assert "opencode.json" in out
    assert '"freellmpool"' in out


def test_opencode_profile_defaults_to_long_running_agent_route_and_timeouts():
    profile = PROFILES["opencode"]
    config = json.loads(profile.config_snippets["opencode.json"])
    provider = config["providers"]["freellmpool"]

    assert profile.model_family == "agent"
    assert config["model"] == "freellmpool/agent"
    assert "agent" in provider["models"]
    assert provider["settings"]["headerTimeout"] >= 600_000
    assert provider["settings"]["timeout"] >= 600_000
    assert provider["settings"]["chunkTimeout"] >= 60_000
    assert provider["settings"]["apiKey"] == "{env:FREELLMPOOL_PROXY_KEY}"


def test_opencode_profile_generates_the_v2_setup_the_plugin_documents():
    """The generated config has the provider shape the OpenCode v2 plugin documents,
    and the env exports name the proxy address its tools and toast read."""
    from pathlib import Path

    readme = (
        Path(__file__).resolve().parents[1] / "integrations" / "opencode" / "README.md"
    ).read_text(encoding="utf-8")
    block = readme.split("copy the provider block", 1)[1].split("```jsonc", 1)[1]
    documented = json.loads(block.split("```", 1)[0])["providers"]["freellmpool"]

    profile = profile_with_base_url(PROFILES["opencode"], "http://100.64.0.42:9090")
    provider = json.loads(profile.config_snippets["opencode.json"])["providers"]["freellmpool"]

    assert provider["package"] == documented["package"]
    assert set(documented["settings"]) <= set(provider["settings"])
    assert provider["settings"]["baseURL"] == "http://100.64.0.42:9090/v1"
    assert set(provider["models"]) == set(documented["models"])
    exports = profile.config_snippets["env exports"].splitlines()
    assert "export FREELLMPOOL_PROXY_URL=http://100.64.0.42:9090" in exports


def test_hermes_profile_uses_supported_custom_endpoint(capsys):
    profile = PROFILES["hermes"]
    assert profile.client_kind == "openai"
    assert profile.model_family == "quality"
    assert profile.base_url == "http://localhost:8080/v1"
    config = profile.config_snippets["~/.hermes/config.yaml"]
    assert "provider: custom" in config
    assert "default: quality" in config
    assert "base_url: http://localhost:8080/v1" in config
    assert "api_key: anything" in config
    assert "hermes model" in profile.notes

    assert main(["profile", "install", "hermes"]) == 0
    out = capsys.readouterr().out
    assert "~/.hermes/config.yaml" in out
    assert "hermes model" in out


@pytest.mark.parametrize("origin", ["http://localhost:8080", "https://proxy.example.test"])
def test_codex_config_offers_a_named_responses_provider_without_replacing_defaults(origin, capsys):
    import tomllib

    profile = profile_with_base_url(PROFILES["codex"], origin)
    snippet = profile.config_snippets["~/.codex/config.toml"]
    assert main(["profile", "install", "codex", "--base-url", origin]) == 0
    assert snippet in capsys.readouterr().out
    config = tomllib.loads(snippet)
    # The top-level "model" option is a string, not a table. This fragment
    # registers the provider without changing the user's selected model.
    assert "model" not in config and "model_provider" not in config
    assert config["model_providers"]["freellmpool"] == {
        "name": "freellmpool", "base_url": f"{origin}/v1", "wire_api": "responses",
    }
    assert "codex --model auto --config model_provider=freellmpool" in snippet


def test_profile_doctor_hermes_dry_run(capsys):
    assert main(["profile", "doctor", "hermes", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "hermes CLI" in out
    assert "freellmpool CLI" in out
    assert "http://localhost:8080/v1/models" in out


def test_unknown_profile_returns_error(capsys):
    assert main(["profile", "show", "bogus"]) == 3
    assert "unknown profile" in capsys.readouterr().err


def _profile(name: str, cost_class: str) -> Profile:
    return Profile(
        name=name,
        label=name,
        client_kind="openai",
        base_url="http://localhost:8080/v1",
        model_family="auto",
        cost_class=cost_class,  # type: ignore[arg-type]
        role_map={"critic": "test role"},
        config_snippets={"shell": "echo test"},
        doctor_checks=(DoctorCheck("url", "models", "http://localhost:8080", "/v1/models"),),
    )


def test_resolver_prefers_safest_cost_class():
    paid = _profile("paid-review", "paid")
    metered = _profile("metered-review", "metered")
    free = _profile("free-review", "free")
    assert compatible_profiles("critic", profiles=(paid, free, metered)) == (
        free,
        metered,
        paid,
    )
    assert resolve_profile_for_role("critic", profiles=(paid, free, metered)) == free


def test_resolver_never_silently_selects_paid_only_profile():
    paid = _profile("paid-review", "paid")
    assert resolve_profile_for_role("critic", profiles=(paid,)) is None
    assert resolve_profile_for_role("critic", explicit_profile="claude") == PROFILES["claude"]


def test_profile_doctor_dry_run_has_no_network_calls(monkeypatch, capsys):
    def fail_network(*_args, **_kwargs):  # pragma: no cover - should never run
        raise AssertionError("dry-run should not call the network")

    monkeypatch.setattr("freellmpool.profiles.urllib.request.urlopen", fail_network)

    assert main(["profile", "doctor", "metaswarm", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "dry-run" in out
    assert "/v1/models" in out
    assert "opencode CLI" in out


class _ModelsHandler(BaseHTTPRequestHandler):
    def log_message(self, _fmt, *_args):
        return

    def do_GET(self):  # noqa: N802
        if self.path == "/v1/models":
            body = json.dumps({"object": "list", "data": []}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()


def test_profile_doctor_opencode_fake_proxy(monkeypatch, capsys):
    monkeypatch.setattr("freellmpool.profiles.shutil.which", lambda name: f"/fake/{name}")

    server = ThreadingHTTPServer(("127.0.0.1", 0), _ModelsHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        assert main(["profile", "doctor", "opencode", "--base-url", base_url]) == 0
    finally:
        server.shutdown()
        server.server_close()
    out = capsys.readouterr().out
    assert "doctor results for 'opencode'" in out
    assert "proxy /v1/models" in out
    assert "All required checks passed" in out


def test_profile_doctor_hermes_warns_when_auth_cannot_be_verified(monkeypatch, capsys):
    monkeypatch.setattr("freellmpool.profiles.shutil.which", lambda name: f"/fake/{name}")
    monkeypatch.delenv("FREELLMPOOL_PROXY_KEY", raising=False)

    class _LockedModelsHandler(_ModelsHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(401)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), _LockedModelsHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        assert main(["profile", "doctor", "hermes", "--base-url", base_url]) == 1
    finally:
        server.shutdown()
        server.server_close()
    out = capsys.readouterr().out
    assert "doctor results for 'hermes'" in out
    assert "[WARN]" in out
    assert "authentication unverified (HTTP 401)" in out
    assert "All required checks passed" not in out


def test_profile_doctor_sends_configured_proxy_key_and_requires_2xx(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr("freellmpool.profiles.shutil.which", lambda name: f"/fake/{name}")
    secret = "doctor-proxy-secret"
    config = tmp_path / "config.toml"
    config.write_text(f'[settings]\nproxy_key = "{secret}"\n', encoding="utf-8")
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(config))
    seen = []

    class _AuthenticatedModelsHandler(_ModelsHandler):
        def do_GET(self):  # noqa: N802
            seen.append(self.headers.get("Authorization"))
            if self.headers.get("Authorization") != f"Bearer {secret}":
                self.send_response(401)
                self.end_headers()
                return
            super().do_GET()

    server = ThreadingHTTPServer(("127.0.0.1", 0), _AuthenticatedModelsHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        assert main(["profile", "doctor", "hermes", "--base-url", base_url]) == 0
    finally:
        server.shutdown()
        server.server_close()
    captured = capsys.readouterr()
    assert seen == [f"Bearer {secret}"]
    assert "reachable (200; authentication verified)" in captured.out
    assert "All required checks passed" in captured.out
    assert secret not in captured.out
    assert secret not in captured.err


def test_profile_doctor_authenticated_claude_uses_non_inference_probe(
    tmp_path, monkeypatch, capsys
):
    """A healthy authenticated proxy must be checkable without invoking a model."""
    monkeypatch.setattr("freellmpool.profiles.shutil.which", lambda name: f"/fake/{name}")
    secret = "claude-doctor-proxy-secret"
    config = tmp_path / "config.toml"
    config.write_text(f'[settings]\nproxy_key = "{secret}"\n', encoding="utf-8")
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(config))
    seen_gets = []
    seen_posts = []

    class _AuthenticatedClaudeProxy(_ModelsHandler):
        def do_GET(self):  # noqa: N802
            seen_gets.append((self.path, self.headers.get("Authorization")))
            if self.headers.get("Authorization") != f"Bearer {secret}":
                self.send_response(401)
                self.end_headers()
                return
            super().do_GET()

        def do_POST(self):  # noqa: N802
            seen_posts.append((self.path, self.headers.get("Authorization")))
            self.send_response(400)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), _AuthenticatedClaudeProxy)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        assert main(["profile", "doctor", "claude", "--base-url", base_url]) == 0
    finally:
        server.shutdown()
        server.server_close()
    captured = capsys.readouterr()
    assert seen_gets == [("/v1/models", f"Bearer {secret}")]
    assert seen_posts == []
    assert "reachable (200; authentication verified)" in captured.out
    assert secret not in captured.out
    assert secret not in captured.err


def test_profile_doctor_default_opener_never_uses_environment_proxies(monkeypatch):
    """A configured proxy bearer must travel directly to the selected endpoint."""
    import urllib.request

    from freellmpool.profiles import _build_doctor_opener

    captured = {}
    sentinel = object()

    def _capture(*handlers):
        captured["handlers"] = handlers
        return sentinel

    monkeypatch.setattr(urllib.request, "build_opener", _capture)

    assert _build_doctor_opener() is sentinel
    proxy_handlers = [
        handler
        for handler in captured["handlers"]
        if isinstance(handler, urllib.request.ProxyHandler)
    ]
    assert len(proxy_handlers) == 1
    assert proxy_handlers[0].proxies == {}


def test_profile_doctor_rejected_configured_proxy_key_is_failure(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr("freellmpool.profiles.shutil.which", lambda name: f"/fake/{name}")
    config = tmp_path / "config.toml"
    config.write_text('[settings]\nproxy_key = "wrong-secret"\n', encoding="utf-8")
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(config))

    class _RejectingModelsHandler(_ModelsHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(403)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), _RejectingModelsHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        assert main(["profile", "doctor", "hermes", "--base-url", base_url]) == 3
    finally:
        server.shutdown()
        server.server_close()
    out = capsys.readouterr().out
    assert "[FAIL]" in out
    assert "configured authentication rejected (HTTP 403)" in out
    assert "required check(s) failed" in out


def test_hermes_base_url_override_preserves_v1_contract():
    profile = profile_with_base_url(PROFILES["hermes"], "http://example.test:9000")
    assert profile.base_url == "http://example.test:9000/v1"
    assert [check.url() for check in profile.doctor_checks if check.kind == "url"] == [
        "http://example.test:9000/v1/models"
    ]


def test_profile_with_base_url_normalizes_openai_url():
    profile = profile_with_base_url(PROFILES["opencode"], "http://example.test:9000/v1")
    assert profile.base_url == "http://example.test:9000/v1"
    url_checks = [check for check in profile.doctor_checks if check.kind == "url"]
    assert url_checks[0].url() == "http://example.test:9000/v1/models"


@pytest.mark.parametrize(
    "base_url",
    (
        "ftp://example.test",
        "http://user:password@example.test",
        "http://example.test:99999",
        "http://example.test/v2",
        "http://example.test?token=sentinel-profile-url-secret",
        "http://example.test/#fragment",
        "http://example.test/\nheader",
    ),
)
def test_profile_doctor_rejects_unsafe_base_url_without_traceback(base_url, capsys):
    assert main(["profile", "doctor", "hermes", "--base-url", base_url, "--dry-run"]) == 3
    captured = capsys.readouterr()
    assert "invalid --base-url" in captured.err
    assert "Traceback" not in captured.err
    assert "sentinel-profile-url-secret" not in captured.out + captured.err


@pytest.mark.parametrize("timeout", ("0", "-1", "nan", "inf"))
def test_profile_doctor_rejects_nonpositive_or_nonfinite_timeout(timeout, capsys):
    assert main(["profile", "doctor", "hermes", "--timeout", timeout, "--dry-run"]) == 3
    captured = capsys.readouterr()
    assert "timeout must be a finite positive number" in captured.err
    assert "Traceback" not in captured.err


def test_run_doctor_check_sanitizes_malformed_url_construction():
    from freellmpool.profiles import run_doctor_check

    check = DoctorCheck("url", "malformed", "http://[sentinel-url-secret", path="/v1/models")

    status, message = run_doctor_check(check, proxy_key="sentinel-proxy-secret")

    assert status == "fail"
    assert "invalid endpoint" in message
    assert "sentinel-url-secret" not in message
    assert "sentinel-proxy-secret" not in message


@pytest.mark.parametrize("name", sorted(PROFILES))
def test_profile_install_carries_a_custom_base_url_through_every_snippet(name, capsys):
    assert main(["profile", "install", name, "--base-url", "http://127.0.0.1:9090"]) == 0
    out = capsys.readouterr().out
    assert "localhost:8080" not in out
    assert "freellmpool proxy --port 9090" in out
    assert "http://127.0.0.1:9090" in out


def test_profile_install_rejects_an_invalid_base_url(capsys):
    assert main(["profile", "install", "opencode", "--base-url", "ftp://example.test"]) == 3
    assert "invalid --base-url" in capsys.readouterr().err


def test_shell_snippets_use_the_proxy_key_variable_instead_of_a_dummy_key():
    """With proxy authentication on, a dummy key is rejected; the shell snippets
    read the key from FREELLMPOOL_PROXY_KEY (by name) and fall back to a dummy."""
    claude = profile_with_base_url(PROFILES["claude"], "http://127.0.0.1:9090")
    shell = claude.config_snippets["shell"]
    assert "export ANTHROPIC_BASE_URL=http://127.0.0.1:9090\n" in shell
    assert 'export ANTHROPIC_AUTH_TOKEN="${FREELLMPOOL_PROXY_KEY:-anything}"' in shell
    assert 'export ANTHROPIC_API_KEY="${FREELLMPOOL_PROXY_KEY:-anything}"' in shell
    assert "dummy" not in shell
    for name, label in (("opencode", "env exports"), ("codex", "shell"), ("aider", "shell")):
        snippet = PROFILES[name].config_snippets[label]
        assert 'export OPENAI_API_KEY="${FREELLMPOOL_PROXY_KEY:-anything}"' in snippet


@pytest.mark.parametrize(
    ("configured_key", "expected_code"),
    [("codex-doctor-proxy-secret", 0), ("wrong-codex-doctor-key", 3), (None, 1)],
)
def test_profile_doctor_codex_against_the_real_proxy(
    configured_key, expected_code, providers, env, quota, tmp_path, monkeypatch, capsys
):
    """The minimal Responses probe draws the proxy's expected 400 once it passes
    authentication; that counts as reachable with or without a configured key, while
    a rejected key still fails."""
    from helpers import make_post

    from freellmpool.proxy import serve
    from freellmpool.router import Pool

    monkeypatch.setattr("freellmpool.profiles.shutil.which", lambda name: f"/fake/{name}")
    monkeypatch.delenv("FREELLMPOOL_PROXY_KEY", raising=False)
    config = tmp_path / "config.toml"
    config.write_text(
        f'[settings]\nproxy_key = "{configured_key}"\n' if configured_key else "",
        encoding="utf-8",
    )
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(config))
    post = make_post({})
    pool = Pool(providers, quota=quota, env=env, post=post)
    httpd = serve(pool, host="127.0.0.1", port=0, api_key="codex-doctor-proxy-secret")
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        code = main(["profile", "doctor", "codex", "--base-url", base_url])
    finally:
        httpd.shutdown()
        httpd.server_close()
    out = capsys.readouterr().out
    assert code == expected_code
    assert post.calls == []
    responses_line = next(line for line in out.splitlines() if "proxy /v1/responses" in line)
    if configured_key == "codex-doctor-proxy-secret":
        assert responses_line.startswith("  [ok]")
        assert "All required checks passed" in out
    elif configured_key:
        assert "configured authentication rejected (HTTP 401)" in responses_line
    else:
        assert "authentication unverified (HTTP 401)" in responses_line
    assert "codex-doctor-proxy-secret" not in out


def test_metaswarm_tailnet_snippet_follows_the_requested_base_url(capsys):
    assert main(["profile", "install", "metaswarm", "--base-url", "http://100.64.0.42:9090"]) == 0
    out = capsys.readouterr().out
    snippet = out.split("--- Tailnet remote agent ---", 1)[1].split("---", 1)[0]
    assert "freellmpool tailnet connect 100.64.0.42 --port 9090" in snippet
    assert "export OPENAI_BASE_URL=http://100.64.0.42:9090/v1" in snippet
    assert 'export OPENAI_API_KEY="${FREELLMPOOL_PROXY_KEY:-anything}"' in snippet
    assert ":8080" not in out
    assert "<" not in snippet and ">" not in snippet  # placeholders are not valid shell


def test_metaswarm_tailnet_snippet_keeps_https(capsys):
    """`tailnet connect` prints http:// setup, so an https proxy gets the
    exports alone rather than a helper that would drop TLS."""
    assert main(["profile", "install", "metaswarm", "--base-url", "https://agents.example.test"]) == 0
    out = capsys.readouterr().out
    snippet = out.split("--- Tailnet remote agent ---", 1)[1].split("---", 1)[0]
    assert "tailnet connect" not in snippet
    assert "export OPENAI_BASE_URL=https://agents.example.test/v1" in snippet
    assert "http://" not in snippet


@pytest.mark.parametrize(
    "selection",
    [{"explicit_profile": "ORCHID"}, {"explicit_model": "orchid/iris"}],
)
def test_explicit_profile_selection_uses_the_supplied_catalog(selection):
    custom = _profile("orchid", "free")
    assert resolve_profile_for_role("critic", profiles=iter([custom]), **selection) is custom
    assert resolve_profile_for_role("critic", profiles=(), explicit_profile="codex") is None


def test_explicit_selection_prefers_the_supplied_profile_over_a_builtin():
    custom = _profile("codex", "free")
    selected = resolve_profile_for_role(
        "critic", profiles=[custom], explicit_profile="codex", explicit_model="other/name",
    )
    assert selected is custom


@pytest.mark.parametrize("name", sorted(PROFILES))
def test_retargeting_a_profile_matches_a_fresh_override(name):
    profile = PROFILES[name]
    interim = profile_with_base_url(profile, "http://first.example.test:9090/v1")
    target = "https://second.example.test"
    changed = profile_with_base_url(interim, target + "/v1")
    assert changed == profile_with_base_url(profile, target)
    assert all("first.example.test" not in text for text in changed.config_snippets.values())


@pytest.mark.parametrize("base_url", [
    "https://agent.example.test", "http://agent.example.test:9102", "https://localhost:9110",
])
def test_profile_install_for_existing_proxy_omits_local_server(base_url, capsys):
    assert main(["profile", "install", "opencode", "--base-url", base_url]) == 0
    text = capsys.readouterr().out
    assert base_url + "/v1" in text
    assert "freellmpool proxy --port" not in text


def test_profile_install_explicit_local_http_port(capsys):
    args = ["profile", "install", "opencode", "--base-url", "http://localhost:9191/v1"]
    assert main(args) == 0
    text = capsys.readouterr().out
    assert "http://localhost:9191/v1" in text
    assert "freellmpool proxy --port 9191" in text


@pytest.mark.parametrize("args", [["install", "aider"], ["doctor", "aider", "--dry-run"]])
def test_explicit_empty_profile_base_url_is_not_the_default_proxy(args, capsys):
    assert main(["profile", *args, "--base-url", ""]) == 3
    captured = capsys.readouterr()
    assert "invalid --base-url" in captured.err
    assert not captured.out


def test_profile_quickstart_for_a_custom_client_without_snippets():
    from dataclasses import replace

    from freellmpool.profiles import render_profile_quickstart

    profile = replace(_profile("custom client", "free"), config_snippets={}, model_family="coding")
    profile = profile_with_base_url(profile, "http://127.0.0.1:9124")
    quickstart = render_profile_quickstart(profile)
    assert profile.base_url in quickstart and profile.model_family in quickstart
    assert "freellmpool proxy --port 9124" in quickstart
