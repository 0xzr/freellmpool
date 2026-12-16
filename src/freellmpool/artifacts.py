"""Append-only run records and deterministic report paths."""

from __future__ import annotations

import codecs
import contextlib
import json
import os
import re
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from io import BufferedReader
from pathlib import Path
from typing import Any

from ._file_cache import file_revision
from ._locking import storage_lock

_WIDE_BOMS = (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE, codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)
RUN_RECORD_SCHEMA_VERSION = "1.0.0"
RUN_RECORD_KINDS = frozenset({"ask", "second-opinion", "battle", "recipe", "job"})

_GENERATED_ID = re.compile(r"[0-9]{8}T[0-9]{6}Z-([0-9]{4,20})")
_ID_FIELD = re.compile(r'"run_id"\s*:\s*"' + _GENERATED_ID.pattern + r'"')
_SAFE_RUN_ID = re.compile(r"^[A-Za-z0-9_.-]+$")


class RunRecordError(ValueError):
    """Raised when a run record cannot be parsed or written safely."""


@dataclass(frozen=True)
class RunRecord:
    """Versioned local record for reportable freellmpool runs."""

    run_id: str
    kind: str
    created_at: str
    title: str
    prompt: str = ""
    output: str = ""
    status: str = "completed"
    provider_id: str | None = None
    model: str | None = None
    role: str | None = None
    profile: str | None = None
    recipe: str | None = None
    usage: Mapping[str, Any] = field(default_factory=dict)
    items: tuple[dict[str, Any], ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RunRecord:
        version = data.get("schema_version")
        if version != RUN_RECORD_SCHEMA_VERSION:
            raise RunRecordError(f"unsupported run record schema version: {version!r}")
        kind = str(data.get("kind", ""))
        run_id = str(data.get("run_id", ""))
        _validate_identity(kind, run_id)
        items = data.get("items", ())
        if not isinstance(items, list | tuple):
            raise RunRecordError("run record items must be a list")
        clean_items: list[dict[str, Any]] = []
        for item in items:
            if isinstance(item, Mapping):
                clean_items.append(dict(item))
        usage = data.get("usage", {})
        metadata = data.get("metadata", {})
        return cls(
            run_id=run_id,
            kind=kind,
            created_at=str(data.get("created_at", "")),
            title=str(data.get("title", kind)),
            prompt=str(data.get("prompt", "")),
            output=str(data.get("output", "")),
            status=str(data.get("status", "completed")),
            provider_id=_optional_str(data.get("provider_id")),
            model=_optional_str(data.get("model")),
            role=_optional_str(data.get("role")),
            profile=_optional_str(data.get("profile")),
            recipe=_optional_str(data.get("recipe")),
            usage=dict(usage) if isinstance(usage, Mapping) else {},
            items=tuple(clean_items),
            metadata=dict(metadata) if isinstance(metadata, Mapping) else {},
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": RUN_RECORD_SCHEMA_VERSION,
            "run_id": self.run_id,
            "kind": self.kind,
            "created_at": self.created_at,
            "title": self.title,
            "prompt": self.prompt,
            "output": self.output,
            "status": self.status,
            "provider_id": self.provider_id,
            "model": self.model,
            "role": self.role,
            "profile": self.profile,
            "recipe": self.recipe,
            "usage": dict(self.usage),
            "items": [dict(item) for item in self.items],
            "metadata": dict(self.metadata),
        }

    @property
    def label(self) -> str:
        if self.recipe:
            return f"{self.kind}:{self.recipe}"
        if self.provider_id and self.model:
            return f"{self.provider_id}/{self.model}"
        return self.kind


class RunRecordStore:
    """JSONL-backed run-record store.

    Writes are append-only. Reads ignore malformed records and replay valid
    records in file order, so "last" is defined by append order rather than a
    mutable pointer file or report-file mtimes.
    """

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        reports_dir: Path | str | None = None,
        clock: Callable[[], datetime] | None = None,
    ):
        self.path = Path(path).expanduser() if path is not None else default_run_records_path()
        self.reports_dir = (
            Path(reports_dir).expanduser() if reports_dir is not None else default_reports_dir()
        )
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.Lock()
        self._sequence_revision: tuple[int, ...] | None = None
        self._sequence = 0

    def append_new(
        self,
        *,
        kind: str,
        title: str,
        prompt: str = "",
        output: str = "",
        status: str = "completed",
        provider_id: str | None = None,
        model: str | None = None,
        role: str | None = None,
        profile: str | None = None,
        recipe: str | None = None,
        usage: Mapping[str, Any] | None = None,
        items: Iterable[Mapping[str, Any]] = (),
        metadata: Mapping[str, Any] | None = None,
    ) -> RunRecord:
        if kind not in RUN_RECORD_KINDS:
            raise RunRecordError(f"unsupported run record kind: {kind!r}")
        with self._lock, self._file_lock():
            sequence = self._next_sequence_locked()
            now = self._clock().astimezone(UTC)
            run_id = f"{now:%Y%m%dT%H%M%SZ}-{sequence:04d}"
            record = RunRecord(
                run_id=run_id,
                kind=kind,
                created_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                title=title,
                prompt=prompt,
                output=output,
                status=status,
                provider_id=provider_id,
                model=model,
                role=role,
                profile=profile,
                recipe=recipe,
                usage=dict(usage or {}),
                items=tuple(dict(item) for item in items),
                metadata=dict(metadata or {}),
            )
            self._append_locked(record)
            self._sequence = sequence
            self._sequence_revision = file_revision(self.path)
            return record

    def append(self, record: RunRecord) -> RunRecord:
        # Imported records must be readable by the same store after restart.
        _validate_identity(record.kind, record.run_id)
        with self._lock, self._file_lock():
            self._append_locked(record)
        return record

    def records(self, *, strict: bool = False) -> list[RunRecord]:
        """Valid records in append order. ``strict=True`` raises ``OSError`` when
        the file exists but cannot be read, instead of reporting no records."""
        return _read_records(self.path, strict=strict)

    def recent(self, limit: int = 20, *, strict: bool = False) -> list[RunRecord]:
        return _read_records(self.path, limit=limit, strict=strict)

    def last(self, *, strict: bool = False) -> RunRecord | None:
        records = self.recent(1, strict=strict)
        return records[0] if records else None

    def latest_matching(
        self, match: Callable[[RunRecord], bool], *, strict: bool = False
    ) -> RunRecord | None:
        """Search newest-first, stopping at the first matching valid record."""
        records = _read_records(self.path, limit=1, match=match, strict=strict)
        return records[0] if records else None

    def get(self, run_id: str, *, strict: bool = False) -> RunRecord | None:
        # Preserve first-match behavior even for duplicated imported IDs.
        records = _read_records(self.path, run_id=run_id, strict=strict)
        return records[0] if records else None

    def report_path(self, run_id: str, fmt: str) -> Path:
        return report_path(run_id, fmt, reports_dir=self.reports_dir)

    def _next_sequence_locked(self) -> int:
        # Reuse the high-water mark only under the writer lock and while the
        # file is unchanged. Another writer, replacement or truncation forces
        # a fresh scan. Invalid nonblank lines still reserve their positions.
        revision = file_revision(self.path)
        if revision is not None and revision == self._sequence_revision:
            return self._sequence + 1

        count = highest = 0
        try:
            # Keep the fast text scan for native logs. Editor-restored
            # UTF-16/32 rows need the same boundaries as report lookup.
            with self.path.open("r", encoding="utf-8", errors="surrogateescape", newline="\n") as fh:
                lines: Iterable[str] = fh
                if isinstance(fh.buffer, BufferedReader) and fh.buffer.peek(4).startswith(_WIDE_BOMS):
                    lines = (
                        raw.decode("utf-8", errors="surrogateescape")
                        for raw in _record_lines(fh.buffer)
                    )
                for line in lines:
                    if not line or line.isspace():
                        continue
                    count += 1
                    # Common case: the generated sequence is covered by the
                    # physical row count. Avoid decoding long prompts/outputs.
                    field_match = _ID_FIELD.search(line)
                    if (
                        field_match is not None
                        and int(field_match[1]) <= count
                        and line.find('"run_id"', field_match.end()) < 0
                    ):
                        continue
                    try:
                        data = _decode_record_line(line.encode("utf-8", errors="surrogateescape"))
                    except ValueError:
                        continue
                    if isinstance(data, dict):
                        match = _GENERATED_ID.fullmatch(str(data.get("run_id", "")))
                        if match:
                            highest = max(highest, int(match[1]))
        except FileNotFoundError:
            pass
        return max(count, highest) + 1

    def _append_locked(self, record: RunRecord) -> None:
        try:
            encoded = json.dumps(record.to_dict(), sort_keys=True, allow_nan=False)
        except (ValueError, TypeError) as exc:
            raise RunRecordError("run record is not JSON serializable") from exc
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            prefix = "\n" if lacks_final_newline(self.path) else ""
            fh.write(prefix + encoded + "\n")

    def _file_lock(self) -> contextlib.AbstractContextManager[None]:
        return storage_lock(self.path, open)


