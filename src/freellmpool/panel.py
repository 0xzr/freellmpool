"""Shared bounded multi-model panel helpers.

This module powers the "second opinion" surfaces: CLI, MCP, and future battle
or recipe flows. It is deliberately smaller than tokenmax: panels ask a few
diverse models, keep structured per-model records, and treat synthesis as a
non-fatal bonus.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ._parallel import ordered_calls
from .capability import normalize_model_name
from .config import provider_selection
from .mode import declared_targets, shared_allowance
from .models import incomplete_output_note, reply_usage, text_output_error
from .router import Pool

DEFAULT_PANEL_COUNT = 3
MIN_PANEL_COUNT = 2
MAX_PANEL_COUNT = 5
DEFAULT_MAX_TOKENS = 512
MIN_MAX_TOKENS = 1
MAX_MAX_TOKENS = 8192
DEFAULT_ROUTING = "quality"
DEFAULT_TIMEOUT = 90.0
_WORKERS = 8


@dataclass(frozen=True)
class PanelAnswer:
    provider_id: str
    model: str
    label: str
    family: str | None
    text: str | None
    latency_ms: int
    error: str | None = None
    cached: bool = False
    usage: dict[str, int] = field(default_factory=dict, hash=False)
    finish_reason: str | None = None

    @property
    def display_label(self) -> str:
        note = incomplete_output_note(self.finish_reason)
        return f"{self.label} · {note}" if note else self.label

    @property
    def ok(self) -> bool:
        return self.error is None and self.text is not None


@dataclass(frozen=True)
class PanelSynthesis:
    provider_id: str | None
    model: str | None
    text: str | None
    error: str | None = None
    usage: dict[str, int] = field(default_factory=dict, hash=False)
    finish_reason: str | None = None

    @property
    def display_label(self) -> str:
        label = f"{self.provider_id}/{self.model}"
        note = incomplete_output_note(self.finish_reason)
        return f"{label} · {note}" if note else label

    @property
    def ok(self) -> bool:
        return self.error is None and self.text is not None


@dataclass(frozen=True)
class PanelResult:
    prompt: str
    answers: tuple[PanelAnswer, ...]
    requested_count: int
    selected_count: int
    max_tokens: int
    truncated: bool = False
    synthesis: PanelSynthesis | None = None

    @property
    def successful_answers(self) -> tuple[PanelAnswer, ...]:
        return tuple(answer for answer in self.answers if answer.ok)

    @property
    def targets(self) -> tuple[tuple[str, str], ...]:
        """Provider/model pairs for local cost reports, including synthesis."""
        pairs = [(a.provider_id, a.model) for a in self.answers]
        final = self.synthesis
        if final and final.provider_id and final.model:
            pairs.append((final.provider_id, final.model))
        return tuple(dict.fromkeys(pairs))

    @property
    def usage(self) -> dict[str, int]:
        """Sum reported tokens once per call, including optional synthesis."""
        totals: dict[str, int] = {}
        replies: tuple[PanelAnswer | PanelSynthesis, ...] = self.answers
        if self.synthesis is not None:
            replies = (*replies, self.synthesis)
        for reply in replies:
            for key, count in reply.usage.items():
                totals[key] = totals.get(key, 0) + count
        return totals


def clamp_panel_count(value: object, default: int = DEFAULT_PANEL_COUNT) -> int:
    return _clamp_int(value, default, MIN_PANEL_COUNT, MAX_PANEL_COUNT)


def clamp_max_tokens(value: object, default: int = DEFAULT_MAX_TOKENS) -> int:
    return _clamp_int(value, default, MIN_MAX_TOKENS, MAX_MAX_TOKENS)


def messages_from_prompt(prompt: str, system: str | None = None) -> list[dict[str, str]]:
    messages: list[dict[str, str]] = []
    if isinstance(system, str) and system.strip():
        messages.append({"role": "system", "content": system.strip()})
    messages.append({"role": "user", "content": prompt})
    return messages


def select_panel_targets(
    pool: Pool,
    messages: list[dict[str, str]],
    *,
    n: object = DEFAULT_PANEL_COUNT,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    routing: str | None = DEFAULT_ROUTING,
    model: str | None = None,
    providers: Iterable[str] | None = None,
    task: str | None = None,
    quota_snapshot: Mapping[str, int] | None = None,
) -> list[Any]:
    """Pick a small, diverse set of targets for a second-opinion panel.

    The selector first prefers one target per provider and, when two or more
    model families are detectable, one target per family. If all candidates
    collapse to one family or no family can be detected, it falls back to the
    existing distinct-provider behavior used by the old MCP panel.

    With a ``quota_snapshot`` (wise mode) the panel spends only declared free
    quota, as wise TOKENMAX does: targets with declared headroom when any have it,
    a shared provider allowance drawn down per pick, and nothing at all once every
    declared target is exhausted.
    """

    limit = clamp_panel_count(n)
    candidates = pool.rank_targets(
        messages,
        routing=routing,
        model=model,
        providers=providers,
        task=task,
        max_tokens=max_tokens,
        quota_snapshot=quota_snapshot,
        keep_unfit=True,
    )
    take = shared_allowance(quota_snapshot) if quota_snapshot is not None else None
    if not candidates:
        return []

    known_families = {family for target in candidates if (family := target_family(target))}
    use_family_diversity = len(known_families) >= 2
    selected: list[Any] = []
    seen_targets: set[tuple[str, str]] = set()
    seen_providers: set[str] = set()
    seen_families: set[str] = set()

    def append(target: Any, *, require_new_provider: bool, require_new_family: bool) -> bool:
        provider_id = target.provider.id
        model_name = target.model
        key = (provider_id, model_name)
        family = target_family(target)
        if key in seen_targets:
            return False
        if require_new_provider and provider_id in seen_providers:
            return False
        if require_new_family and family is not None and family in seen_families:
            return False
        if take is not None and not take(target):
            return False
        selected.append(target)
        seen_targets.add(key)
        seen_providers.add(provider_id)
        if family is not None:
            seen_families.add(family)
        return len(selected) >= limit

    passes = (
        (True, use_family_diversity),
        (True, False),
        (False, use_family_diversity),
        (False, False),
    )
    for require_new_provider, require_new_family in passes:
        for target in candidates:
            if append(
                target,
                require_new_provider=require_new_provider,
                require_new_family=require_new_family,
            ):
                return selected
    return selected


def run_panel(
    pool: Pool,
    *,
    prompt: str,
    messages: list[dict[str, str]] | None = None,
    system: str | None = None,
    n: object = DEFAULT_PANEL_COUNT,
    routing: str | None = DEFAULT_ROUTING,
    model: str | None = None,
    providers: Iterable[str] | None = None,
    max_tokens: object = DEFAULT_MAX_TOKENS,
    temperature: float = 0.0,
    timeout: float = DEFAULT_TIMEOUT,
    synthesize: bool = False,
    task: str | None = None,
    quota_snapshot: Mapping[str, int] | None = None,
    before_dispatch: Callable[[int], None] | None = None,
) -> PanelResult:
    """Ask a small diverse panel; ``quota_snapshot`` turns on wise-mode spending
    (see :func:`select_panel_targets`), which also covers the synthesis call."""
    # A string such as "false" is truthy but must not trigger an extra request.
    if not isinstance(synthesize, bool):
        raise ValueError("'synthesize' must be a boolean")
    requested_count = _int_or_default(n, DEFAULT_PANEL_COUNT)
    selected_count = clamp_panel_count(n)
    token_limit = clamp_max_tokens(max_tokens)
    truncated = requested_count != selected_count or _int_or_default(max_tokens, token_limit) != token_limit
    msgs = messages if messages is not None else messages_from_prompt(prompt, system)
    # Both panel selection and the optional synthesis must see the same
    # restrictions, even when the caller supplied a one-shot iterable.
    allowed = provider_selection(providers)
    picks = select_panel_targets(
        pool,
        msgs,
        n=selected_count,
        max_tokens=token_limit,
        routing=routing,
        model=model,
        providers=allowed,
        task=task,
        quota_snapshot=quota_snapshot,
    )
    if not picks:
        return PanelResult(
            prompt=prompt,
            answers=(),
            requested_count=requested_count,
            selected_count=0,
            max_tokens=token_limit,
            truncated=truncated,
        )

    # A CLI can confirm the actual width after filtering but before any
    # workers start. Do not rank twice: quota or health could change in between.
    if before_dispatch is not None:
        before_dispatch(len(picks))

    def ask_one(target: Any) -> PanelAnswer:
        started = time.monotonic()
        provider_id = target.provider.id
        model_name = target.model
        try:
            reply = pool.chat(
                msgs,
                model=model_name,
                providers=[provider_id],
                max_tokens=token_limit,
                temperature=temperature,
                timeout=timeout,
                task=task,
            )
            latency_ms = round((time.monotonic() - started) * 1000)
            label = f"{reply.provider_id}/{reply.model}"
            problem = text_output_error(reply)
            return PanelAnswer(
                provider_id=reply.provider_id,
                model=reply.model,
                label=label,
                family=model_family(reply.model),
                text=None if problem else reply.text,
                error=problem,
                latency_ms=latency_ms,
                cached=bool(getattr(reply, "cached", False)),
                usage=reply_usage(reply),
                finish_reason=getattr(reply, "finish_reason", None) if not problem else None,
            )
        except Exception as exc:  # noqa: BLE001 - one opinion failing must not abort the panel
            latency_ms = round((time.monotonic() - started) * 1000)
            return PanelAnswer(
                provider_id=provider_id,
                model=model_name,
                label=f"{provider_id}/{model_name}",
                family=target_family(target),
                text=None,
                latency_ms=latency_ms,
                error=f"{type(exc).__name__}: {exc}",
            )

    answers = tuple(ordered_calls(ask_one, picks, _WORKERS))

    synthesis = (
        _synthesize(
            pool, prompt, answers, token_limit, timeout, messages=msgs,
            providers=allowed, model=model, temperature=temperature, task=task,
            wise=quota_snapshot is not None,
        )
        if synthesize
        else None
    )
    return PanelResult(
        prompt=prompt,
        answers=answers,
        requested_count=requested_count,
        selected_count=len(picks),
        max_tokens=token_limit,
        truncated=truncated or len(picks) < selected_count,
        synthesis=synthesis,
    )


def render_panel_markdown(result: PanelResult, *, title: str = "freellmpool panel") -> str:
    prompt = result.prompt.replace("\n", " ").strip()
    if len(prompt) > 70:
        prompt = prompt[:69] + "..."
    lines = [f'{title} - {len(result.answers)} free models on: "{prompt}"', ""]
    for answer in result.answers:
        if answer.error:
            lines.append(f"### {answer.label}  (failed)\n{answer.error}\n")
        else:
            tag = "cache" if answer.cached else f"{answer.latency_ms}ms"
            lines.append(f"### {answer.display_label}  ({tag})\n{answer.text or ''}\n")
    if result.synthesis is not None:
        if result.synthesis.error:
            lines.append(f"### synthesis (failed)\n{result.synthesis.error}")
        else:
            label = result.synthesis.display_label
            lines.append(f"### synthesis - via {label}\n{result.synthesis.text or ''}")
    return "\n".join(lines).rstrip()


def target_family(target: Any) -> str | None:
    return model_family(getattr(target, "model", ""))


def model_family(name: str) -> str | None:
    """Return a coarse model family label for panel diversity decisions."""
    normalized = normalize_model_name(name)
    match = re.match(r"[a-z]+", normalized)
    family = match.group(0) if match else ""
    return family if len(family) >= 4 else None


def _synthesize(
    pool: Pool,
    prompt: str,
    answers: Sequence[PanelAnswer],
    max_tokens: int,
    timeout: float,
    *,
    messages: list[dict[str, str]],
    providers: list[str] | None,
    model: str | None,
    temperature: float,
    task: str | None,
    wise: bool = False,
) -> PanelSynthesis | None:
    successful = [answer for answer in answers if answer.ok]
    if not successful:
        return None
    blob = "\n\n".join(f"[{answer.display_label}]\n{answer.text}" for answer in successful)
    syn_prompt = (
        "Below are several models' answers to the same question. Synthesize the single "
        "best, correct, concise answer, resolving any disagreements.\n\n"
        f"Question: {prompt}\n\n{blob}"
    )
    # Keep the system and conversation context without repeating the
    # final user question already embedded in the synthesis request.
    history = list(messages)
    if history and history[-1].get("role") == "user" and history[-1].get("content") == prompt:
        history.pop()
    syn_messages = [*history, *messages_from_prompt(syn_prompt)]
    if wise:
        # Recheck: the panel itself has just spent declared quota.
        targets = pool.rank_targets(
            syn_messages, routing="quality", model=model, providers=providers, task=task,
            max_tokens=max_tokens, quota_snapshot=pool.quota.snapshot(), keep_unfit=True,
        )
        if not targets:
            return PanelSynthesis(
                provider_id=None,
                model=None,
                text=None,
                error="skipped: declared local free quota is exhausted in wise mode",
            )
        if declared_targets(targets):
            model, providers = targets[0].model, [targets[0].provider.id]
    try:
        reply = pool.chat(
            syn_messages,
            model=model,
            providers=providers,
            routing="quality",
            max_tokens=max_tokens,
            temperature=temperature,
            task=task,
            timeout=timeout,
        )
        problem = text_output_error(reply)
        return PanelSynthesis(
            provider_id=reply.provider_id,
            model=reply.model,
            text=None if problem else reply.text,
            error=problem,
            usage=reply_usage(reply),
            finish_reason=getattr(reply, "finish_reason", None) if not problem else None,
        )
    except Exception as exc:  # noqa: BLE001 - synthesis is a bonus, never fatal
        return PanelSynthesis(
            provider_id=None,
            model=None,
            text=None,
            error=f"{type(exc).__name__}: {exc}",
        )


def _clamp_int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


def _int_or_default(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
