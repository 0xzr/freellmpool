"""Effective pool configuration, including explicit environment mappings."""

from __future__ import annotations

import pytest
from helpers import make_post

from freellmpool import Pool
from freellmpool.cli import main
from freellmpool.config import configured_providers, load_catalog
from freellmpool.quota import QuotaStore
from freellmpool.stats import StatsStore


def test_pool_uses_explicit_state_paths_instead_of_process_defaults(tmp_path, monkeypatch):
    other = tmp_path / "ambient"
    for setting in ("QUOTA_PATH", "STATS_PATH", "CACHE_PATH"):
        monkeypatch.setenv(f"FREELLMPOOL_{setting}", str(other / setting))
    monkeypatch.setenv("FREELLMPOOL_CACHE_MAX_ENTRIES", "120")

    env = {
        "FREELLMPOOL_CONFIG_FILE": str(tmp_path / "config.toml"),
        "FREELLMPOOL_QUOTA_PATH": str(tmp_path / "quota.json"),
        "FREELLMPOOL_STATS_PATH": str(tmp_path / "stats.json"),
        "FREELLMPOOL_HEALTH_FILE": str(tmp_path / "health.json"),
        "FREELLMPOOL_CACHE_PATH": str(tmp_path / "cache.db"),
        "FREELLMPOOL_CACHE_MAX_ENTRIES": "17",
        "FREELLMPOOL_CACHE_TTL": "60",
    }
    pool = Pool.from_default_config(env=env, post=make_post({}))
    assert pool.quota.path == tmp_path / "quota.json"
    assert pool._stats_store.path == tmp_path / "stats.json"
    assert pool._cache.path == tmp_path / "cache.db"
    assert pool._cache.max_entries == 17
    assert not other.exists()


def test_pool_uses_explicit_user_catalog_alongside_builtins(tmp_path, monkeypatch):
    monkeypatch.setenv("FREELLMPOOL_CONFIG", str(tmp_path / "unused.toml"))
    custom = tmp_path / "profiles.toml"
    custom.write_text(
        '[[provider]]\nid = "custom"\nbase_url = "https://custom.test/v1"\n'
        'auth = "none"\nmodels = [{name="custom-small"}]\n',
        encoding="utf-8",
    )
    env = {
        "FREELLMPOOL_CONFIG_FILE": str(tmp_path / "config.toml"),
        "FREELLMPOOL_CONFIG": str(custom),
        "FREELLMPOOL_QUOTA_PATH": str(tmp_path / "quota.json"),
        "FREELLMPOOL_STATS_PATH": str(tmp_path / "stats.json"),
        "FREELLMPOOL_HEALTH_FILE": str(tmp_path / "health.json"),
    }
    pool = Pool.from_default_config(env=env, post=make_post({}))
    assert "custom" in {provider.id for provider in pool.providers}
    builtin_ids = {provider.id for provider in load_catalog()}
    assert {provider.id for provider in load_catalog(env=env)} == builtin_ids | {"custom"}
    assert "custom" in {provider.id for provider in configured_providers(env=env)}
    reply = pool.ask("hello", providers=["custom"])
    assert reply.provider_id == "custom"
    pool.flush()
    assert QuotaStore(path=tmp_path / "quota.json").used("custom", "custom-small") == 1
    assert StatsStore(tmp_path / "stats.json").snapshot()["requests"] == 1


@pytest.mark.parametrize(
    ("ttl", "options", "invalid"),
    [
        ("5m", "", "FREELLMPOOL_CACHE_TTL"),
        ("inf", "", "FREELLMPOOL_CACHE_TTL"),
        ("", 'cooldown_seconds = "1 minute"', "cooldown_seconds"),
        ("", "cooldown_seconds = -3", "cooldown_seconds"),
        ("", "cache_ttl = []", "cache_ttl"),
        ("", "cache_ttl = nan", "cache_ttl"),
        ("", "cache_ttl = true", "cache_ttl"),
        ("", "cooldown_seconds = inf", "cooldown_seconds"),
    ],
)
def test_invalid_durations_do_not_break_pool_or_doctor(
    tmp_path, monkeypatch, capsys, ttl, options, invalid
):
    config = tmp_path / "config.toml"
    config.write_text(f"[settings]\n{options}\n", encoding="utf-8")
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(config))
    monkeypatch.setenv("FREELLMPOOL_CACHE_TTL", ttl)
    monkeypatch.setenv("FREELLMPOOL_CACHE_PATH", str(tmp_path / "cache.db"))
    monkeypatch.setenv("FREELLMPOOL_QUOTA_PATH", str(tmp_path / "quota.json"))
    pool = Pool.from_default_config()
    assert pool.cooldown_seconds == 60.0
    assert pool._cache is None
    assert main(["doctor"]) == 1
    output = capsys.readouterr().out
    assert "config validation: FAIL" in output
    assert invalid in output
    assert "ttl=5m" not in output and "1 minute" not in output


@pytest.mark.parametrize("broken", ["directory", "database"])
def test_unavailable_cache_is_optional_and_doctor_reports_it(
    tmp_path, monkeypatch, capsys, broken
):
    path = tmp_path / "occupied"
    path.write_text("not a database or a directory", encoding="utf-8")
    cache = path / "cache.db" if broken == "directory" else path
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(tmp_path / "config.toml"))
    monkeypatch.setenv("FREELLMPOOL_CACHE_TTL", "20")
    monkeypatch.setenv("FREELLMPOOL_CACHE_PATH", str(cache))
    monkeypatch.setenv("FREELLMPOOL_QUOTA_PATH", str(tmp_path / "quota.json"))
    events = []
    pool = Pool.from_default_config(on_event=events.append)
    assert pool._cache is None
    assert {"event": "cache_unavailable"} in events
    assert main(["doctor"]) == 1
    assert "cache_unavailable" in capsys.readouterr().out
    assert path.read_text(encoding="utf-8") == "not a database or a directory"
