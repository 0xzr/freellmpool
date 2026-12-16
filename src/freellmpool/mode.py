"""Quota-wise mode policy helpers.

``FREELLMPOOL_MODE=wise`` is intentionally a conservative overlay on top of
the existing router. It lowers defaults and refuses implicit fallback to
unknown/unmetered targets once declared local free quota is exhausted, while
explicit user choices still win.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TextIO

if TYPE_CHECKING:
    from .router import Pool, Target

MODE_ENV = "FREELLMPOOL_MODE"
WISE_MODE = "wise"
NORMAL_MODE = "normal"
WISE_DEFAULT_MAX_TOKENS = 512
WISE_DEFAULT_ROUTING = "spread"
WISE_TOKENMAX_DEFAULT_MODELS = 3
WISE_EXPENSIVE_MODEL_THRESHOLD = 3


@dataclass(frozen=True)
class ProviderHeadroom:
    provider_id: str
    label: str
    used: int
    limit: int
    remaining: int | None
    declared_models: int
    status: str
    # Percentage warning for capacity reports. Wise mode additionally
    # warns when only one request remains, even with a small daily hint.
    low_quota: bool = False


def current_mode(
    env: Mapping[str, str] | None = None,
    *,
    override: str | None = None,
    settings: Mapping[str, object] | None = None,
) -> str:
    """Return the normalized freellmpool operating mode."""
    env = os.environ if env is None else env
    raw = override or env.get(MODE_ENV) or (settings or {}).get("mode") or NORMAL_MODE
    mode = str(raw).strip().lower()
    return WISE_MODE if mode == WISE_MODE else NORMAL_MODE


def is_wise_enabled(
    env: Mapping[str, str] | None = None,
    *,
    override: str | None = None,
    settings: Mapping[str, object] | None = None,
) -> bool:
    return current_mode(env, override=override, settings=settings) == WISE_MODE


def default_routing_for_mode(env: Mapping[str, str], settings: Mapping[str, object]) -> str:
    """Return the pool routing default, preserving explicit config/env choices."""
    env_routing = env.get("FREELLMPOOL_ROUTING")
    if env_routing:
        return str(env_routing).lower()
    cfg_routing = settings.get("routing")
    if cfg_routing:
        return str(cfg_routing).lower()
    return WISE_DEFAULT_ROUTING if is_wise_enabled(env, settings=settings) else "fair"


def target_key(target: Any) -> str:
    return f"{target.provider.id}::{target.model}"


def provider_used(snapshot: Mapping[str, int], provider_id: str) -> int:
    """Today's requests across every model of one provider."""
    prefix = f"{provider_id}::"
    return sum(int(count) for key, count in snapshot.items() if key.startswith(prefix))


def provider_usage_lookup(
    snapshot: Mapping[str, int], *, multiple: bool = False
) -> Callable[[str], int]:
    """Count all of a provider's usage, including retired models, in one snapshot.

    A single shared cap is common. Avoid building an index for that case
    unless a second provider is requested or a report already needs several.
    """

    def index() -> dict[str, int]:
        totals: dict[str, int] = {}
        for key, count in snapshot.items():
            provider_id, separator, _ = key.partition("::")
            if separator:
                totals[provider_id] = totals.get(provider_id, 0) + int(count)
        return totals

    counts = index() if multiple else None
    exact: dict[str, int] = {}

    def used(provider_id: str) -> int:
        nonlocal counts
        if provider_id in exact:
            return exact[provider_id]
        # Custom ids can overlap the separator; retain prefix semantics.
        if (counts is None and not exact) or "::" in provider_id or provider_id.endswith(":"):
            exact[provider_id] = provider_used(snapshot, provider_id)
            return exact[provider_id]
        if counts is None:
            counts = index()
        return counts.get(provider_id, 0)

    return used


def _shared_rpd(provider: Any) -> int:
    return int(getattr(provider, "rpd", 0) or 0)


def target_remaining(target: Any, snapshot: Mapping[str, int]) -> int | None:
    """Requests left today under a target's declared caps, or None if it has none.

    Both the model's own ``rpd`` and its provider's shared ``rpd`` apply (for
    example OpenRouter's one 50/day allowance across every free model).
    """
    return remaining_lookup(snapshot)(target)


