"""Anthropic Messages API shim — run Claude Code (and any Anthropic-API tool) on
free models. Translates Anthropic `/v1/messages` <-> the pool's OpenAI-style chat,
including tools (tool_use / tool_result) and the streaming event sequence.

The streaming path is *buffered-then-replayed*: freellmpool resolves the full
completion (with failover + tool calls) and then emits Anthropic's exact SSE event
sequence, so clients that require streaming work without true mid-stream failover.

This is experimental — text + tool-use are covered; images/vision are not yet.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

from .context import estimate_input_tokens
from .models import message_refusal


def _flatten_text(blocks: Any) -> str:
    if isinstance(blocks, str):
        return blocks
    if isinstance(blocks, list):
        return "".join(
            str(b.get("text") or "")
            for b in blocks
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


def _safe_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_float(value: Any, default: float) -> float:
    try:
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _tool_failed(block: dict[str, Any]) -> bool:
    """Accept either Messages outcome field; a chat tool reply always ends a call."""
    if "status" in block:
        if "is_error" in block:
            raise ValueError("tool_result cannot specify both status and is_error")
        status = block["status"]
        if status == "running":
            raise ValueError("a running tool_result is not supported by the chat bridge")
        if not isinstance(status, str) or status not in ("completed", "failed"):
            raise ValueError("tool_result status must be completed or failed")
        return status == "failed"
    failed = block.get("is_error", False)
    if not isinstance(failed, bool):
        raise ValueError("tool_result is_error must be a boolean")
    return failed


def request_to_chat(body: dict[str, Any]) -> dict[str, Any]:
    """Anthropic Messages request -> kwargs for Pool.chat()."""
    messages: list[dict[str, Any]] = []

    system = body.get("system")
    sys_text = _flatten_text(system) if system else ""
    if sys_text:
        messages.append({"role": "system", "content": sys_text})

    for m in body.get("messages", []):
        if not isinstance(m, dict):
            continue
        role = m.get("role", "user")
        content = m.get("content")
        if isinstance(content, str):
            messages.append({"role": role, "content": content})
            continue
        if not isinstance(content, list):
            continue
        parts: list[dict[str, Any]] = []
        tool_images: list[dict[str, Any]] = []
        tool_calls: list[dict[str, Any]] = []
        tool_results: list[dict[str, Any]] = []
        for b in content:
            if not isinstance(b, dict):
                continue
            t = b.get("type")
            if t == "text":
                parts.append({"type": "text", "text": str(b.get("text") or "")})
            elif t == "tool_use":
                tool_calls.append(
                    {
                        "id": b.get("id") or "toolu_0",
                        "type": "function",
                        "function": {
                            "name": b.get("name"),
                            "arguments": json.dumps(b.get("input") or {}, ensure_ascii=False),
                        },
                    }
                )
            elif t == "tool_result":
                rc = b.get("content")
                result_images: list[dict[str, Any]] = []
                if isinstance(rc, list):
                    result_images = [
                        _image_part(x.get("source"))
                        for x in rc
                        if isinstance(x, dict) and x.get("type") == "image"
                    ]
                    rc = _flatten_text(rc)
                result_text = "" if rc is None else str(rc)
                call_id = b.get("tool_use_id") or "toolu_0"
                if result_images:
                    # Chat tool messages carry text only, so the images ride in
                    # the user message that follows the tool results, each group
                    # labelled with the call it belongs to.
                    tool_images.append(
                        {"type": "text", "text": f"Images returned by tool call {call_id}:"}
                    )
                    tool_images.extend(result_images)
                    note = (
                        f"[the tool returned {len(result_images)} image(s); they are "
                        f"attached to the next message under tool call {call_id}]"
                    )
                    result_text = f"{result_text}\n{note}" if result_text else note
                if _tool_failed(b):
                    # Chat has no failure flag. Mark this call's own result,
                    # not a sibling result or the user's follow-up text.
                    result_text = f"[tool error]\n{result_text}" if result_text else "[tool error]"
                tool_results.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": result_text,
                    }
                )
            elif t == "image":
                parts.append(_image_part(b.get("source")))
        if role == "assistant":
            text = "".join(part["text"] for part in parts if part["type"] == "text")
            msg: dict[str, Any] = {"role": "assistant", "content": text or None}
            if tool_calls:
                msg["tool_calls"] = tool_calls
            messages.append(msg)
        else:
            # Tool results answer the preceding assistant tool calls, so they
            # come first; any text in the same turn is the user's follow-up.
            messages.extend(tool_results)
            if tool_images or any(part["type"] == "image_url" for part in parts):
                # Retain the single caption-first convention. With multiple
                # blocks, preserve positions so each label stays by its image.
                if len(parts) == 2 and parts[0]["type"] == "image_url" and parts[1]["type"] == "text":
                    parts.reverse()
                messages.append({"role": "user", "content": parts + tool_images})
            elif parts:
                messages.append({"role": "user", "content": "".join(p["text"] for p in parts)})

    return {
        "messages": messages,
        "tools": _client_tools(body.get("tools")),
        "tool_choice": _tool_choice(body.get("tool_choice")),
        "max_tokens": _safe_int(body.get("max_tokens"), 1024),
        "temperature": _safe_float(body.get("temperature"), 0.0),
        "model": body.get("model", "auto"),
    }


def _client_tools(raw: Any) -> list[dict[str, Any]] | None:
    """Anthropic client tools as chat function tools.

    Server tools (``web_search_20250305``, ``bash_...``, ``code_execution_...``)
    are run by Anthropic itself or carry no schema, so a pooled model cannot use
    them: next to client tools they are left out, and a request that offers
    only server tools is refused rather than answered without them.
    """
    if raw is None:
        return None
    if not isinstance(raw, list) or not all(isinstance(t, dict) for t in raw):
        raise ValueError("'tools' must be an array of tool objects")
    client = [t for t in raw if t.get("type") in (None, "custom")]
    if raw and not client:
        kinds = ", ".join(sorted({str(t.get("type")) for t in raw}))
        raise ValueError(
            f"server tools ({kinds}) cannot run on pooled models; "
            "offer client tools with an 'input_schema'"
        )
    for t in client:
        if not isinstance(t.get("name"), str) or not t["name"]:
            raise ValueError("each tool needs a non-empty 'name'")
        if t.get("input_schema") is not None and not isinstance(t["input_schema"], dict):
            raise ValueError("a tool's 'input_schema' must be an object")
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("input_schema") or {"type": "object"},
            },
        }
        for t in client
    ] or None


def _image_part(source: Any) -> dict[str, Any]:
    """An Anthropic image source as an OpenAI ``image_url`` content part.

    Raises ``ValueError`` (a 400 for the client) for a source the pool cannot
    pass on, such as a Files API reference, instead of dropping the image."""
    if isinstance(source, dict):
        if source.get("type") == "base64":
            media_type, data = source.get("media_type"), source.get("data")
            if isinstance(media_type, str) and isinstance(data, str) and data:
                return {"type": "image_url", "image_url": {"url": f"data:{media_type};base64,{data}"}}
        elif source.get("type") == "url" and isinstance(source.get("url"), str):
            return {"type": "image_url", "image_url": {"url": source["url"]}}
    kind = source.get("type") if isinstance(source, dict) else None
    raise ValueError(
        f"unsupported image source {kind!r}; send a base64 or url image source"
        if isinstance(kind, str) and len(kind) <= 40
        else "unsupported image source; send a base64 or url image source"
    )


def _tool_choice(choice: Any) -> Any:
    if choice is None:
        return None
    if not isinstance(choice, dict):
        raise ValueError("'tool_choice' must be an object")
    if "disable_parallel_tool_use" in choice and not isinstance(choice["disable_parallel_tool_use"], bool):
        raise ValueError("'tool_choice.disable_parallel_tool_use' must be a boolean")
    t = choice.get("type")
    if t == "auto":
        return "auto"
    if t == "none":
        return "none"
    if t == "any":
        return "required"
    if t == "tool":
        name = choice.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError("'tool_choice' of type 'tool' must name the tool to call")
        return {"type": "function", "function": {"name": name}}
    raise ValueError("unsupported 'tool_choice'; use auto, none, any or a named tool")


_ANTHROPIC_EARLY_STOP = {"length": "max_tokens", "content_filter": "refusal"}


def anthropic_stop_reason(finish_reason: object, default: str = "end_turn") -> str:
    """Anthropic ``stop_reason`` for a pool finish_reason (None = normal stop)."""
    if isinstance(finish_reason, str):
        return _ANTHROPIC_EARLY_STOP.get(finish_reason, default)
    return default


def _content_blocks(reply: Any) -> tuple[list[dict[str, Any]], str]:
    """Build Anthropic content blocks + stop_reason from a pool Reply."""
    blocks: list[dict[str, Any]] = []
    if refusal := message_refusal(reply.message):
        return [{"type": "text", "text": refusal}], "refusal"
    tool_calls = (reply.message or {}).get("tool_calls") if reply.message else None
    if tool_calls:
        if reply.text:
            blocks.append({"type": "text", "text": reply.text})
        for tc in tool_calls:
            fn = tc.get("function") or {}
            try:
                inp = json.loads(fn.get("arguments") or "{}")
            except (json.JSONDecodeError, ValueError):
                inp = {}
            blocks.append(
                {
                    "type": "tool_use",
                    "id": tc.get("id") or f"toolu_{uuid4().hex}",
                    "name": fn.get("name"),
                    "input": inp,
                }
            )
        return blocks, anthropic_stop_reason(getattr(reply, "finish_reason", None), "tool_use")
    blocks.append({"type": "text", "text": reply.text})
    return blocks, anthropic_stop_reason(getattr(reply, "finish_reason", None))


def reply_to_message(reply: Any, model: str, msg_id: str | None = None) -> dict[str, Any]:
    blocks, stop_reason = _content_blocks(reply)
    return {
        "id": msg_id if msg_id is not None else f"msg_freellmpool_{uuid4().hex}",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": blocks,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": reply.prompt_tokens or 0,
            "output_tokens": reply.completion_tokens or 0,
        },
    }


def reply_to_sse(reply: Any, model: str, msg_id: str | None = None) -> Iterator[str]:
    """Yield Anthropic SSE event blocks (buffered replay of a finished reply)."""
    blocks, stop_reason = _content_blocks(reply)

    def ev(name: str, data: dict[str, Any]) -> str:
        return f"event: {name}\ndata: {json.dumps(data)}\n\n"

    yield ev(
        "message_start",
        {
            "type": "message_start",
            "message": {
                "id": msg_id if msg_id is not None else f"msg_freellmpool_{uuid4().hex}",
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": reply.prompt_tokens or 0, "output_tokens": 0},
            },
        },
    )
    for i, block in enumerate(blocks):
        if block["type"] == "text":
            yield ev(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": i,
                    "content_block": {"type": "text", "text": ""},
                },
            )
            yield ev(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": i,
                    "delta": {"type": "text_delta", "text": block["text"]},
                },
            )
        else:  # tool_use
            yield ev(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": i,
                    "content_block": {
                        "type": "tool_use",
                        "id": block["id"],
                        "name": block["name"],
                        "input": {},
                    },
                },
            )
            yield ev(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": i,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": json.dumps(block["input"]),
                    },
                },
            )
        yield ev("content_block_stop", {"type": "content_block_stop", "index": i})
    yield ev(
        "message_delta",
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason, "stop_sequence": None},
            "usage": {"output_tokens": reply.completion_tokens or 0},
        },
    )
    yield ev("message_stop", {"type": "message_stop"})


def estimate_tokens(body: dict[str, Any]) -> int:
    """Rough token estimate for /v1/messages/count_tokens (chars/4)."""
    chat = request_to_chat(body)
    # Use the same text, tool schemas and call history as the router's
    # context check. Encoded image bytes aren't prompt text.
    return max(1, estimate_input_tokens(chat["messages"], chat["tools"]))
