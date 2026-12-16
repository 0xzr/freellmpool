"""Async API: :class:`AsyncPool` mirrors :class:`~freellmpool.Pool` over httpx.AsyncClient.

    from freellmpool import AsyncPool

    async with AsyncPool.from_default_config() as pool:
        reply = await pool.aask("Explain CAP theorem in one sentence.")
        print(reply.text)

It shares the sync Pool's routing, quota, cooldown, metrics, and (opt-in) response
cache — only the HTTP I/O is async. A single ``httpx.AsyncClient`` is created lazily
and reused for the pool's lifetime; close it with ``await pool.aclose()`` or an
``async with``. If used across multiple event loops the client is recreated per loop.
"""

from __future__ import annotations

import asyncio
import threading
import weakref
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from contextvars import copy_context
from typing import Any

from . import client as _client
from .client import (
    _CONNECT_TIMEOUT,
    _USER_AGENT,
    _retryable,
    default_post,
)
from .config import provider_selection
from .conformance import required_features
from .context import context_limit_from_error
from .errors import (
    NoProvidersConfigured,
    ProviderHTTPError,
)
from .models import Provider, Reply
from .observe import emit
from .route_health import HealthLease
from .router import (
    Pool,
    Target,
    _cache_entry,
    _cached_reply,
    _ChatAttempt,
    _exhausted,
    _is_account_quota_exhaustion,
    _is_health_failure,
    _next_attempt,
    _reply_problem,
)
from .routing_modes import normalize_routing_mode

#: An async transport: ``await apost(url, headers, json_body, timeout) -> HTTPResult``.
AsyncPostFn = Callable[[str, dict[str, Any], dict[str, Any], float], Awaitable["_client.HTTPResult"]]


async def _aread_capped_response(chunks: Any, deadline: float, timeout: float) -> tuple[bytes, str]:
    out: list[bytes] = []
    total = 0
    loop = asyncio.get_running_loop()
    async for chunk in chunks:
        total += len(chunk)
        if total > _client._MAX_RESPONSE_BYTES:
            raise ProviderHTTPError(
                502,
                f"upstream response exceeded {_client._MAX_RESPONSE_BYTES} bytes",
                retryable=True,
            )
        _client._check_response_deadline(loop.time(), deadline, timeout)
        out.append(chunk)
    _client._check_response_deadline(loop.time(), deadline, timeout)
    raw = b"".join(out)
    return raw, raw.decode("utf-8", "replace")