def remaining_lookup(snapshot: Mapping[str, int]) -> Callable[[Any], int | None]:
    """Build a remaining-quota lookup scoped to one immutable usage snapshot.

    A shared allowance covers even models not in the candidate set.
    """
    used = provider_usage_lookup(snapshot)

    def remaining(target: Any) -> int | None:
        limits = []
        rpd = int(getattr(target, "rpd", 0) or 0)
        if rpd > 0:
            limits.append(rpd - int(snapshot.get(target_key(target), 0)))
        provider: Any = getattr(target, "provider", None)
        shared = _shared_rpd(provider)
        if shared > 0:
            limits.append(shared - used(provider.id))
        return max(0, min(limits)) if limits else None

    return remaining


def declared_targets(targets: Iterable[Any]) -> list[Any]:
    return [
        target
        for target in targets
        if int(getattr(target, "rpd", 0) or 0) > 0
        or _shared_rpd(getattr(target, "provider", None)) > 0
    ]


def declared_quota_exhausted(targets: Iterable[Any], snapshot: Mapping[str, int]) -> bool:
    """True when every declared-RPD target in the candidate set is exhausted."""
    declared = declared_targets(targets)
    remaining = remaining_lookup(snapshot)
    return bool(declared) and all(remaining(t) == 0 for t in declared)


class WiseQuotaExhausted(ValueError):
    """No automatic request fits the user's remaining declared free quota."""

    def __init__(self) -> None:
        super().__init__("declared local free quota is exhausted in wise mode")


def wise_prompt_target(
    pool: Pool,
    prompt: str,
    *,
    system: str | None,
    routing: str | None,
    task: str | None,
    max_tokens: int,
    snapshot: Mapping[str, int] | None,
) -> Target | None:
    """Select a declared target for an unpinned prompt, or keep normal routing."""
    if snapshot is None:
        return None
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    targets = pool.rank_targets(
        messages, routing=routing, task=task, max_tokens=max_tokens,
        quota_snapshot=snapshot, keep_unfit=True,
    )
    if not targets and declared_quota_exhausted(pool.rank_targets(messages), snapshot):
        raise WiseQuotaExhausted
    return targets[0] if declared_targets(targets) else None


def targets_with_declared_headroom(
    targets: Iterable[Any], snapshot: Mapping[str, int]
) -> list[Any]:
    remaining = remaining_lookup(snapshot)
    return [target for target in targets if (remaining(target) or 0) > 0]


def shared_allowance(snapshot: Mapping[str, int]) -> Callable[[Any], bool]:
    """Return ``take(target)`` for picking fan-out targets under shared daily caps.

    Every pick spends one request, so a provider-wide allowance (OpenRouter's one
    50/day across its free models) is drawn down as targets are picked, not checked
    per model. ``take`` spends one request of the target's provider allowance, or
    returns False (spending nothing) once that allowance is gone. A provider without
    a shared cap is always taken.
    """
    left: dict[str, int] = {}
    used = provider_usage_lookup(snapshot)

    def take(target: Any) -> bool:
        provider = target.provider
        shared = _shared_rpd(provider)
        if shared <= 0:
            return True
        if provider.id not in left:
            left[provider.id] = shared - used(provider.id)
        remaining = left[provider.id]
        if remaining <= 0:
            return False
        left[provider.id] = remaining - 1
        return True

    return take


def provider_ids_with_declared_headroom(
    targets: Iterable[Any], snapshot: Mapping[str, int]
) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    for target in targets_with_declared_headroom(targets, snapshot):
        provider_id = target.provider.id
        if provider_id not in seen:
            seen.add(provider_id)
            ids.append(provider_id)
    return ids


