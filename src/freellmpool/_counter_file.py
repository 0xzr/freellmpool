"""Shared recovery for JSON counters. Called under the store's writer lock."""

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path
from typing import Any


def load_for_update(path: Path) -> dict[str, Any]:
    """Back up invalid contents before repair, without moving the active file.

    The caller atomically replaces the original only after its update is
    complete. Read, copy, or publication errors must reach the store, where
    the delta can be retained for another flush instead of losing history.
    """
    try:
        with path.open("r", encoding="utf-8-sig") as source:
            data = json.load(source)
        if isinstance(data, dict):
            return data
    except FileNotFoundError:
        return {}
    except ValueError:  # Undecodable JSON or malformed UTF-8.
        pass

    # Stage the backup so an interrupted copy cannot destroy a previous one.
    backup = tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False,
    )
    stage = Path(backup.name)
    try:
        with backup, path.open("rb") as raw:
            shutil.copyfileobj(raw, backup)
        stage.replace(path.with_suffix(path.suffix + ".corrupt"))
    finally:
        stage.unlink(missing_ok=True)
    return {}
