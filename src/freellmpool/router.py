"""The Pool: provider selection and failover.

A :class:`Pool` holds the configured providers, a quota store, and the
strategy for ordering candidate (provider, model) targets. :meth:`ask` walks
that ordered list, calling each target until one succeeds, recording quota use
and per-day budgets as it goes.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Generator, Iterable
from dataclasses import dataclass
from typing import Any

from . import client as _client
from .cache import Cache
from .capability import capability_table, fit_penalty, model_capability, prompt_difficulty
from .client import (
    MultipartPostFn,
    PostFn,
    StreamPostFn,
    default_multipart_post,
    default_post,
    default_stream_post,
)
from .config import (
    configured_embedders,
    configured_providers,
    configured_transcribers,
    effective_env,
    load_catalog,
    load_embedders,
    load_transcribers,
    settings,
)
from .conformance import (
    ConformanceStore,
    default_conformance_path,
    required_features,
    target_fingerprint,
)
from .context import context_limit_from_error, estimate_input_tokens
from .errors import (
    AllProvidersExhausted,
    ContextWindowExceeded,
    NoProvidersConfigured,
    ProviderHTTPError,
)
from .metrics import Metrics, score_stat
from .mode import target_remaining
from .models import EmbedReply, Provider, Reply, TranscribeReply
from .observe import EventHook, emit
from .quota import QuotaStore
from .route_health import (
    FailureUpdate,
    HealthLease,
    RouteHealthStore,
    default_route_health_path,
    score_record,
)
from .routing_modes import normalize_routing_mode
from .stats import StatsStore
from .task_quality import (
    TASK_GENERAL,
    model_task_score,
    resolve_task,
    task_evidence_table,
    validate_task,
)

# A parsed "context limit" below this is treated as garbled/implausible and not
# learned, so one bad provider error can't poison routing pool-wide.
_MIN_LEARNABLE_CONTEXT = 256
# Learned limits expire so a transient/edge provider error can't park a model for
# the whole process lifetime (providers drift; some report per-request limits).
_CTX_LIMIT_TTL = 1800.0  # seconds (30 min)
# Quality-routing latency tuning. A target whose smoothed latency reaches
# _QUALITY_SLOW_S counts as fully slow (penalty 1.0); interactive coding wants
# sub-handful-of-seconds, so 8s is "slow". An unmeasured target gets a neutral mid
# penalty (~2.7s-equivalent) so it is still sampled but loses to a proven-fast model.
# Both stay well under the capability under-power penalty (>=5), so latency only
# breaks ties among models that already clear the difficulty bar.
_QUALITY_SLOW_S = 8.0
_QUALITY_UNKNOWN_LAT = 0.34
_QUALITY_UNKNOWN_TASK = 0.5
_QUALITY_TASK_WEIGHT = 1.0
# "spread" routing groups providers into coarse usage tiers of this many requests, so the
# least-used tier is served first (spreading load across the WHOLE pool to avoid one
# provider hitting its rate limit), while within a tier the fastest/healthiest is preferred.
# Small bucket => stronger spread; large => more latency-greedy. 8 balances both for
# sustained agentic loops on free tiers.
_SPREAD_BUCKET = 8
_AGENT_CAPABILITY_TIER = 0.05
_ACCOUNT_BACKOFF_SECONDS = 15 * 60
_SUCCESS_BATCH_SIZE = 32
_SUCCESS_FLUSH_INTERVAL = 1.0


def _positive_int_setting(env: dict[str, str], name: str, default: int) -> int:
    try:
        return max(1, int(env.get(name, str(default))))
    except (TypeError, ValueError):
        return default


def _positive_float_setting(
    env: dict[str, str], name: str, default: float
) -> float:
    try:
        return max(0.001, float(env.get(name, str(default))))
    except (TypeError, ValueError):
        return default


def _is_health_failure(exc: Exception) -> bool:
    """Whether an exception reflects provider *availability* (so it should count
    against the target's health metrics) vs a client/capability error that says
    nothing about whether the provider is up.

    429 / 408 / 5xx and raw network errors are availability failures. Other 4xx
    (400 bad request, 401/403 auth, 402 payment/capability, 404 unknown model,
    and the gemini "tools unsupported" 400) are not — counting them would let a
    tool request poison routing for later non-tool traffic.
    """
    if isinstance(exc, ProviderHTTPError):
        return exc.status in (429, 408) or exc.status >= 500
    return True  # connection error, timeout, etc.


_JSON_FENCE = re.compile(r"\A```(?:json)?[ \t]*\n(.*)\n```\Z", re.DOTALL)


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not standard JSON")


def _parsed_json(text: str) -> tuple[bool, Any]:
    """Parse standard JSON only: NaN and Infinity are rejected."""
    try:
        return True, json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return False, None


def _tool_call_problem(
    calls: list[Any], tools: Any, tool_choice: Any, finish_reason: str | None
) -> str | None:
    """Why a reply's tool calls must not be executed, or None if they can."""
    if not tools:
        return "tool call without any offered tool"
    if tool_choice == "none":
        return "tool call although tool_choice is none"
    if finish_reason in ("length", "content_filter"):
        return f"tool call stopped early ({finish_reason})"
    offered = {
        tool["function"]["name"]
        for tool in tools
        if isinstance(tool, dict)
        and tool.get("type", "function") == "function"
        and isinstance(tool.get("function"), dict)
        and isinstance(tool["function"].get("name"), str)
    }
    forced = None
    if isinstance(tool_choice, dict) and isinstance(tool_choice.get("function"), dict):
        forced = tool_choice["function"].get("name")
    for call in calls:
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict):
            return "malformed tool call"
        name = function.get("name")
        if not isinstance(name, str) or name not in offered:
            return "tool call for a function that was not offered"
        if forced and name != forced:
            return "tool call for a different function than tool_choice requires"
        arguments = function.get("arguments")
        ok, value = _parsed_json(arguments) if isinstance(arguments, str) else (False, None)
        if not ok or not isinstance(value, dict):
            return "tool call arguments are not a JSON object"
    return None


def _cache_identity(target: Target, env: dict[str, str]) -> str | None:
    """The endpoint a cached answer came from, as conformance evidence names it
    (the URL requests really go to, Cloudflare's account id filled in). None
    for a plugin adapter, whose implementation has no stable identity."""
    from .plugins import registered_adapters  # lazy: avoids import cycle

    if target.provider.adapter in registered_adapters():
        return None
    return target_fingerprint(target.provider, target.model, env=env)


def _cache_entry(reply: Reply, target: Target, env: dict[str, str]) -> dict[str, Any] | None:
    """What the response cache stores for a reply, including which endpoint
    answered (a changed base URL, account or adapter must not replay old
    answers); None when the answer must not be cached."""
    identity = _cache_identity(target, env)
    if identity is None:
        return None
    return {
        "target": identity,
        "text": reply.text,
        "provider_id": reply.provider_id,
        "model": reply.model,
        "prompt_tokens": reply.prompt_tokens,
        "completion_tokens": reply.completion_tokens,
        "message": reply.message,
    }


def _cached_reply(
    hit: dict[str, Any] | None, candidates: Iterable[Target], env: dict[str, str]
) -> Reply | None:
    """A cache hit as a Reply, or None when it cannot serve this request: the
    entry must be well formed and its target must still be a candidate (it may
    have been disabled, removed, or excluded by a feature requirement since),
    with the same provider endpoint and adapter that produced the answer."""
    if not isinstance(hit, dict):
        return None
    text, provider_id, model = hit.get("text"), hit.get("provider_id"), hit.get("model")
    message = hit.get("message")
    if not (
        isinstance(text, str)
        and isinstance(provider_id, str)
        and isinstance(model, str)
        and (message is None or isinstance(message, dict))
    ):
        return None
    fingerprint = hit.get("target")
    if not any(
        t.provider.id == provider_id
        and t.model == model
        and fingerprint is not None
        and fingerprint == _cache_identity(t, env)
        for t in candidates
    ):
        return None
    return Reply(
        text=text,
        provider_id=provider_id,
        model=model,
        raw={},
        prompt_tokens=_client._token_count(hit.get("prompt_tokens")),
        completion_tokens=_client._token_count(hit.get("completion_tokens")),
        message=message,
        cached=True,
    )


