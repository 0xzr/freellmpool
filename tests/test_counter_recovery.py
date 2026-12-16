"""Counter recovery must retain the source and pending changes until publication."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from freellmpool.quota import QuotaStore
from freellmpool.stats import StatsStore


@pytest.mark.parametrize("kind", ["quota", "stats"])
@pytest.mark.parametrize("stage", ["archive", "save"])
def test_interrupted_recovery_never_discards_original_or_pending_delta(
    tmp_path, monkeypatch, kind, stage,
):
    path = tmp_path / f"{kind}.json"
    archive = path.with_suffix(".json.corrupt")
    earlier = b"older backup"
    archive.write_bytes(earlier)
    interrupted = b'{"requests": 8, "prompt_tokens":'
    path.write_bytes(interrupted)
    factory = QuotaStore if kind == "quota" else StatsStore
    store = factory(
        path, clock=lambda: datetime(2026, 6, 1, tzinfo=UTC),
        flush_every=1, flush_interval=60,
    )
    key = "example::model" if kind == "quota" else "requests"
    original_replace = Path.replace

    def unavailable(source, destination):
        if destination == archive:
            raise OSError("backup destination temporarily unavailable")
        return original_replace(source, destination)

    def failed_save():
        raise OSError("could not publish repaired counters")

    try:
        with monkeypatch.context() as patch:
            if stage == "archive":
                patch.setattr(Path, "replace", unavailable)
            else:
                patch.setattr(store, "_save", failed_save)
            if kind == "quota":
                store.record("example", "model", 2)
            else:
                store.add(requests=2)
            assert path.read_bytes() == interrupted
            assert archive.read_bytes() == (earlier if stage == "archive" else interrupted)
            assert store.snapshot()[key] == 2
            assert not list(tmp_path.glob("*.tmp"))
    finally:
        store.flush()
    assert archive.read_bytes() == interrupted
    assert store.snapshot()[key] == 2
    assert factory(path, clock=lambda: datetime(2026, 6, 1, tzinfo=UTC)).snapshot()[key] == 2


def test_interrupted_counter_copy_preserves_previous_archive_and_active_file(
    tmp_path, monkeypatch,
):
    from freellmpool import _counter_file

    path = tmp_path / "stats.json"
    archived = path.with_suffix(".json.corrupt")
    archived.write_bytes(b"earlier backup")
    raw = b'{"requests":'
    path.write_bytes(raw)
    store = StatsStore(path, flush_every=1, flush_interval=60)

    def interrupted(source, destination):
        destination.write(source.read(4))
        raise OSError("interrupted backup")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(_counter_file.shutil, "copyfileobj", interrupted)
            store.add(requests=1)
        assert path.read_bytes() == raw
        assert archived.read_bytes() == b"earlier backup"
        assert not list(tmp_path.glob("*.tmp"))
        assert store.snapshot()["requests"] == 1
    finally:
        store.flush()
    assert archived.read_bytes() == raw
    assert StatsStore(path).snapshot()["requests"] == 1
