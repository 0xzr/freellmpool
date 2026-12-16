"""llm plugin: free LLMs via freellmpool.

    llm install llm-freellmpool
    llm -m freellmpool "Explain the CAP theorem in one sentence."

Can start with zero API keys when a freellmpool keyless provider is available.
Add provider keys as env vars to unlock more — see https://github.com/0xzr/freellmpool.
"""

from __future__ import annotations

import llm

from freellmpool import Pool


@llm.hookimpl
def register_models(register):
    register(Freellmpool())


def _token_count(value):
    # Older pool versions did not consistently normalize provider counters.
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _chat_messages(prompt, conversation) -> list[dict[str, str]]:
    # Current llm passes the complete authoritative chain, including the
    # latest turn. reply() and --continue may have no legacy history at all.
    chain = getattr(prompt, "messages", None)
    if chain is not None:
        from llm.parts import ReasoningPart, TextPart

        messages = []
        for message in chain:
            if message.role not in ("system", "user", "assistant"):
                raise llm.ModelError("freellmpool supports only text conversations")
            pieces = []
            for part in message.parts:
                if isinstance(part, TextPart):
                    pieces.append(part.text)
                elif not isinstance(part, ReasoningPart):
                    raise llm.ModelError("freellmpool supports only text conversations")
            if pieces:
                messages.append({"role": message.role, "content": "".join(pieces)})
        if not messages:
            raise llm.ModelError("freellmpool requires a text prompt")
        return messages

    # Older llm versions supplied only individual prompts and responses.
    messages = []
    if prompt.system:
        messages.append({"role": "system", "content": prompt.system})
    if conversation:
        for prev in conversation.responses:
            if prev.prompt.prompt:
                messages.append({"role": "user", "content": prev.prompt.prompt})
            text = prev.text()
            if text:
                messages.append({"role": "assistant", "content": text})
    messages.append({"role": "user", "content": prompt.prompt})
    return messages


class Freellmpool(llm.Model):
    model_id = "freellmpool"
    can_stream = False

    class Options(llm.Options):
        target: str | None = None  # "auto" | "groq" | "groq/openai/gpt-oss-20b"

    def execute(self, prompt, stream, response, conversation):
        messages = _chat_messages(prompt, conversation)

        target = getattr(prompt.options, "target", None) or "auto"
        provider, model = None, None
        if target and target != "auto":
            if "/" in target:
                p, _, m = target.partition("/")
                provider, model = [p], m
            else:
                provider = [target]

        pool = Pool.from_default_config()
        try:
            reply = pool.chat(messages, model=model, providers=provider)
        finally:
            # Each invocation owns a new pool. Publish batched counters
            # before the next invocation chooses its target. Older pool
            # releases did not expose flush().
            flush = getattr(pool, "flush", None)
            if callable(flush):
                flush()

        reason = getattr(reply, "finish_reason", None)
        if not reply.text or not reply.text.strip():
            detail = f" ({reason})" if reason else ""
            raise llm.ModelError(f"freellmpool returned no visible text{detail}")
        response.response_json = {"provider": reply.provider_id, "model": reply.model}
        if reason in ("length", "content_filter"):
            response.response_json["finish_reason"] = reason
        # llm --usage and Response.usage() read these fields, not response_json.
        # Replaying a cache hit incurred no new provider usage.
        set_usage = getattr(response, "set_usage", None)
        if callable(set_usage) and not getattr(reply, "cached", False):
            inputs = _token_count(getattr(reply, "prompt_tokens", None))
            outputs = _token_count(getattr(reply, "completion_tokens", None))
            if inputs is not None or outputs is not None:
                set_usage(input=inputs, output=outputs)
        yield reply.text