def default_data_dir() -> Path:
    override = os.environ.get("FREELLMPOOL_DATA_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "freellmpool"


def default_run_records_path() -> Path:
    override = os.environ.get("FREELLMPOOL_RUN_RECORDS_PATH")
    if override:
        return Path(override).expanduser()
    return default_data_dir() / "run_records.jsonl"


def default_reports_dir() -> Path:
    override = os.environ.get("FREELLMPOOL_REPORT_DIR") or os.environ.get(
        "FREELLMPOOL_REPORTS_DIR"
    )
    if override:
        return Path(override).expanduser()
    return default_data_dir() / "reports"


def report_path(run_id: str, fmt: str, *, reports_dir: Path | str | None = None) -> Path:
    if not is_safe_run_id(run_id):
        raise RunRecordError(f"unsafe run id: {run_id!r}")
    suffix = _suffix_for_format(fmt)
    root = Path(reports_dir).expanduser() if reports_dir is not None else default_reports_dir()
    return root / f"{run_id}.{suffix}"


def _validate_identity(kind: str, run_id: str) -> None:
    if kind not in RUN_RECORD_KINDS:
        raise RunRecordError(f"unsupported run record kind: {kind!r}")
    if not is_safe_run_id(run_id):
        raise RunRecordError(f"unsafe run id: {run_id!r}")


def is_safe_run_id(run_id: str) -> bool:
    return bool(run_id and _SAFE_RUN_ID.fullmatch(run_id) and "/" not in run_id and "\\" not in run_id)


def _suffix_for_format(fmt: str) -> str:
    normalized = fmt.lower().lstrip(".")
    if normalized in {"md", "markdown"}:
        return "md"
    if normalized in {"html", "htm"}:
        return "html"
    raise RunRecordError(f"unsupported report format: {fmt!r}")


def lacks_final_newline(path: Path) -> bool:
    """True when the non-empty JSONL file at ``path`` ends mid-line.

    A write cut short (a crash, a full disk) leaves a last line with no
    newline. An object appended straight after it would join that line, and
    readers would drop both as one malformed line, so appenders start a new
    line first. The fragment itself stays (the file is append-only) and is
    skipped on read. A tail that cannot be read counts as unterminated: the
    worst case is a blank line, which readers skip.
    """
    try:
        with path.open("rb") as tail:
            if tail.seek(0, os.SEEK_END) == 0:
                return False
            tail.seek(-1, os.SEEK_END)
            return tail.read(1) != b"\n"
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _record_lines(fh: BufferedReader, *, reverse: bool = False) -> Iterator[bytes]:
    """Preserve a signed UTF-16/32 prefix followed by ordinary UTF-8 appends."""
    header = fh.read(4)
    fh.seek(0)
    spans: list[tuple[int, int]] = []
    if header.startswith(_WIDE_BOMS):
        width = 4 if header in (codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE) else 2
        little = header.startswith(codecs.BOM_UTF16_LE)
        zeros = b"\0" * (width - 1)
        # A UTF-8 append starts with ASCII JSON, never a partial wide code
        # unit. Keep only offsets when scanning towards a reverse lookup.
        while b"\0" in header:
            start = fh.tell()
            row = bytearray()
            while part := fh.readline():
                row.extend(part)
                if not part.endswith(b"\n"):
                    break
                # A byte 0x0A inside e.g. 上 or 😊 is not a line break.
                if not little and len(row) % width == 0 and row.endswith(zeros + b"\n"):
                    break
                pos = fh.tell()
                ahead = fh.read(4)
                fh.seek(pos)
                if little and len(row) % width == 1 and ahead.startswith(zeros):
                    row.extend(fh.read(width - 1))
                    break
                # Appending after an unterminated import inserts a native
                # separator, not an encoded wide newline.
                if ahead.startswith(b'{"') and b"\0" not in ahead:
                    # The same byte sequence can occur in wide text. A
                    # complete record must end at a code-unit boundary.
                    size = 2 if row.endswith(b"\r\n") else 1
                    if (len(row) - size) % width == 0 and row[:-size].rstrip(b"\0 \t\r").endswith(b"}"):
                        del row[-size:]
                        break
            if not row:
                break
            if reverse:
                spans.append((start, len(row)))
            else:
                yield bytes(row)
            pos = fh.tell()
            header = fh.read(4)
            fh.seek(pos)
    if reverse:
        yield from _reverse_lines(fh, start=fh.tell())
        for start, size in reversed(spans):
            fh.seek(start)
            yield fh.read(size)
    else:
        yield from fh


def _reverse_lines(fh: BufferedReader, *, start: int = 0) -> Iterator[bytes]:
    """Read newest lines first without decoding an entire JSONL history.

    Split on bytes so a chunk boundary in a UTF-8 character is harmless.
    Keep long lines as fragments, joining once rather than copying every block.
    """
    end = fh.seek(0, os.SEEK_END)
    fragments: list[bytes] = []
    while end > start:
        size = min(end - start, 64 * 1024)
        end -= size
        fh.seek(end)
        lines = fh.read(size).split(b"\n")
        fragments.append(lines.pop())
        if lines:
            yield b"".join(reversed(fragments))
            fragments = [lines[0]]
            yield from reversed(lines[1:])
    if fragments:
        yield b"".join(reversed(fragments))


def _decode_record_line(raw: bytes) -> Any:
    """Honor JSON's encoding detection, including records saved with a BOM."""
    try:
        return json.loads(raw)
    except UnicodeDecodeError:
        # Appending after a complete UTF-16/32 record adds one ASCII LF.
        # Binary forward iteration includes it; the reverse reader doesn't.
        if raw.endswith(b"\n") and b"\x00" in raw:
            return json.loads(raw[:-1])
        raise


def _read_records(
    path: Path,
    *,
    limit: int = 0,
    run_id: str | None = None,
    strict: bool = False,
    match: Callable[[RunRecord], bool] | None = None,
) -> list[RunRecord]:
    rows: list[RunRecord] = []
    try:
        with path.open("rb") as fh:
            lines = _record_lines(fh, reverse=limit > 0)
            for line in lines:
                if not line or line.isspace():
                    continue
                try:
                    data = _decode_record_line(line)
                    if not isinstance(data, dict):
                        continue
                    if run_id is not None and str(data.get("run_id", "")) != run_id:
                        continue
                    record = RunRecord.from_dict(data)
                except ValueError:  # invalid JSON, torn UTF-8, or unsupported record
                    continue
                if match is not None and not match(record):
                    continue
                rows.append(record)
                if run_id is not None or (limit > 0 and len(rows) >= limit):
                    break
    except FileNotFoundError:
        return []
    except OSError:
        if strict:
            raise
        return []
    if limit > 0:
        rows.reverse()
    return rows


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if text else None
