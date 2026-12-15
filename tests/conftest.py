"""Shared fixtures: fake providers, env, and a fixed-clock quota store."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from freellmpool.models import Model, Provider
from freellmpool.quota import QuotaStore


@pytest.fixture(autouse=True, scope="session")
def _isolated_home(tmp_path_factory):
    """Run the suite against an empty home directory, as CI does.

    Every default state path (config.toml, keys, quota, stats, route health,
    cache) lives under ``~/.config/freellmpool``. Without this, a test that
    builds a Pool without its own store reads the developer's real keys and
    writes test counters into their real quota file. Tests that need a
    specific home still set ``HOME`` themselves.
    """
    import os

    home = tmp_path_factory.mktemp("home")
    patch = pytest.MonkeyPatch()
    patch.setenv("HOME", str(home))
    patch.delenv("XDG_CONFIG_HOME", raising=False)
    for name in list(os.environ):
        if name.startswith("FREELLMPOOL_"):
            patch.delenv(name)
    yield home
    patch.undo()


@pytest.fixture
def providers() -> list[Provider]:
    return [
        Provider(
            id="alpha",
            label="Alpha",
            adapter="openai",
            base_url="https://alpha.test/v1",
            key_env="ALPHA_KEY",
            models=(Model("alpha-small", rpd=2), Model("alpha-big", rpd=0)),
        ),
        Provider(
            id="beta",
            label="Beta",
            adapter="openai",
            base_url="https://beta.test/v1",
            key_env="BETA_KEY",
            models=(Model("beta-1", rpd=0),),
        ),
        Provider(
            id="gee",
            label="Gee",
            adapter="gemini",
            base_url="https://gee.test/v1beta",
            key_env="GEE_KEY",
            models=(Model("gee-flash", rpd=0),),
        ),
        Provider(
            id="free",
            label="Keyless",
            adapter="openai",
            base_url="https://free.test/v1",
            auth="none",
            models=(Model("free-1", rpd=0),),
        ),
    ]


@pytest.fixture
def env() -> dict[str, str]:
    return {"ALPHA_KEY": "a", "BETA_KEY": "b", "GEE_KEY": "g"}


@pytest.fixture
def quota(tmp_path) -> QuotaStore:
    clock = lambda: datetime(2026, 6, 2, 12, 0, tzinfo=UTC)  # noqa: E731
    return QuotaStore(path=tmp_path / "quota.json", clock=clock)