class AsyncPool:
    """Async counterpart to :class:`~freellmpool.Pool`.

    Wraps a sync ``Pool`` for all configuration and bookkeeping; pass ``apost`` to
    inject a transport (the test suite does this to avoid the network).
    """

    def __init__(self, pool: Pool, *, apost: AsyncPostFn | None = None):
        self._pool = pool
        if apost is None and pool._post is not default_post:
            # Never silently replace an injected transport with a network
            # client when moving from Pool to AsyncPool. Run a synchronous
            # callback off-loop, under the same deadline as an async one.
            async def threaded_post(
                url: str, headers: dict[str, Any], body: dict[str, Any], timeout: float
            ) -> _client.HTTPResult:
                return await asyncio.to_thread(pool._post, url, headers, body, timeout)

            apost = threaded_post
        self._apost_fn = apost
        self._accounting: set[asyncio.Future[None]] = set()
        self._aclient: Any = None  # lazy httpx.AsyncClient
        self._aclient_loop: asyncio.AbstractEventLoop | None = None  # the loop the client is bound to
        self._client_guard: tuple[
            weakref.ReferenceType[asyncio.AbstractEventLoop], asyncio.Lock
        ] | None = None

    @classmethod
    def from_default_config(
        cls, *, apost: AsyncPostFn | None = None, **kwargs: Any
    ) -> AsyncPool:
        return cls(Pool.from_default_config(**kwargs), apost=apost)

    # ---- expose the underlying pool's config -------------------------
    @property
    def providers(self) -> list[Provider]:
        return self._pool.providers

    @property
    def metrics(self) -> Any:
        return self._pool.metrics

    @property
    def env(self) -> dict[str, str]:
        return self._pool.env

    @property
    def stats(self) -> dict[str, Any]:
        return self._pool.stats

    @property
    def quota(self) -> Any:
        return self._pool.quota

    # ---- client lifecycle --------------------------------------------
    def _client_lock(self, loop: asyncio.AbstractEventLoop) -> asyncio.Lock:
        # A contended asyncio.Lock binds to its loop. On a later asyncio.run
        # replace the lock as well as the HTTP client. Keep this separate from
        # _aclient_loop: closing detaches the client before it finishes awaiting.
        guard = self._client_guard
        if guard is None or guard[0]() is not loop:
            guard = (weakref.ref(loop), asyncio.Lock())
            self._client_guard = guard
        return guard[1]

    async def _client_obj(self) -> Any:
        import httpx

        running = asyncio.get_running_loop()
        async with self._client_lock(running):
            # An AsyncClient is bound to the loop that created it; if we're now on
            # a different loop (e.g. a second asyncio.run), drop the stale one.
            if self._aclient is not None and self._aclient_loop is not running:
                try:
                    await self._close_client_locked()
                except Exception:  # noqa: BLE001 — old loop may be closed
                    pass
            if self._aclient is None:
                self._aclient = _client._http_client(
                    httpx.AsyncClient,
                    httpx.AsyncHTTPTransport,
                    headers={"User-Agent": _USER_AGENT},
                    limits=httpx.Limits(
                        max_keepalive_connections=20, max_connections=100, keepalive_expiry=30.0
                    ),
                    # Keep provider credentials on the validated origin. A public
                    # provider URL could otherwise redirect to a loopback/private
                    # target and receive the Authorization header.
                    follow_redirects=False,
                )
                self._aclient_loop = running
            return self._aclient

    async def _close_client_locked(self) -> None:
        # HTTPX can mark the client closed before its transport raises or is
        # cancelled. Detach first so the next call cannot reuse that client.
        client = self._aclient
        self._aclient = None
        self._aclient_loop = None
        if client is not None:
            await client.aclose()

    async def aclose(self) -> None:
        try:
            async with self._client_lock(asyncio.get_running_loop()):
                await self._close_client_locked()
        finally:
            # Closing is a durability boundary. Let the caller cancel, but
            # not between draining successful requests and flushing the stores.
            cleanup = asyncio.create_task(self._flush_accounting())
            cancelled = None
            # A timeout and a surrounding task group can both cancel close.
            # Re-shield every wait; a bare second await would cancel gather
            # and any still-queued accounting work it is draining.
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError as exc:
                    cancelled = exc
            cleanup.result()  # propagate cleanup failures, including cancellation
            if cancelled is not None:
                raise cancelled

    async def _flush_accounting(self) -> None:
        loop = asyncio.get_running_loop()
        pending = [job for job in self._accounting.copy() if job.get_loop() is loop]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await asyncio.to_thread(self._pool.flush)

    async def __aenter__(self) -> AsyncPool:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()

    async def _apost(
        self,
        url: str,
        headers: dict[str, Any],
        body: dict[str, Any],
        timeout: float,
        *,
        max_attempts: int | None = None,
    ) -> Any:
        # HTTPX times individual phases. An idle response, slow client
        # acquisition or a custom transport may otherwise outlive their sum.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        timer = asyncio.timeout_at(deadline)
        client = None
        try:
            async with timer:
                if self._apost_fn is not None:
                    result = await self._apost_fn(url, headers, body, timeout)
                    _client._check_response_deadline(loop.time(), deadline, timeout)
                    return result
                client = await self._client_obj()
                return await self._http_post(client, url, headers, body, deadline, max_attempts)
        except TimeoutError as exc:
            if not timer.expired():
                raise  # The transport raised its own error.
            if client is None and self._apost_fn is None:
                import httpx

                raise httpx.PoolTimeout("request deadline expired acquiring the HTTP client") from exc
            raise ProviderHTTPError(504, "upstream exceeded request deadline", retryable=True) from exc

    async def _http_post(
        self,
        client: Any,
        url: str,
        headers: dict[str, Any],
        body: dict[str, Any],
        deadline: float,
        max_attempts: int | None,
    ) -> _client.HTTPResult:
        import httpx

        attempt_limit = (
            _client._MAX_TRANSPORT_ATTEMPTS
            if max_attempts is None
            else max(1, int(max_attempts))
        )
        last_exc: httpx.HTTPError | None = None
        last_result: _client.HTTPResult | None = None
        for attempt in range(attempt_limit):
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                if attempt == 0:
                    raise httpx.PoolTimeout("request deadline expired acquiring the HTTP client")
                break
            try:
                async with client.stream(
                    "POST",
                    url,
                    headers=headers,
                    json=body,
                    timeout=httpx.Timeout(remaining, connect=min(_CONNECT_TIMEOUT, remaining)),
                ) as resp:
                    raw, text = await _aread_capped_response(
                        resp.aiter_bytes(), deadline, remaining
                    )
                    status = resp.status_code
                    response_headers = dict(resp.headers)
            except httpx.HTTPError as exc:
                last_exc = exc
                if not _client._retryable_transport_error(exc, httpx):
                    raise
                if attempt + 1 >= attempt_limit:
                    raise
                delay = _client._retry_delay_monotonic(None, attempt, deadline, asyncio.get_running_loop().time)
                if delay is None:
                    raise
                await asyncio.sleep(delay)
                continue
            result = _client._json_result(status, raw, text, headers=response_headers)
            last_result = result
            if _retryable(result.status) and attempt + 1 < attempt_limit:
                delay = _client._retry_delay_monotonic(
                    result, attempt, deadline, asyncio.get_running_loop().time
                )
                if delay is not None:
                    await asyncio.sleep(delay)
                    continue
            return result
        if last_exc is not None:  # pragma: no cover - loop structure guard
            raise last_exc
        if last_result is not None:
            return last_result
        raise ProviderHTTPError(502, "transport retry loop exhausted", retryable=True)

    # ---- per-target async dispatch -----------------------------------
    async def _acall(
        self,
        provider: Provider,
        model: str,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int,
        temperature: float,
        timeout: float,
        tools: Any,
        tool_choice: Any,
        response_format: Any,
        max_transport_attempts: int | None = None,
    ) -> Reply:
        max_tokens = _client.effective_max_tokens(model, max_tokens)
        api_key = provider.api_key(self.env)
        from .plugins import registered_adapters

        if provider.adapter in registered_adapters():
            # A plugin-registered (sync) adapter, including one that replaces a
            # built-in name: run it off the event loop exactly as the sync Pool
            # would. Unknown names fall through to the native async openai shape
            # (matching client._resolve_adapter).
            return await asyncio.to_thread(
                _client.call,
                provider,
                model,
                messages,
                api_key=api_key,
                env=self.env,
                max_tokens=max_tokens,
                temperature=temperature,
                timeout=timeout,
                tools=tools,
                tool_choice=tool_choice,
                response_format=response_format,
                post=(
                    self._pool._chat_post_once
                    if max_transport_attempts == 1
                    else self._pool._post
                ),
            )
        if provider.adapter == "gemini":
            _client._check_gemini_options(tools, response_format)
            return await self._acall_gemini(
                provider,
                model,
                messages,
                api_key=api_key,
                max_tokens=max_tokens,
                temperature=temperature,
                timeout=timeout,
                max_transport_attempts=max_transport_attempts,
            )
        return await self._acall_openai(
            provider,
            model,
            messages,
            api_key=api_key,
            max_tokens=max_tokens,
            temperature=temperature,
            timeout=timeout,
            tools=tools,
            tool_choice=tool_choice,
            response_format=response_format,
            max_transport_attempts=max_transport_attempts,
        )

    async def _acall_openai(
        self,
        provider: Any,
        model: Any,
        messages: Any,
        *,
        api_key: Any,
        max_tokens: Any,
        temperature: Any,
        timeout: Any,
        tools: Any,
        tool_choice: Any,
        response_format: Any,
        max_transport_attempts: Any,
    ) -> Reply:
        url, headers, body = _client._openai_chat_request(
            provider,
            model,
            messages,
            api_key=api_key,
            env=self.env,
            max_tokens=max_tokens,
            temperature=temperature,
            tools=tools,
            tool_choice=tool_choice,
            response_format=response_format,
        )
        result = await self._apost(
            url,
            headers,
            body,
            timeout,
            max_attempts=max_transport_attempts,
        )
        if result.status != 200:
            raise _client._provider_http_error(result)
        return _client._openai_reply(
            provider, model, result.body, result.headers, history=messages,
        )

    async def _acall_gemini(
        self,
        provider: Any,
        model: Any,
        messages: Any,
        *,
        api_key: Any,
        max_tokens: Any,
        temperature: Any,
        timeout: Any,
        max_transport_attempts: Any = None,
    ) -> Reply:
        url, headers, body = _client._gemini_request(
            provider, model, messages, api_key=api_key, max_tokens=max_tokens, temperature=temperature,
        )
        result = await self._apost(
            url,
            headers,
            body,
            timeout,
            max_attempts=max_transport_attempts,
        )
        if result.status != 200:
            raise _client._provider_http_error(result)
        return _client._gemini_reply(provider, model, result.body, result.headers)

    async def _acquire_route(self, target: Target) -> HealthLease | None:
        """Return a probe to the store if its caller cancels during disk I/O."""
        pool = self._pool
        if pool.route_health is None:
            return pool._acquire_route(target)

        # Cancelling to_thread does not stop an already running worker.
        # Hand off release responsibility under a short lock, never held
        # during disk I/O, so cancellation need not wait for a slow acquire.
        handoff = threading.Lock()
        cancelled = False
        acquired: HealthLease | None = None

        def acquire() -> HealthLease | None:
            nonlocal acquired
            lease = pool._acquire_route(target)
            with handoff:
                if not cancelled:
                    acquired = lease
                    return lease
            if lease is not None:
                pool._release_incomplete_probe(target, lease)
            return None

        try:
            return await asyncio.to_thread(acquire)
        except asyncio.CancelledError:
            with handoff:
                cancelled = True
                lease = acquired
            if lease is not None:
                await asyncio.to_thread(pool._release_incomplete_probe, target, lease)
            raise

    async def _account_success(
        self, target: Target, latency_ms: float, lease: HealthLease, reply: Reply
    ) -> None:
        """Once a provider succeeds, cancellation must not split its accounting."""
        pool = self._pool

        def write() -> None:
            pool._record_route_success(target, latency_ms, lease)
            pool.quota.record(target.provider.id, target.model)
            pool._bump_stats(
                requests=1,
                prompt_tokens=reply.prompt_tokens or 0,
                completion_tokens=reply.completion_tokens or 0,
            )

        def finished(job: asyncio.Future[None]) -> None:
            self._accounting.discard(job)
            if not job.cancelled():
                job.exception()  # observe errors even if the waiter was cancelled

        # Submit before yielding. An extra task wrapping to_thread can itself
        # be cancelled at loop shutdown while this write is still queued.
        job = asyncio.get_running_loop().run_in_executor(None, copy_context().run, write)
        self._accounting.add(job)
        job.add_done_callback(finished)
        await asyncio.shield(job)

    # ---- entrypoints --------------------------------------------------
    async def aask(self, prompt: str, *, system: str | None = None, **kwargs: Any) -> Reply:
        messages: list[dict[str, Any]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        return await self.achat(messages, **kwargs)

    async def achat(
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
        """Async failover completion — same routing/cache/metrics as :meth:`Pool.chat`.

        ``timeout`` is one overall deadline shared by every failover attempt.
        """
        p = self._pool
        if not p.providers:
            raise NoProvidersConfigured("no provider has an API key set")
        deadline = p._clock() + max(0.0, timeout)
        provider_list = provider_selection(providers)
        eff = normalize_routing_mode(routing, p.routing)
        features = required_features(
            messages,
            tools=tools,
            response_format=response_format,
            protocol=protocol,
        )
        exact_pin = (
            model is not None and provider_list is not None and len(provider_list) == 1
        )
        candidates, verified = await asyncio.to_thread(
            p._feature_plan,
            p._all_targets(include=provider_list, model=model),
            features,
            exact_pin=exact_pin,
        )

        resolved_task = p._ranking_task(
            candidates, messages, eff, task, for_cache=p._cache is not None,
        )
        cache_key = None
        if p._cache is not None:
            cache_key = p._cache.make_key(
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
            cached = _cached_reply(
                await asyncio.to_thread(p._cache.get, cache_key),  # blocking sqlite off-loop
                candidates,
                p.env,
                response_format,
            )
            if cached is not None:
                emit(p._on_event, "cache_hit", key=cache_key)
                await asyncio.to_thread(p._bump_stats, cache_hits=1)
                return cached
            emit(p._on_event, "cache_miss", key=cache_key)

        targets, est_tokens = await asyncio.to_thread(
            p._plan_chat, candidates, messages, max_tokens, eff, resolved_task, tools,
        )
        if not targets:
            raise NoProvidersConfigured("no candidate (provider, model) matched the given filters")
        pending, fallback = p._attempt_queues(targets, verified, exact_pin=exact_pin)
        deferred: deque[_ChatAttempt] = deque()
        # Keep local skips in the diagnostic trail, not the provider attempt count.
        attempts: list[tuple[str, str]] = []
        dispatched = 0
        unavailable_providers: set[str] = set()
        exhausted_accounts: set[str] = set()
        client_error: ProviderHTTPError | None = None
        ctx_overflow = False
        non_ctx_failure = False
        while pending or deferred or fallback:
            now = p._clock()
            attempt = _next_attempt(
                pending,
                deferred,
                fallback,
                lambda pid, at: pid in unavailable_providers or p._held_back(pid, at),
                now,
            )
            target = attempt.target
            is_deferred = attempt.retry_at is not None
            if is_deferred and target.provider.id in exhausted_accounts:
                # The account ran out after this retry was queued; waiting is pointless.
                attempts.append((target.name, "skipped (provider account exhausted this request)"))
                continue
            if attempt.retry_at is not None:
                delay = _client._retry_delay_seconds(
                    max(0.0, attempt.retry_at - p._clock()),
                    0,
                    deadline,
                    p._clock,
                )
                if delay is None:
                    attempts.append((target.name, "skipped (retry delay exceeds timeout)"))
                    continue
                await asyncio.sleep(delay)
            if target.provider.id in unavailable_providers and not is_deferred:
                attempts.append((target.name, "skipped (provider quota unavailable this request)"))
                continue
            api_key = target.provider.api_key(self.env)
            if api_key is None and not target.provider.keyless:
                non_ctx_failure = True
                attempts.append((target.name, "missing api key"))
                continue
            cap = p._effective_context(target)
            needed = est_tokens + _client.effective_max_tokens(target.model, max_tokens)
            if cap is not None and needed > cap:
                attempts.append(
                    (target.name, f"skipped (context ~{cap} < needed ~{needed} tokens)")
                )
                emit(p._on_event, "context_skip", target=target.name, context=cap, needed=needed)
                ctx_overflow = True
                continue
            if p._clock() >= deadline:
                non_ctx_failure = True
                attempts.append((target.name, "skipped (overall request timeout exhausted)"))
                break
            lease = attempt.lease
            if lease is None:
                lease = await self._acquire_route(target)
            if lease is None:
                non_ctx_failure = True
                attempts.append((target.name, p._route_skip_note()))
                emit(p._on_event, "circuit_skip", target=target.name)
                continue
            try:
                started = p._attempt_start(target, deadline, n=dispatched + 1)
            except BaseException:
                await asyncio.to_thread(p._release_incomplete_probe, target, lease)
                raise
            remaining = deadline - started
            if remaining <= 0:
                await asyncio.to_thread(p._release_incomplete_probe, target, lease)
                non_ctx_failure = True
                attempts.append((target.name, "skipped (overall request timeout exhausted)"))
                break
            dispatched += 1
            try:
                reply = await self._acall(
                    target.provider,
                    target.model,
                    messages,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    timeout=remaining,
                    tools=tools,
                    tool_choice=tool_choice,
                    response_format=response_format,
                    max_transport_attempts=(
                        1 if attempt.allow_defer or is_deferred else None
                    ),
                )
            except asyncio.CancelledError:
                await asyncio.to_thread(p._release_incomplete_probe, target, lease)
                raise
            except ProviderHTTPError as exc:
                is_ctx, limit = context_limit_from_error(
                    exc.status, str(exc), error_type=exc.error_type, error_code=exc.error_code
                )
                if is_ctx:
                    await asyncio.to_thread(
                        p._record_route_failure, target, exc, lease
                    )
                    ctx_overflow = True
                    if limit is not None:
                        p._learn_context_limit(target.name, limit)
                    emit(p._on_event, "error", target=target.name, reason=str(exc))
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
                    p._mark_cooldown(target.provider.id, p._clock(), exc.retry_after)
                    unavailable_providers.add(target.provider.id)
                    emit(p._on_event, "cooldown", target=target.name, status=429)
                if account_exhausted:
                    p._mark_account_backoff(target.provider.id, p._clock(), exc.retry_after)
                    unavailable_providers.add(target.provider.id)
                    exhausted_accounts.add(target.provider.id)
                # Any non-context failure (incl. a rate-limit, which might have fit)
                # means "too long" isn't provably the whole story — stay generic.
                non_ctx_failure = True
                if not exc.retryable and not account_exhausted and client_error is None:
                    client_error = exc
                if _is_health_failure(exc):
                    p.metrics.record_failure(target.name, str(exc))
                await asyncio.to_thread(p._record_route_failure, target, exc, lease)
                if defer_retry:
                    retry_at = p._retry_at(exc)
                    retry_lease = await asyncio.to_thread(
                        p._refresh_route_lease, lease
                    )
                    deferred.append(
                        _ChatAttempt(target, lease=retry_lease, retry_at=retry_at)
                    )
                emit(p._on_event, "error", target=target.name, reason=str(exc))
                attempts.append((target.name, str(exc)))
                continue
            except Exception as exc:  # noqa: BLE001
                non_ctx_failure = True
                defer_retry = attempt.allow_defer and _client._retryable_transport_exception(exc)
                local_saturation = _client._is_local_pool_timeout(exc)
                if local_saturation:
                    await asyncio.to_thread(
                        p._release_incomplete_probe, target, lease
                    )
                    retry_lease = None
                else:
                    p.metrics.record_failure(target.name, f"{type(exc).__name__}: {exc}")
                    await asyncio.to_thread(
                        p._record_route_failure, target, exc, lease
                    )
                    retry_lease = await asyncio.to_thread(
                        p._refresh_route_lease, lease
                    )
                if defer_retry:
                    deferred.append(
                        _ChatAttempt(
                            target, lease=retry_lease, retry_at=p._retry_at(exc)
                        )
                    )
                emit(p._on_event, "error", target=target.name, reason=f"{type(exc).__name__}")
                attempts.append((target.name, f"{type(exc).__name__}: {exc}"))
                continue

            problem = _reply_problem(reply, tool_choice, response_format, tools, history=messages)
            if problem is not None:
                non_ctx_failure = True
                p.metrics.record_failure(target.name, problem)
                await asyncio.to_thread(p._record_route_empty, target, lease)
                emit(p._on_event, "error", target=target.name, reason=problem)
                attempts.append((target.name, problem))
                continue

            latency_ms = max(0.0, (p._clock() - started) * 1000.0)
            p.metrics.record_success(target.name, latency_ms)
            reply.attempts = dispatched
            await self._account_success(target, latency_ms, lease, reply)
            emit(
                p._on_event,
                "success",
                target=target.name,
                latency_ms=round(latency_ms, 1),
                attempts=dispatched,
            )
            # A cut-off answer is never cached: a hit would replay it as complete.
            if p._cache is not None and cache_key is not None and not reply.finish_reason:
                entry = _cache_entry(reply, target, p.env)
                if entry is not None:
                    stored = await asyncio.to_thread(p._cache.put, cache_key, entry)
                    event = "cache_store" if stored else "cache_store_failed"
                    emit(p._on_event, event, key=cache_key, target=target.name)
            return reply

        emit(p._on_event, "exhausted", attempts=dispatched)
        raise _exhausted(
            attempts,
            client_error,
            context_only=ctx_overflow and not non_ctx_failure,
            est_tokens=est_tokens,
        )
