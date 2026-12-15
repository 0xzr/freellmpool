# Model activity audit — 2026-12-15

This maintenance audit records the evidence for the 2026-12-15 catalog refresh.
It follows the local procedure in [`CATALOG_SENTINEL.md`](CATALOG_SENTINEL.md)
and mirrors [the 2026-10-07 audit](MODEL_ACTIVITY_AUDIT_2026-10-07.md):
completion probes ran on a maintainer machine with its local freellmpool key
configuration, and no provider key was stored in GitHub or in this repository.
No credentials, account identifiers, prompts beyond the fixed canary, or
response content are stored here. Changes that rest on provider documentation
instead of a probe are marked *doc-based*.

## Method

1. Pass 1: `scripts/vet_catalog.py` listed each locally configured provider's
   live models and pinged all 402 cataloged chat routes of the 17 configured
   providers (pollinations, llm7, ovh, kilo, opencode, huggingface, groq,
   vercel, cerebras, nvidia, openrouter, cloudflare, mistral, cohere,
   sambanova, zhipu, ollama) through the packaged client with the fixed
   single-word canary. Vercel answered 403 for every route, so the run spent no
   gateway credit. Aion Labs, ModelScope, Morph, SiliconFlow, Requesty, and
   Gemini had no local credential, so their routes were not probed.
2. Pass 2: every route pass 1 classified as dead (404, 410, invalid model),
   every enabled route that failed, and every new chat id from the live
   listings was probed again through the same client with `max_tokens=256`, at
   most four providers in parallel, two seconds apart per provider (47 s for
   Pollinations, which allows one reply per 45 s). Non-chat ids, MiniMax ids,
   `~` alias ids, and paid listings were skipped.
3. Pass 3 and fresh canaries: routes whose retirement rested on an account-
   flavored message (Hugging Face "not supported by any provider you have
   enabled", LLM7 "currently unavailable", Mistral "Invalid model",
   Pollinations) were probed a third time, and every new route that answered
   in pass 2 got three further sequential completions before it was added.

The evidence rules from the previous refreshes still apply. A 401, 402, 429,
timeout, or isolated 5xx is account state, not retirement evidence. A route was
disabled only when two separate passes returned the same model-level failure
(404, 410, invalid model, "unavailable for free"), or when a provider's own
documentation and two probe passes both say the route cannot be used (Mistral,
below). A route was enabled only after three fresh sequential non-empty
completions. It joins automatic routing only when every canary finished within
15 seconds, the provider has no single-automatic-selector policy, and the model
is a general chat model; translation specialists, alpha models, and sub-2B
models, and spellings that duplicate an existing automatic route, were added
pin-only. Rows are disabled, never deleted, as in the 2026-10-07 refresh.

## Counts

| Modality | Provider groups | Cataloged | Enabled | Automatic | Enabled exact-pin-only |
|---|---:|---:|---:|---:|---:|
| Chat, before | 23 | 443 | 178 | 147 | 31 |
| Chat, after | 23 | 463 | 115 | 99 | 16 |

Embeddings go from 25 cataloged / 14 enabled to 25 / 10, and transcription from
5 / 5 to 5 / 4 (all Mistral rows). Enabled capability routes go from 197 to 129.

## Disabled: two passes of the same model-level failure (45 routes) plus 2 Mistral pins

