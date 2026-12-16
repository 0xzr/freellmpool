"""HTTP client and per-adapter request/response shaping.

Three adapters cover every provider in the catalog:

* ``openai``     — standard ``/chat/completions`` (Groq, Cerebras, OpenRouter,
                   Kilo, Mistral, Cohere, SambaNova, ...).
* ``cloudflare`` — Cloudflare Workers AI, which exposes an OpenAI-compatible
                   route once ``{account_id}`` is substituted into the URL.
* ``gemini``     — Google Generative Language API (different body shape).

All network access goes through a single injectable ``post`` callable so the
router and adapters can be unit-tested without touching the network.
"""

from __future__ import annotations

import json
import logging
import math
import random
import re
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any, TypeGuard, cast

from ._version import __version__
from .errors import ProviderHTTPError
from .models import EmbedReply, Provider, Reply, TranscribeReply

Message = dict[str, str]

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)
# Reasoning models burn output budget on hidden reasoning; give them headroom
# if the caller left max_tokens at a small default.
_THINKING_HINTS = (
    "glm-4.7",
    "glm-5",  # GLM-5.x reasons first; a small budget comes back with no content
    "-r1",
    "reasoning",
    "thinking",
    "magistral",
    "deepseek-r1",
    "nemotron",
    "gpt-oss",  # emits reasoning; needs token headroom or content comes back empty
    "gemini-3.6",
    "gemini-3.7",
)
_THINKING_FLOOR = 4096  # room for reasoning, but under caps like Groq's gpt-oss limit


def _is_thinking(model: str) -> bool:
    m = model.lower()
    return any(h in m for h in _THINKING_HINTS)


def effective_max_tokens(model: str, max_tokens: int, *, thinking_floor: bool = True) -> int:
    """The completion budget a request really sends: a reasoning model gets at
    least ``_THINKING_FLOOR`` so hidden reasoning cannot eat the whole answer.
    Buffered and streamed requests, and the router's context-window checks, all
    use this, so one request has one budget whichever path serves it."""
    if thinking_floor and _is_thinking(model) and max_tokens < _THINKING_FLOOR:
        return _THINKING_FLOOR
    return max_tokens


def _strip_think(text: str) -> str:
    return _THINK_RE.sub("", text).strip()


def _token_count(value: object) -> int | None:
    """A provider usage counter as a non-negative int, or None if absent/malformed."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        # ASCII digits only ("²" passes isdigit), and short enough for int().
        return int(text) if text.isascii() and text.isdigit() and len(text) <= 18 else None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and value == value and 0 <= value < float("inf"):
        return int(value)
    return None


# Provider stop reasons that mean "the answer is not complete", normalized to the
# OpenAI names. Anything else (stop, tool_calls, STOP, ...) is a normal finish.
_EARLY_FINISH = {
    "length": "length",
    "max_tokens": "length",
    "MAX_TOKENS": "length",
    "content_filter": "content_filter",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
    "BLOCKLIST": "content_filter",
    "PROHIBITED_CONTENT": "content_filter",
    "SPII": "content_filter",
}


def _stream_error(event: dict[str, Any], choice: object) -> str | None:
    """The failure a stream event or completion body reports, or None: a
    top-level or choice-level ``error`` (any non-null value, even ``{}``) or
    ``finish_reason: "error"``."""
    choice = choice if isinstance(choice, dict) else {}
    for error in (event.get("error"), choice.get("error")):
        if error is not None and error is not False:
            message = error.get("message") if isinstance(error, dict) else error
            return str(message or "error event")
    if choice.get("finish_reason") == "error":
        return "finish_reason error"
    return None


def _early_finish(value: object) -> str | None:
    return _EARLY_FINISH.get(value) if isinstance(value, str) else None


def _usage_of(body: dict[str, Any], key: str = "usage") -> dict[str, Any]:
    usage = body.get(key)
    return usage if isinstance(usage, dict) else {}


def _valid_tool_calls(raw: object) -> list[dict[str, Any]]:
    """Normalize tool calls to named functions with ids and text arguments.

    Entries that are not a named function (e.g. ``[null]``, or an explicit
    non-function ``type``) are dropped. Object arguments are serialized and
    missing ones become ``{}``; anything else is kept as sent, so the router can
    reject a reply whose arguments are not a JSON object instead of the client
    inventing them. Ids are unique: a missing or repeated id gets a fresh one
    that no other call in the reply uses.
    """
    valid: list[tuple[dict[str, Any], str, Any]] = []
    for call in raw if isinstance(raw, list) else []:
        if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
            continue
        if call.get("type") not in (None, "function"):
            continue
        function: dict[str, Any] = call["function"]
        name = function.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        arguments = function.get("arguments")
        if isinstance(arguments, dict):
            arguments = json.dumps(arguments)
        elif arguments is None or arguments == "":
            arguments = "{}"
        valid.append((call, name, arguments))
    supplied = {c.get("id") for c, _, _ in valid if isinstance(c.get("id"), str) and c.get("id")}
    used: set[str] = set()
    calls: list[dict[str, Any]] = []
    for index, (call, name, arguments) in enumerate(valid):
        call_id = call.get("id")
        if not (isinstance(call_id, str) and call_id) or call_id in used:
            n = index
            while f"call_{n}" in supplied or f"call_{n}" in used:
                n += 1
            call_id = f"call_{n}"
        used.add(call_id)
        calls.append(
            {
                **call,
                "id": call_id,
                "type": "function",
                "function": {**call["function"], "name": name, "arguments": arguments},
            }
        )
    return calls


def _openai_reply(provider: Any, model: str, body: dict[str, Any]) -> Reply:
    """Decode an OpenAI-style chat completion body (shared by sync and async)."""
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ProviderHTTPError(502, "no choices in response", retryable=True)
    if not isinstance(choices[0], dict):
        raise ProviderHTTPError(502, "malformed choice in response", retryable=True)
    error = _stream_error(body, choices[0])
    if error is not None:
        # Same rule as streams: an explicit error means the content is partial.
        raise ProviderHTTPError(502, f"upstream error: {error[:200]}", retryable=True)
    message = choices[0].get("message") or {}
    if not isinstance(message, dict):
        raise ProviderHTTPError(502, "malformed message in response", retryable=True)
    if "tool_calls" in message:
        message = dict(message)
        tool_calls = _valid_tool_calls(message.pop("tool_calls"))
        if tool_calls:
            message["tool_calls"] = tool_calls
    usage = _usage_of(body)
    return Reply(
        text=_strip_think(_content_text(message.get("content"))),
        provider_id=provider.id,
        model=model,
        raw=body,
        prompt_tokens=_token_count(usage.get("prompt_tokens")),
        completion_tokens=_token_count(usage.get("completion_tokens")),
        message=message,
        finish_reason=_early_finish(choices[0].get("finish_reason")),
    )


def _gemini_reply(provider: Any, model: str, body: dict[str, Any]) -> Reply:
    """Decode a Gemini generateContent body (shared by sync and async)."""
    candidates = body.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise ProviderHTTPError(502, "no candidates in response", retryable=True)
    if not isinstance(candidates[0], dict):
        raise ProviderHTTPError(502, "malformed candidate in response", retryable=True)
    content = candidates[0].get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    texts = (part.get("text") for part in parts or [] if isinstance(part, dict))
    usage = _usage_of(body, "usageMetadata")
    return Reply(
        text=_strip_think("".join(text for text in texts if isinstance(text, str))),
        provider_id=provider.id,
        model=model,
        raw=body,
        prompt_tokens=_token_count(usage.get("promptTokenCount")),
        completion_tokens=_token_count(usage.get("candidatesTokenCount")),
        finish_reason=_early_finish(candidates[0].get("finishReason")),
    )


def _content_text(content: Any) -> str:
    """Coerce an OpenAI-style ``content`` to text. Providers may return a plain
    string, a list of content-part dicts (``[{"type":"text","text":...}]``), or
    null — none of which should crash response parsing."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text") or "" for p in content if isinstance(p, dict))
    return ""


