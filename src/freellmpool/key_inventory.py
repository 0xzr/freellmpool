"""Safe local inventory of manually-created provider keys.

The inventory is metadata only by default: it tracks which provider keys exist,
where they live (env var name), optional dates and notes. Secret values should
stay in env vars, config.toml, a shell profile, or a real secret manager.
"""

from __future__ import annotations

import contextlib
import os
import re
import tempfile
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from .toml_utils import dump_simple_toml, toml_escape

try:
    import fcntl  # POSIX advisory file locks
except ImportError:  # pragma: no cover - non-POSIX (Windows)
    fcntl = None  # type: ignore[assignment]

_SECRET_PATTERNS = [
    re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"\bsk-or-[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"\bgsk_[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"\bcsk-[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"\bnvapi-[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9_]{8,}\b"),
    re.compile(r"\bAIza[A-Za-z0-9_\-]{8,}\b"),
]


def redact_secrets(text: str) -> str:
    """Return text with common API-key shapes redacted."""
    redacted = text
    for pattern in _SECRET_PATTERNS:
        redacted = pattern.sub("[redacted]", redacted)
    return redacted


def default_inventory_path() -> Path:
    override = os.environ.get("FREELLMPOOL_KEYS_PATH")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "freellmpool" / "keys.toml"


@dataclass(frozen=True)
class KeyRecord:
    provider: str
    env_var: str | None = None
    label: str | None = None
    created_at: str | None = None
    expires_at: str | None = None
    commercial_allowed: bool | None = None
    notes: str | None = None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> KeyRecord:
        return cls(
            provider=str(row.get("provider", "")).strip(),
            env_var=_optional_str(row.get("env_var")),
            label=_optional_str(row.get("label")),
            created_at=_optional_date(row.get("created_at")),
            expires_at=_optional_date(row.get("expires_at")),
            commercial_allowed=_optional_bool(row.get("commercial_allowed")),
            notes=_optional_str(row.get("notes")),
        )

    @property
    def display_label(self) -> str:
        return self.label or self.env_var or self.provider

    def safe_notes(self) -> str | None:
        if self.notes is None:
            return None
        return redact_secrets(self.notes)


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _optional_bool(value: Any) -> bool | None:
    if value is None:
        return None
    return bool(value)


def _optional_date(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    return text or None


def load_inventory(path: Path | None = None) -> list[KeyRecord]:
    """Load [[keys]] records from TOML. Missing or invalid files return []."""
    path = path or default_inventory_path()
    try:
        data = tomllib.loads(path.read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError, RecursionError):  # TOMLDecodeError and bad UTF-8 are ValueErrors
        return []
    records = []
    for row in data.get("keys", []):
        if not isinstance(row, dict):
            continue
        record = KeyRecord.from_row(row)
        if record.provider:
            records.append(record)
    return records


def records_by_provider(records: list[KeyRecord]) -> dict[str, list[KeyRecord]]:
    grouped: dict[str, list[KeyRecord]] = {}
    for record in records:
        grouped.setdefault(record.provider, []).append(record)
    return grouped


def default_config_path() -> Path:
    """Return the config.toml path used for [keys] values.

    FREELLMPOOL_CONFIG_FILE points to config.toml. FREELLMPOOL_CONFIG is reserved
    for the user provider catalog, matching freellmpool.config.
    """
    override = os.environ.get("FREELLMPOOL_CONFIG_FILE")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "freellmpool" / "config.toml"


def _write_private(path: Path, text: str) -> None:
    """Replace ``path`` (or the file it links to) with ``text`` atomically.

    The new contents go to a private (0600) temporary file in the same
    directory first, so a failure never leaves the original truncated and the
    secret bytes never exist at a wider mode.
    """
    target = Path(os.path.realpath(path))
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp_name)
        raise


@contextlib.contextmanager
def _keys_lock(*paths: Path) -> Iterator[None]:
    """Hold the cross-process lock of every file a key writer replaces.

    Writers read config.toml and keys.toml, change them and replace them, so
    two writers of one file must take turns or one would replace the other's
    change, even when their other files differ. Each lock file sits next to
    the real file it guards, and they are taken in sorted order so two
    writers never wait on each other's second lock.
    """
    if fcntl is None:
        yield
        return
    with contextlib.ExitStack() as stack:
        for target in sorted({Path(os.path.realpath(path)) for path in paths}):
            target.parent.mkdir(parents=True, exist_ok=True)
            handle = stack.enter_context(open(target.with_name(target.name + ".lock"), "a"))
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)  # released when the file closes
        yield


