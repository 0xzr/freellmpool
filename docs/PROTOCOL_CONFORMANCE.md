# Protocol conformance canaries

A successful short completion proves basic availability, not support for
streaming, tools, structured JSON, images, the OpenAI Responses bridge, or the
Anthropic Messages bridge. freellmpool records those capabilities separately
for each exact provider/model target.

## Run and inspect canaries

Run the default deterministic matrix against at most the first automatic
model (enabled and not pin-only) of eight configured providers. A pin-only
model, such as one that spends trial credits, is probed only when named with
`--model`:

```bash
freellmpool conformance run
freellmpool conformance status
freellmpool conformance status --json
```

Narrow the quota spend when needed:

```bash
freellmpool conformance run \
  --providers groq,cerebras \
  --model some-exact-model \
  --features chat,streaming,tools,json,json_schema,vision,responses,anthropic_messages \
  --max-targets 2 \
  --timeout 10 \
  --json
```

Each selected feature makes at most one request per target, requests no more
than 16 output tokens (512 for a reasoning model such as gpt-oss, which spends
output tokens on hidden reasoning before it answers), and clamps its timeout to
60 seconds. Every answer counts
against the local daily quota, as a routed request does, and a run without
`--model` skips models whose declared daily allowance is already used up. The prompts,
tool schema, and one-pixel vision image are fixed synthetic constants. Canaries
never send repository files, user prompts, or previous conversations.

Registered providers and `freellmpool.providers` entry-point providers are
included in both `freellmpool models` and `freellmpool conformance run`, so
plugin targets can earn the same per-feature evidence as built-in targets.

The state defaults to
`~/.config/freellmpool/conformance.json`. Set
`FREELLMPOOL_CONFORMANCE_FILE` to use another path. The file contains only a
target fingerprint, bounded status/classification values, timestamps, and
verification counts. It never stores credentials, provider response text,
exception messages, prompts, repository content, or user content.

## Routing contract

Evidence orders feature-specific traffic; it does not gate it. For a request
that needs tools, streaming, JSON, vision, or the Responses/Messages bridges:

1. targets with a current `pass` for every required feature are tried first;
2. targets with no evidence (the normal state of a fresh install) stay
   eligible and are tried next, and ordinary failover moves past a provider
   that rejects the request;
3. targets recorded as `unsupported` for a required feature are skipped.

If every candidate is recorded as `unsupported`, routing fails locally without
spending provider quota. A request explicitly pinned to exactly one provider
and one model ignores the evidence. Running the canaries therefore makes agent
traffic faster and more reliable, but it is never a prerequisite.

Evidence is bound to the provider id, adapter, the base URL requests really go
to (Cloudflare's with the account id filled in), and model id. Changing an
adapter, endpoint, Cloudflare account, or model id invalidates the old evidence
automatically; run the canaries again. Unsupported feature results remain separate from
provider availability health and do not open availability circuits.

`freellmpool models --json`, the proxy `/v1/models` responses, and `/status`
include `capabilities` and `verified_features`.

A JSON request (`response_format` of `json_object` or `json_schema`, or the
Responses `text.format` equivalents) succeeds only with an answer that parses
as JSON, and as an object for `json_object`. One surrounding Markdown code
fence is removed first; any other answer counts as a failure and the request
moves on to the next target. Responses `text.format` types other than `text`,
`json_object`, and `json_schema` are rejected with a 400.

## Streaming delivery contract

A passing `streaming` canary is target-specific evidence that an upstream can
produce a stream. At the proxy boundary, text-only OpenAI Responses and
Anthropic Messages requests are forwarded incrementally rather than collected
into a complete answer first. Tool calls and richer content still use the
buffered compatibility path and are framed only after the complete upstream
reply is available.

Streaming failover is allowed only before freellmpool commits the downstream
event stream. The proxy selects an upstream and obtains its first usable text
delta before sending downstream stream headers or events; a failure in that
pre-commit phase may try another eligible target. After commit, it never
replays the request on another provider. If the committed stream fails, the
proxy emits the protocol's error framing when the connection is still writable
and closes without a successful terminal event.

## Keyed canaries run locally

No workflow holds provider keys, so keyed conformance canaries run on a
maintainer machine with the ordinary provider environment variables or the
freellmpool key configuration. `freellmpool conformance run` still accepts a
`FREELLMPOOL_CONFORMANCE_KEYS_JSON` map for scripted runs. This input is capped
at 64 KiB; only catalog-declared `key_env` and `extra_env` names are imported,
values are bounded strings, unknown names are ignored, and values are never
printed or persisted in evidence.