@dataclass
class HTTPResult:
    status: int
    body: dict[str, Any]
    text: str
    headers: dict[str, Any] | None = None


PostFn = Callable[[str, dict[str, Any], dict[str, Any], float], HTTPResult]
# A streaming transport returns (status, iterable-of-SSE-lines). The iterable
# keeps the connection open until exhausted/closed.
from collections.abc import Iterable, Iterator  # noqa: E402

StreamPostFn = Callable[
    [str, dict[str, Any], dict[str, Any], float],
    "tuple[int, Iterable[str]] | tuple[int, dict[str, Any], Iterable[str]]",
]

_USER_AGENT = f"freellmpool/{__version__} (+https://github.com/0xzr/freellmpool)"

_CONNECT_TIMEOUT = 10.0  # fail fast on dead/unreachable providers so failover is quick
# Cap a single upstream reply so a broken/malicious provider can't OOM the proxy.
_MAX_RESPONSE_BYTES = 32 * 1024 * 1024  # 32 MiB
# Bound one decoded SSE line. Python strings can consume multiple bytes per
# character, so a character cap also bounds the in-process line buffer.
_MAX_STREAM_LINE_CHARS = 1 * 1024 * 1024
_MAX_TRANSPORT_ATTEMPTS = 2
_RETRY_BACKOFF_S = 0.2
_shared = None  # one pooled, keep-alive httpx.Client shared across calls/threads
_shared_lock = threading.Lock()


def _no_proxy_key(entry: str) -> str | None:
    """The httpx mount pattern for one NO_PROXY entry, or None when httpx can't match it.

    Follows httpx's own mapping, and also accepts the bracketed IPv6 forms
    ("[::1]", "[::1]:8080") and the non-ASCII host names that httpx rejects.
    """
    import ipaddress

    import httpx

    def is_ip(text: str, version: int) -> bool:
        try:
            return ipaddress.ip_address(text.split("/")[0]).version == version
        except ValueError:
            return False

    bracketed = re.fullmatch(r"\[([^\]]+)\](?::(\d+))?", entry)
    if bracketed and is_ip(bracketed.group(1), 6):
        host, port = bracketed.groups()
        key = f"all://[{host}]" + (f":{port}" if port else "")
    elif "://" in entry:
        key = entry
    elif is_ip(entry, 4):
        key = f"all://{entry}"
    elif is_ip(entry, 6):
        key = f"all://[{entry}]"
    elif entry.lower() == "localhost":
        key = f"all://{entry}"
    elif entry.isascii():
        key = f"all://*{entry}"
    else:
        # httpx matches hosts in their Unicode form and can't put a wildcard in
        # front of one, so a non-ASCII entry matches its exact host only.
        key = f"all://{entry.lstrip('*.')}"
    try:
        httpx.URL(key)
    except httpx.InvalidURL:
        return None
    return key


