"""Measure each configured provider with a tiny prompt and report a table.

Backs ``freellmpool benchmark``. It calls the client directly — one model per
provider (the first one automatic routing may use, or a pinned ``model``) — so
it measures raw provider latency, and records the results into the given pool's
:class:`~freellmpool.metrics.Metrics` (and each answered request in its quota
counters). In a long-running process (a library embedding, or a proxy that calls
``benchmark(pool)`` on its own pool) that warms ``routing="fast"``; the one-shot
``freellmpool benchmark`` CLI exits afterward, so there it only serves as a
latency report.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from . import client as _client
from .catalog import discover_openai_models
from .errors import ProviderHTTPError
from .router import Pool

_PROMPT = "Reply with the single word: ok"


@dataclass
class BenchRow:
    target: str
    ok: bool
    latency_ms: float | None
    tokens: int | None
    error: str | None


def _pick_model_for_health(
    provider: Any, model: str | None, pool: Pool, timeout: float
) -> tuple[str | None, str | None]:
    """Pick a probe model, preferring ids currently listed by /models.

    The packaged/user catalog can drift. Health checks should report real health,
    not burn a request on a retired model when the provider exposes discovery.
    Without a pinned ``model`` only a catalog model that automatic routing may use
    (enabled and ``auto``) is probed, so a pin-only model such as a trial-credit
    one is never spent implicitly; a provider without one (listed by /models,
    when discovery works) is reported as not probeable instead of being sent to a
    disabled, pin-only or arbitrary live model.
    """
    discovered: set[str] | None = None
    if provider.adapter == "openai":
        try:
            discovered = set(
                discover_openai_models(
                    provider.base_url,
                    api_key=provider.api_key(pool.env),
                    timeout=min(timeout, 10.0),
                )
            )
        except ValueError:
            discovered = None

    if model:
        if discovered is not None and model not in discovered:
            return None, f"model not listed by /models: {model}"
        picked = provider.model(model)
        return (picked.name if picked else model), None

    automatic = [str(m.name) for m in provider.models if m.enabled and m.auto]
    if discovered:
        automatic = [name for name in automatic if name in discovered]
        if not automatic:
            return None, "not probeable: no automatic catalog model is listed by /models"
    if not automatic:
        return None, "not probeable: no automatic catalog model (pin one with -m)"
    return automatic[0], None


def benchmark(
    pool: Pool,
    *,
    model: str | None = None,
    providers: Any = None,
    prompt: str = _PROMPT,
    max_tokens: int = 16,
    timeout: float = 30.0,
    workers: int = 8,
    enforce_thinking_floor: bool = True,
) -> list[BenchRow]:
    """Time one call per configured provider, concurrently. Returns rows sorted
    fastest-first (successes), then failures.

    ``enforce_thinking_floor=False`` keeps ``max_tokens`` exact for reasoning models
    (health probes); a reply then cut off by that limit with no text still counts as
    a response.
    """
    include = {p.strip() for p in providers} if providers else None
    candidates = [p for p in pool.providers if include is None or p.id in include]

    def run(provider: Any) -> BenchRow:
        # Model selection (incl. the /models discovery probe) runs INSIDE the worker so it's
        # parallelized across the pool — not serialized before the threadpool, which would add
        # up to N*min(timeout,10s) of preflight latency on slow endpoints.
        mname, skip_note = _pick_model_for_health(provider, model, pool, timeout)
        if skip_note or not mname:
            target = f"{provider.id}/{model}" if model else provider.id
            return BenchRow(target, False, None, None, skip_note)
        key = f"{provider.id}/{mname}"
        started = time.monotonic()
        try:
            reply = _client.call(
                provider,
                mname,
                [{"role": "user", "content": prompt}],
                api_key=provider.api_key(pool.env),
                env=pool.env,
                max_tokens=max_tokens,
                temperature=0.0,
                timeout=timeout,
                enforce_thinking_floor=enforce_thinking_floor,
                post=pool._post,
            )
        except ProviderHTTPError as exc:
            pool.metrics.record_failure(key, str(exc))
            return BenchRow(key, False, None, None, str(exc))
        except Exception as exc:  # noqa: BLE001 — report it, don't abort the sweep
            pool.metrics.record_failure(key, f"{type(exc).__name__}: {exc}")
            return BenchRow(key, False, None, None, f"{type(exc).__name__}: {exc}")
        elapsed = (time.monotonic() - started) * 1000.0
        pool.quota.record(provider.id, mname)  # the provider counted this request
        if reply.text or (not enforce_thinking_floor and reply.finish_reason == "length"):
            pool.metrics.record_success(key, elapsed)
            return BenchRow(key, True, elapsed, reply.completion_tokens, None)
        pool.metrics.record_failure(key, "empty completion")
        return BenchRow(key, False, None, None, "empty completion")

    if not candidates:
        return []
    with ThreadPoolExecutor(max_workers=min(workers, len(candidates))) as ex:
        rows = list(ex.map(run, candidates))
    rows.sort(key=lambda r: (not r.ok, r.latency_ms if r.latency_ms is not None else 1e18))
    return rows


def render_table(rows: list[BenchRow]) -> str:
    """Format benchmark rows as a fixed-width table."""
    if not rows:
        return "No configured providers to benchmark (set an API key first)."
    width = max(len(r.target) for r in rows)
    lines = [f"  {'provider/model':<{width}}  {'status':<6}  {'latency':>9}  note"]
    for r in rows:
        if r.ok:
            lat = f"{r.latency_ms:,.0f} ms" if r.latency_ms is not None else "-"
            note = f"{r.tokens} tok" if r.tokens else ""
            lines.append(f"  {r.target:<{width}}  {'ok':<6}  {lat:>9}  {note}")
        else:
            err_lines = (r.error or "").splitlines()
            note = err_lines[0][:60] if err_lines else ""
            lines.append(f"  {r.target:<{width}}  {'FAIL':<6}  {'-':>9}  {note}")
    ok = sum(1 for r in rows if r.ok)
    lines.append(f"\n  {ok}/{len(rows)} providers responded")
    return "\n".join(lines)