Mistral's `mistral-medium-2505` and `mistral-medium-2508` returned 400 `Invalid
model` in all three passes and are absent from the listing. Hugging Face's seven
ids are also absent from the public router listing (107 models), checked without
a key. Pollinations' `openai`, `gpt-oss`, and `ovh-reasoning` returned 402 rate
limit responses in pass 1 (not evidence), so their two confirming passes are
passes 2 and 3; `openai-fast` failed in all three, and a direct keyless request
to `openai-fast` and to `openai` returned the same 400. NVIDIA's 410 bodies name
an end-of-life date and are returned identically when the request carries a
deliberately invalid key, so they do not depend on the account.

| Provider | Route | Pass 1 | Pass 2 | Pass 3 |
| --- | --- | --- | --- | --- |
| `cloudflare` | `@cf/deepseek-ai/deepseek-r1-distill-qwen-32b` | 410 deprecated | 410 deprecated | — |
| `cloudflare` | `@cf/google/gemma-2b-it-lora` | 410 deprecated | 410 deprecated | — |
| `cloudflare` | `@cf/google/gemma-7b-it-lora` | 410 deprecated | 410 deprecated | — |
| `cloudflare` | `@cf/meta/llama-3.1-8b-instruct-fp8` | 410 deprecated | 410 deprecated | — |
| `cloudflare` | `@cf/meta/llama-3.2-1b-instruct` | 410 deprecated | 410 deprecated | — |
| `cloudflare` | `@cf/nvidia/nemotron-3-120b-a12b` | 410 deprecated | 410 deprecated | — |
| `cloudflare` | `@cf/qwen/qwen3-30b-a3b-fp8` | 410 deprecated | 410 deprecated | — |
| `cloudflare` | `@cf/qwen/qwq-32b` | 410 deprecated | 410 deprecated | — |
| `huggingface` | `CohereLabs/aya-expanse-32b` | 400 not supported | 400 not supported | 400 not supported |
| `huggingface` | `CohereLabs/aya-vision-32b` | 400 not supported | 400 not supported | 400 not supported |
| `huggingface` | `CohereLabs/command-a-reasoning-08-2025` | 400 not supported | 400 not supported | 400 not supported |
| `huggingface` | `Qwen/Qwen3-4B-Instruct-2507` | 400 not supported | 400 not supported | 400 not supported |
| `huggingface` | `Qwen/Qwen3.5-122B-A10B` | 400 not supported | 400 not supported | 400 not supported |
| `huggingface` | `XiaomiMiMo/MiMo-V2.5-Pro` | 400 not supported | 400 not supported | 400 not supported |
| `huggingface` | `deepseek-ai/DeepSeek-R1` | 400 not supported | 400 not supported | 400 not supported |
| `kilo` | `cohere/north-mini-code:free` | 404 not found | 404 not found | — |
| `kilo` | `dots-studio/dots-3-note-preview:free` | 404 not found | 404 not found | — |
| `kilo` | `inclusionai/ling-3.0-flash-sante:free` | 404 not found | 404 not found | — |
| `kilo` | `liquid/lfm-2.5-2.6b:free` | 404 not found | 404 not found | — |
| `kilo` | `nvidia/nemotron-3-super-120b-a12b:free` | 404 not found | 404 not found | — |
| `kilo` | `poolside/laguna-s-2.1:free` | 404 not found | 404 not found | — |
| `kilo` | `poolside/laguna-xs-2.1:free` | 404 not found | 404 not found | — |
| `kilo` | `stepfun/step-3.7-flash:free` | 404 not found | 404 not found | — |
| `llm7` | `codestral-latest` | 400 unavailable | 400 unavailable | 400 unavailable |
| `mistral` | `mistral-medium-2505` | 400 invalid model | 400 invalid model | 400 invalid model |
| `mistral` | `mistral-medium-2508` | 400 invalid model | 400 invalid model | 400 invalid model |
| `nvidia` | `google/gemma-4-31b-it` | 410 end of life | 410 end of life | — |
| `nvidia` | `meta/llama-3.2-11b-vision-instruct` | 410 end of life | 410 end of life | — |
| `nvidia` | `meta/llama-3.2-90b-vision-instruct` | 410 end of life | 410 end of life | — |
| `nvidia` | `moonshotai/kimi-k3` | 410 end of life | 410 end of life | — |
| `nvidia` | `nvidia/nemotron-3-super-120b-a12b` | 410 end of life | 410 end of life | — |
| `nvidia` | `openai/gpt-oss-20b` | 410 end of life | 410 end of life | — |
| `nvidia` | `z-ai/glm-5.3` | 410 end of life | 410 end of life | — |
| `ollama` | `nemotron-3-nano:30b` | 410 retired | 410 retired | — |
| `openrouter` | `apodex/apodex-1.1-mini:free` | 404 no longer available | 404 no longer available | — |
| `openrouter` | `cohere/north-mini-code:free` | 404 no longer available | 404 no longer available | — |
| `openrouter` | `dots-studio/dots-3-note-preview:free` | 404 no longer available | 404 no longer available | — |
| `openrouter` | `inclusionai/ling-3.0-flash-sante:free` | 404 no longer available | 404 no longer available | — |
| `openrouter` | `nvidia/nemotron-3-super-120b-a12b:free` | 404 unavailable for free | 404 unavailable for free | — |
| `openrouter` | `poolside/laguna-xs-2.1:free` | 404 no longer available | 404 no longer available | — |
| `ovh` | `Mistral-7B-Instruct-v0.3` | 404 not found | 404 not found | — |
| `ovh` | `Mistral-Nemo-Instruct-2407` | 404 not found | 404 not found | — |
| `ovh` | `Qwen3-Coder-30B-A3B-Instruct` | 404 not found | 404 not found | — |
| `pollinations` | `gpt-oss` | 402 rate limit | 400 invalid model | 400 invalid model |
| `pollinations` | `openai` | 402 rate limit | 400 invalid model | 400 invalid model |
| `pollinations` | `openai-fast` | 400 invalid model | 400 invalid model | 400 invalid model |
| `pollinations` | `ovh-reasoning` | 402 rate limit | 400 invalid model | 400 invalid model |

## Disabled: Mistral free mode no longer includes API use (25 chat routes, 4 embedders, 1 transcriber)

All 27 enabled Mistral chat routes were disabled. Two (the medium-2505 and
2508 pins) are in the table above. The other 25 returned HTTP 402 "You need a
subscription to access this API" (`billing_no_api_budget_configured`, code 2314)
in both passes: `mistral-small-latest`, `codestral-latest`, `codestral-2508`,
`mistral-medium-latest`, `mistral-medium-3`, `mistral-medium-3-5`,
`mistral-small-2603`, `mistral-small-2506`, `magistral-small-latest`,
`magistral-medium-latest`, `ministral-3b-2512`, `ministral-3b-latest`,
`ministral-8b-2512`, `ministral-8b-latest`, `ministral-14b-2512`,
`ministral-14b-latest`, `devstral-2512`, `devstral-latest`,
`devstral-medium-latest`, `mistral-code-latest`, `mistral-code-fim-latest`,
`mistral-code-agent-latest`, `mistral-vibe-cli-latest`, `mistral-vibe-cli-fast`,
and `mistral-vibe-cli-with-tools`. A 402 alone would be account state, but
Mistral's [plan tiers page](https://docs.mistral.ai/deployment/ai-studio/tier)
says free mode has "no API usage" and that model requests fail with HTTP 402
(code 2314) until pay-as-you-go prepaid credit is enabled, which matches every
response. The four `[[embedder]]` rows (`mistral-embed`, `mistral-embed-2312`,
`codestral-embed`, `codestral-embed-2505`) and the `[[transcriber]]` row
(`voxtral-mini-latest`) returned the same 402 in two direct probes each and are
disabled with them. The 15 Mistral rows that were already disabled stay as they
were. This is an upstream plan change, so it is expected for every free-mode
key, not only this account.

## Disabled: doc-based (1 route)

| Provider | Route | Evidence |
| --- | --- | --- |
| `gemini` | `gemini-2.5-flash` | *doc-based.* Google's [deprecation table](https://aistudio.google.com/docs/deprecations) lists a 2026-12-01 shutdown with calls rerouted to `gemini-3.5-flash-lite` and billed at its rates. No Gemini key was available to probe. |

## Added (10 enabled, 10 disabled pins)

Each enabled route answered once in pass 2 and then returned three fresh
sequential non-empty completions. "Slowest" is the slowest of those three.
Pin-only routes are enabled but excluded from automatic fan-out. The 1.7B
`liquid/lfm-3-1.7b:free` model, the Daily alpha model, and the Cohere
translation specialist are pin-only on quality grounds, and
`north-mini-code-1.0` is the listed spelling of the automatic
`north-mini-code-1-0` route.

| Provider | Route | Change | Fresh canaries | Slowest | Routing |
| --- | --- | --- | ---: | ---: | --- |
| `kilo` | `meta/muse-ember-1.1:free` | added | 3/3 | 2.0 s | automatic |
| `kilo` | `nvidia/nemotron-3.5-super-vl:free` | added | 3/3 | 1.0 s | automatic |
| `kilo` | `recursive/flint-v1.1:free` | added | 3/3 | 1.5 s | automatic |
| `openrouter` | `meta/muse-ember-1.1:free` | added | 3/3 | 3.8 s | automatic |
| `openrouter` | `nvidia/nemotron-3.5-super-vl:free` | added | 3/3 | 0.8 s | automatic |
| `openrouter` | `recursive/flint-v1.1:free` | added | 3/3 | 1.1 s | automatic |
| `openrouter` | `liquid/lfm-3-1.7b:free` | added | 3/3 | 0.6 s | pin-only |
| `cloudflare` | `@cf/daily-co/phonellm-mini-alpha-2` | added | 3/3 | 0.4 s | pin-only |
| `cohere` | `north-mini-code-1.0` | added | 3/3 | 0.3 s | pin-only |
| `cohere` | `north-small-translate-1.0` | added | 3/3 | 0.1 s | pin-only |

Added disabled (`enabled = false`, `auto = false`) pins that did not reach
three fresh canaries or have no probe:

| Provider | Routes | Why |
| --- | --- | --- |
| `ovh` | `DeepSeek-V4.1-Flash-1017`, `gemma-4-26b-a4b`, `qwen3.6-35b-a3b`, `laguna-xs-2.1`, `nemotron3-nano-30b`, `nemotron3-omni-30b`, `qwen3-vl-30b-a3b` | One non-empty completion each in pass 2 (0.3 to 1.6 s). OVH's anonymous quota for the probing host then answered 429 on every call (`Retry-After` of about 16 days, `x-ratelimit-limit-year: 1`), so no route reached three canaries. OVH is keyless, so none are enabled until three repeat canaries pass from a host with quota. |
| `zhipu` | `glm-4.6v-flash` | Listed free on Z.ai's [pricing page](https://docs.z.ai/guides/overview/pricing). Two of three canaries non-empty (2.1 s, 1.4 s; one 429), then six of six later calls answered 429. |
| `gemini` | `gemini-4-hydrogen`, `gemini-3.8-flash` | *doc-based.* Google's [pricing page](https://aistudio.google.com/docs/pricing) lists a free tier for both. No key, so never probed. |

## Not changed: account state and provider-wide findings

- Hugging Face: 14 enabled routes returned 402 "Purchase pre-paid credits" in
  both passes. Hugging Face's [pricing page](https://huggingface.co/docs/inference-providers/pricing)
  says free users get no monthly credit and PRO users get $2, so a free account
  sees 402 on every route. Routes stay enabled for accounts with credit; the
  catalog comment and `docs/ACCOUNTS.md` no longer promise a monthly credit.
- Ollama Cloud: the five enabled routes (`gpt-oss:120b`, `gpt-oss:20b`,
  `gemma4:31b`, `nemotron-3-super`, `nemotron-3-ultra`) returned 402 "add usage
  credits" in both passes, as did 13 of the 14 probed new listings (the
  fifteenth, a MiniMax id, was skipped). The new `clef:27b` is a decision model
  that only supports a different endpoint. `nemotron-3-nano:30b` (410 "retired on November 9, 2026") is disabled
  above.
- Vercel: all eight enabled routes returned 403 "add a credit card to use free AI
  Gateway credit" in both passes. No credit was spent, and nothing changed.
- Cerebras: `gpt-oss-120b` returned 402 in both passes, and the two new listings
  (`inkling-2-small`, `qwen-3.8-27b`) returned the same 402. Cerebras'
  [pricing page](https://www.cerebras.ai/pricing) says the one-time $5
  promotional credit requires a payment method and expires after 30 days.
- NVIDIA: the four remaining enabled routes (`nvidia/nemotron-3-nano-omni-30b-a3b-reasoning`,
  `nvidia/nemotron-3-ultra-550b-a55b`, `poolside/laguna-xs-2.1`,
  `nvidia/nemotron-3.5-lightning-30b-a3b`) and eight of nine new listings returned 403
  "Authorization failed" in both passes. A deliberately invalid key
  gets the identical 403, so this is indistinguishable from an expired or
  unentitled key and is not model evidence. 95 of the 102 cataloged NVIDIA ids
  now answer 410 or 404; 88 of them were already disabled before this refresh
  and the other 7 are in the table above. `perplexity-ai/pplx-decider-v1.3`
  returned 404.
- LLM7: `default`, `fast`, and `gpt-oss:20b` returned 429 "free token allowance
  has been reached, retry in 3600 seconds" with the local token in both passes;
  the keyless requests also returned 429 (some only after about 52 s). They stay
  enabled.
  `codestral-latest` (400 "currently unavailable", absent from the listing) is
  disabled above. The 74 new listings were not probed: the token's free allowance
  was exhausted and most are pro-tier models (Claude, GPT, Gemini, and others).
  The keyless-tier candidates
  `gemma4:31b` and `mistral-Nemo-Instruct-2407` returned 429 keyless and keyed, so
  they are not added.
- OpenCode Zen: all nine new free ids returned 429 "Free usage limit reached.
  Free models work in OpenCode" on both `/zen/v1` and the base URL its
  [docs](https://opencode.ai/docs/zen) now list
  (`https://opencode.ai/inference/openai/v1`), as did `big-pickle` and the one
  still-cataloged id. The docs say free chat models require OpenCode, so the
  base URL is unchanged, no id was added, and eight cataloged rows that return
  400 "Model is unavailable" stay disabled.