def _environment_proxy_mounts(transport_cls: Any, limits: Any) -> dict[str, Any]:
    """httpx's proxy routing from the environment, built from a normalized NO_PROXY."""
    from urllib.request import getproxies

    info = getproxies()
    entries = [part.strip() for part in info.get("no", "").split(",") if part.strip()]
    if "*" in entries:  # NO_PROXY=* turns every proxy off, as in httpx
        return {}
    mounts: dict[str, Any] = {}
    for scheme in ("http", "https", "all"):
        url = info.get(scheme)
        if url:
            proxy = url if "://" in url else f"http://{url}"
            mounts[f"{scheme}://"] = transport_cls(proxy=proxy, limits=limits)
    skipped = []
    for entry in entries:
        key = _no_proxy_key(entry)
        if key is None:
            skipped.append(entry)
        else:
            mounts[key] = None  # None routes the host to the direct transport
    if skipped:
        logging.getLogger("freellmpool").warning(
            "ignoring NO_PROXY entries that httpx cannot match: %s", ", ".join(skipped)
        )
    return mounts


def _http_client(client_cls: Any, transport_cls: Any, *, limits: Any, **options: Any) -> Any:
    """Build an httpx client that survives NO_PROXY entries httpx can't parse.

    httpx turns every NO_PROXY entry into a URL pattern while it builds a
    client. A bracketed IPv6 address ("[::1]"), an IPv6 range or a non-ASCII
    host name raises InvalidURL there, which made every provider call fail
    before it was sent (#158). On that error the same proxy routing is built
    here from a normalized NO_PROXY instead, and any entry that still can't
    be matched is skipped and logged.
    """
    import httpx

    try:
        return client_cls(limits=limits, **options)
    except httpx.InvalidURL:
        pass
    return client_cls(
        transport=transport_cls(limits=limits),
        mounts=_environment_proxy_mounts(transport_cls, limits),
        limits=limits,
        **options,
    )


def _client() -> Any:
    """A process-wide pooled httpx.Client. Reusing connections (keep-alive) avoids
    a TCP+TLS handshake on every request — a big win for repeated calls to the
    same provider (agent loops). httpx.Client is thread-safe."""
    global _shared
    if _shared is None:  # fast path: avoid the lock once initialized
        with _shared_lock:
            if _shared is None:  # double-checked under the threaded proxy
                import atexit

                import httpx

                _shared = _http_client(
                    httpx.Client,
                    httpx.HTTPTransport,
                    headers={"User-Agent": _USER_AGENT},
                    limits=httpx.Limits(
                        max_keepalive_connections=20, max_connections=100, keepalive_expiry=30.0
                    ),
                    # Don't follow redirects: a validated public base_url could 3xx to
                    # a loopback/internal host and we'd resend the provider API key to
                    # the redirect target (SSRF / key exfil). Chat APIs don't redirect;
                    # a 3xx is treated as a failed attempt and fails over.
                    follow_redirects=False,
                )
                atexit.register(_shared.close)
    return _shared


def _timeout(timeout: float) -> Any:
    import httpx

    return httpx.Timeout(timeout, connect=min(_CONNECT_TIMEOUT, timeout))


def default_post(
    url: str,
    headers: dict[str, Any],
    json_body: dict[str, Any],
    timeout: float,
    *,
    max_attempts: int | None = None,
) -> HTTPResult:
    """Real network POST via the pooled httpx client.

    Streams the response so we can (1) cap it at ``_MAX_RESPONSE_BYTES`` — a broken
    or malicious provider can't OOM the proxy — and (2) enforce a wall-clock deadline
    so a slow-drip upstream (one byte before each per-read timeout) can't pin a worker
    indefinitely. Either guard raises, which the router treats as a failed attempt and
    fails over."""
    import httpx

    deadline = time.monotonic() + timeout
    attempt_limit = (
        _MAX_TRANSPORT_ATTEMPTS if max_attempts is None else max(1, int(max_attempts))
    )
    last_exc: httpx.HTTPError | None = None
    last_result: HTTPResult | None = None
    for attempt in range(attempt_limit):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            result = _post_once(url, headers, json_body, remaining, deadline)
        except httpx.HTTPError as exc:
            last_exc = exc
            if not _retryable_transport_error(exc, httpx):
                raise
            if attempt + 1 >= attempt_limit:
                raise
            delay = _retry_delay(None, attempt, deadline)
            if delay is None:
                raise
            time.sleep(delay)
            continue
        last_result = result
        if _retryable(result.status) and attempt + 1 < attempt_limit:
            delay = _retry_delay(result, attempt, deadline)
            if delay is not None:
                time.sleep(delay)
                continue
        return result
    if last_exc is not None:  # pragma: no cover - loop structure guard
        raise last_exc
    if last_result is not None:
        return last_result
    raise ProviderHTTPError(502, "transport retry loop exhausted", retryable=True)


def _post_once(
    url: str, headers: dict[str, Any], json_body: dict[str, Any], timeout: float, deadline: float
) -> HTTPResult:
    with _client().stream(
        "POST", url, headers=headers, json=json_body, timeout=_timeout(timeout)
    ) as resp:
        raw, text = _read_capped_response(resp.iter_bytes(), deadline, timeout)
        status = resp.status_code
        headers = dict(getattr(resp, "headers", {}) or {})
    return _json_result(status, raw, text, headers=headers)


