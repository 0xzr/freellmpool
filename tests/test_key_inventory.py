from __future__ import annotations

import os

import pytest

from freellmpool.key_inventory import (
    KeyRecord,
    append_inventory_record,
    load_inventory,
    records_by_provider,
    redact_secrets,
    upsert_config_key,
)


def test_load_inventory_reads_records(tmp_path):
    path = tmp_path / "keys.toml"
    path.write_text(
        '[[keys]]\n'
        'provider = "groq"\n'
        'env_var = "GROQ_API_KEY"\n'
        'label = "main"\n'
        'created_at = "2026-06-05"\n'
        'commercial_allowed = true\n'
    )
    records = load_inventory(path)
    assert len(records) == 1
    assert records[0].provider == "groq"
    assert records[0].env_var == "GROQ_API_KEY"
    assert records[0].display_label == "main"
    assert records[0].commercial_allowed is True


def test_load_inventory_missing_file_is_empty(tmp_path):
    assert load_inventory(tmp_path / "missing.toml") == []


def test_records_by_provider_groups_records(tmp_path):
    path = tmp_path / "keys.toml"
    path.write_text(
        '[[keys]]\nprovider = "groq"\nenv_var = "GROQ_API_KEY"\n'
        '[[keys]]\nprovider = "groq"\nenv_var = "GROQ_API_KEY_2"\n'
        '[[keys]]\nprovider = "mistral"\nenv_var = "MISTRAL_API_KEY"\n'
    )
    grouped = records_by_provider(load_inventory(path))
    assert len(grouped["groq"]) == 2
    assert len(grouped["mistral"]) == 1


def test_redact_secrets_common_shapes():
    text = "before gsk_abcdefghijk after"
    assert redact_secrets(text) == "before [redacted] after"


def test_upsert_config_key_creates_new_file(tmp_path):
    path = tmp_path / "config.toml"

    upsert_config_key("GROQ_API_KEY", "secret", path)

    assert path.read_text() == '[keys]\nGROQ_API_KEY = "secret"\n'
    if hasattr(os, "fchmod"):
        assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_upsert_config_key_updates_keys_without_touching_other_tables(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        "[settings]\n"
        'default_provider = "groq"\n'
        "\n"
        "[keys]\n"
        'GROQ_API_KEY = "old"\n',
        encoding="utf-8",
    )

    upsert_config_key("GROQ_API_KEY", "new", path)
    upsert_config_key("CEREBRAS_API_KEY", "second", path)

    text = path.read_text()
    assert '[settings]\ndefault_provider = "groq"' in text
    assert 'GROQ_API_KEY = "new"' in text
    assert 'CEREBRAS_API_KEY = "second"' in text
    assert text.count("GROQ_API_KEY") == 1


def test_append_inventory_record_deduplicates_provider_env_pair(tmp_path):
    path = tmp_path / "keys.toml"
    record = KeyRecord(provider="groq", env_var="GROQ_API_KEY", label="main")

    append_inventory_record(record, path)
    append_inventory_record(record, path)

    records = load_inventory(path)
    assert len(records) == 1
    assert records[0].provider == "groq"
    assert records[0].env_var == "GROQ_API_KEY"
    assert records[0].label == "main"


def test_key_record_safe_notes_redacts_secrets():
    notes = "created with sk-abcdefghijk"
    record = KeyRecord(provider="groq", notes=notes)

    assert record.safe_notes() == redact_secrets(notes)
    assert "sk-abcdefghijk" not in record.safe_notes()


def test_upsert_config_key_keeps_dotted_and_colon_alias_keys(tmp_path):
    import tomllib

    path = tmp_path / "config.toml"
    original = (
        "[aliases]\n"
        '"gpt-4.1" = "p/a"\n'
        '"gpt-oss:20b" = "p/b"\n'
        "\n"
        '["odd table"]\n'
        '"key with space" = 1.5\n'
    )
    path.write_text(original, encoding="utf-8")

    upsert_config_key("GROQ_API_KEY", "secret", path)

    assert tomllib.loads(path.read_text(encoding="utf-8")) == {
        **tomllib.loads(original),
        "keys": {"GROQ_API_KEY": "secret"},
    }


@pytest.mark.parametrize(
    "original",
    [
        'mode = "wise"\n[keys]\nA = "1"\n',
        "[settings]\nports = [1, 2]\n",
        "[settings.proxy]\nhost = 'x'\n",
        "[settings]\nsince = 2026-01-01\n",
        'keys = "not a table"\n',
    ],
)
def test_upsert_config_key_refuses_structures_it_cannot_rewrite(tmp_path, original):
    path = tmp_path / "config.toml"
    path.write_text(original, encoding="utf-8")

    with pytest.raises(ValueError, match="by hand"):
        upsert_config_key("GROQ_API_KEY", "secret", path)

    assert path.read_text(encoding="utf-8") == original