def _exhausted(
    attempts: list[tuple[str, str]],
    client_error: ProviderHTTPError | None,
    *,
    context_only: bool = False,
    est_tokens: int = 0,
) -> Exception:
    """The error for a request no target could serve: a pure context overflow,
    else the first non-retryable client error, else plain exhaustion."""
    if context_only:
        return ContextWindowExceeded(attempts, est_tokens=est_tokens)
    if client_error is not None:
        return AllProvidersExhausted(
            attempts, client_status=client_error.status, client_message=str(client_error)
        )
    return AllProvidersExhausted(attempts)


def _reply_problem(
    reply: Reply, tool_choice: Any, response_format: Any = None, tools: Any = None
) -> str | None:
    """Why a decoded reply must not count as a success, or None if it can.

    Tool calls must target an offered function with JSON-object arguments
    (and the forced one, if any). For a JSON ``response_format`` the text must
    be standard JSON (an object for ``json_object``). A reply wrapped in one
    Markdown code fence is unwrapped in place, since many free models add the
    fence even in JSON mode.
    """
    tool_calls = reply.message.get("tool_calls") if reply.message else None
    if tool_calls and reply.message is not None:
        # Plugin adapters build ``message`` themselves: keep only the normalized
        # list (ids, ``type``, text arguments) that every protocol converter reads.
        normalized = _client._valid_tool_calls(tool_calls)
        if not isinstance(tool_calls, list) or len(normalized) != len(tool_calls):
            return "malformed tool call"
        reply.message["tool_calls"] = tool_calls = normalized
    has_tool_calls = bool(tool_calls)
    if not reply.text and not has_tool_calls:
        return "empty completion"
    required = tool_choice == "required" or (
        isinstance(tool_choice, dict) and tool_choice.get("type") == "function"
    )
    if required and not has_tool_calls:
        return "no tool call for a required tool_choice"
    if has_tool_calls:
        problem = _tool_call_problem(tool_calls or [], tools, tool_choice, reply.finish_reason)
        if problem is not None:
            return problem
    kind = response_format.get("type") if isinstance(response_format, dict) else None
    if kind in ("json_object", "json_schema") and not has_tool_calls:
        text = reply.text.strip()
        ok, value = _parsed_json(text)
        fenced = None if ok else _JSON_FENCE.match(text)
        if fenced:
            ok, value = _parsed_json(fenced.group(1))
        if not ok or (kind == "json_object" and not isinstance(value, dict)):
            return "reply is not the requested JSON"
        if fenced:
            reply.text = fenced.group(1).strip()
    return None


def _is_account_quota_exhaustion(
    exc: ProviderHTTPError,
    provider_id: str | None = None,
) -> bool:
    """Recognize provider-wide credit exhaustion, not model/request errors."""
    if exc.status not in (402, 429):
        return False
    message = str(exc).lower()
    if provider_id == "vercel" and exc.status == 402:
        return True
    return any(
        marker in message
        for marker in (
            "depleted your monthly",
            "used up your daily free allocation",
            "insufficient credits",
            "quota exhausted",
            "quota has been exhausted",
            "credit balance",
            # Observed in the 2026-12-15 refresh: account-level, not per model.
            "purchase pre-paid credits",  # Hugging Face
            "add usage credits",  # Ollama Cloud
            "subscription to access this api",  # Mistral free mode
            "payment required to access this resource",  # Cerebras
            "free-models-per-day",  # OpenRouter: one daily allowance per account
        )
    )


def _health_failure_class(exc: Exception, provider_id: str | None = None) -> str:
    """Reduce failures to a privacy-safe class suitable for persistent state."""
    if isinstance(exc, ProviderHTTPError):
        if _is_account_quota_exhaustion(exc, provider_id):
            return "provider_quota"
        if exc.status == 429:
            return "rate_limit"
        if exc.status == 408:
            return "timeout"
        if exc.status >= 500:
            return "availability"
        if exc.status in (401, 403):
            return "auth"
        if exc.status in (404, 410):
            return "retirement"
        if exc.status == 402:
            return "capability"
        return "client"
    if isinstance(exc, TimeoutError):
        return "timeout"
    return "transport"


@dataclass(frozen=True)
class Target:
    """A concrete (provider, model) pair the router can call."""

    provider: Provider
    model: str
    rpd: int
    context: int | None = None  # declared context-window size (tokens), if known

    @property
    def name(self) -> str:
        return f"{self.provider.id}/{self.model}"


@dataclass(frozen=True)
class _ChatAttempt:
    target: Target
    allow_defer: bool = False
    lease: HealthLease | None = None
    # Set only on a deferred retry: the clock time it becomes eligible.
    retry_at: float | None = None


def _provider_first_wave(targets: list[Target]) -> tuple[list[Target], list[Target]]:
    """Split an ordered route list into one target per provider, then the rest."""
    seen: set[str] = set()
    first: list[Target] = []
    remaining: list[Target] = []
    for target in targets:
        bucket = first if target.provider.id not in seen else remaining
        bucket.append(target)
        seen.add(target.provider.id)
    return first, remaining


def _next_attempt(
    pending: deque[_ChatAttempt],
    deferred: deque[_ChatAttempt],
    fallback: deque[_ChatAttempt],
    held_back: Callable[[str, float], bool],
    now: float,
) -> _ChatAttempt:
    """Pick the next attempt of one buffered chat (shared by sync and async).

    The plan comes first. A deferred retry that still has to wait for its
    Retry-After goes behind a fallback model whose provider is not ``held_back``
    (rate-limited this request, cooling down, or backed off), so one slow 429
    never idles a request that another provider can answer now. Once no such
    model is left, the deferred retry runs.
    """
    if pending:
        return pending.popleft()
    head = deferred[0] if deferred else None
    if head is not None and head.retry_at is not None and head.retry_at > now:
        for index, attempt in enumerate(fallback):
            if not held_back(attempt.target.provider.id, now):
                del fallback[index]
                return attempt
    if deferred:
        return deferred.popleft()
    return fallback.popleft()


@dataclass
class _ProviderOrderStats:
    """Precomputed routing stats for one provider in a candidate set."""

    targets: list[Target]
    used: int = 0
    all_over: bool = True
    all_failing: bool = True
    best_score: float = float("inf")