def _read_capped_response(chunks: Any, deadline: float, timeout: float) -> tuple[bytes, str]:
    out: list[bytes] = []
    total = 0
    for chunk in chunks:
        total += len(chunk)
        if total > _MAX_RESPONSE_BYTES:
            raise ProviderHTTPError(
                502, f"upstream response exceeded {_MAX_RESPONSE_BYTES} bytes", retryable=True
            )
        if time.monotonic() > deadline:
            raise ProviderHTTPError(504, f"upstream exceeded {timeout:.0f}s deadline", retryable=True)
        out.append(chunk)
    raw = b"".join(out)
    return raw, raw.decode("utf-8", "replace")


def _json_result(status: int, raw: bytes, text: str, headers: dict[str, Any] | None = None) -> HTTPResult:
    try:
        body = json.loads(raw) if raw else {}
        if not isinstance(body, dict):
            body = {}
    except (json.JSONDecodeError, ValueError):
        body = {}
    return HTTPResult(status=status, body=body, text=text, headers=headers)


def _header(headers: dict[str, Any] | None, name: str) -> str | None:
    if not headers:
        return None
    direct = headers.get(name)
    if direct is not None:
        return str(direct)
    low = name.lower()
    for key, value in headers.items():
        if str(key).lower() == low:
            return str(value)
    return None


def _retry_after_seconds(headers: dict[str, Any] | None) -> float | None:
    raw = _header(headers, "Retry-After")
    if raw:
        raw = raw.strip()
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
        try:
            return max(0.0, parsedate_to_datetime(raw).timestamp() - time.time())
        except (TypeError, ValueError, OSError):
            pass

    # RFC RateLimit-Reset is a delay in seconds. The widespread legacy
    # X-RateLimit-Reset convention is usually a Unix timestamp, though some
    # providers return a delay; distinguish epoch-shaped values conservatively.
    reset = _header(headers, "RateLimit-Reset")
    if reset:
        try:
            return max(0.0, float(reset.strip()))
        except ValueError:
            pass
    legacy = _header(headers, "X-RateLimit-Reset")
    if legacy:
        try:
            value = float(legacy.strip())
        except ValueError:
            return None
        if value >= 1_000_000_000:
            return max(0.0, value - time.time())
        return max(0.0, value)
    return None


def _retry_delay(result: HTTPResult | None, attempt: int, deadline: float) -> float | None:
    return _retry_delay_monotonic(result, attempt, deadline, time.monotonic)


def _retry_delay_monotonic(
    result: HTTPResult | None, attempt: int, deadline: float, now: Any
) -> float | None:
    base = _retry_after_seconds(result.headers if result is not None else None)
    return _retry_delay_seconds(base, attempt, deadline, now)


def _retry_delay_seconds(
    retry_after: float | None, attempt: int, deadline: float, now: Any
) -> float | None:
    """Return one bounded retry delay from already-parsed provider guidance."""
    base = retry_after
    if base is None:
        base = _RETRY_BACKOFF_S * (attempt + 1)
    jitter = random.uniform(0.0, min(0.1, base * 0.1)) if base > 0 else 0.0
    delay = base + jitter
    return delay if now() + delay < deadline else None


def _retryable_transport_error(exc: Any, httpx: Any) -> bool:
    return isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))


def _retryable_transport_exception(exc: Exception) -> bool:
    import httpx

    return _retryable_transport_error(exc, httpx)


def _is_local_pool_timeout(exc: Exception) -> bool:
    """A connection-pool wait timeout is local saturation, not provider health."""
    import httpx

    return isinstance(exc, httpx.PoolTimeout)


class _StreamLines:
    """An explicitly-closeable line iterator over a streaming response, so the
    connection is released back to the pool on exhaustion, early close, OR non-200
    (where the caller closes it before ever iterating). Does NOT close the shared
    client — only the response/stream."""

    def __init__(
        self,
        cm: Any,
        resp: Any,
        deadline: float | None = None,
        max_line_chars: int = _MAX_STREAM_LINE_CHARS,
    ) -> None:
        self._cm, self._resp = cm, resp
        self._closed = False
        self._deadline = deadline  # monotonic wall-clock cap on the whole stream
        self._max_line_chars = max_line_chars

    def __iter__(self) -> Iterator[str]:
        # Iterate raw text chunks (not iter_lines) and split lines ourselves, so the
        # deadline is checked on EVERY chunk received — a slow-drip upstream that
        # trickles bytes *without a newline* would block iter_lines forever and never
        # reach a between-lines check. The per-read httpx timeout bounds idle gaps;
        # this total deadline bounds steady slow-drip that would pin a worker.
        parts: list[str] = []
        buffered_chars = 0
        try:
            for chunk in self._resp.iter_text():
                if self._deadline is not None and time.monotonic() > self._deadline:
                    raise ProviderHTTPError(
                        504, "upstream exceeded stream deadline", retryable=True
                    )
                if not chunk:
                    continue
                start = 0
                while True:
                    newline = chunk.find("\n", start)
                    end = len(chunk) if newline < 0 else newline
                    segment_chars = end - start
                    if segment_chars > self._max_line_chars - buffered_chars:
                        raise ProviderHTTPError(
                            502,
                            f"upstream stream line exceeded {self._max_line_chars} characters",
                            retryable=True,
                        )
                    if segment_chars:
                        parts.append(chunk[start:end])
                        buffered_chars += segment_chars
                    if newline < 0:
                        break
                    line = "".join(parts).rstrip("\r")
                    parts = []
                    buffered_chars = 0
                    start = newline + 1
                    yield line
            if parts:
                yield "".join(parts).rstrip("\r")
        finally:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._cm.__exit__(None, None, None)  # releases the connection to the pool
        except Exception:  # noqa: BLE001 — best-effort cleanup
            pass


