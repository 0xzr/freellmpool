"""Local file revisions and optional quality-routing score overlays."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any


def score_path(variable: str, default: str, env: Mapping[str, str] | None) -> Path:
    if env is None:
        # Standalone readers and capability sync must select the same
        # overlays as Pool.from_default_config, including config.toml.
        from .config import effective_env

        env = effective_env()
    override = env.get(variable) or os.environ.get(variable)
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "freellmpool" / default


def file_revision(path: Path) -> tuple[int, ...] | None:
    """Notice replacements even when a copy preserved mtime and file size."""
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def read_score_file(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except ValueError:
        # A concurrent or interrupted write can end mid-character or mid-JSON.
        return {}
    return data if isinstance(data, dict) else {}


class PartialScores(Exception):
    """Use available scores for this call, without filling the LRU."""

    def __init__(self, scores: Mapping[str, float]):
        self.scores = scores


def score_overlay(
    bundled: Path, user: Path | None, read: Callable[[Path], dict[str, float]]
) -> Mapping[str, float]:
    """Merge readable sources; a transient failure does not change a file revision."""
    table: dict[str, float] = {}
    incomplete = False
    for path in (bundled, user):
        if path is not None:
            try:
                table.update(read(path))
            except OSError:
                incomplete = True
    scores = MappingProxyType(table)
    if incomplete:
        # lru_cache stores returned values but never exceptions. Keep the
        # healthy source this time and retry both on the next cache miss.
        raise PartialScores(scores)
    return scores
