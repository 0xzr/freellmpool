"""The config cache must parse exactly the bytes its cache key was computed from."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from freellmpool.config import known_aliases, load_catalog, load_config_file

_CATALOG = (
    "[[provider]]\n"
    'id = "p"\nbase_url = "https://api.example.test/v1"\n'
    'models = [{{ name = "{model}" }}]\n'
)


def _replace_after_first_read(monkeypatch: pytest.MonkeyPatch, path: Path, text: str) -> None:
    """Atomically swap ``path`` to ``text`` right after the next read of it returns."""
    target = path.resolve()
    real_read_bytes = Path.read_bytes
    swapped = []

    def read_bytes(self: Path) -> bytes:
        data = real_read_bytes(self)
        if self == target and not swapped:
            swapped.append(True)
            staged = path.with_name(path.name + ".new")
            staged.write_text(text, encoding="utf-8")
            os.replace(staged, path)
        return data

    monkeypatch.setattr(Path, "read_bytes", read_bytes)


def test_config_replaced_mid_load_is_not_cached_under_the_old_content(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    first = '[settings]\nvalue = "A"\n'
    path.write_text(first, encoding="utf-8")
    env = {"FREELLMPOOL_CONFIG_FILE": str(path)}

    _replace_after_first_read(monkeypatch, path, '[settings]\nvalue = "B"\n')
    assert load_config_file(env)["settings"]["value"] == "A"  # the bytes that were read
    assert load_config_file(env)["settings"]["value"] == "B"

    path.write_text(first, encoding="utf-8")  # the A content comes back
    assert load_config_file(env)["settings"]["value"] == "A"


def test_alias_discovery_uses_the_same_config_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    first = '[aliases]\n"alpha-model" = "auto"\n'
    path.write_text(first, encoding="utf-8")
    env = {"FREELLMPOOL_CONFIG_FILE": str(path)}

    _replace_after_first_read(monkeypatch, path, '[aliases]\n"beta-model" = "auto"\n')
    assert "alpha-model" in known_aliases(env)
    assert "beta-model" in known_aliases(env)

    path.write_text(first, encoding="utf-8")
    aliases = known_aliases(env)
    assert "alpha-model" in aliases
    assert "beta-model" not in aliases


def test_catalog_replaced_mid_load_is_not_cached_under_the_old_content(tmp_path, monkeypatch):
    path = tmp_path / "providers.toml"
    first = _CATALOG.format(model="model-a")
    path.write_text(first, encoding="utf-8")

    _replace_after_first_read(monkeypatch, path, _CATALOG.format(model="model-b"))
    assert load_catalog(path)[0].models[0].name == "model-a"
    assert load_catalog(path)[0].models[0].name == "model-b"

    path.write_text(first, encoding="utf-8")
    assert load_catalog(path)[0].models[0].name == "model-a"


def test_non_table_aliases_do_not_break_alias_discovery(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("aliases = 5\n", encoding="utf-8")
    assert "gpt-4o-mini" in known_aliases({"FREELLMPOOL_CONFIG_FILE": str(path)})


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_settings_aliases_and_custom_catalog_keep_utf8_editor_changes(tmp_path, encoding):
    from freellmpool.config import config_diagnostics, resolve_alias

    config = tmp_path / "config.toml"
    catalog = tmp_path / "providers.toml"
    env = {"FREELLMPOOL_CONFIG_FILE": str(config), "FREELLMPOOL_CONFIG": str(catalog)}
    config.write_text(
        '[aliases]\ndraft = "p/blue"\n[settings]\nlabel = "Café\ufeff"\n',
        encoding=encoding, newline="\r\n",
    )
    catalog.write_text(_CATALOG.format(model="blue"), encoding=encoding, newline="\r\n")

    assert resolve_alias("draft", env) == "p/blue"
    assert "draft" in known_aliases(env)
    assert load_config_file(env)["settings"]["label"] == "Café\ufeff"
    assert not config_diagnostics(env)
    assert [p.models[0].name for p in load_catalog(catalog) if p.id == "p"] == ["blue"]

    # Keep the real syntax location instead of diagnosing the file signature.
    config.write_text("[settings]\nvalue = ?\n", encoding=encoding)
    error = config_diagnostics(env)[0]
    assert error["code"] == "toml_syntax" and error["line"] == 2
