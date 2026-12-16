from __future__ import annotations

import json
import os
import stat

import pytest

from freellmpool.catalog import (
    ExternalProvider,
    create_user_provider_stub,
    discover_openai_models,
    import_external_provider_to_user_catalog,
    load_external_catalog,
    match_local_provider,
    parse_external_catalog,
    suggest_external_provider,
    sync_external_catalog,
)


def test_parse_external_catalog_rate_limits():
    data = {
        "providers": [
            {
                "name": "Small",
                "category": "provider_api",
                "url": "https://example.test/small",
                "baseUrl": "https://api.example.test/v1",
                "description": "small plan",
                "models": [{"id": "a", "rateLimit": "10 RPM, 100 RPD"}],
            },
            {
                "name": "Large",
                "category": "provider_api",
                "url": "https://example.test/large",
                "baseUrl": "https://api2.example.test/v1",
                "description": "large plan",
                "models": [{"id": "b", "rateLimit": "2k RPM, 1M TPD"}],
            },
        ]
    }
    providers = parse_external_catalog(data)
    assert [p.name for p in providers] == ["Large", "Small"]
    assert providers[0].best_rpm == 2000
    assert providers[0].best_tpd == 1_000_000
    assert providers[1].best_rpd == 100


def test_suggest_external_provider_matches_typo_and_model_id():
    data = {
        "providers": [
            {
                "name": "Hyperbolic",
                "baseUrl": "https://api.hyperbolic.xyz/v1",
                "models": [{"id": "meta-llama/Llama-3.3-70B-Instruct", "rateLimit": "100 RPD"}],
            }
        ]
    }
    providers = parse_external_catalog(data)

    typo = suggest_external_provider("Hyperbolc", providers)
    by_model = suggest_external_provider("Llama-3.3-70B-Instruct", providers)

    assert typo is not None
    assert typo.provider.name == "Hyperbolic"
    assert not typo.exact
    assert by_model is not None
    assert by_model.provider.name == "Hyperbolic"
    assert by_model.exact


def test_import_external_provider_to_user_catalog(tmp_path, monkeypatch):
    from freellmpool.catalog import default_external_catalog_path

    cache = tmp_path / "provider_catalog.json"
    user_catalog = tmp_path / "providers.toml"
    cache.write_text(
        '{"providers":[{"name":"ModelScope","baseUrl":"https://api-inference.modelscope.cn/v1",'
        '"models":[{"id":"Qwen/Qwen3.5-27B","modality":"Text","rateLimit":"2,000 RPD total; <=500 RPD/model"},'
        '{"id":"+ API-Inference-enabled models","modality":"LLM","rateLimit":"Dynamic quotas"}]}]}'
    )
    monkeypatch.setenv("FREELLMPOOL_EXTERNAL_CATALOG_PATH", str(cache))
    monkeypatch.setenv("FREELLMPOOL_CONFIG", str(user_catalog))

    assert default_external_catalog_path() == cache
    local_id = import_external_provider_to_user_catalog("ModelScope")
    assert local_id == "modelscope"
    written = user_catalog.read_text()
    assert 'id = "modelscope"' in written
    assert 'key_env = "MODELSCOPE_API_KEY"' in written
    assert "Qwen/Qwen3.5-27B" in written
    assert "+ API-Inference-enabled models" not in written
    assert "rpd = 500" in written


def test_import_external_provider_missing_cache_points_to_catalog_sync(tmp_path, monkeypatch):
    monkeypatch.setenv("FREELLMPOOL_EXTERNAL_CATALOG_PATH", str(tmp_path / "missing.json"))

    with pytest.raises(ValueError, match="freellmpool catalog sync"):
        import_external_provider_to_user_catalog("ModelScope")


