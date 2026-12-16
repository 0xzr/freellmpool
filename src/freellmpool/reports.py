"""Markdown, HTML, and cost-audit rendering for run records."""

from __future__ import annotations

import html
import os
import re
import sys
import tempfile
import webbrowser
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

from .artifacts import RunRecord, RunRecordStore
from .config import effective_env, load_catalog
from .mode import provider_usage_lookup
from .models import incomplete_output_note, token_count
from .quota import QuotaStore, default_quota_path
from .savings import BASELINE_LABEL, format_saved

_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE)
_API_KEY_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"\bsk-or-[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"\bgsk_[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"\bcsk-[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"\bnvapi-[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9_]{8,}\b"),
    re.compile(r"\bAIza[A-Za-z0-9_\-]{8,}\b"),
)
_KEY_ASSIGN_RE = re.compile(
    r"\b([A-Z0-9_]*(?:API_KEY|TOKEN|SECRET|PASSWORD|KEY)[A-Z0-9_]*\s*[:=]\s*)"
    r"([\"']?)[^\"'\s]{8,}\2",
    re.IGNORECASE,
)
_URL_SCHEME_RE = re.compile(r"https?://", re.IGNORECASE)
_SCHEMELESS_CDN_RE = re.compile(r"//\s*cdn", re.IGNORECASE)
_SCRIPT_SRC_RE = re.compile(r"script-src", re.IGNORECASE)


def render_markdown_report(record: RunRecord) -> str:
    lines = [
        f"# {redact_secrets(record.title)}",
        "",
        f"- run: `{record.run_id}`",
        f"- type: `{record.kind}`",
        f"- status: `{record.status}`",
        f"- created: `{record.created_at}`",
    ]
    for label, value in _record_fields(record):
        lines.append(f"- {label}: `{redact_secrets(value)}`")
    if _has_usage(record):
        prompt_tokens, completion_tokens = usage_totals(record)
        lines.append(f"- usage: `{prompt_tokens}` prompt tokens, `{completion_tokens}` completion tokens")
    if record.prompt:
        lines.extend(["", "## Prompt", redact_secrets(record.prompt)])
    if record.output:
        lines.extend(["", "## Output", redact_secrets(record.output)])
    if record.items:
        lines.extend(["", "## Records"])
        for idx, item in enumerate(record.items, start=1):
            label = str(item.get("label") or item.get("model") or item.get("id") or f"item {idx}")
            lines.extend(["", f"### {redact_secrets(label)}"])
            model_line = _item_model_line(item)
            if model_line:
                lines.append(model_line)
            if item.get("error"):
                lines.extend(["", f"Error: {redact_secrets(str(item['error']))}"])
            text = item.get("text") or item.get("output")
            if text:
                lines.extend(["", redact_secrets(str(text))])
    return "\n".join(lines).rstrip() + "\n"


def render_html_report(record: RunRecord) -> str:
    css = """
    body{font:15px/1.5 system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;margin:0;color:#1f2933;background:#f6f8fa}
    main{max-width:980px;margin:0 auto;padding:32px 20px}
    h1{font-size:28px;line-height:1.2;margin:0 0 12px}
    h2{font-size:18px;margin:28px 0 10px}
    h3{font-size:16px;margin:20px 0 8px}
    .meta{display:grid;grid-template-columns:160px 1fr;gap:6px 12px;margin:18px 0;padding:14px;border:1px solid #d6dde5;background:#fff}
    .label{color:#52616f;font-weight:600}
    pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#fff;border:1px solid #d6dde5;padding:14px;margin:0}
    .item{border:1px solid #d6dde5;background:#fff;padding:14px;margin:12px 0}
    .error{color:#9f1239;font-weight:600}
    """
    meta_rows = [
        ("run", record.run_id),
        ("type", record.kind),
        ("status", record.status),
        ("created", record.created_at),
    ]
    meta_rows.extend(_record_fields(record))
    if _has_usage(record):
        prompt_tokens, completion_tokens = usage_totals(record)
        meta_rows.append(("usage", f"{prompt_tokens} prompt tokens, {completion_tokens} completion tokens"))
    meta = "\n".join(
        f'<div class="label">{_h(label)}</div><div>{_h(value)}</div>' for label, value in meta_rows
    )
    sections = [
        "<!doctype html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>{_h(record.title)}</title>",
        f"<style>{css}</style>",
        "</head>",
        "<body><main>",
        f"<h1>{_h(record.title)}</h1>",
        f'<section class="meta">{meta}</section>',
    ]
    if record.prompt:
        sections.extend(["<h2>Prompt</h2>", f"<pre>{_h(record.prompt)}</pre>"])
    if record.output:
        sections.extend(["<h2>Output</h2>", f"<pre>{_h(record.output)}</pre>"])
    if record.items:
        sections.append("<h2>Records</h2>")
        for idx, item in enumerate(record.items, start=1):
            label = str(item.get("label") or item.get("model") or item.get("id") or f"item {idx}")
            sections.append('<section class="item">')
            sections.append(f"<h3>{_h(label)}</h3>")
            model_line = _item_model_line(item)
            if model_line:
                sections.append(f"<p>{_h(model_line)}</p>")
            if item.get("error"):
                sections.append(f'<p class="error">Error: {_h(str(item["error"]))}</p>')
            text = item.get("text") or item.get("output")
            if text:
                sections.append(f"<pre>{_h(str(text))}</pre>")
            sections.append("</section>")
    sections.extend(["</main></body>", "</html>"])
    rendered = "\n".join(sections)
    # Defense in depth for self-contained reports: untrusted text may contain
    # URLs or CSP snippets even after escaping, so neutralize external-reference
    # tokens in the final document as well.
    return _neutralize_external_references(rendered)