def test_upsert_config_key_failure_never_truncates_the_config(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    original = '[keys]\nGROQ_API_KEY = "keep-me"\n'
    path.write_text(original, encoding="utf-8")

    def broken_dump(data):
        raise RuntimeError("serializer failed")

    monkeypatch.setattr("freellmpool.key_inventory.dump_simple_toml", broken_dump)
    with pytest.raises(RuntimeError):
        upsert_config_key("CEREBRAS_API_KEY", "new", path)

    assert path.read_text(encoding="utf-8") == original
    # No temporary file is left behind (the writers' lock file stays).
    assert [p.name for p in tmp_path.iterdir() if p.name != "config.toml.lock"] == ["config.toml"]


def test_upsert_config_key_replaces_through_a_symlink_at_0600(tmp_path):
    target = tmp_path / "dotfiles" / "config.toml"
    target.parent.mkdir()
    target.write_text('[keys]\nGROQ_API_KEY = "old"\n', encoding="utf-8")
    target.chmod(0o644)
    link = tmp_path / "config.toml"
    link.symlink_to(target)

    upsert_config_key("GROQ_API_KEY", "new", link)

    assert link.is_symlink()
    assert 'GROQ_API_KEY = "new"' in target.read_text(encoding="utf-8")
    if hasattr(os, "fchmod"):
        assert oct(target.stat().st_mode & 0o777) == "0o600"


_TWO_RECORDS = (
    "# my keys\n"
    "[[keys]]\n"
    'provider = "groq"\n'
    'env_var = "GROQ_API_KEY"\n'
    "created_at = 2026-06-05\n"
    'rotated_by = "me"\n'
    "\n"
    "[[keys]]\n"
    'provider = "cerebras"\n'
    'env_var = "CEREBRAS_API_KEY"\n'
)


def test_append_inventory_record_reads_the_inventory_once(tmp_path, monkeypatch):
    from pathlib import Path

    path = tmp_path / "keys.toml"
    path.write_text(_TWO_RECORDS, encoding="utf-8")
    real_open = Path.open
    reads = 0

    def first_read_only(self, mode="r", *args, **kwargs):
        nonlocal reads
        if self == path and "r" in mode:
            reads += 1
            if reads > 1:
                raise OSError(5, "transient read failure")
        return real_open(self, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", first_read_only)
        append_inventory_record(KeyRecord(provider="mistral", env_var="MISTRAL_API_KEY"), path)

    text = path.read_text(encoding="utf-8")
    assert text.startswith(_TWO_RECORDS)
    assert [(r.provider, r.created_at) for r in load_inventory(path)] == [
        ("groq", "2026-06-05"),
        ("cerebras", None),
        ("mistral", None),
    ]


@pytest.mark.parametrize(
    "original",
    [
        '[keys]\nprovider = "groq"\nenv_var = "GROQ_API_KEY"\n',
        'keys = [{ provider = "groq", env_var = "GROQ_API_KEY" }]\n',
        'keys = ["groq"]\n',
    ],
)
def test_append_inventory_record_refuses_layouts_it_cannot_extend(tmp_path, original):
    path = tmp_path / "keys.toml"
    path.write_text(original, encoding="utf-8")

    with pytest.raises(ValueError, match=r"\[\[keys\]\]"):
        append_inventory_record(KeyRecord(provider="mistral", env_var="MISTRAL_API_KEY"), path)

    assert path.read_text(encoding="utf-8") == original


def test_save_key_refuses_one_file_for_config_and_inventory(tmp_path):
    from freellmpool.key_inventory import save_key

    path = tmp_path / "config.toml"
    original = '[keys]\nGROQ_API_KEY = "keep-me"\n'
    path.write_text(original, encoding="utf-8")
    link = tmp_path / "keys.toml"
    link.symlink_to(path)

    for inventory in (path, link):
        with pytest.raises(ValueError, match="both the config file and the key inventory"):
            save_key(
                {"CEREBRAS_API_KEY": "new"},
                KeyRecord(provider="cerebras", env_var="CEREBRAS_API_KEY"),
                config_path=path,
                inventory_path=inventory,
            )

    assert path.read_text(encoding="utf-8") == original


def test_concurrent_save_key_runs_keep_both_keys(tmp_path, monkeypatch):
    import threading
    import tomllib

    from freellmpool import key_inventory

    pytest.importorskip("fcntl")
    config = tmp_path / "config.toml"
    inventory = tmp_path / "keys.toml"
    real_write = key_inventory._write_private
    second: list[threading.Thread] = []
    second_done = threading.Event()

    def save_second() -> None:
        key_inventory.save_key(
            {"MISTRAL_API_KEY": "m"},
            KeyRecord(provider="mistral", env_var="MISTRAL_API_KEY"),
            config_path=config,
            inventory_path=inventory,
        )
        second_done.set()

    def write_after_second_save(path, text):
        if not second:
            # The first save has read both files and prepared both texts. A
            # second save that finished now would be replaced by them.
            second.append(threading.Thread(target=save_second))
            second[0].start()
            second_done.wait(0.5)
        real_write(path, text)

    monkeypatch.setattr(key_inventory, "_write_private", write_after_second_save)
    key_inventory.save_key(
        {"GROQ_API_KEY": "g"},
        KeyRecord(provider="groq", env_var="GROQ_API_KEY"),
        config_path=config,
        inventory_path=inventory,
    )
    second[0].join(10)

    assert not second[0].is_alive()
    assert tomllib.loads(config.read_text(encoding="utf-8"))["keys"] == {
        "GROQ_API_KEY": "g",
        "MISTRAL_API_KEY": "m",
    }
    assert sorted(record.provider for record in load_inventory(inventory)) == ["groq", "mistral"]


def test_single_file_key_writers_wait_for_the_shared_lock(tmp_path, monkeypatch):
    import threading

    from freellmpool import key_inventory

    pytest.importorskip("fcntl")
    config = tmp_path / "config.toml"
    inventory = tmp_path / "keys.toml"
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(config))
    writers = [
        threading.Thread(target=upsert_config_key, args=("GROQ_API_KEY", "g", config)),
        threading.Thread(
            target=append_inventory_record,
            args=(KeyRecord(provider="groq", env_var="GROQ_API_KEY"), inventory),
        ),
    ]
    with key_inventory._keys_lock(config, inventory):
        for writer in writers:
            writer.start()
        for writer in writers:
            writer.join(0.3)
        assert not config.exists()
        assert not inventory.exists()
    for writer in writers:
        writer.join(10)

    assert 'GROQ_API_KEY = "g"' in config.read_text(encoding="utf-8")
    assert [record.provider for record in load_inventory(inventory)] == ["groq"]


def test_writers_with_different_configs_share_the_inventory_lock(tmp_path, monkeypatch):
    """Two saves to different config files but one keys.toml must not lose a record."""
    import threading
    import tomllib

    from freellmpool import key_inventory

    pytest.importorskip("fcntl")
    inventory = tmp_path / "keys.toml"
    first_config, second_config = tmp_path / "a" / "config.toml", tmp_path / "b" / "config.toml"
    real_write = key_inventory._write_private
    second: list[threading.Thread] = []
    second_done = threading.Event()

    def save_second() -> None:
        key_inventory.save_key(
            {"MISTRAL_API_KEY": "m"},
            KeyRecord(provider="mistral", env_var="MISTRAL_API_KEY"),
            config_path=second_config,
            inventory_path=inventory,
        )
        second_done.set()

    def write_after_second_save(path, text):
        if not second:
            second.append(threading.Thread(target=save_second))
            second[0].start()
            second_done.wait(0.5)
        real_write(path, text)

    monkeypatch.setattr(key_inventory, "_write_private", write_after_second_save)
    key_inventory.save_key(
        {"GROQ_API_KEY": "g"},
        KeyRecord(provider="groq", env_var="GROQ_API_KEY"),
        config_path=first_config,
        inventory_path=inventory,
    )
    second[0].join(10)

    assert not second[0].is_alive()
    assert tomllib.loads(first_config.read_text(encoding="utf-8"))["keys"] == {"GROQ_API_KEY": "g"}
    assert tomllib.loads(second_config.read_text(encoding="utf-8"))["keys"] == {"MISTRAL_API_KEY": "m"}
    assert sorted(record.provider for record in load_inventory(inventory)) == ["groq", "mistral"]


def test_inventory_append_locks_the_inventory_it_writes(tmp_path, monkeypatch):
    import threading

    from freellmpool import key_inventory

    pytest.importorskip("fcntl")
    inventory = tmp_path / "keys.toml"
    monkeypatch.setenv("FREELLMPOOL_CONFIG_FILE", str(tmp_path / "elsewhere" / "config.toml"))
    writer = threading.Thread(
        target=append_inventory_record,
        args=(KeyRecord(provider="groq", env_var="GROQ_API_KEY"), inventory),
    )
    with key_inventory._keys_lock(inventory):
        writer.start()
        writer.join(0.3)
        assert not inventory.exists()
    writer.join(10)

    assert [record.provider for record in load_inventory(inventory)] == ["groq"]


def test_key_writers_accept_a_bom_signed_config_and_inventory(tmp_path):
    import codecs
    import tomllib

    config = tmp_path / "config.toml"
    inventory = tmp_path / "keys.toml"
    config.write_text('[settings]\nlabel = "Caf\u00e9"\n[keys]\nA_KEY = "a"\n', encoding="utf-8-sig")
    inventory.write_text('[[keys]]\nprovider = "groq"\nenv_var = "GROQ_API_KEY"\n', encoding="utf-8-sig")

    assert [r.provider for r in load_inventory(inventory)] == ["groq"]
    upsert_config_key("B_KEY", "b", config)
    append_inventory_record(KeyRecord(provider="vaaya", env_var="VAAYA_API_KEY"), inventory)

    assert not config.read_bytes().startswith(codecs.BOM_UTF8)
    data = tomllib.loads(config.read_text(encoding="utf-8"))
    assert data == {"settings": {"label": "Caf\u00e9"}, "keys": {"A_KEY": "a", "B_KEY": "b"}}
    assert [r.provider for r in load_inventory(inventory)] == ["groq", "vaaya"]
