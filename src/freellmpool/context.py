"""Context-window helpers: input-size estimation and provider error parsing.

Pure, dependency-free functions shared by the sync and async routers. freellmpool
never truncates a request; instead it uses these to (a) skip models whose window
is known (declared or learned from a prior error) to be too small, and (b) raise a
clear :class:`~freellmpool.errors.ContextWindowExceeded` when nothing fits.

The token estimate is deliberately a rough ``chars / 4`` — the same heuristic the
Anthropic shim uses — so there is no tokenizer dependency. It is approximate (it
under-counts CJK/code), so it is only ever used to *skip a window already known to
be too small*, never to truncate.
"""

from __future__ import annotations

import json
import re
from typing import Any

# Phrases that mark a 400/413 as a *context-window* overflow specifically — kept
# narrow so unrelated 400s ("tool description too long", "image url too long",
# "reduce the length of the JSON schema") do not match.
_CTX_PHRASES = re.compile(
    r"maximum context length|context length is|context window|maximum_context_length|"
    r"context length exceeded|context_length_exceeded|"
    r"prompt is too long|input is too long|too many (?:input )?tokens|"
    r"exceeds the (?:model'?s )?context|reduce the length of the messages",
    re.IGNORECASE,
)

# The model's *limit* (not the "you requested N" figure): the number that follows
# "context length/window". e.g. "maximum context length is 4096 tokens" -> 4096.
# Require the size to be attached directly to the window description. A number
# after "exceeded by" or "you requested" is not evidence of model capacity.
_LIMIT_RE = re.compile(
    r"\bcontext\s+(?:length|window)(?:\s+(?:size|limit))?"
    r"(?:\s+for (?:this|the) model)?(?:\s+(?:is|of|cannot exceed))?\s*[:=]?\s*"
    r"(\d{1,3}(?:,\d{3}){1,3}|\d{1,12})\s*tokens?\b",
    re.IGNORECASE,
)

_TOKENS_PER_CHAR = 0.25  # ~4 chars/token; see module docstring on why this is rough


def estimate_input_tokens(messages: Any, tools: Any = None) -> int:
    """A rough token estimate of a request's input (messages + any tools).

    Counts string content, refusal text, text parts of multimodal content,
    assistant call history and serialized ``tools`` (all sent in the body).
    Never raises. The chars/4 estimate under-counts CJK/code, so it is only used to
    skip a window already known too small — never to truncate.
    """
    chars = 0
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        content = m.get("content")
        if isinstance(content, str):
            chars += len(content)
        elif isinstance(content, list):  # multimodal parts
            for part in content:
                if isinstance(part, dict):
                    text = part.get("refusal" if part.get("type") == "refusal" else "text")
                    if isinstance(text, str):
                        chars += len(text)
        refusal = m.get("refusal")
        if isinstance(refusal, str):
            chars += len(refusal)
        calls = m.get("tool_calls") or m.get("function_call")
        if calls:  # assistant function-call turns can be large
            # HTTPX sends Unicode JSON. Count characters as for plain text,
            # not the extra ASCII escapes added by json.dumps defaults.
            try:
                chars += len(json.dumps(calls, ensure_ascii=False))
            except (TypeError, ValueError):  # pragma: no cover - defensive
                pass
    if tools:
        try:
            chars += len(json.dumps(tools, ensure_ascii=False))
        except (TypeError, ValueError):  # pragma: no cover - defensive
            pass
    return int(chars * _TOKENS_PER_CHAR)


def context_limit_from_error(
    status: int, message: str, *, error_type: str | None = None, error_code: str | None = None,
) -> tuple[bool, int | None]:
    """Classify a provider error: ``(is_context_overflow, learned_limit_or_None)``.

    Only ``400``/``413`` with a context-specific phrase or code count. Parse the limit
    from the "context length/window ... N tokens" figure when present (ignoring the
    separate "you requested N" number), else ``None``.
    """
    if status not in (400, 413):
        return (False, None)
    msg = message or ""
    if "context_length_exceeded" not in (error_type, error_code) and not _CTX_PHRASES.search(msg):
        return (False, None)
    limit: int | None = None
    m = _LIMIT_RE.search(msg)
    if m:
        digits = m.group(1).replace(",", "")
        if digits.isdigit():
            limit = int(digits)
    return (True, limit)