def write_report(record: RunRecord, fmt: str, *, store: RunRecordStore | None = None) -> Path:
    path, _ = write_report_with_text(record, fmt, store=store)
    return path


def write_report_with_text(
    record: RunRecord, fmt: str, *, store: RunRecordStore | None = None
) -> tuple[Path, str]:
    """Return the saved document too, so the CLI need not render or read it again."""
    store = store or RunRecordStore()
    path = store.report_path(record.run_id, fmt)
    path.parent.mkdir(parents=True, exist_ok=True)
    # report_path has already normalized aliases such as .HTM and HTML.
    text = render_html_report(record) if path.suffix == ".html" else render_markdown_report(record)
    # A report may already be open or have a previous complete version.
    # Stage beside the destination and close before replacing on Windows.
    temporary = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, prefix=".report-", suffix=".tmp", delete=False,
    )
    staged = Path(temporary.name)
    try:
        with temporary:
            temporary.write(text)
        staged.replace(path)
    except BaseException:
        with suppress(OSError):
            staged.unlink(missing_ok=True)
        raise
    return path, text


def render_record_list(records: list[RunRecord]) -> str:
    if not records:
        return "No run records found."
    lines = ["run id                 type             status      created               title"]
    for record in records:
        title = redact_secrets(record.title).replace("\n", " ")
        if len(title) > 44:
            title = title[:43] + "..."
        lines.append(
            f"{record.run_id:<22} {record.kind:<16} {record.status:<11} {record.created_at:<20} {title}"
        )
    return "\n".join(lines)


def render_cost_report(
    record: RunRecord,
    *,
    quota: QuotaStore | None = None,
    catalog: Any | None = None,
) -> str:
    prompt_tokens, completion_tokens = usage_totals(record)
    if quota is None or catalog is None:
        env = effective_env()
        if quota is None:
            quota = QuotaStore(path=default_quota_path(env))
        if catalog is None:
            from .plugins import with_registered_providers

            catalog = with_registered_providers(load_catalog(env=env))
    quota_snapshot = quota.snapshot()
    lines = [
        f"Cost audit for {record.run_id}",
        f"  type:     {record.kind}",
        f"  role:     {record.role or '-'}",
        f"  profile:  {record.profile or '-'}",
        f"  recipe:   {record.recipe or '-'}",
        f"  tokens:   {prompt_tokens:,} in / {completion_tokens:,} out",
        f"  savings:  {format_saved(prompt_tokens, completion_tokens)}",
    ]
    targets = _record_targets(record)
    if targets:
        lines.append("  local quota hints:")
        limits, shared = _catalog_limits(catalog, targets)
        for provider_id, model in targets:
            key = f"{provider_id}::{model}"
            used = int(quota_snapshot.get(key, 0))
            rpd = limits.get((provider_id, model), 0)
            hint = "unknown" if rpd <= 0 else str(rpd)
            lines.append(f"    {provider_id}/{model}: used {used}/{hint} today")
        if shared:
            usage = provider_usage_lookup(quota_snapshot, multiple=len(shared) > 1)
            for provider_id, limit in shared.items():
                used = usage(provider_id)
                lines.append(f"    {provider_id} (shared): used {used}/{limit} today")
    lines.append(f"  baseline: {BASELINE_LABEL}")
    return "\n".join(lines)


def open_report_path(
    path: Path,
    *,
    opener: Callable[[str], bool] | None = None,
    stream: Any | None = None,
) -> bool:
    opener = opener or webbrowser.open
    stream = stream if stream is not None else sys.stdout
    target = path.resolve()
    try:
        opened = bool(opener(target.as_uri()))
    except Exception:  # noqa: BLE001 - opening is best effort
        opened = False
    if not opened:
        print(target, file=stream)
    return opened


