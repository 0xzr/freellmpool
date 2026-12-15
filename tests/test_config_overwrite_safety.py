"""A config or key inventory that exists but cannot be parsed is never
overwritten (it would silently drop the user's other keys and settings)."""

from __future__ import annotations

import pytest

from freellmpool.config import config_diagnostics, load_config_file
from freellmpool.key_inventory import KeyRecord, append_inventory_record, upsert_config_key

BROKEN = {
    "invalid TOML": b'[keys]\nGROQ_API_KEY = "keep-me"\nbroken =\n',
    "not UTF-8": b'[keys]\nGROQ_API_KEY = "keep-me"\n# caf\xe9\n',
}


@pytest.mark.parametrize("content", BROKEN.values(), ids=BROKEN.keys())
def test_upsert_refuses_to_overwrite_an_unreadable_config(tmp_path, content):
    path = tmp_path / "config.toml"
    path.write_bytes(content)
    with pytest.raises(ValueError, match="not readable TOML"):
        upsert_config_key("CEREBRAS_API_KEY", "new", path)
    assert path.read_bytes() == content


@pytest.mark.parametrize("content", BROKEN.values(), ids=BROKEN.keys())
def test_inventory_append_refuses_to_overwrite_an_unreadable_file(tmp_path, content):
    path = tmp_path / "keys.toml"
    path.write_bytes(content)
    with pytest.raises(ValueError, match="not readable TOML"):
        append_inventory_record(KeyRecord(provider="groq", env_var="GROQ_API_KEY"), path)
    assert path.read_bytes() == content


def test_non_utf8_config_is_a_diagnostic_not_a_crash(tmp_path):
    path = tmp_path / "config.toml"
    path.write_bytes(BROKEN["not UTF-8"])
    env = {"FREELLMPOOL_CONFIG_FILE": str(path)}
    assert load_config_file(env) == {}
    [diagnostic] = config_diagnostics(env)
    assert diagnostic["code"] == "config_encoding"
    assert "keep-me" not in repr(diagnostic)


def test_keys_add_stops_before_writing_when_inventory_is_unreadable(
    tmp_path, monkeypatch, capsys
):
    from freellmpool.cli import main

    config = tmp_path / "config.toml"
    config.write_text('[keys]\nGROQ_API_KEY = "keep-me"\n', encoding="utf-8")
    inventory = tmp_path / "keys.toml"
    inventory.write_bytes(BROKEN["invalid TOML"])
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(config))
    monkeypatch.setenv("FREELLMPOOL_KEYS_PATH", str(inventory))

    assert main(["keys", "add", "cerebras", "--value", "new", "--yes"]) == 3

    assert config.read_text(encoding="utf-8") == '[keys]\nGROQ_API_KEY = "keep-me"\n'
    assert inventory.read_bytes() == BROKEN["invalid TOML"]
    assert "not readable TOML" in capsys.readouterr().err


def test_keys_add_checks_the_inventory_layout_before_writing_the_config(
    tmp_path, monkeypatch, capsys
):
    from freellmpool.cli import main

    config = tmp_path / "config.toml"
    config.write_text('[keys]\nGROQ_API_KEY = "keep-me"\n', encoding="utf-8")
    inventory = tmp_path / "keys.toml"
    table_inventory = '[keys]\nprovider = "groq"\nenv_var = "GROQ_API_KEY"\n'
    inventory.write_text(table_inventory, encoding="utf-8")
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(config))
    monkeypatch.setenv("FREELLMPOOL_KEYS_PATH", str(inventory))

    assert main(["keys", "add", "cerebras", "--value", "new", "--yes"]) == 3

    assert config.read_text(encoding="utf-8") == '[keys]\nGROQ_API_KEY = "keep-me"\n'
    assert inventory.read_text(encoding="utf-8") == table_inventory
    assert "[[keys]]" in capsys.readouterr().err


def test_keys_add_refuses_one_file_for_config_and_inventory(tmp_path, monkeypatch, capsys):
    from freellmpool.cli import main

    config = tmp_path / "config.toml"
    config.write_text('[keys]\nGROQ_API_KEY = "keep-me"\n', encoding="utf-8")
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(config))
    monkeypatch.setenv("FREELLMPOOL_KEYS_PATH", str(config))

    assert main(["keys", "add", "cerebras", "--value", "new", "--yes"]) == 3

    assert config.read_text(encoding="utf-8") == '[keys]\nGROQ_API_KEY = "keep-me"\n'
    assert "both the config file and the key inventory" in capsys.readouterr().err


@pytest.mark.parametrize("keys_value", ["[]", '"GROQ_API_KEY"', "1"])
def test_keys_add_refuses_a_non_table_keys_entry_with_a_message(
    tmp_path, monkeypatch, capsys, keys_value
):
    from freellmpool.cli import main

    config = tmp_path / "config.toml"
    original = f"keys = {keys_value}\n"
    config.write_text(original, encoding="utf-8")
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(config))
    monkeypatch.setenv("FREELLMPOOL_KEYS_PATH", str(tmp_path / "keys.toml"))

    assert main(["keys", "add", "groq", "--value", "example", "--yes"]) == 3

    assert config.read_text(encoding="utf-8") == original
    assert "add the key to its [keys] table by hand" in capsys.readouterr().err