def read_existing_toml(path: Path) -> tuple[str, dict[str, Any]]:
    """Read and parse a file we are about to rewrite: ("", {}) if it does not
    exist, and a ValueError if it exists but cannot be read, so it is never
    overwritten. A leading UTF-8 BOM (some Windows editors add one) is dropped,
    as the config loader drops it, so the rewrite is plain UTF-8."""
    try:
        text = path.read_bytes().decode("utf-8-sig")
        return text, tomllib.loads(text)
    except FileNotFoundError:
        return "", {}
    except (OSError, ValueError, RecursionError):  # TOMLDecodeError and bad UTF-8 are ValueErrors
        raise ValueError(
            f"{path} exists but is not readable TOML; fix it or move it aside, then retry"
        ) from None


def upsert_config_key(env_var: str, value: str, path: Path | None = None) -> Path:
    """Write one [keys] value to config.toml and return the path.

    This small writer keeps every table of string, number and boolean values,
    but not comments, and refuses a file it could not rewrite unchanged. It is
    used by the interactive CLI helper.
    """
    path = path or default_config_path()
    with _keys_lock(path):
        _write_private(path, _config_with_keys(path, {env_var: value}))
    return path


def _config_with_keys(path: Path, values: dict[str, str]) -> str:
    _text, data = read_existing_toml(path)
    keys = data.get("keys", {})
    if isinstance(keys, dict) and all(isinstance(table, dict) for table in data.values()):
        data["keys"] = {**keys, **values}
        text = dump_simple_toml(data)
        with contextlib.suppress(tomllib.TOMLDecodeError):
            if tomllib.loads(text) == data:
                return text
    raise ValueError(
        f"{path} uses TOML that keys add cannot rewrite unchanged (for example "
        "nested tables, arrays or dates); add the key to its [keys] table by hand"
    )


def append_inventory_record(record: KeyRecord, path: Path | None = None) -> Path:
    """Append a metadata record to keys.toml unless the same provider/env exists."""
    path = path or default_inventory_path()
    with _keys_lock(path):
        text = _inventory_with_record(path, record)
        if text is not None:
            _write_private(path, text)
    return path


def save_key(
    values: dict[str, str],
    record: KeyRecord,
    *,
    config_path: Path | None = None,
    inventory_path: Path | None = None,
) -> tuple[Path, Path]:
    """Write key values to config.toml and their metadata record to keys.toml.

    Both files are read once and their new text prepared before either is
    replaced, so an unreadable or unfamiliar file stops with nothing written.
    The locks of both files are held from the reads to the last replacement.
    """
    config_path = config_path or default_config_path()
    inventory_path = inventory_path or default_inventory_path()
    if _same_file(config_path, inventory_path):
        raise ValueError(
            f"{config_path} is both the config file and the key inventory; "
            "point FREELLMPOOL_KEYS_PATH at a separate keys.toml"
        )
    with _keys_lock(config_path, inventory_path):
        config_text = _config_with_keys(config_path, values)
        inventory_text = _inventory_with_record(inventory_path, record)
        _write_private(config_path, config_text)
        if inventory_text is not None:
            _write_private(inventory_path, inventory_text)
    return config_path, inventory_path


def _same_file(first: Path, second: Path) -> bool:
    try:
        return os.path.samefile(first, second)
    except OSError:  # one of them does not exist yet
        return os.path.realpath(first) == os.path.realpath(second)


def _inventory_with_record(path: Path, record: KeyRecord) -> str | None:
    """keys.toml text with ``record`` appended, or None when it is already there.

    The file is parsed once, strictly. Anything but ``[[keys]]`` records, or
    an append that would not parse back to those records plus the new one, is
    refused instead of rewritten without the user's records.
    """
    text, data = read_existing_toml(path)
    rows = data.get("keys", [])
    if isinstance(rows, list) and all(isinstance(row, dict) for row in rows):
        for row in rows:
            known = KeyRecord.from_row(row)
            if (known.provider, known.env_var) == (record.provider, record.env_var):
                return None
        block = _dump_inventory([record])
        separator = "" if not text else ("\n" if text.endswith("\n") else "\n\n")
        updated = text + separator + block
        expected = {**data, "keys": [*rows, *tomllib.loads(block)["keys"]]}
        with contextlib.suppress(tomllib.TOMLDecodeError):
            if tomllib.loads(updated) == expected:
                return updated
    raise ValueError(
        f"{path} does not hold its records as [[keys]] entries; "
        "fix it or move it aside, then retry"
    )


def _dump_inventory(records: list[KeyRecord]) -> str:
    chunks = []
    for record in records:
        lines = ["[[keys]]", f'provider = "{toml_escape(record.provider)}"']
        for name in ("env_var", "label", "created_at", "expires_at", "notes"):
            value = getattr(record, name)
            if value:
                lines.append(f'{name} = "{toml_escape(value)}"')
        if record.commercial_allowed is not None:
            lines.append(f"commercial_allowed = {str(record.commercial_allowed).lower()}")
        chunks.append("\n".join(lines))
    return "\n\n".join(chunks) + ("\n" if chunks else "")