def _has_usage(record: RunRecord) -> bool:
    return bool(record.usage) or any(item.get("usage") for item in record.items)


def usage_totals(record: RunRecord) -> tuple[int, int]:
    prompt_tokens = token_count(record.usage.get("prompt_tokens")) or 0
    completion_tokens = token_count(record.usage.get("completion_tokens")) or 0
    for item in record.items:
        usage = item.get("usage")
        if isinstance(usage, Mapping):
            prompt_tokens += token_count(usage.get("prompt_tokens")) or 0
            completion_tokens += token_count(usage.get("completion_tokens")) or 0
    return prompt_tokens, completion_tokens


def redact_secrets(value: str) -> str:
    text = _BEARER_RE.sub("Bearer <redacted>", value)
    text = _KEY_ASSIGN_RE.sub(r"\1<redacted>", text)
    for pattern in _API_KEY_PATTERNS:
        text = pattern.sub("<redacted-api-key>", text)
    return text


def _record_fields(record: RunRecord) -> list[tuple[str, str]]:
    fields: list[tuple[str, str]] = []
    for label, value in (
        ("provider", record.provider_id),
        ("model", record.model),
        ("role", record.role),
        ("profile", record.profile),
        ("recipe", record.recipe),
    ):
        if value:
            fields.append((label, value))
    if note := incomplete_output_note(record.metadata.get("finish_reason")):
        fields.append(("output", note))
    return fields


def _item_model_line(item: Mapping[str, Any]) -> str:
    provider = item.get("provider_id")
    model = item.get("model")
    if provider and model:
        return f"`{provider}/{model}`"
    if model:
        return f"`{model}`"
    return ""


def _record_targets(record: RunRecord) -> list[tuple[str, str]]:
    seen: set[tuple[str, str]] = set()
    targets: list[tuple[str, str]] = []

    def add(provider_id: Any, model: Any) -> None:
        if not provider_id or not model:
            return
        key = (str(provider_id), str(model))
        if key not in seen:
            seen.add(key)
            targets.append(key)

    add(record.provider_id, record.model)
    for item in record.items:
        add(item.get("provider_id"), item.get("model"))
    # Panel recipes store Markdown, not per-model items; battle items do
    # not include the final synthesis. Older records lack this metadata.
    panel_targets = record.metadata.get("panel_targets")
    if isinstance(panel_targets, list):
        for pair in panel_targets:
            if isinstance(pair, list) and len(pair) == 2 and all(isinstance(name, str) for name in pair):
                add(pair[0], pair[1])
    return targets


def _catalog_limits(
    catalog: Any, targets: list[tuple[str, str]]
) -> tuple[dict[tuple[str, str], int], dict[str, int]]:
    """Read the catalog once; per-model hints do not replace shared caps."""
    wanted = set(targets)
    providers = {pid for pid, _ in wanted}
    limits: dict[tuple[str, str], int] = {}
    shared: dict[str, int] = {}
    for provider in catalog:
        pid = getattr(provider, "id", None)
        if pid not in providers:
            continue
        cap = int(getattr(provider, "rpd", 0) or 0)
        if cap > 0:
            shared.setdefault(pid, cap)
        for item in getattr(provider, "models", ()):
            key = (pid, getattr(item, "name", None))
            if key in wanted:
                limits.setdefault(key, int(getattr(item, "rpd", 0) or 0))
    return limits, shared


def _h(value: str) -> str:
    escaped = html.escape(redact_secrets(str(value)), quote=True)
    return _neutralize_external_references(escaped)


def _neutralize_external_references(value: str) -> str:
    text = _URL_SCHEME_RE.sub(lambda m: "hxxps://" if m.group(0).lower().startswith("https") else "hxxp://", value)
    text = _SCHEMELESS_CDN_RE.sub("// local-cdn-redacted", text)
    return _SCRIPT_SRC_RE.sub("script source", text)


def resolve_report_target(
    store: RunRecordStore, target: str | None, *, strict: bool = False
) -> tuple[RunRecord | None, Path | None]:
    if target is None:
        return store.last(strict=strict), None
    candidate = Path(os.path.expanduser(target))
    if candidate.exists() or "/" in target or "\\" in target:
        return None, candidate
    # Imported run ids may contain dots. A suffix alone is not evidence of
    # a file; prefer a matching record while keeping missing-path diagnostics.
    record = store.get(target, strict=strict)
    if record is None and candidate.suffix:
        return None, candidate
    return record, None