def default_stream_post(url: str, headers: dict[str, Any], json_body: dict[str, Any], timeout: float) -> Any:
    """Open a streaming POST and retain response headers for reset guidance."""
    deadline = time.monotonic() + timeout
    cm = _client().stream("POST", url, headers=headers, json=json_body, timeout=_timeout(timeout))
    try:
        resp = cm.__enter__()
    except BaseException:  # opening the stream failed — release the connection
        cm.__exit__(*sys.exc_info())
        raise
    return (
        resp.status_code,
        dict(getattr(resp, "headers", {}) or {}),
        _StreamLines(cm, resp, deadline=deadline),
    )


def stream_call(
    provider: Provider,
    model: str,
    messages: list[Message],
    *,
    api_key: str | None,
    env: dict[str, str],
    max_tokens: int = 1024,
    temperature: float = 0.0,
    timeout: float = 90.0,
    stream_post: StreamPostFn = default_stream_post,
    outcome: dict[str, Any] | None = None,
    enforce_thinking_floor: bool = True,
) -> Iterator[str]:
    """Stream content deltas from an OpenAI-shape provider.

    Raises :class:`ProviderHTTPError` on the first iteration if the provider did
    not return 200 — so the router can still fail over *before* any bytes are
    sent to the client. Once tokens start flowing there is no mid-stream failover.
    If the provider stops early (length, content filter), ``outcome`` (when
    given) receives ``finish_reason``.
    """
    url, headers, body = _openai_chat_request(
        provider,
        model,
        messages,
        api_key=api_key,
        env=env,
        max_tokens=effective_max_tokens(model, max_tokens, thinking_floor=enforce_thinking_floor),
        temperature=temperature,
        stream=True,
    )
    opened = stream_post(url, headers, body, timeout)
    if len(opened) == 2:
        status, line_iter = opened
        response_headers = None
    else:
        status, response_headers, line_iter = opened
    close = getattr(line_iter, "close", lambda: None)
    if status != 200:
        # Drain a *bounded* prefix of the error body so the router can classify it
        # — e.g. a context-length 400 — instead of seeing only a bare status code.
        parts: list[str] = []
        total = 0
        try:
            for chunk in line_iter:
                parts.append(chunk)
                total += len(chunk)
                if total >= 500:
                    break
        except Exception:  # noqa: BLE001 — best-effort; fall back to the status
            pass
        finally:
            close()
        err_body = "".join(parts)[:500]
        try:
            parsed_error = json.loads(err_body)
        except (json.JSONDecodeError, ValueError, RecursionError):
            parsed_error = {}
        raise _provider_http_error(
            HTTPResult(
                status=status,
                body=parsed_error if isinstance(parsed_error, dict) else {},
                text=err_body or f"HTTP {status}",
                headers=response_headers,
            )
        )
    done = False
    try:
        for line in line_iter:
            if not line:
                continue
            if line.startswith("data:"):
                line = line[len("data:") :]
            line = line.strip()
            if not line or line == "[DONE]":
                if line == "[DONE]":
                    done = True
                    break
                continue
            try:
                obj = json.loads(line)
            except (json.JSONDecodeError, ValueError, RecursionError):
                continue
            if not isinstance(obj, dict):
                continue  # keep-alive or non-object event
            choices = obj.get("choices")
            choice = choices[0] if isinstance(choices, list) and choices else None
            error = _stream_error(obj, choice)
            if error is not None:
                # Some gateways report a failure as a data event (then [DONE]);
                # without this a truncated answer would be returned as complete.
                raise ProviderHTTPError(502, f"upstream stream error: {error[:200]}", retryable=True)
            delta = choice.get("delta") if isinstance(choice, dict) else None
            content = delta.get("content") if isinstance(delta, dict) else None
            if isinstance(content, str) and content:
                yield content
            early = _early_finish(choice.get("finish_reason")) if isinstance(choice, dict) else None
            if early and outcome is not None:
                outcome["finish_reason"] = early
        if not done:
            raise ProviderHTTPError(
                502,
                "stream ended before [DONE]",
                retryable=True,
            )
    finally:
        close()


def _retryable(status: int) -> bool:
    # 429 (rate limit) and 5xx are worth trying another provider for.
    # 408 request timeout too. 4xx config errors are not retryable per-call but
    # the router still advances to a different provider regardless.
    return status == 429 or status == 408 or 500 <= status < 600


def _err_message(result: HTTPResult) -> str:
    err = result.body.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or err)
    if isinstance(err, str):
        return err
    return (result.text or "").strip()[:200] or "no body"


def _provider_http_error(result: HTTPResult) -> ProviderHTTPError:
    """Build an HTTP error without discarding provider backoff guidance."""
    error = result.body.get("error") if isinstance(result.body, dict) else None
    error_type = error.get("type") if isinstance(error, dict) else None
    if not isinstance(error_type, str) or len(error_type) > 128:
        error_type = None
    return ProviderHTTPError(
        result.status,
        _err_message(result),
        retryable=_retryable(result.status),
        retry_after=_retry_after_seconds(result.headers),
        error_type=error_type,
    )