class Pool:
    def __init__(
        self,
        providers: list[Provider],
        *,
        quota: QuotaStore | None = None,
        env: dict[str, str] | None = None,
        post: PostFn = default_post,
        cooldown_seconds: float = 60.0,
        clock: Callable[[], float] | None = None,
        embedders: list[Provider] | None = None,
        transcribers: list[Provider] | None = None,
        stream_post: StreamPostFn = default_stream_post,
        transcribe_post: MultipartPostFn = default_multipart_post,
        cache: Cache | None = None,
        metrics: Metrics | None = None,
        routing: str = "fair",
        on_event: EventHook | None = None,
        stats_store: StatsStore | None = None,
        route_health: RouteHealthStore | None = None,
        conformance: ConformanceStore | None = None,
    ):
        self.providers = providers
        # Auto-routable targets, plus every target by model name for explicit pins.
        enabled_targets: list[Target] = []
        targets_by_model: dict[str, list[Target]] = {}
        for provider in providers:
            for model_obj in provider.models:
                target = Target(provider, model_obj.name, model_obj.rpd, model_obj.context)
                targets_by_model.setdefault(model_obj.name, []).append(target)
                if model_obj.enabled and model_obj.auto:
                    enabled_targets.append(target)
        self._enabled_targets = tuple(enabled_targets)
        self._targets_by_model = {k: tuple(v) for k, v in targets_by_model.items()}
        self.embedders = embedders or []
        self.transcribers = transcribers or []
        self.env = env if env is not None else dict(os.environ)
        self._transcribe_post = transcribe_post
        self.quota = quota or QuotaStore(
            flush_every=_positive_int_setting(
                self.env, "FREELLMPOOL_QUOTA_FLUSH_EVERY", _SUCCESS_BATCH_SIZE
            ),
            flush_interval=_positive_float_setting(
                self.env,
                "FREELLMPOOL_QUOTA_FLUSH_INTERVAL",
                _SUCCESS_FLUSH_INTERVAL,
            ),
        )
        self._post = post
        self._stream_post = stream_post
        self._cache = cache
        self.cooldown_seconds = cooldown_seconds
        self._clock = clock or time.monotonic
        self.metrics = metrics or Metrics()
        self.route_health = route_health
        # Evidence is per endpoint (a Cloudflare account id is part of one), so a
        # store passed in without an environment reads under this pool's.
        self.conformance = conformance.bound_to(self.env) if conformance is not None else None
        # "fair"   — least-used provider first, then least-used model in provider.
        # "fast"   — lowest measured provider latency / failure penalty first.
        # "quality"— match prompt difficulty to model capability (benchmark-scored),
        #            so hard prompts get strong models and easy ones get light ones.
        # "legacy"/"model" keep the old per-(provider, model) balancing behavior.
        self.routing = normalize_routing_mode(routing)
        self._on_event = on_event
        # provider_id -> monotonic time until which to deprioritize after a 429
        self._cooldown_until: dict[str, float] = {}
        self._cooldown_lock = threading.Lock()
        # Provider-account quota failures apply to every model on that account.
        # Remember them longer than a transient 429 so sustained agent loops do
        # not retry a known-depleted catalog on every turn.
        self._account_backoff_until: dict[str, float] = {}
        # cumulative usage for the estimated-cost metric. `self.stats` is the
        # in-memory session counter; `_stats_store` (optional) persists lifetime
        # totals across restarts so the served-free / estimated-cost number grows.
        self.stats = {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "cache_hits": 0}
        self._stats_store = stats_store
        self._stats_lock = threading.Lock()  # the proxy serves requests on many threads
        # Context-window limits learned from provider errors, keyed by provider/model.
        # Lets the pool stop routing oversized requests to models it has seen reject
        # them, without a hand-maintained per-model context table.
        self._ctx_limits: dict[str, tuple[int, float]] = {}  # name -> (limit, learned_at)
        self._ctx_lock = threading.Lock()

    def _bump_stats(self, **deltas: int) -> None:
        """Thread-safe read-modify-write of the session stats counters, plus a
        write-through to the persistent lifetime store (outside the in-memory lock
        so disk I/O never serializes request accounting)."""
        with self._stats_lock:
            for key, delta in deltas.items():
                self.stats[key] = self.stats.get(key, 0) + delta
        if self._stats_store is not None:
            self._stats_store.add(**deltas)

    def stats_snapshot(self) -> dict[str, Any]:
        """A consistent copy of the session stats counters, read under the lock so
        readers (/status, MCP, CLI) never see a torn requests/tokens pair."""
        with self._stats_lock:
            return dict(self.stats)

    def flush(self) -> None:
        """Persist any batched quota, aggregate-stat, and route-health updates."""
        for store in (self.quota, self._stats_store, self.route_health):
            flush = getattr(store, "flush", None)
            if callable(flush):
                flush()

    def _chat_post_once(self, url: str, headers: dict[str, Any], body: dict[str, Any], timeout: float) -> Any:
        """Use one built-in transport attempt while preserving injected post APIs."""
        if self._post is default_post:
            return default_post(url, headers, body, timeout, max_attempts=1)
        return self._post(url, headers, body, timeout)

    def cooldown_snapshot(self, now: float) -> dict[str, float]:
        """Provider -> seconds remaining for transient or account-quota backoff."""
        with self._cooldown_lock:
            provider_ids = self._cooldown_until.keys() | self._account_backoff_until.keys()
            result = {
                provider_id: max(
                    0.0,
                    self._cooldown_until.get(provider_id, 0.0) - now,
                    self._account_backoff_until.get(provider_id, 0.0) - now,
                )
                for provider_id in provider_ids
            }
        if self.route_health is not None:
            for provider_id, remaining in self.route_health.provider_cooldowns().items():
                result[provider_id] = max(result.get(provider_id, 0.0), remaining)
        return result

    def lifetime_stats(self) -> dict[str, Any]:
        """Persistent lifetime totals (+ first_seen), or the in-memory session
        totals if no persistent store is wired."""
        if self._stats_store is not None:
            return self._stats_store.snapshot()
        return {**self.stats_snapshot(), "first_seen": None}

    def route_health_snapshot(self) -> Any:
        """Persistent health rows for status surfaces, or an empty mapping."""
        return self.route_health.snapshot() if self.route_health is not None else {}

    def route_cooldown_snapshot(self) -> dict[str, float]:
        """Persistent per-model circuit reset times for readiness surfaces."""
        return self.route_health.route_cooldowns() if self.route_health is not None else {}

    def conformance_snapshot(self) -> dict[str, Any]:
        """Sanitized per-model protocol evidence for status/model surfaces."""

        return self.conformance.snapshot() if self.conformance is not None else {
            "version": 1,
            "targets": {},
        }

    def _acquire_route(self, target: Target) -> HealthLease | None:
        if self.route_health is None:
            return HealthLease(started_at=time.time(), generations={})
        return self.route_health.acquire_many(
            (f"{target.provider.id}/*", target.name)
        )

    def _record_route_success(
        self,
        target: Target,
        latency_ms: float,
        lease: HealthLease,
    ) -> None:
        if self.route_health is None:
            return
        self.route_health.record_success_many(
            (target.name, f"{target.provider.id}/*"),
            latency_ms,
            lease=lease,
        )

    def _record_route_failure(
        self,
        target: Target,
        exc: Exception,
        lease: HealthLease,
    ) -> None:
        if self.route_health is None:
            return
        failure_class = _health_failure_class(exc, target.provider.id)
        counts = _is_health_failure(exc)
        retry_after = exc.retry_after if isinstance(exc, ProviderHTTPError) else None
        updates = [
            FailureUpdate(
                key=target.name,
                failure_class=failure_class,
                retry_after=retry_after,
                counts_for_health=counts,
                open_immediately=(
                    isinstance(exc, ProviderHTTPError) and exc.status == 429
                ),
            )
        ]
        if failure_class in {"rate_limit", "provider_quota", "auth"}:
            provider_retry = retry_after
            if failure_class == "provider_quota":
                provider_retry = max(
                    retry_after or 0.0,
                    _ACCOUNT_BACKOFF_SECONDS,
                    self.cooldown_seconds,
                )
            updates.append(
                FailureUpdate(
                    key=f"{target.provider.id}/*",
                    failure_class=failure_class,
                    retry_after=provider_retry,
                    counts_for_health=failure_class != "auth",
                    open_immediately=(
                        failure_class in {"rate_limit", "provider_quota"}
                    ),
                )
            )
        self.route_health.record_failures(
            updates,
            lease=lease,
        )

    def _record_route_empty(self, target: Target, lease: HealthLease) -> None:
        if self.route_health is not None:
            self.route_health.record_failure(target.name, "empty", lease=lease)

    def _refresh_route_lease(self, lease: HealthLease) -> HealthLease:
        """Keep one deferred retry authorized after its failure is persisted."""
        if self.route_health is None:
            return lease
        return self.route_health.refresh_lease(lease)

    def _release_local_saturation(
        self, target: Target, lease: HealthLease
    ) -> None:
        """Release a half-open probe that never reached the provider."""
        if self.route_health is not None:
            self.route_health.release_many(
                (f"{target.provider.id}/*", target.name), lease=lease
            )

    def _record_dispatch_failure(
        self, target: Target, exc: Exception, lease: HealthLease
    ) -> None:
        """Record a failed dispatch, unless our own connection pool was saturated
        and the request never reached the provider."""
        if _client._is_local_pool_timeout(exc):
            self._release_local_saturation(target, lease)
        else:
            self._record_route_failure(target, exc, lease)

    def rank_targets(
        self,
        messages: list[dict[str, Any]],
        *,
        routing: str | None = None,
        model: str | None = None,
        providers: Iterable[str] | None = None,
        task: str | None = None,
    ) -> list[Target]:
        """Public: the ordered candidate (provider, model) targets for ``messages``,
        using the same ordering the failover loop would. Powers the MCP route
        explainer and multi-model panel (which fan out across the top targets) without
        re-implementing routing. Read-only — does not call any provider."""
        provider_list = list(providers) if providers else None
        eff = normalize_routing_mode(routing, self.routing)
        difficulty = prompt_difficulty(messages) if eff == "quality" else None
        if eff == "quality":
            resolved_task = resolve_task(messages, task)
        else:
            validate_task(task)
            resolved_task = TASK_GENERAL
        return self._order(
            self._all_targets(include=provider_list, model=model),
            difficulty=difficulty,
            routing=eff,
            task=resolved_task,
        )

    def _mark_cooldown(self, provider_id: str, now: float) -> None:
        until = now + self.cooldown_seconds
        with self._cooldown_lock:
            self._cooldown_until[provider_id] = max(
                self._cooldown_until.get(provider_id, 0.0), until
            )

    def _held_back(self, provider_id: str, now: float) -> bool:
        """Cooling down after a 429 or backed off after account exhaustion."""
        return self._cooled(provider_id, now) or self._account_backed_off(provider_id, now)

    def _cooled(self, provider_id: str, now: float) -> bool:
        with self._cooldown_lock:
            return self._cooldown_until.get(provider_id, 0.0) > now

    def _mark_account_backoff(self, provider_id: str, now: float) -> None:
        until = now + max(_ACCOUNT_BACKOFF_SECONDS, self.cooldown_seconds)
        with self._cooldown_lock:
            self._account_backoff_until[provider_id] = max(
                self._account_backoff_until.get(provider_id, 0.0), until
            )

    def _account_backed_off(self, provider_id: str, now: float) -> bool:
        with self._cooldown_lock:
            return self._account_backoff_until.get(provider_id, 0.0) > now

    # ---- context-window awareness -------------------------------------

    def _effective_context(self, target: Target) -> int | None:
        """The tightest known context window for a target: the smaller of its
        declared size and any (non-expired) limit learned from a prior error."""
        learned = None
        with self._ctx_lock:
            entry = self._ctx_limits.get(target.name)
        if entry is not None and self._clock() - entry[1] < _CTX_LIMIT_TTL:
            learned = entry[0]
        sizes = [v for v in (target.context, learned) if v is not None]
        return min(sizes) if sizes else None

    def _learn_context_limit(self, target_name: str, limit: int) -> None:
        """Record a context-window limit revealed by a provider error (tighter wins,
        with a TTL). Implausibly small figures are ignored so a garbled error can't
        park a model."""
        if limit < _MIN_LEARNABLE_CONTEXT:
            return
        now = self._clock()
        with self._ctx_lock:
            prev = self._ctx_limits.get(target_name)
            # Keep a still-fresh, equal-or-tighter prior untouched — so a looser (or
            # repeated) value can't keep refreshing the tight limit's clock and defeat
            # the TTL. Only a strictly tighter new observation (or an expired/absent
            # prior) updates the entry and its timestamp.
            if prev is not None and now - prev[1] < _CTX_LIMIT_TTL and prev[0] <= limit:
                return
            self._ctx_limits[target_name] = (limit, now)

    # ---- construction -------------------------------------------------

    @classmethod
    def from_default_config(
        cls,
        *,
        env: dict[str, str] | None = None,
        quota: QuotaStore | None = None,
        post: PostFn = default_post,
        on_event: EventHook | None = None,
    ) -> Pool:
        from .plugins import with_registered_providers  # lazy: avoids import cycle

        # Merge config.toml [keys] underneath the real environment.
        env = effective_env(env)
        providers = configured_providers(with_registered_providers(load_catalog()), env)
        embedders = configured_embedders(load_embedders(), env)
        transcribers = configured_transcribers(load_transcribers(), env)
        cfg = settings(env)
        cooldown = float(cfg.get("cooldown_seconds", 60.0))
        ttl = float(env.get("FREELLMPOOL_CACHE_TTL") or cfg.get("cache_ttl", 0) or 0)
        cache = Cache(ttl) if ttl > 0 else None
        from .mode import default_routing_for_mode

        routing = default_routing_for_mode(env, cfg)
        return cls(
            providers,
            quota=quota,
            env=env,
            post=post,
            cooldown_seconds=cooldown,
            embedders=embedders,
            transcribers=transcribers,
            cache=cache,
            routing=routing,
            on_event=on_event,
            stats_store=StatsStore(
                flush_every=_positive_int_setting(
                    env, "FREELLMPOOL_STATS_FLUSH_EVERY", _SUCCESS_BATCH_SIZE
                ),
                flush_interval=_positive_float_setting(
                    env,
                    "FREELLMPOOL_STATS_FLUSH_INTERVAL",
                    _SUCCESS_FLUSH_INTERVAL,
                ),
            ),
            route_health=RouteHealthStore(
                path=default_route_health_path(env),
                base_cooldown=cooldown,
                success_flush_every=_positive_int_setting(
                    env,
                    "FREELLMPOOL_ROUTE_HEALTH_FLUSH_EVERY",
                    _SUCCESS_BATCH_SIZE,
                ),
                success_flush_interval=_positive_float_setting(
                    env,
                    "FREELLMPOOL_ROUTE_HEALTH_FLUSH_INTERVAL",
                    _SUCCESS_FLUSH_INTERVAL,
                ),
            ),
            conformance=ConformanceStore(default_conformance_path(env), env=env),
        )

    def embed(
        self,
        texts: str | list[str],
        *,
        model: str | None = None,
        providers: Iterable[str] | None = None,
        timeout: float = 90.0,
    ) -> EmbedReply:
        """Embed one or more texts, failing over across configured embedders."""
        inputs = [texts] if isinstance(texts, str) else list(texts)
        if not self.embedders:
            raise NoProvidersConfigured(
                "no embedder configured; set a key for one of: cohere, "
                "cloudflare, nvidia (see docs/ACCOUNTS.md)"
            )
        include = {p.strip() for p in providers} if providers else None
        # Like chat, an exact provider+model pin may use a row that is disabled
        # for automatic selection (e.g. a paid-plan route).
        exact_pin = model is not None and include is not None and len(include) == 1
        attempts: list[tuple[str, str]] = []
        client_error: ProviderHTTPError | None = None
        for emb in self.embedders:
            if include is not None and emb.id not in include:
                continue
            for m in emb.models:
                if not m.enabled and not exact_pin:
                    continue
                if model is not None and m.name != model:
                    continue
                target = Target(emb, m.name, m.rpd, m.context)
                lease = self._acquire_route(target)
                if lease is None:
                    attempts.append((target.name, "skipped (persistent circuit open)"))
                    continue
                started = self._clock()
                try:
                    reply = _client.embed(
                        emb,
                        m.name,
                        inputs,
                        api_key=emb.api_key(self.env),
                        env=self.env,
                        timeout=timeout,
                        post=self._post,
                    )
                except Exception as exc:  # noqa: BLE001 — try the next embedder
                    attempts.append((target.name, f"{type(exc).__name__}: {exc}"))
                    self._record_dispatch_failure(target, exc, lease)
                    if (
                        isinstance(exc, ProviderHTTPError)
                        and not exc.retryable
                        and not _is_account_quota_exhaustion(exc, target.provider.id)
                        and client_error is None
                    ):
                        client_error = exc
                    continue
                # Account for embeddings like chat: per-day quota + lifetime stats, so
                # a heavy embedding workload doesn't bypass RPD pacing / usage totals.
                self._record_route_success(
                    target,
                    max(0.0, (self._clock() - started) * 1000.0),
                    lease,
                )
                self.quota.record(emb.id, m.name)
                self._bump_stats(requests=1, prompt_tokens=reply.prompt_tokens or 0)
                return reply
        if not attempts:  # provider/model pins matched no configured embedder
            raise NoProvidersConfigured("no candidate embedder/model matched the given filters")
        raise _exhausted(attempts, client_error)

    def transcribe(
        self,
        audio: bytes,
        filename: str,
        *,
        model: str | None = None,
        providers: Iterable[str] | None = None,
        language: str | None = None,
        response_format: str = "json",
        timeout: float = 90.0,
    ) -> TranscribeReply:
        """Transcribe audio→text, failing over across configured transcribers (Whisper)."""
        if not self.transcribers:
            raise NoProvidersConfigured(
                "no transcriber configured; set a key for one of: groq (see docs/ACCOUNTS.md)"
            )
        include = {p.strip() for p in providers} if providers else None
        exact_pin = model is not None and include is not None and len(include) == 1
        attempts: list[tuple[str, str]] = []
        client_error: ProviderHTTPError | None = None
        for tr in self.transcribers:
            if include is not None and tr.id not in include:
                continue
            for m in tr.models:
                if not m.enabled and not exact_pin:
                    continue
                if model is not None and m.name != model:
                    continue
                target = Target(tr, m.name, m.rpd, m.context)
                lease = self._acquire_route(target)
                if lease is None:
                    attempts.append((target.name, "skipped (persistent circuit open)"))
                    continue
                started = self._clock()
                try:
                    reply = _client.transcribe(
                        tr,
                        m.name,
                        audio,
                        filename,
                        api_key=tr.api_key(self.env),
                        env=self.env,
                        language=language,
                        response_format=response_format,
                        timeout=timeout,
                        post=self._transcribe_post,
                    )
                except Exception as exc:  # noqa: BLE001 — try the next transcriber
                    attempts.append((target.name, f"{type(exc).__name__}: {exc}"))
                    self._record_dispatch_failure(target, exc, lease)
                    if (
                        isinstance(exc, ProviderHTTPError)
                        and not exc.retryable
                        and not _is_account_quota_exhaustion(exc, target.provider.id)
                        and client_error is None
                    ):
                        client_error = exc
                    continue
                self._record_route_success(
                    target,
                    max(0.0, (self._clock() - started) * 1000.0),
                    lease,
                )
                self.quota.record(tr.id, m.name)
                self._bump_stats(requests=1, prompt_tokens=reply.prompt_tokens or 0)
                return reply
        if not attempts:  # provider/model pins matched no configured transcriber
            raise NoProvidersConfigured("no candidate transcriber/model matched the given filters")
        raise _exhausted(attempts, client_error)

    # ---- candidate ordering -------------------------------------------

    def _all_targets(
        self,
        include: Iterable[str] | None = None,
        model: str | None = None,
    ) -> list[Target]:
        include_set = {p.strip() for p in include} if include else None
        source = self._targets_by_model.get(model, ()) if model is not None else self._enabled_targets
        if include_set is None:
            return list(source)
        return [target for target in source if target.provider.id in include_set]

    def _feature_targets(
        self,
        targets: list[Target],
        features: Iterable[str],
        *,
        exact_pin: bool,
    ) -> list[Target]:
        """Drop targets recorded as rejecting a required feature; keep exact pins."""

        wanted = frozenset(features)
        if not wanted or exact_pin or self.conformance is None:
            return targets
        return self.conformance.eligible_targets(targets, wanted)

    def _retry_at(self, exc: Exception) -> float:
        """When a deferred retry of a failed attempt may run (Retry-After or backoff)."""
        retry_after = exc.retry_after if isinstance(exc, ProviderHTTPError) else None
        wait = retry_after if retry_after is not None else _client._RETRY_BACKOFF_S
        return self._clock() + max(0.0, wait)

    def _verified_set(
        self,
        targets: list[Target],
        features: Iterable[str],
        *,
        exact_pin: bool,
    ) -> frozenset[Target]:
        """Targets with passing conformance evidence for every wanted feature."""

        wanted = frozenset(features)
        if not wanted or exact_pin or self.conformance is None or not targets:
            return frozenset()
        return frozenset(self.conformance.verified_targets(targets, wanted))

    def _prefer_verified(
        self,
        targets: list[Target],
        features: Iterable[str],
        *,
        exact_pin: bool,
    ) -> list[Target]:
        """Stable-partition an ordered route list: conformance-verified targets first."""

        verified = self._verified_set(targets, features, exact_pin=exact_pin)
        if not verified:
            return targets
        return [t for t in targets if t in verified] + [t for t in targets if t not in verified]

    def _attempt_queues(
        self,
        targets: list[Target],
        verified: frozenset[Target],
        *,
        exact_pin: bool,
    ) -> tuple[deque[_ChatAttempt], deque[_ChatAttempt]]:
        """Plan the failover order for one buffered chat (shared by sync and async).

        Providers that are cooling down or backed off go last, not skipped, so a
        transient 429 never fails a request outright; each target's state is read
        once so a concurrent 429 cannot put it in both buckets. Among the rest,
        conformance-verified targets come first. With several usable providers,
        each tier tries one target per provider (those may defer a Retry-After)
        before a second model of the same provider. A deferred retry still waiting
        on its Retry-After yields to a second model whose provider has not
        rate-limited this request and is not cooling down (``_next_attempt``).
        """
        now = self._clock()
        targets = [t for t in targets if t in verified] + [t for t in targets if t not in verified]
        cooled = {t for t in targets if self._held_back(t.provider.id, now)}
        sequence = [t for t in targets if t not in cooled] + [t for t in targets if t in cooled]
        usable = {
            t.provider.id
            for t in sequence
            if t.provider.keyless or t.provider.api_key(self.env) is not None
        }
        if exact_pin or len(usable) <= 1:
            return deque(_ChatAttempt(t) for t in sequence), deque()
        lead = [t for t in sequence if t in verified and t not in cooled]
        pending: deque[_ChatAttempt] = deque()
        if lead:
            first, rest = _provider_first_wave(lead)
            pending.extend(_ChatAttempt(t, allow_defer=True) for t in first)
            pending.extend(_ChatAttempt(t) for t in rest)
        first, rest = _provider_first_wave([t for t in sequence if t not in lead])
        pending.extend(_ChatAttempt(t, allow_defer=True) for t in first)
        return pending, deque(_ChatAttempt(t) for t in rest)

    def _order(
        self,
        targets: list[Target],
        difficulty: float | None = None,
        routing: str | None = None,
        task: str = TASK_GENERAL,
    ) -> list[Target]:
        """Order candidate targets for failover.

        ``fair`` (default): least-used provider first, then least-used model inside
        that provider. This prevents wide catalogs from getting extra traffic only
        because they expose more models.

        ``fast``: lowest measured provider latency / failure penalty first, then
        least-used provider.

        ``spread``: least-used *tier* first (usage bucketed by ``_SPREAD_BUCKET``) so load
        spreads across the WHOLE pool — no single provider hits its rate limit first — then
        fastest/healthiest within a tier. Best for sustained agentic loops on free tiers:
        the breadth of ``fair`` with the speed of ``fast``.

        ``quality``: match the request's ``difficulty`` (0–1) and bounded validated
        task evidence to each model's benchmark-scored capability — strong models
        for hard prompts, proven task fits when available, and light models for easy
        ones (rationing scarce strong-model quota). Ordered globally, not
        provider-grouped, since capability match is the opted-in intent.

        ``agent``: keep every turn on the strongest available benchmark capability
        tier, then spread usage and prefer healthy/fast targets within that tier.
        This avoids weak-model stalls in long tool loops without parking on one
        provider until its free quota is exhausted.

        ``legacy``/``model`` preserve the previous per-target balancing. Either way
        the ordering is a hint — failover still reaches all.
        """

        # One quota and metrics snapshot instead of locked reads per target (matters
        # for large catalogs and route explanations).
        snap = self.quota.snapshot()
        metrics = self.metrics
        msnap = metrics.snapshot()
        hsnap = self.route_health_snapshot()
        mode = normalize_routing_mode(routing, self.routing)

        def used_of(t: Target) -> int:
            return int(snap.get(f"{t.provider.id}::{t.model}", 0))

        def over_of(t: Target) -> int:
            return 1 if target_remaining(t, snap) == 0 else 0

        def stat_of(t: Target) -> Any:
            return msnap.get(t.name)

        def health_of(t: Target) -> Any:
            return hsnap.get(t.name)

        def failing_of(t: Target) -> bool:
            health = health_of(t)
            if health is not None and (
                health.state != "closed"
                or (
                    self.route_health is not None
                    and health.consecutive_failures >= self.route_health.failure_threshold
                )
            ):
                return True
            st = stat_of(t)
            return bool(st and st.failing)

        def score_of(t: Target) -> float:
            health = health_of(t)
            if health is not None:
                return score_record(health)
            return score_stat(stat_of(t))

        if mode == "agent":
            table = capability_table()
            provider_used: dict[str, int] = {}
            for target in targets:
                provider_id = target.provider.id
                provider_used[provider_id] = provider_used.get(provider_id, 0) + used_of(target)

            def agent_key(
                t: Target,
            ) -> tuple[int, int, int, int, int, float, float, int, int]:
                capability = model_capability(t.model, table)
                tier = int((capability + 1e-9) / _AGENT_CAPABILITY_TIER)
                account_used = provider_used[t.provider.id]
                return (
                    over_of(t),
                    1 if failing_of(t) else 0,
                    -tier,
                    account_used // _SPREAD_BUCKET,
                    used_of(t) // _SPREAD_BUCKET,
                    score_of(t),
                    -capability,
                    account_used,
                    used_of(t),
                )

            return sorted(targets, key=agent_key)

        if mode == "quality":
            table = capability_table()
            need = difficulty if difficulty is not None else 0.5
            task_table = task_evidence_table(task) if task != TASK_GENERAL else {}
            has_task_evidence = any(
                model_task_score(target.model, task_table) is not None
                for target in targets
            )

            def lat_pen(t: Target) -> float:
                # Latency penalty in [0,1]: a measured target's smoothed latency
                # scaled so anything >= _QUALITY_SLOW_S counts as fully slow; an
                # unmeasured one gets a neutral mid value so it is still sampled.
                # Because the capability under-power penalty is >=5 for any model
                # below the difficulty bar, this term only re-orders models that
                # *already clear* the bar — so quality stops parking on a giant that
                # takes tens of seconds when a comparably-capable model answers in ~1s.
                st = stat_of(t)
                latency = st.ewma_ms if st is not None else None
                if latency is None:
                    health = health_of(t)
                    latency = health.ewma_ms if health is not None else None
                if latency is None:
                    return _QUALITY_UNKNOWN_LAT
                return float(min(latency / 1000.0, _QUALITY_SLOW_S) / _QUALITY_SLOW_S)

            def quality_key(t: Target) -> tuple[int, int, float, int]:
                # over-budget, then known-failing sink to the back (still reachable);
                # then capability/task fit blended with latency; then least-used.
                # With no valid task evidence the added term is exactly zero.
                task_penalty = 0.0
                if has_task_evidence:
                    measured = model_task_score(t.model, task_table)
                    task_score = _QUALITY_UNKNOWN_TASK if measured is None else measured
                    task_penalty = (1.0 - task_score) * _QUALITY_TASK_WEIGHT
                return (
                    over_of(t),
                    1 if failing_of(t) else 0,
                    fit_penalty(model_capability(t.model, table), need)
                    + task_penalty
                    + lat_pen(t),
                    used_of(t),
                )

            return sorted(targets, key=quality_key)

        if mode in ("legacy", "model", "model-fast"):

            def legacy_fast_key(t: Target) -> tuple[int, float, int]:
                return (over_of(t), score_of(t), used_of(t))

            def legacy_fair_key(t: Target) -> tuple[int, int, int]:
                return (over_of(t), 1 if failing_of(t) else 0, used_of(t))

            key = legacy_fast_key if mode == "model-fast" else legacy_fair_key
            return sorted(targets, key=key)

        by_provider: dict[str, _ProviderOrderStats] = {}
        for target in targets:
            provider_id = target.provider.id
            stats = by_provider.setdefault(provider_id, _ProviderOrderStats(targets=[]))
            stats.targets.append(target)
            target_used = used_of(target)
            target_over = over_of(target)
            target_failing = failing_of(target)
            stats.used += target_used
            stats.all_over = stats.all_over and bool(target_over)
            stats.all_failing = stats.all_failing and target_failing
            stats.best_score = min(stats.best_score, score_of(target))

        def target_fair_key(t: Target) -> tuple[int, int, int]:
            return (over_of(t), 1 if failing_of(t) else 0, used_of(t))

        def target_fast_key(t: Target) -> tuple[int, float, int]:
            return (over_of(t), score_of(t), used_of(t))

        def target_spread_key(t: Target) -> tuple[int, int, int, float]:
            # least-used TIER first (spread across the whole pool), then fastest within tier.
            return (
                over_of(t),
                1 if failing_of(t) else 0,
                used_of(t) // _SPREAD_BUCKET,
                score_of(t),
            )

        if mode == "fast":

            def provider_fast_key(provider_id: str) -> tuple[int, float, int]:
                stats = by_provider[provider_id]
                return (1 if stats.all_over else 0, stats.best_score, stats.used)

            provider_order = sorted(by_provider, key=provider_fast_key)
            target_key: Callable[[Target], tuple[Any, ...]] = target_fast_key
        elif mode == "spread":

            def provider_spread_key(provider_id: str) -> tuple[int, int, int, float]:
                # group providers into usage tiers (least-used tier first → load spreads
                # across ALL providers), then prefer the fastest/healthiest within a tier.
                stats = by_provider[provider_id]
                return (
                    1 if stats.all_over else 0,
                    1 if stats.all_failing else 0,
                    stats.used // _SPREAD_BUCKET,
                    stats.best_score,
                )

            provider_order = sorted(by_provider, key=provider_spread_key)
            target_key = target_spread_key
        else:

            def provider_fair_key(provider_id: str) -> tuple[int, int, int]:
                stats = by_provider[provider_id]
                return (
                    1 if stats.all_over else 0,
                    1 if stats.all_failing else 0,
                    stats.used,
                )

            provider_order = sorted(by_provider, key=provider_fair_key)
            target_key = target_fair_key

        ordered: list[Target] = []
        for provider_id in provider_order:
            ordered.extend(sorted(by_provider[provider_id].targets, key=target_key))
        return ordered

    # ---- the main entrypoint ------------------------------------------

    def ask(
        self,
        prompt: str,
        *,
        system: str | None = None,
        model: str | None = None,
        providers: Iterable[str] | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.0,
        timeout: float = 90.0,
        tools: list[Any] | None = None,
        tool_choice: Any = None,
        routing: str | None = None,
        task: str | None = None,
    ) -> Reply:
        """Send ``prompt`` to the first provider that succeeds.

        ``model`` / ``providers`` optionally restrict the candidate set.
        ``routing`` overrides the pool's default routing mode for this request.
        Raises :class:`NoProvidersConfigured` if nothing is usable, or
        :class:`AllProvidersExhausted` if every candidate failed.
        """
        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        return self.chat(
            messages,
            model=model,
            providers=providers,
            max_tokens=max_tokens,
            temperature=temperature,
            timeout=timeout,
            tools=tools,
            tool_choice=tool_choice,
            routing=routing,
            task=task,
        )

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        providers: Iterable[str] | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.0,
        timeout: float = 90.0,
        tools: list[Any] | None = None,
        tool_choice: Any = None,
        response_format: Any = None,
        protocol: str | None = None,
        routing: str | None = None,
        task: str | None = None,
    ) -> Reply:
        """Like :meth:`ask` but takes raw OpenAI-style ``messages``.

        ``timeout`` is one overall deadline shared by every failover attempt.
        """
        if not self.providers:
            raise NoProvidersConfigured(
                "no provider has an API key set; see .env.example for the env vars"
            )

        provider_list = list(providers) if providers else None
        features = required_features(
            messages,
            tools=tools,
            response_format=response_format,
            protocol=protocol,
        )
        exact_pin = (
            model is not None and provider_list is not None and len(provider_list) == 1
        )
        candidates = self._feature_targets(
            self._all_targets(include=provider_list, model=model),
            features,
            exact_pin=exact_pin,
        )
        # Resolve the effective routing mode *before* the cache key so that a
        # per-request override (fast/quality/fair/…) keys its own cache bucket and
        # never serves a reply produced under a different mode's intent.
        eff = normalize_routing_mode(routing, self.routing)
        if eff == "quality":
            resolved_task = resolve_task(messages, task)
        else:
            validate_task(task)
            resolved_task = TASK_GENERAL
        cache_key = None
        if self._cache is not None:
            cache_key = self._cache.make_key(
                messages,
                model,
                provider_list,
                max_tokens,
                temperature,
                tools,
                tool_choice,
                eff,
                response_format=response_format,
                protocol=protocol,
                task=resolved_task,
            )
            cached = _cached_reply(self._cache.get(cache_key), candidates, self.env)
            if cached is not None:
                emit(self._on_event, "cache_hit", key=cache_key)
                self._bump_stats(cache_hits=1)
                return cached
            emit(self._on_event, "cache_miss", key=cache_key)

        difficulty = prompt_difficulty(messages, max_tokens, tools) if eff == "quality" else None
        targets = self._order(
            candidates,
            difficulty=difficulty,
            routing=eff,
            task=resolved_task,
        )
        if not targets:
            raise NoProvidersConfigured("no candidate (provider, model) matched the given filters")
        verified = self._verified_set(targets, features, exact_pin=exact_pin)
        deadline = self._clock() + max(0.0, timeout)
        pending, fallback = self._attempt_queues(targets, verified, exact_pin=exact_pin)
        deferred: deque[_ChatAttempt] = deque()

        attempts: list[tuple[str, str]] = []
        unavailable_providers: set[str] = set()  # provider-wide quota failures this request
        exhausted_accounts: set[str] = set()  # account-wide exhaustion this request
        client_error: ProviderHTTPError | None = None  # first non-retryable 4xx seen
        # Context-window awareness: estimate the request size once, skip models we
        # already know are too small, and fail loudly if nothing fits.
        est_tokens = estimate_input_tokens(messages, tools)
        ctx_overflow = False
        non_ctx_failure = False
        while pending or deferred or fallback:
            now = self._clock()
            attempt = _next_attempt(
                pending,
                deferred,
                fallback,
                lambda pid, at: pid in unavailable_providers or self._held_back(pid, at),
                now,
            )
            target = attempt.target
            is_deferred = attempt.retry_at is not None
            if is_deferred and target.provider.id in exhausted_accounts:
                # The account ran out after this retry was queued; waiting is pointless.
                attempts.append((target.name, "skipped (provider account exhausted this request)"))
                continue
            if attempt.retry_at is not None:
                # Only the part of the wait that other attempts have not used up.
                delay = _client._retry_delay_seconds(
                    max(0.0, attempt.retry_at - self._clock()),
                    0,
                    deadline,
                    self._clock,
                )
                if delay is None:
                    attempts.append((target.name, "skipped (retry delay exceeds timeout)"))
                    continue
                time.sleep(delay)
            if target.provider.id in unavailable_providers and not is_deferred:
                # A provider-wide quota failure already occurred this request; do
                # not waste calls on another model backed by the same account.
                attempts.append((target.name, "skipped (provider quota unavailable this request)"))
                continue
            api_key = target.provider.api_key(self.env)
            if api_key is None and not target.provider.keyless:  # pragma: no cover
                non_ctx_failure = True
                attempts.append((target.name, "missing api key"))
                continue
            cap = self._effective_context(target)
            needed = est_tokens + _client.effective_max_tokens(target.model, max_tokens)
            if cap is not None and needed > cap:
                attempts.append(
                    (target.name, f"skipped (context ~{cap} < needed ~{needed} tokens)")
                )
                emit(self._on_event, "context_skip", target=target.name, context=cap, needed=needed)
                ctx_overflow = True
                continue
            started = self._clock()
            remaining = deadline - started
            if remaining <= 0:
                attempts.append((target.name, "skipped (overall request timeout exhausted)"))
                break
            lease = attempt.lease
            if lease is None:
                lease = self._acquire_route(target)
            if lease is None:
                non_ctx_failure = True
                attempts.append((target.name, "skipped (persistent circuit open)"))
                emit(self._on_event, "circuit_skip", target=target.name)
                continue
            emit(self._on_event, "attempt", target=target.name, n=len(attempts) + 1)
            try:
                reply = _client.call(
                    target.provider,
                    target.model,
                    messages,
                    api_key=api_key,
                    env=self.env,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    timeout=remaining,
                    tools=tools,
                    tool_choice=tool_choice,
                    response_format=response_format,
                    post=(
                        self._chat_post_once
                        if attempt.allow_defer or is_deferred
                        else self._post
                    ),
                )
            except ProviderHTTPError as exc:
                is_ctx, limit = context_limit_from_error(exc.status, str(exc))
                if is_ctx:
                    self._record_route_failure(target, exc, lease)
                    ctx_overflow = True
                    if limit is not None:
                        self._learn_context_limit(target.name, limit)
                    emit(self._on_event, "error", target=target.name, reason=str(exc))
                    attempts.append(
                        (target.name, f"context window exceeded (limit ~{limit or '?'})")
                    )
                    continue
                account_exhausted = _is_account_quota_exhaustion(exc, target.provider.id)
                defer_retry = (
                    attempt.allow_defer
                    and _client._retryable(exc.status)
                    and not account_exhausted
                )
                if exc.status == 429:
                    self._mark_cooldown(target.provider.id, self._clock())
                    unavailable_providers.add(target.provider.id)
                    emit(self._on_event, "cooldown", target=target.name, status=429)
                if account_exhausted:
                    self._mark_account_backoff(target.provider.id, self._clock())
                    unavailable_providers.add(target.provider.id)
                    exhausted_accounts.add(target.provider.id)
                # Any non-context failure (incl. a rate-limit, which might have fit)
                # means "too long" isn't provably the whole story — stay generic.
                non_ctx_failure = True
                # A non-retryable 4xx usually means the request itself is invalid;
                # remember the first one so an exhausted pool can surface the real
                # client error instead of a generic 502. (Failover still proceeds —
                # another provider may accept it.)
                if not exc.retryable and not account_exhausted and client_error is None:
                    client_error = exc
                if _is_health_failure(exc):
                    self.metrics.record_failure(target.name, str(exc))
                # Failure and circuit transitions are durable before another
                # provider is tried. The refreshed lease authorizes only this
                # request's deferred retry and cannot override a newer generation.
                self._record_route_failure(target, exc, lease)
                if defer_retry:
                    deferred.append(
                        _ChatAttempt(
                            target,
                            lease=self._refresh_route_lease(lease),
                            retry_at=self._retry_at(exc),
                        )
                    )
                emit(self._on_event, "error", target=target.name, reason=str(exc))
                attempts.append((target.name, str(exc)))
                continue
            except Exception as exc:  # network error, etc. — try the next one
                non_ctx_failure = True
                defer_retry = attempt.allow_defer and _client._retryable_transport_exception(exc)
                local_saturation = _client._is_local_pool_timeout(exc)
                if local_saturation:
                    self._release_local_saturation(target, lease)
                else:
                    self.metrics.record_failure(target.name, f"{type(exc).__name__}: {exc}")
                    self._record_route_failure(target, exc, lease)
                if defer_retry:
                    deferred.append(
                        _ChatAttempt(
                            target,
                            lease=(
                                None
                                if local_saturation
                                else self._refresh_route_lease(lease)
                            ),
                            retry_at=self._retry_at(exc),
                        )
                    )
                emit(self._on_event, "error", target=target.name, reason=f"{type(exc).__name__}")
                attempts.append((target.name, f"{type(exc).__name__}: {exc}"))
                continue

            problem = _reply_problem(reply, tool_choice, response_format, tools)
            if problem is not None:
                non_ctx_failure = True
                self.metrics.record_failure(target.name, problem)
                self._record_route_empty(target, lease)
                emit(self._on_event, "error", target=target.name, reason=problem)
                attempts.append((target.name, problem))
                continue

            latency_ms = max(0.0, (self._clock() - started) * 1000.0)
            self.metrics.record_success(target.name, latency_ms)
            self._record_route_success(target, latency_ms, lease)
            emit(
                self._on_event,
                "success",
                target=target.name,
                latency_ms=round(latency_ms, 1),
                attempts=len(attempts) + 1,
            )
            self.quota.record(target.provider.id, target.model)
            reply.attempts = len(attempts) + 1
            self._bump_stats(
                requests=1,
                prompt_tokens=reply.prompt_tokens or 0,
                completion_tokens=reply.completion_tokens or 0,
            )
            # A cut-off answer is never cached: a hit would replay it as complete.
            if self._cache is not None and cache_key is not None and not reply.finish_reason:
                entry = _cache_entry(reply, target, self.env)
                if entry is not None:
                    self._cache.put(cache_key, entry)
                    emit(self._on_event, "cache_store", key=cache_key, target=target.name)
            return reply

        emit(self._on_event, "exhausted", attempts=len(attempts))
        raise _exhausted(
            attempts,
            client_error,
            context_only=ctx_overflow and not non_ctx_failure,
            est_tokens=est_tokens,
        )

    def stream_chat(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        providers: Iterable[str] | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.0,
        timeout: float = 90.0,
        routing: str | None = None,
        task: str | None = None,
        protocol: str | None = None,
    ) -> Generator[Any, None, None]:
        """Stream content deltas with token-level streaming.

        Yields a meta dict ``{"provider", "model"}`` first, then content-delta
        strings. If the provider stopped early, the same meta dict gains
        ``finish_reason`` ("length" or "content_filter") once the stream is
        drained. Failover happens *before* the first token (on a non-200); once
        tokens flow, freellmpool is committed to that provider. Gemini-adapter
        providers are skipped (no OpenAI-shape stream). ``timeout`` is one
        overall deadline shared by every pre-stream failover attempt.
        """
        if not self.providers:
            raise NoProvidersConfigured("no provider has an API key set")
        eff = normalize_routing_mode(routing, self.routing)
        difficulty = prompt_difficulty(messages, max_tokens) if eff == "quality" else None
        if eff == "quality":
            resolved_task = resolve_task(messages, task)
        else:
            validate_task(task)
            resolved_task = TASK_GENERAL
        provider_list = list(providers) if providers else None
        candidates = self._all_targets(include=provider_list, model=model)
        stream_features = required_features(messages, stream=True, protocol=protocol)
        stream_pin = model is not None and provider_list is not None and len(provider_list) == 1
        candidates = self._feature_targets(candidates, stream_features, exact_pin=stream_pin)
        targets = self._order(
            candidates,
            difficulty=difficulty,
            routing=eff,
            task=resolved_task,
        )
        targets = self._prefer_verified(targets, stream_features, exact_pin=stream_pin)
        # Native streaming speaks the OpenAI SSE shape only. Gemini and any
        # plugin adapter (including one registered over "openai") answer
        # through the buffered path instead.
        from .plugins import registered_adapters  # lazy: avoids import cycle

        custom = registered_adapters()
        targets = [
            t for t in targets if t.provider.adapter != "gemini" and t.provider.adapter not in custom
        ]
        if not targets:
            raise NoProvidersConfigured("no streamable (provider, model) matched the filters")

        now = self._clock()
        deadline = now + max(0.0, timeout)
        states = [
            (
                t,
                self._cooled(t.provider.id, now)
                or self._account_backed_off(t.provider.id, now),
            )
            for t in targets
        ]
        sequence = [t for t, c in states if not c] + [t for t, c in states if c]
        attempts: list[tuple[str, str]] = []
        unavailable_providers: set[str] = set()
        client_error: ProviderHTTPError | None = None
        est_tokens = estimate_input_tokens(messages)
        ctx_overflow = False
        non_ctx_failure = False
        for target in sequence:
            if target.provider.id in unavailable_providers:
                attempts.append((target.name, "skipped (provider quota unavailable this request)"))
                continue
            api_key = target.provider.api_key(self.env)
            if api_key is None and not target.provider.keyless:
                non_ctx_failure = True
                attempts.append((target.name, "missing api key"))
                continue
            cap = self._effective_context(target)
            needed = est_tokens + _client.effective_max_tokens(target.model, max_tokens)
            if cap is not None and needed > cap:
                attempts.append(
                    (target.name, f"skipped (context ~{cap} < needed ~{needed} tokens)")
                )
                emit(self._on_event, "context_skip", target=target.name, context=cap, needed=needed)
                ctx_overflow = True
                continue
            started = self._clock()
            remaining = deadline - started
            if remaining <= 0:
                attempts.append((target.name, "skipped (overall request timeout exhausted)"))
                break
            lease = self._acquire_route(target)
            if lease is None:
                non_ctx_failure = True
                attempts.append((target.name, "skipped (persistent circuit open)"))
                emit(self._on_event, "circuit_skip", target=target.name, stream=True)
                continue
            emit(self._on_event, "attempt", target=target.name, stream=True)
            outcome: dict[str, Any] = {}
            gen = _client.stream_call(
                target.provider,
                target.model,
                messages,
                api_key=api_key,
                env=self.env,
                max_tokens=max_tokens,
                temperature=temperature,
                timeout=remaining,
                stream_post=self._stream_post,
                outcome=outcome,
            )
            try:
                first = next(gen)  # triggers connection + status check
            except StopIteration:
                non_ctx_failure = True
                self.metrics.record_failure(target.name, "empty stream")
                self._record_route_empty(target, lease)
                emit(self._on_event, "error", target=target.name, reason="empty stream")
                attempts.append((target.name, "empty stream"))
                continue
            except ProviderHTTPError as exc:
                is_ctx, limit = context_limit_from_error(exc.status, str(exc))
                if is_ctx:
                    self._record_route_failure(target, exc, lease)
                    ctx_overflow = True
                    if limit is not None:
                        self._learn_context_limit(target.name, limit)
                    emit(self._on_event, "error", target=target.name, reason=str(exc))
                    attempts.append(
                        (target.name, f"context window exceeded (limit ~{limit or '?'})")
                    )
                    continue
                if exc.status == 429:
                    self._mark_cooldown(target.provider.id, self._clock())
                    unavailable_providers.add(target.provider.id)
                    emit(self._on_event, "cooldown", target=target.name, status=429)
                account_exhausted = _is_account_quota_exhaustion(exc, target.provider.id)
                if account_exhausted:
                    self._mark_account_backoff(target.provider.id, self._clock())
                    unavailable_providers.add(target.provider.id)
                # Any non-context failure (incl. a rate-limit, which might have fit)
                # means "too long" isn't provably the whole story — stay generic.
                non_ctx_failure = True
                if not exc.retryable and not account_exhausted and client_error is None:
                    client_error = exc
                if _is_health_failure(exc):
                    self.metrics.record_failure(target.name, str(exc))
                self._record_route_failure(target, exc, lease)
                emit(self._on_event, "error", target=target.name, reason=str(exc))
                attempts.append((target.name, str(exc)))
                continue
            except Exception as exc:  # noqa: BLE001
                non_ctx_failure = True
                if not _client._is_local_pool_timeout(exc):
                    self.metrics.record_failure(target.name, f"{type(exc).__name__}: {exc}")
                self._record_dispatch_failure(target, exc, lease)
                emit(self._on_event, "error", target=target.name, reason=f"{type(exc).__name__}")
                attempts.append((target.name, f"{type(exc).__name__}: {exc}"))
                continue

            # First byte arrived. Quota is spent now; the health outcome and the
            # success event (with this time-to-first-token latency) are recorded
            # once, when the stream has been read to the end.
            latency_ms = max(0.0, (self._clock() - started) * 1000.0)
            self.quota.record(target.provider.id, target.model)
            self._bump_stats(requests=1)
            meta: dict[str, Any] = {
                "provider": target.provider.id,
                "model": target.model,
                "attempts": len(attempts) + 1,
            }
            yield meta
            # Accumulate the streamed text so we can record token usage when the stream
            # ends. Providers rarely send a usage block on a stream, so without this the
            # session + lifetime token / savings totals — and the dashboard's tok/s — never
            # move for streaming clients (e.g. OpenCode). chars/4 ≈ tokens, matching
            # estimate_tokens; prompt size reuses est_tokens computed above.
            streamed_chars = len(first) if isinstance(first, str) else 0
            drained = False
            try:
                yield first
                for chunk in gen:
                    if isinstance(chunk, str):
                        streamed_chars += len(chunk)
                    yield chunk
            except Exception as exc:
                self.metrics.record_failure(
                    target.name,
                    f"{type(exc).__name__}: {exc}",
                )
                self._record_route_failure(target, exc, lease)
                emit(
                    self._on_event,
                    "error",
                    target=target.name,
                    reason=f"mid-stream {type(exc).__name__}",
                )
                raise
            else:
                drained = True
                if outcome.get("finish_reason"):
                    meta["finish_reason"] = outcome["finish_reason"]
                self.metrics.record_success(target.name, latency_ms)
                self._record_route_success(target, latency_ms, lease)
                emit(
                    self._on_event,
                    "success",
                    target=target.name,
                    latency_ms=round(latency_ms, 1),
                    stream=True,
                )
            finally:
                # The manual loop (vs `yield from`) doesn't auto-delegate close(), so on an
                # early consumer disconnect we must close the upstream stream ourselves to
                # release the provider HTTP connection promptly. Guard for iterators that
                # aren't generators. Only count a fully-drained stream — a disconnected/
                # truncated one isn't a completed response.
                closer = getattr(gen, "close", None)
                if callable(closer):
                    closer()
                if drained:
                    self._bump_stats(
                        prompt_tokens=max(0, est_tokens),
                        completion_tokens=streamed_chars // 4,
                    )
            return

        emit(self._on_event, "exhausted", attempts=len(attempts))
        raise _exhausted(
            attempts,
            client_error,
            context_only=ctx_overflow and not non_ctx_failure,
            est_tokens=est_tokens,
        )