def provider_headroom_lookup(
    providers: Sequence[Any], snapshot: Mapping[str, int]
) -> Callable[[Any], ProviderHeadroom]:
    """Index one report's usage, including models no longer in the catalog."""
    usage = provider_usage_lookup(snapshot, multiple=len(providers) > 1)

    def headroom(provider: Any) -> ProviderHeadroom:
        limit = 0
        outstanding = 0  # what each capped model still has left, summed
        declared_models = 0
        uncapped = False  # an enabled model with no cap of its own
        for model in provider.models:
            if not getattr(model, "enabled", True):
                continue
            rpd = int(getattr(model, "rpd", 0) or 0)
            if rpd <= 0:
                uncapped = True
                continue
            declared_models += 1
            limit += rpd
            outstanding += max(0, rpd - int(snapshot.get(f"{provider.id}::{model.name}", 0)))
        # Usage counts every model, capped or not; only the remaining allowance
        # depends on the caps.
        used = usage(provider.id)
        # Compare each allowance to its own starting supply. A fresh
        # 10-request model under a 100-request account is not 90% spent.
        near_limit = limit > 0 and outstanding * 5 <= limit
        shared = _shared_rpd(provider)
        if shared > 0:  # one account-wide allowance, not one per model
            shared_left = max(0, shared - used)
            # A model without its own cap can spend whatever the shared allowance has left.
            capped_only = declared_models > 0 and not uncapped
            near_limit = shared_left * 5 <= shared or (capped_only and near_limit)
            outstanding = min(outstanding, shared_left) if capped_only else shared_left
            limit = shared
        if not declared_models and not uncapped:
            # An account can still have a daily limit and historical usage
            # after every model is disabled, but no usable headroom.
            remaining = None
            status = "disabled"
        elif limit <= 0 or (uncapped and shared <= 0 and outstanding == 0):
            # No declared limit, or the capped models are spent but a model with
            # no cap of its own (and no shared cap) can still answer: what is
            # left today is unknown, not exhausted.
            remaining = None
            status = "unknown"
        else:
            remaining = outstanding
            if remaining == 0:
                status = "exhausted"
            elif remaining == 1 or near_limit:
                status = "low"
            else:
                status = "available"
        return ProviderHeadroom(
            provider_id=provider.id,
            label=provider.label,
            used=used,
            limit=limit,
            remaining=remaining,
            declared_models=declared_models,
            status=status,
            low_quota=status == "low" and near_limit,
        )

    return headroom


def provider_headroom_rows(
    providers: Sequence[Any], snapshot: Mapping[str, int]
) -> list[ProviderHeadroom]:
    headroom = provider_headroom_lookup(providers, snapshot)
    rows = [headroom(p) for p in providers]
    rows.sort(key=_headroom_sort_key)
    return rows


def recommended_mode(rows: Sequence[ProviderHeadroom]) -> str:
    declared = [row for row in rows if row.limit > 0]
    if not declared:
        return NORMAL_MODE
    if any(row.status in {"low", "exhausted"} for row in declared):
        return WISE_MODE
    return NORMAL_MODE


def render_quota_wise_status(providers: Sequence[Any], snapshot: Mapping[str, int], *, active: bool) -> str:
    rows = provider_headroom_rows(providers, snapshot)
    rec = recommended_mode(rows)
    lines = [
        "Quota-wise status (UTC):",
        f"  active mode:      {WISE_MODE if active else NORMAL_MODE}",
        f"  recommended mode: {rec}",
        "",
        "local headroom from declared RPD hints:",
        f"  {'provider':<13} {'used':>7} {'limit':>7} {'remain':>7}  status",
    ]
    if not rows:
        lines.append("  (no configured providers)")
        return "\n".join(lines)
    for row in rows:
        limit = "-" if row.limit <= 0 else str(row.limit)
        remaining = "-" if row.remaining is None else str(row.remaining)
        lines.append(
            f"  {row.provider_id:<13} {row.used:>7} {limit:>7} {remaining:>7}  {row.status}"
        )
    return "\n".join(lines)


def confirm_expensive_operation(
    label: str,
    *,
    assume_yes: bool = False,
    limit_option: str = "--max-models",
    stdin: TextIO | None = None,
    stderr: TextIO | None = None,
) -> bool:
    """Prompt before expensive wise-mode work; non-interactive callers fail closed."""
    if assume_yes:
        return True
    stdin = sys.stdin if stdin is None else stdin
    stderr = sys.stderr if stderr is None else stderr
    if stderr is None:
        return False  # print(file=None) would send diagnostics to stdout.
    try:
        if stdin is None or not getattr(stdin, "isatty", lambda: False)():
            print(
                f"freellmpool: wise mode refuses {label} in non-interactive mode; "
                f"pass --yes or lower {limit_option}.",
                file=stderr,
            )
            return False
        # No trailing newline: a line-buffered console otherwise hides the
        # question while readline() waits for an answer.
        print(f"freellmpool wise mode: {label}. Continue? [y/N] ", end="", file=stderr, flush=True)
        answer = stdin.readline().strip().lower()
    except (OSError, ValueError):
        return False
    return answer in {"y", "yes"}


def _headroom_sort_key(row: ProviderHeadroom) -> tuple[int, int, str]:
    rank = {"available": 0, "low": 1, "exhausted": 2, "unknown": 3, "disabled": 4}
    return (rank.get(row.status, 9), -(row.remaining or 0), row.provider_id)