def _gemini_image_parts(content: Any) -> list[dict[str, Any]]:
    """OpenAI image parts as Gemini inline data. Gemini cannot fetch arbitrary
    URLs, so a remote image is refused rather than silently dropped; the router
    then tries a provider that can see it."""
    parts: list[dict[str, Any]] = []
    for part in content if isinstance(content, list) else []:
        if not isinstance(part, dict) or part.get("type") not in {"image_url", "input_image"}:
            continue
        image = part.get("image_url")
        url = image.get("url") if isinstance(image, dict) else image
        if not isinstance(url, str):
            raise ProviderHTTPError(400, "image part has no usable URL", retryable=False)
        header, sep, data = url.partition(",")
        if url.startswith("data:") and sep and header.endswith(";base64"):
            mime_type = header[len("data:") : -len(";base64")] or "image/png"
            parts.append({"inline_data": {"mime_type": mime_type, "data": data}})
        else:
            raise ProviderHTTPError(
                400, "the Gemini adapter only accepts inline (data:) images", retryable=False
            )
    return parts


def _to_gemini_contents(messages: list[Message]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Split OpenAI-style messages into (systemInstruction, contents)."""
    system: str | None = None
    contents: list[dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content")
        text = _content_text(content)
        if role == "system":
            system = f"{system}\n{text}" if system else text
            continue
        gem_role = "model" if role == "assistant" else "user"
        parts: list[dict[str, Any]] = [{"text": text}] if text or not isinstance(content, list) else []
        parts.extend(_gemini_image_parts(content))
        contents.append({"role": gem_role, "parts": parts or [{"text": ""}]})
    system_instruction = {"parts": [{"text": system}]} if system else None
    return system_instruction, contents


def _gemini_generation_config(model: str, max_tokens: int, temperature: float) -> dict[str, Any]:
    """Build the supported Gemini generation config for the selected family.

    Gemini 3.6 and 3.7 removed sampling controls such as ``temperature``;
    sending the legacy field makes otherwise valid requests fail.
    """
    config: dict[str, Any] = {"maxOutputTokens": max_tokens}
    if not model.startswith(("gemini-3.6-", "gemini-3.7-")):
        config["temperature"] = temperature
    return config


def _adapter_gemini(
    provider: Any,
    model: Any,
    messages: Any,
    *,
    api_key: Any,
    env: Any,
    max_tokens: Any,
    temperature: Any,
    timeout: Any,
    tools: Any,
    tool_choice: Any,
    response_format: Any,
    post: Any,
) -> Reply:
    # Gemini uses a different tool schema; skip tools for now (the router will
    # fail over to an openai-shape provider that supports them).
    if tools:
        raise ProviderHTTPError(400, "gemini adapter does not support tools", retryable=True)
    if response_format is not None:
        raise ProviderHTTPError(
            400,
            "gemini adapter does not support OpenAI response_format",
            retryable=True,
        )
    return _call_gemini(
        provider,
        model,
        messages,
        api_key=api_key,
        max_tokens=max_tokens,
        temperature=temperature,
        timeout=timeout,
        post=post,
    )


def _resolve_adapter(name: str) -> Any:
    from .plugins import registered_adapters  # lazy: avoids import cycle

    custom = registered_adapters()
    if name in custom:
        return custom[name]
    return _BUILTIN_ADAPTERS.get(name, _call_openai)


def call(
    provider: Provider,
    model: str,
    messages: list[Message],
    *,
    api_key: str | None,
    env: dict[str, str],
    max_tokens: int = 1024,
    temperature: float = 0.0,
    timeout: float = 90.0,
    tools: list[Any] | None = None,
    tool_choice: Any = None,
    response_format: Any = None,
    enforce_thinking_floor: bool = True,
    post: PostFn = default_post,
) -> Reply:
    """Dispatch one completion to ``provider`` and normalize the response.

    Routes through the adapter named by ``provider.adapter`` (built-in or
    plugin-registered). Raises :class:`ProviderHTTPError` on a non-200 status.
    Strictly quota-bounded maintenance probes may set
    ``enforce_thinking_floor=False``; normal callers retain reasoning headroom.
    """
    max_tokens = effective_max_tokens(model, max_tokens, thinking_floor=enforce_thinking_floor)
    adapter = _resolve_adapter(provider.adapter)
    kwargs = {
        "api_key": api_key,
        "env": env,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "timeout": timeout,
        "tools": tools,
        "tool_choice": tool_choice,
        "post": post,
    }
    # Keep custom adapters source-compatible for ordinary calls. A structured-output
    # request opts into the new adapter keyword and cleanly fails over if an older
    # custom adapter does not support it.
    if response_format is not None or adapter in _BUILTIN_ADAPTERS.values():
        kwargs["response_format"] = response_format
    return cast(
        Reply,
        adapter(
            provider,
            model,
            messages,
            **kwargs,
        ),
    )


def effective_base_url(provider: Provider, env: dict[str, str]) -> str:
    """The base URL requests actually go to: Cloudflare's ``{account_id}`` is
    filled from ``CLOUDFLARE_ACCOUNT_ID``."""
    base_url = provider.base_url
    if provider.adapter == "cloudflare" or "{account_id}" in base_url:
        base_url = base_url.replace("{account_id}", env.get("CLOUDFLARE_ACCOUNT_ID", ""))
    return base_url


def _openai_chat_request(
    provider: Provider,
    model: str,
    messages: list[Message],
    *,
    api_key: str | None,
    env: dict[str, str],
    max_tokens: int,
    temperature: float,
    stream: bool = False,
    tools: list[Any] | None = None,
    tool_choice: Any = None,
    response_format: Any = None,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    """URL, headers and body of an OpenAI-shape chat completion (sync and async)."""
    base_url = effective_base_url(provider, env)
    headers = {"Content-Type": "application/json"}
    if api_key:  # keyless providers (e.g. OVH anonymous) send no auth header
        headers["Authorization"] = f"Bearer {api_key}"
    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": stream,
    }
    if tools:  # function/tool calling — passed through to providers that support it
        body["tools"] = tools
        if tool_choice is not None:
            body["tool_choice"] = tool_choice
    if response_format is not None:
        body["response_format"] = response_format
    return f"{base_url}/chat/completions", headers, body


def _call_openai(
    provider: Provider,
    model: str,
    messages: list[Message],
    *,
    api_key: str | None,
    env: dict[str, str],
    max_tokens: int,
    temperature: float,
    timeout: float,
    tools: list[Any] | None = None,
    tool_choice: Any = None,
    response_format: Any = None,
    post: PostFn,
) -> Reply:
    url, headers, body = _openai_chat_request(
        provider,
        model,
        messages,
        api_key=api_key,
        env=env,
        max_tokens=max_tokens,
        temperature=temperature,
        tools=tools,
        tool_choice=tool_choice,
        response_format=response_format,
    )
    result = post(url, headers, body, timeout)
    if result.status != 200:
        raise _provider_http_error(result)
    return _openai_reply(provider, model, result.body)


# Built-in request/response shapes. Plugins can register more via
# freellmpool.plugins.register_adapter; an unknown adapter name falls back to openai.
_BUILTIN_ADAPTERS = {
    "openai": _call_openai,
    "cloudflare": _call_openai,  # OpenAI-compatible once {account_id} is filled
    "gemini": _adapter_gemini,
}


_FLOAT32_MAX = 3.4028234663852886e38


def _is_embedding_vector(value: object) -> TypeGuard[list[float]]:
    """A non-empty list of finite numbers that fit a float32 (the base64 wire form)."""
    return (
        isinstance(value, list)
        and bool(value)
        and all(
            isinstance(x, int | float)
            and not isinstance(x, bool)
            and math.isfinite(x)
            and abs(x) <= _FLOAT32_MAX
            for x in value
        )
    )


def embed(
    provider: Provider,
    model: str,
    inputs: list[str],
    *,
    api_key: str | None,
    env: dict[str, str],
    timeout: float = 90.0,
    post: PostFn = default_post,
) -> EmbedReply:
    """Dispatch an embeddings request (OpenAI ``/embeddings`` shape)."""
    url = f"{effective_base_url(provider, env)}/embeddings"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    body = {"model": model, "input": inputs, "encoding_format": "float"}
    if provider.id == "nvidia":
        # NVIDIA's asymmetric embedding NIMs require the caller to declare
        # whether inputs are queries or passages. Pool.embed is a general
        # lookup surface, so use the query form; symmetric NIMs accept it too.
        body["input_type"] = "query"
    result = post(url, headers, body, timeout)
    if result.status != 200:
        raise _provider_http_error(result)
    data = result.body.get("data")
    if not isinstance(data, list) or not data:
        raise ProviderHTTPError(502, "no embeddings in response", retryable=True)
    rows = [row for row in data if isinstance(row, dict)]
    if len(rows) != len(inputs):
        raise ProviderHTTPError(
            502, f"expected {len(inputs)} embeddings, got {len(rows)}", retryable=True
        )
    # Rows carry an `index`; providers may return them out of order, and the
    # caller matches vectors to inputs by position.
    indices = [row.get("index") for row in rows]
    if any(index is not None for index in indices):
        if sorted(i for i in indices if isinstance(i, int) and not isinstance(i, bool)) != list(
            range(len(inputs))
        ):
            raise ProviderHTTPError(502, "embedding indices do not match the inputs", retryable=True)
        rows.sort(key=lambda row: row["index"])
    vectors: list[list[float]] = []
    for row in rows:
        vector = row.get("embedding")
        if not _is_embedding_vector(vector):
            raise ProviderHTTPError(502, "empty or non-numeric embedding vector", retryable=True)
        vectors.append([float(x) for x in vector])
    if len({len(vector) for vector in vectors}) != 1:
        raise ProviderHTTPError(502, "embedding vectors differ in length", retryable=True)
    return EmbedReply(
        vectors=vectors,
        provider_id=provider.id,
        model=model,
        prompt_tokens=_token_count(_usage_of(result.body).get("prompt_tokens")),
    )


# A multipart transport: (url, headers, files, data, timeout) -> HTTPResult. Separate from
# PostFn because audio uploads are multipart/form-data, not a JSON body. Injectable for tests.
MultipartPostFn = Callable[[str, dict[str, Any], dict[str, Any], dict[str, Any], float], HTTPResult]


def default_multipart_post(
    url: str, headers: dict[str, Any], files: dict[str, Any], data: dict[str, Any], timeout: float
) -> HTTPResult:
    """Real network multipart POST (file upload) via the pooled httpx client. httpx sets the
    multipart Content-Type + boundary from ``files`` itself. Inherits ``follow_redirects=False``
    so a redirect can't exfiltrate the API key (SSRF). Streams + caps the response like
    ``default_post`` so a broken provider can't OOM the proxy and a slow-drip upstream can't
    pin a worker past the deadline."""
    import httpx

    deadline = time.monotonic() + timeout
    last_exc: httpx.HTTPError | None = None
    last_result: HTTPResult | None = None
    for attempt in range(_MAX_TRANSPORT_ATTEMPTS):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            result = _multipart_once(url, headers, files, data, remaining, deadline)
        except httpx.HTTPError as exc:
            last_exc = exc
            if not _retryable_transport_error(exc, httpx):
                raise
            if attempt + 1 >= _MAX_TRANSPORT_ATTEMPTS:
                raise
            delay = _retry_delay(None, attempt, deadline)
            if delay is None:
                raise
            time.sleep(delay)
            continue
        last_result = result
        if _retryable(result.status) and attempt + 1 < _MAX_TRANSPORT_ATTEMPTS:
            delay = _retry_delay(result, attempt, deadline)
            if delay is not None:
                time.sleep(delay)
                continue
        return result
    if last_exc is not None:  # pragma: no cover - loop structure guard
        raise last_exc
    if last_result is not None:
        return last_result
    raise ProviderHTTPError(502, "transport retry loop exhausted", retryable=True)


def _multipart_once(
    url: str, headers: dict[str, Any], files: dict[str, Any], data: dict[str, Any], timeout: float, deadline: float
) -> HTTPResult:
    with _client().stream(
        "POST", url, headers=headers, files=files, data=data, timeout=_timeout(timeout)
    ) as resp:
        raw, text = _read_capped_response(resp.iter_bytes(), deadline, timeout)
        status = resp.status_code
        response_headers = dict(getattr(resp, "headers", {}) or {})
        ctype = _header(response_headers, "content-type") or ""
    # Only a parsed JSON object, or plain text when a text format was asked for,
    # can carry a transcript. Anything else (truncated JSON, an HTML page, a 200
    # RFC 9457 problem report even with a "text" member) has no "text", so
    # transcribe() treats it as a failed provider and fails over. An error
    # status keeps its parsed body, problem report or not, for the error message.
    body: Any = {}
    media_type = ctype.split(";", 1)[0].strip().lower()
    is_json = media_type == "application/json" or media_type.endswith("+json")
    if is_json and not (status == 200 and media_type == "application/problem+json"):
        try:
            body = json.loads(raw) if raw else {}
        except (json.JSONDecodeError, ValueError):
            body = {}
        if not isinstance(body, dict):  # provider returned a JSON list/scalar
            body = {}
    elif (
        data.get("response_format") in _PLAIN_TRANSCRIPT_FORMATS
        and media_type in _PLAIN_TRANSCRIPT_TYPES
    ):
        body = {"text": text}
    return HTTPResult(status=status, body=body, text=text, headers=response_headers)


# Transcription formats a provider answers with a plain-text body, not JSON,
# and the media types such a body may come with (none at all from bare servers).
_PLAIN_TRANSCRIPT_FORMATS = frozenset({"text", "srt", "vtt"})
_PLAIN_TRANSCRIPT_TYPES = frozenset({"", "text/plain", "text/vtt", "text/srt", "application/x-subrip"})


def transcribe(
    provider: Provider,
    model: str,
    audio: bytes,
    filename: str,
    *,
    api_key: str | None,
    env: dict[str, str],
    language: str | None = None,
    response_format: str = "json",
    timeout: float = 90.0,
    post: MultipartPostFn = default_multipart_post,
) -> TranscribeReply:
    """Dispatch an audio-transcription request (OpenAI ``/audio/transcriptions`` shape)."""
    url = f"{effective_base_url(provider, env)}/audio/transcriptions"
    headers = {}  # NOTE: no Content-Type — the transport sets the multipart boundary
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    files = {"file": (filename or "audio", audio, "application/octet-stream")}
    data = {"model": model, "response_format": response_format}
    if language:
        data["language"] = language
    result = post(url, headers, files, data, timeout)
    if result.status != 200:
        raise _provider_http_error(result)
    body = result.body if isinstance(result.body, dict) else {}
    raw_text = body.get("text")
    # `default_multipart_post` always lands the transcript under body["text"] (plain-text
    # responses too), so a missing/non-string text field means a malformed response — retry
    # another provider rather than passing a raw JSON blob through as the transcript.
    if not isinstance(raw_text, str):
        raise ProviderHTTPError(502, "malformed transcription response (no text)", retryable=True)
    # A present `text` field is a successful result — an empty string means the clip was silent,
    # NOT a failure. Returning "" avoids needless failover/exhaustion for legitimately silent audio.
    text = raw_text.strip()
    return TranscribeReply(
        text=text,
        provider_id=provider.id,
        model=model,
        raw=body,
        prompt_tokens=_token_count(_usage_of(body).get("prompt_tokens")),
    )


def _call_gemini(
    provider: Provider,
    model: str,
    messages: list[Message],
    *,
    api_key: str | None,
    max_tokens: int,
    temperature: float,
    timeout: float,
    post: PostFn,
) -> Reply:
    system_instruction, contents = _to_gemini_contents(messages)
    url = f"{provider.base_url}/models/{model}:generateContent"
    headers = {"Content-Type": "application/json"}
    if api_key:  # keyless gemini-shape providers (if any) send no auth header
        headers["x-goog-api-key"] = api_key
    body: dict[str, Any] = {
        "contents": contents,
        "generationConfig": _gemini_generation_config(model, max_tokens, temperature),
    }
    if system_instruction:
        body["systemInstruction"] = system_instruction

    result = post(url, headers, body, timeout)
    if result.status != 200:
        raise _provider_http_error(result)
    return _gemini_reply(provider, model, result.body)