- SambaNova: every route the provider still serves returned 401 "Incorrect API
  key" (two others, `Llama-4-Maverick-17B-128E-Instruct` and `gemma-3-12b-it`,
  returned 404), including `gpt-oss-120b` and `gemma-4-31B-it`, the two models that the
  [rate-limit page](https://docs.sambanova.ai/docs/en/models/rate-limits) lists
  for the free tier (20 requests/minute, 20/day, 200K tokens/day while no payment
  method is linked). They cannot be enabled until a working key is probed; all
  nine routes stay disabled.
- Zhipu: `glm-4.7-flash` answered in pass 2 (3.8 s) after a pass-1 429, and
  answered 2 of 3 in a later check (one 429). Z.ai's pricing page lists only
  `GLM-4.7-Flash`, `GLM-4.5-Flash`, and `GLM-4.6V-Flash` as free, so the 13 new
  listings (`glm-5.x`, `glm-4.5`, `glm-4.6`, `glm-4.7`, and variants) were not
  probed to avoid spending money.
- Cohere: all 16 routes passed in pass 1 (the 2026-10-07 monthly-cap 429s are
  gone). Trial keys are limited to 1,000 calls per month and 20 requests per
  minute ([rate limits](https://docs.cohere.com/docs/rate-limits)); the cap is per
  key, so no per-route `rpd` hint was set.
- OpenRouter: 36 cataloged ids dropped out of the listing (33 `:free` variants,
  `openrouter/owl-alpha`, and two Lyria previews; 404 "no longer available" or
  "unavailable for free"). Six of them were enabled and are disabled above; the
  rest were already disabled. `z-ai/glm-5.3:free` returned 429 "Provider returned
  error" in six probes on OpenRouter and Kilo and was not added;
  `scaledown/toolcall:free` needs a `tools` array and is not a chat route. Without
  $10 of purchased credit the `:free` cap is 20 requests/minute and 50/day
  ([limits](https://openrouter.ai/docs/api-reference/limits)), so the 30 routes
  that carried `rpd = 1000` now use 50 and new rows use 50.
- Cloudflare: eight enabled routes are deprecated (410, disabled above). New
  listings: `@cf/daily-co/phonellm-mini-alpha-2` is added; the six
  `@cf/cloudflare/clairic*` and `clef*` models need a different input schema (400
  "required properties"); `deepseek-v4.1-flash-1017`, `-1214`, `apertus-v1.5-8b`,
  `inkling-2-small`, and `glm-5.3` returned 403 "not available" for this account;
  `eurollm-9b-it` returned 400 "no config".
- Kilo: of the six new listings, three were added; `z-ai/glm-5.3:free` returned
  429 "Provider returned error", `scaledown/toolcall:free` needs a `tools` array, and
  the `~z-ai/glm-latest:free` alias was not probed.
- OVH anonymous quota: OVH's anonymous quota for the probing host ran out during
  this refresh (see the OVH row above). The three OVH 404s in the table were
  confirmed in passes 1 and 2 before that happened.
- Pollinations: the public listing at `text.pollinations.ai/models` still
  advertises `openai-fast` (aliases `openai`, `gpt-oss`, `gpt-oss-20b`,
  `ovh-reasoning`), but the gateway returns 400 `Invalid model or alias:
  "openai/gpt-6-luna:classic"`, a model id the request never contained. That
  looks like a provider-side routing defect rather than a retired model, and it
  is the reason all four enabled routes are disabled. Re-enable them when the
  endpoint answers again. The newer `gen.pollinations.ai` API needs a key that
  freellmpool does not catalog.
- Passing but disabled by policy (unchanged): Groq `allam-2-7b` (absent from the
  free plan) and Cloudflare `@cf/meta/llama-3.1-70b-instruct` (deprecated, still
  answering).
- Not added: MiniMax ids on every provider (`minimax-m3.1-flash` on NVIDIA,
  Ollama, SambaNova, LLM7, and Hugging Face), Hugging Face's 91 new listings
  (402), Vercel's 431 new listings (403), Gemini routes beyond the two doc-based
  pins, and any brand-new provider.

## Doc-based and verified-from-docs notes

| Topic | Source | Applied |
| --- | --- | --- |
| Mistral free mode has no API usage | <https://docs.mistral.ai/deployment/ai-studio/tier> | All Mistral routes disabled; `docs/ACCOUNTS.md`, the Mistral guide, and the README row updated |
| Hugging Face monthly credit | <https://huggingface.co/docs/inference-providers/pricing> | Catalog comment, provider table, and `docs/ACCOUNTS.md` corrected; routes not flipped on 402 |
| Gemini shutdowns and free models | <https://aistudio.google.com/docs/deprecations>, <https://aistudio.google.com/docs/pricing> | `gemini-2.5-flash` disabled; `gemini-4-hydrogen` and `gemini-3.8-flash` added disabled; `gemini-3.5-flash` was already disabled |
| SambaNova free tier | <https://docs.sambanova.ai/docs/en/models/rate-limits> | Documented; not enabled (key rejected) |
| Z.ai free models | <https://docs.z.ai/guides/overview/pricing> | `glm-4.6v-flash` added disabled; paid GLM listings not probed |
| OpenCode free models | <https://opencode.ai/docs/zen> | Documented; base URL unchanged |
| OpenRouter free limits | <https://openrouter.ai/docs/api-reference/limits> | `rpd` 1000 became 50 |
| Cohere trial limits | <https://docs.cohere.com/docs/rate-limits> | Documented; no `rpd` hint |
| Cerebras trial credit | <https://www.cerebras.ai/pricing> | `docs/ACCOUNTS.md` notes the payment method |

## Metaswarm default panel

This refresh did not change the metaswarm adapter. Four of the five default
`FREELLMPOOL_STRONG_MODELS` routes are unusable: `nvidia/moonshotai/kimi-k3`
(410, end of life 2026-10-15), `nvidia/nvidia/nemotron-3-ultra-550b-a55b`
(403 for this key), `mistral/mistral-medium-latest` (402, free mode ended), and
`openrouter/nvidia/nemotron-3-super-120b-a12b:free` (404 "unavailable for
free"). Only `openrouter/nvidia/nemotron-3-ultra-550b-a55b:free` answered
(3.7 s in pass 1). The panel needs a follow-up change; routes that answered in
this refresh and could replace the failed ones include
`kilo/nvidia/nemotron-3-ultra-550b-a55b:free` (7.3 s), `ovh/Qwen3.5-397B-A17B`
(2.9 s), `cohere/command-a-plus-05-2026` (0.3 s), and
`cloudflare/@cf/openai/gpt-oss-120b` (0.7 s).
