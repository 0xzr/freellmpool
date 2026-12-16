"""Core data types: Provider, Model, Reply."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Model:
    """A single model offered by a provider."""

    name: str
    rpd: int = 0  # free-tier requests-per-day hint; 0 = unknown/unmetered
    enabled: bool = True  # off-by-default models (failed live validation) are skipped by auto
    context: int | None = None  # optional context-window size (tokens); None = unknown
    auto: bool = True  # aliases stay pinnable but can be excluded from automatic fan-out/failover

    @property
    def key(self) -> str:
        """Unused-namespace-safe identifier, filled in by Provider."""
        return self.name


@dataclass(frozen=True)
class Provider:
    """A free-tier LLM endpoint and the models it serves."""

    id: str
    label: str
    adapter: str  # "openai" | "gemini" | "cloudflare"
    base_url: str
    models: tuple[Model, ...]
    key_env: str | None = None
    auth: str = "bearer"  # "bearer" | "none" (keyless)
    key_optional: bool = False  # works without a key, uses one if present
    extra_env: tuple[str, ...] = field(default_factory=tuple)
    rpd: int = 0  # daily request cap shared by all of this provider's models; 0 = none

    @property
    def keyless(self) -> bool:
        """True if this provider can be used without any API key at all."""
        return self.auth == "none" or self.key_optional or not self.key_env

    def is_configured(self, env: dict[str, str] | None = None) -> bool:
        """True if this provider is usable: any extra env vars are present, and
        either it's keyless or its API key is set."""
        env = env if env is not None else dict(os.environ)
        if not all(env.get(name) for name in self.extra_env):
            return False
        if self.keyless:
            return True
        return bool(self.key_env and env.get(self.key_env))

    def api_key(self, env: dict[str, str] | None = None) -> str | None:
        env = env if env is not None else dict(os.environ)
        if not self.key_env:
            return None
        return env.get(self.key_env) or None

    def model(self, name: str) -> Model | None:
        for m in self.models:
            if m.name == name:
                return m
        return None


def token_count(value: object) -> int | None:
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


_USAGE_DETAIL_KEYS = {
    "prompt_tokens_details": (
        "audio_tokens", "cache_write_tokens", "cached_tokens", "image_tokens", "text_tokens",
    ),
    "completion_tokens_details": (
        "accepted_prediction_tokens", "audio_tokens", "reasoning_tokens",
        "rejected_prediction_tokens", "text_tokens",
    ),
}


def chat_usage_details(usage: object) -> dict[str, dict[str, int]]:
    """Optional token breakdowns, not additional tokens to charge."""
    details: dict[str, dict[str, int]] = {}
    if isinstance(usage, dict):
        for group, keys in _USAGE_DETAIL_KEYS.items():
            values = usage.get(group)
            if isinstance(values, dict):
                for key in keys:
                    count = token_count(values.get(key))
                    if count is not None:
                        details.setdefault(group, {})[key] = count
    return details


@dataclass
class Reply:
    """A normalized successful completion from some provider."""

    text: str
    provider_id: str
    model: str
    raw: dict[str, Any]
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    attempts: int = 1  # provider attempts for this request; zero for a cache hit
    message: dict[str, Any] | None = None  # raw assistant message (carries tool_calls, etc.)
    cached: bool = False  # True if served from the response cache
    # "length" or "content_filter" when the provider stopped early; None otherwise.
    finish_reason: str | None = None

    def __post_init__(self) -> None:
        # Built-in and plugin replies must agree before session and lifetime
        # accounting, even when an adapter supplies a string or sentinel.
        self.prompt_tokens = token_count(self.prompt_tokens)
        self.completion_tokens = token_count(self.completion_tokens)

    def __str__(self) -> str:  # pragma: no cover - convenience
        return self.text


def reply_usage(reply: Reply) -> dict[str, int]:
    """Provider-reported tokens for this call, excluding replayed cache entries."""
    if getattr(reply, "cached", False):
        return {}
    usage: dict[str, int] = {}
    for key in ("prompt_tokens", "completion_tokens"):
        count = getattr(reply, key, None)
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            usage[key] = count
    return usage


def is_tool_message(message: dict[str, Any]) -> bool:
    """A prior invocation or result still requires tool protocol support."""
    return (
        message.get("role") in ("tool", "function")
        or bool(message.get("tool_calls"))
        or bool(message.get("function_call"))
    )


def message_refusal(message: object) -> str | None:
    """Return the visible refusal in place of a null content field."""
    if not isinstance(message, dict) or message.get("content"):
        return None
    value = message.get("refusal")
    return value if isinstance(value, str) and value else None


def incomplete_output_note(reason: object) -> str:
    """A short notice for a usable but incomplete answer, never part of its text."""
    return f"incomplete ({reason})" if reason in ("length", "content_filter") else ""


def text_output_error(reply: Reply) -> str | None:
    """Text-only workflows need an answer, not just a valid protocol terminal."""
    if reply.text and reply.text.strip():
        return None
    reason = getattr(reply, "finish_reason", None)
    if reason == "length":
        return "output token limit reached before any text was returned"
    if reason == "content_filter":
        return "provider stopped with content_filter before returning text"
    return "provider returned no text"


@dataclass
class EmbedReply:
    """A normalized embeddings result from some provider."""

    vectors: list[list[float]]
    provider_id: str
    model: str
    prompt_tokens: int | None = None


@dataclass
class TranscribeReply:
    """A normalized audio-transcription (speech→text) result from some provider."""

    text: str
    provider_id: str
    model: str
    raw: dict[str, Any]
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