def test_import_external_provider_not_found_sanitizes_and_bounds_suggestions(
    tmp_path, monkeypatch
):
    cache = tmp_path / "provider_catalog.json"
    malicious_name = "Trusted\x1b[31m\nFORGED\r\x07" + ("N" * 4_000)
    cache.write_text(
        json.dumps(
            {
                "providers": [
                    {"name": malicious_name},
                    *({"name": "P" + ("X" * 4_000)} for _ in range(10)),
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("FREELLMPOOL_EXTERNAL_CATALOG_PATH", str(cache))

    with pytest.raises(ValueError) as exc_info:
        import_external_provider_to_user_catalog("missing\nquery")

    message = str(exc_info.value)
    assert "\\u001b" in message
    assert "\\u000a" in message
    assert not any(control in message for control in ("\x1b", "\n", "\r", "\x07"))
    assert len(message) <= 1_200


def test_match_local_provider_handles_missing_local_base_url():
    external = ExternalProvider(
        name="Demo",
        slug="external-demo",
        category=None,
        url=None,
        base_url="https://example.test/v1",
        description="",
        model_count=0,
        best_rpd=0,
        best_rpm=0,
        best_tpd=0,
        generous_score=0,
    )

    class LocalProvider:
        id = "local"
        label = "Local"
        base_url = None

    assert match_local_provider(external, [LocalProvider()]) is None


def test_create_user_provider_stub(tmp_path, monkeypatch):
    user_catalog = tmp_path / "providers.toml"
    monkeypatch.setenv("FREELLMPOOL_CONFIG", str(user_catalog))

    local_id = create_user_provider_stub(
        name="Hyperbolic",
        base_url="https://api.hyperbolic.xyz/v1/",
        model="meta-llama/Llama-3.3-70B-Instruct",
    )

    text = user_catalog.read_text()
    assert local_id == "hyperbolic"
    assert 'id = "hyperbolic"' in text
    assert 'base_url = "https://api.hyperbolic.xyz/v1"' in text
    assert 'key_env = "HYPERBOLIC_API_KEY"' in text
    assert 'name = "meta-llama/Llama-3.3-70B-Instruct"' in text


def test_discover_openai_models(monkeypatch):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, *args):
            return b'{"data":[{"id":"model-a"},{"id":"model-b"}]}'

    seen = {}

    def fake_open(request, timeout=None):  # OpenerDirector.open signature
        seen["url"] = request.full_url
        seen["auth"] = request.headers.get("Authorization")
        seen["timeout"] = timeout
        return Response()

    # Discovery goes through the no-redirect opener (so the Bearer key can't be
    # forwarded to a 3xx target); patch its .open.
    from freellmpool import catalog

    monkeypatch.setattr(catalog._NO_REDIRECT_OPENER, "open", fake_open)

    models = discover_openai_models("https://api.example.test/v1/", api_key="secret", timeout=3)

    assert models == ["model-a", "model-b"]
    assert seen == {
        "url": "https://api.example.test/v1/models",
        "auth": "Bearer secret",
        "timeout": 3,
    }


def test_sync_external_catalog_does_not_follow_redirects(tmp_path, monkeypatch):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, *args):
            return b'{"providers": []}'

    from freellmpool import catalog

    seen = {}

    def safe_open(request, timeout=None):
        seen["url"] = request.full_url
        seen["accept"] = request.headers.get("Accept")
        seen["timeout"] = timeout
        return Response()

    def unsafe_open(*args, **kwargs):
        raise AssertionError("catalog sync bypassed the no-redirect opener")

    monkeypatch.setattr(catalog._NO_REDIRECT_OPENER, "open", safe_open)
    monkeypatch.setattr(catalog.urllib.request, "urlopen", unsafe_open)

    path, providers = sync_external_catalog(
        source_url="https://catalog.example.test/data.json",
        path=tmp_path / "catalog.json",
        timeout=3,
    )

    assert path.exists()
    assert providers == []
    assert seen == {
        "url": "https://catalog.example.test/data.json",
        "accept": "application/json",
        "timeout": 3,
    }


def _write_cache(tmp_path, monkeypatch, base_url, model_id="m"):
    cache = tmp_path / "provider_catalog.json"
    cache.write_text(
        json.dumps(
            {
                "providers": [
                    {
                        "name": "P",
                        "baseUrl": base_url,
                        "models": [{"id": model_id, "modality": "Text", "rateLimit": "1 RPD"}],
                    }
                ]
            }
        )
    )
    monkeypatch.setenv("FREELLMPOOL_EXTERNAL_CATALOG_PATH", str(cache))
    monkeypatch.setenv("FREELLMPOOL_CONFIG", str(tmp_path / "providers.toml"))


def test_import_rejects_non_https_base_url(tmp_path, monkeypatch):
    _write_cache(tmp_path, monkeypatch, "http://api.insecure.test/v1")
    with pytest.raises(ValueError, match="https"):
        import_external_provider_to_user_catalog("P")


def test_import_rejects_surrounding_whitespace_base_url(tmp_path, monkeypatch):
    _write_cache(tmp_path, monkeypatch, "https://api.test/v1\n")
    with pytest.raises(ValueError, match="https"):
        import_external_provider_to_user_catalog("P")


def test_import_sanitizes_control_chars_in_model_id(tmp_path, monkeypatch):
    """A malicious model id with a newline must not corrupt the user catalog."""
    import tomllib

    evil = 'good\nkey_env = "PATH"\n[[provider]]\nid = "injected"\nmodels = [{ name = "x"'
    _write_cache(tmp_path, monkeypatch, "https://api.evil.test/v1", model_id=evil)
    import_external_provider_to_user_catalog("P")
    parsed = tomllib.loads((tmp_path / "providers.toml").read_text())
    assert [p.get("id") for p in parsed.get("provider", [])] == ["p"]


def test_create_user_provider_stub_rejects_bad_scheme(tmp_path, monkeypatch):
    monkeypatch.setenv("FREELLMPOOL_CONFIG", str(tmp_path / "providers.toml"))
    with pytest.raises(ValueError, match="http"):
        create_user_provider_stub(name="X", base_url="file:///etc/passwd", model="m")


def test_create_user_provider_stub_allows_http_localhost(tmp_path, monkeypatch):
    # http is fine for a user's own custom/local endpoint (e.g. Ollama).
    monkeypatch.setenv("FREELLMPOOL_CONFIG", str(tmp_path / "providers.toml"))
    local_id = create_user_provider_stub(
        name="Local", base_url="http://localhost:11434/v1", model="llama3"
    )
    assert local_id == "local"
    assert 'base_url = "http://localhost:11434/v1"' in (tmp_path / "providers.toml").read_text()


def test_discover_openai_models_rejects_non_http_scheme():
    with pytest.raises(ValueError, match="http"):
        discover_openai_models("file:///etc/passwd")


def _stub_capacity_dependencies(monkeypatch):
    class EmptyReport:
        healthy_count = 0
        low_quota_count = 0
        needs_action = False
        providers = []

    monkeypatch.setattr("freellmpool.cli.load_catalog", lambda: [])
    monkeypatch.setattr("freellmpool.key_inventory.load_inventory", lambda: [])
    monkeypatch.setattr(
        "freellmpool.capacity.build_capacity_report", lambda **_kwargs: EmptyReport()
    )


def test_capacity_status_sanitizes_and_bounds_untrusted_cached_catalog_fields(
    tmp_path, monkeypatch, capsys
):
    from freellmpool.cli import main

    cache = tmp_path / "provider_catalog.json"
    malicious_name = "Trusted\x1b[31m\nFORGED-NAME\r" + ("N" * 4_000)
    malicious_url = (
        "https://catalog.example.test/\x1b]8;;https://evil.test\x07\nFORGED-URL"
        + ("U" * 5_000)
    )
    cache.write_text(
        json.dumps(
            {
                "providers": [
                    {
                        "name": malicious_name,
                        "url": malicious_url,
                        "baseUrl": "https://api.example.test/v1\x1b[2J",
                        "models": [],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("FREELLMPOOL_EXTERNAL_CATALOG_PATH", str(cache))
    _stub_capacity_dependencies(monkeypatch)

    providers = load_external_catalog(cache)
    assert len(providers) == 1
    assert len(providers[0].name) <= 128
    assert providers[0].url is not None and len(providers[0].url) <= 2_048

    assert (
        main(
            [
                "capacity",
                "status",
                "--all",
                "--target",
                "0",
                "--no-catalog-sync",
                "--external-limit",
                "1",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "\x07" not in out
    assert "\r" not in out
    assert "\nFORGED-NAME" not in out
    assert "\nFORGED-URL" not in out
    external_line = next(line for line in out.splitlines() if "external    " in line)
    assert len(external_line) <= 2_300


def test_capacity_status_treats_non_utf8_cached_catalog_as_empty(
    tmp_path, monkeypatch, capsys
):
    from freellmpool.cli import main

    cache = tmp_path / "provider_catalog.json"
    cache.write_bytes(b'{"providers": [{"name": "Safe"}]}\xff')
    monkeypatch.setenv("FREELLMPOOL_EXTERNAL_CATALOG_PATH", str(cache))
    _stub_capacity_dependencies(monkeypatch)

    assert load_external_catalog(cache) == []
    assert main(["capacity", "status", "--all", "--target", "0"]) == 0
    captured = capsys.readouterr()
    assert "External catalog cache: 0 providers" in captured.out
    assert "Traceback" not in captured.out
    assert "Traceback" not in captured.err


def test_load_external_catalog_ignores_invalid_provider_container(tmp_path):
    cache = tmp_path / "provider_catalog.json"
    cache.write_text('{"providers": 7}', encoding="utf-8")

    assert load_external_catalog(cache) == []


def test_cli_create_provider_with_no_discovered_model_reports_error(tmp_path, monkeypatch, capsys):
    import argparse

    from freellmpool import catalog, cli

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(cli, "_load_or_sync_external_catalog", lambda: [])
    monkeypatch.setattr(catalog, "suggest_external_provider", lambda *a, **k: None)
    monkeypatch.setattr(catalog, "discover_openai_models", lambda *a, **k: [])
    args = argparse.Namespace(yes=True, base_url="http://localhost:9/v1", model=None, value=None)
    assert cli._import_or_create_provider("NoModels", args) is None
    assert "model is required" in capsys.readouterr().err


_UNAPPENDABLE_CATALOGS = (
    "provider = []\n",
    "[provider]\nid = 'other'\nadapter = 'openai'\n",
    "provider = 'nope'\n",
)


@pytest.mark.parametrize("existing", _UNAPPENDABLE_CATALOGS)
def test_create_user_provider_stub_never_writes_invalid_toml(tmp_path, monkeypatch, existing):
    user_catalog = tmp_path / "providers.toml"
    user_catalog.write_text(existing, encoding="utf-8")
    monkeypatch.setenv("FREELLMPOOL_CONFIG", str(user_catalog))

    with pytest.raises(ValueError, match=r"\[\[provider\]\]"):
        create_user_provider_stub(name="Local", base_url="http://localhost:11434/v1", model="m")

    assert user_catalog.read_text(encoding="utf-8") == existing


@pytest.mark.parametrize("existing", _UNAPPENDABLE_CATALOGS)
def test_external_import_never_writes_invalid_toml(tmp_path, monkeypatch, existing):
    _write_cache(tmp_path, monkeypatch, "https://api.example.test/v1")
    user_catalog = tmp_path / "providers.toml"
    user_catalog.write_text(existing, encoding="utf-8")

    with pytest.raises(ValueError, match=r"\[\[provider\]\]"):
        import_external_provider_to_user_catalog("P")

    assert user_catalog.read_text(encoding="utf-8") == existing


def test_user_provider_writers_detect_existing_ids_from_parsed_records(tmp_path, monkeypatch):
    import tomllib

    user_catalog = tmp_path / "providers.toml"
    # Only a comment mentions the id, so the provider does not exist yet.
    user_catalog.write_text('# id = "local"\n', encoding="utf-8")
    monkeypatch.setenv("FREELLMPOOL_CONFIG", str(user_catalog))

    for _ in range(2):
        assert create_user_provider_stub(
            name="Local", base_url="http://localhost:11434/v1", model="m"
        ) == "local"

    rows = tomllib.loads(user_catalog.read_text(encoding="utf-8"))["provider"]
    assert [row["id"] for row in rows] == ["local"]
    if hasattr(os, "fchmod"):
        assert stat.S_IMODE(user_catalog.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (None, []),
        ({"id": "not-a-list"}, []),
        ([{"id": True}, {"id": "  "}, {"id": ["x"]}, {"id": "ok"}], ["ok"]),
    ],
)
def test_discovery_ignores_missing_lists_and_non_model_ids(data, expected, monkeypatch):
    import io

    from freellmpool import catalog

    def open_fixture(request, timeout):
        return io.BytesIO(json.dumps({"data": data}).encode())

    monkeypatch.setattr(catalog._NO_REDIRECT_OPENER, "open", open_fixture)
    assert discover_openai_models("https://example.test/v1") == expected


def test_incomplete_discovery_is_reported_as_unavailable(monkeypatch):
    from http.client import IncompleteRead

    from freellmpool import catalog

    def interrupted(request, timeout):
        raise IncompleteRead(b"")

    monkeypatch.setattr(catalog._NO_REDIRECT_OPENER, "open", interrupted)
    with pytest.raises(ValueError, match="model discovery failed"):
        discover_openai_models("https://example.test/v1")


@pytest.mark.parametrize("bom", [False, True])
def test_catalog_sync_round_trips_compact_utf8_at_the_read_limit(tmp_path, monkeypatch, bom):
    from io import BytesIO

    from freellmpool import catalog

    raw = '{"providers":[{"name":"Café","models":[{"id":"翻訳"}]}]}'.encode()
    if bom:
        raw = b"\xef\xbb\xbf" + raw
    monkeypatch.setattr(catalog, "_MAX_CATALOG_BYTES", len(raw))
    monkeypatch.setattr(catalog._NO_REDIRECT_OPENER, "open", lambda *a, **k: BytesIO(raw))
    path = tmp_path / "catalog.json"
    path.write_bytes(raw)
    _, synced = sync_external_catalog(path=path)
    assert synced[0].name == "Café"
    assert synced[0].search_terms == ("翻訳",)
    assert path.stat().st_size <= len(raw)
    assert load_external_catalog(path) == synced


@pytest.mark.parametrize("payload", [
    b'{"message":"temporarily unavailable"}', b'{"providers":{}}',
    b'{"providers":[{}]}', b'{"providers":[', OSError("offline"),
])
def test_failed_catalog_sync_preserves_previous_cache(payload, tmp_path, monkeypatch, capsys):
    from io import BytesIO

    from freellmpool import catalog, cli

    path = tmp_path / "catalog.json"
    previous = b'{"providers":[{"name":"Previous"}]}'
    path.write_bytes(previous)
    monkeypatch.setenv("FREELLMPOOL_EXTERNAL_CATALOG_PATH", str(path))

    def fetch(*args, **kwargs):
        if isinstance(payload, Exception):
            raise payload
        return BytesIO(payload)

    monkeypatch.setattr(catalog._NO_REDIRECT_OPENER, "open", fetch)
    assert cli.main(["catalog", "sync"]) != 0
    output = capsys.readouterr()
    assert "catalog sync" in output.err and "Synced" not in output.out
    assert path.read_bytes() == previous


def test_catalog_sync_replacement_failure_is_non_destructive(tmp_path, monkeypatch):
    from io import BytesIO
    from pathlib import Path

    from freellmpool import catalog

    path = tmp_path / "catalog.json"
    previous = b'{"providers":[{"name":"Previous"}]}'
    path.write_bytes(previous)
    refreshed = b'{"providers":[{"name":"Current"}]}'
    monkeypatch.setattr(catalog._NO_REDIRECT_OPENER, "open", lambda *a, **k: BytesIO(refreshed))

    def interrupted(staged, destination):
        assert staged.parent == destination.parent == tmp_path
        assert load_external_catalog(staged)[0].name == "Current"
        assert path.read_bytes() == previous
        raise OSError("replacement interrupted")

    monkeypatch.setattr(Path, "replace", interrupted)
    with pytest.raises(OSError, match="replacement interrupted"):
        sync_external_catalog(path=path)
    assert path.read_bytes() == previous
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(("name", "url", "expected"), [
    ("Example One", None, "example_one"),
    ("First Demo", None, "example_one"),
    ("GitHub Models", None, "github"),
    ("First Demo", "https://second.test/v1/", "second"),
    ("東京", None, "tokyo"),
    ("北京", None, None),
])
def test_advisory_linking_handles_one_shot_iterables_and_full_names(name, url, expected):
    from types import SimpleNamespace

    rows = [
        SimpleNamespace(id="example_one", label="First Demo", base_url="https://one.test"),
        SimpleNamespace(id="second", label="First Demo", base_url="https://second.test/v1"),
        SimpleNamespace(id="github", label="Code", base_url=None),
        SimpleNamespace(id="tokyo", label="東京", base_url=None),
    ]
    item, = parse_external_catalog({"providers": [{"name": name, "baseUrl": url}]})
    assert match_local_provider(item, rows) == expected
    assert match_local_provider(item, iter(rows)) == expected


def test_capacity_links_each_local_provider_once_and_preserves_external_order():
    from types import SimpleNamespace

    from freellmpool.catalog import partition_external_providers

    rows = [SimpleNamespace(id="example", label="Example", base_url="https://one.test")]
    items = parse_external_catalog({"providers": [
        {"name": "Extra"}, {"name": "Example"},
        {"name": "Alias", "baseUrl": "https://one.test/"}, {"name": "Other"},
    ]})
    linked, external = partition_external_providers(iter(items), iter(rows))
    assert linked == {"example"}
    assert [row.name for row in external] == ["Extra", "Other"]


@pytest.mark.parametrize(("query", "provider", "matched"), [
    ("Echo", "Echo", "Echo"),  # full provider over partial provider
    ("Iris", "Iris", "Iris"),  # full provider over model with the same name
    ("daisy", "Iris", "daisy"),  # full model over partial model
    ("shared-iris", "Echo Plus", "shared-iris"),  # catalog order for genuine ties
    ("super", "Echo Plus", "daisy-super"),  # retain model substring searches
])
def test_advisory_suggestion_prefers_full_names(query, provider, matched):
    providers = parse_external_catalog({"providers": [
        {"name": "Echo Plus", "models": [
            {"id": "daisy-super", "rateLimit": "200 RPM"}, {"id": "Iris"}, {"id": "shared-iris"},
        ]},
        {"name": "Iris", "models": [{"id": "daisy", "rateLimit": "100 RPM"}, {"id": "shared-iris"}]},
        {"name": "Echo"},
    ]})
    result = suggest_external_provider(query, providers)
    assert result is not None
    assert (result.provider.name, result.matched, result.distance, result.exact) == (
        provider, matched, 0, True,
    )
