# Getting your free API keys (step by step)

`freellmpool` is only as good as the free tiers you plug into it. Many providers
below offer a cardless free tier, but requirements can change. Cerebras now
offers finite trial credit rather than recurring free capacity, Vercel can
require customer/card verification even for a zero-price route, Mistral's free
mode no longer includes API usage, and Hugging Face gives free accounts no
monthly inference credit. You don't need
every provider — even **one** key gets you going. Start with Groq, then add
OpenRouter or another provider for failover.

> **No keys at all?** **OVHcloud** and **Kilo Gateway** expose keyless routes, and **LLM7** works without a key. Therefore
> `freellmpool ask "hi"` can answer after installation while at least one enabled
> keyless route is available. The credentials below can add routes, capacity,
> and failover; their eligibility and terms differ by provider.

Each key takes about a minute. Once you have one, either `export` it in your
shell or store it with `freellmpool keys add <provider>` in the user
`config.toml`. A plain CLI invocation does not parse `.env` by itself; copy
[`.env.example`](../.env.example) only when your shell, `direnv`, or Docker
Compose will explicitly load it.

> Tip: run `freellmpool providers` at any time to see which keys are detected.

---

## Start here (fastest to sign up for)

### Groq — *~1 min, no card*
1. Go to <https://console.groq.com/keys> and sign in with Google/GitHub.
2. Click **Create API Key**, name it anything, copy the value (`gsk_...`).
3. `export GROQ_API_KEY=gsk_...`

   The same key also powers free **audio transcription** (Whisper) via
   `/v1/audio/transcriptions`.

### Cerebras — *finite $5 trial credit, payment method required*
1. Go to <https://cloud.cerebras.ai> and sign in.
2. Open **API Keys** → **Generate key**, copy it (`csk-...`).
3. `export CEREBRAS_API_KEY=csk-...`

The two currently documented Cerebras models are available only when explicitly
pinned. They are not automatic recurring-free capacity. Cerebras'
[pricing page](https://www.cerebras.ai/pricing) says the one-time $5 promotional
credit requires a valid payment method on the account, expires 30 days after
activation, and pauses API access when it is exhausted unless you buy credit; a
key without that credit answers HTTP 402. See Cerebras'
[model list](https://inference-docs.cerebras.ai/models/overview) before using
the trial.

That's enough to start. Run `freellmpool ask "hello"`.

---

## Add more free pools (optional)

### OpenRouter — *many `:free` models*
1. <https://openrouter.ai/keys> → sign in → **Create Key**.
2. `export OPENROUTER_API_KEY=sk-or-...`

   Without purchased credit, `:free` models are limited to 20 requests/minute and
   50 requests/day across the whole account; buying at least $10 of credit once
   raises the daily cap to 1,000 ([limits](https://openrouter.ai/docs/api-reference/limits)).
   The catalog's `rpd` hints use the 50/day floor. OpenRouter also retires `:free`
   variants often (36 cataloged ids had dropped out of its listing by 2026-12-15),
   so expect pins to age.

### Requesty (*200 free-model requests/day, no card*)
1. <https://app.requesty.ai/api-keys> → sign in → create a key.
2. `export REQUESTY_API_KEY=rqsty-...`

   The 200/day cap is per account and covers the zero-priced models listed at
   <https://www.requesty.ai/free-models>; paid models need account credit.

   Requesty model ids have no `:free` suffix, and its free catalog changes over
   time, so a route freellmpool lists as free can become priced under the same
   id. Keep no paid credit on the account you use here, or set a monthly spend
   limit on the key from the Requesty API Keys page, so a repriced route cannot
   bill you more than you allow.

### Vaaya (*200K free tokens/day plus Whisper, no card*)
1. <https://vaaya.ai/free-llm-api/key> → sign in → connect a GitHub account that
   is at least 90 days old (one free allowance per GitHub account) → copy the key.
2. `export VAAYA_API_KEY=vaaya_sk_...`

   The free allowance is 200,000 tokens a day and 30 requests a minute per
   account. It is shared by `openai/gpt-oss-120b:free`, `openai/gpt-oss-20b:free`,
   `deepseek/deepseek-v4-flash:free` and `google/gemma-4-26b-a4b-it:free`, and it
   resets at midnight IST. The same key also gets 30 minutes of Whisper
   transcription a day, which freellmpool uses as a transcriber. Free models are
   not available in mainland China.

   The key also reaches Vaaya's paid models. freellmpool catalogs only `:free`
   ids, but an explicit pin to any other id bills the account if it has credit,
   so keep no paid credit on the account you use here. Vaaya's terms forbid
   sharing or reselling the free allowance, so don't expose a proxy that holds
   your key to other people.

### Google Gemini (AI Studio) — *free tier on selected models*
1. <https://aistudio.google.com/apikey> → **Create API key**.
2. `export GEMINI_API_KEY=...`

   Google's [pricing page](https://aistudio.google.com/docs/pricing) currently lists
   a free tier for `gemini-4-hydrogen`, `gemini-3.8-flash`, `gemini-3.6-flash`,
   `gemini-3.5-flash-lite`, `gemini-3.1-flash-lite`, `gemini-3-flash-preview`, and
   `gemini-2.5-flash-lite`. `gemini-2.5-flash` was scheduled to shut down on
   2026-12-01 ([deprecations](https://aistudio.google.com/docs/deprecations)), so
   the catalog disables it. The refresh had no Gemini key, so every Gemini route
   is disabled and pin-only until a credentialed canary passes.

### Mistral — *API access is no longer free*
1. <https://console.mistral.ai/api-keys> → **Create new key**.
2. `export MISTRAL_API_KEY=...`

   Mistral's [plan tiers page](https://docs.mistral.ai/deployment/ai-studio/tier)
   says free mode has no API usage: model requests made with the key fail with
   HTTP 402 (code 2314) until you enable pay-as-you-go with prepaid credits or
   move to a plan with API access. Every Mistral route (chat, embeddings, and
   Voxtral transcription) returned that 402 in the 2026-12-15 refresh, so freellmpool
   disables them all. The rows stay in the catalog and remain pinnable if your key
   does have API access; enabling them again is a catalog change, not a config
   option. Do not add credit just to use the pool.

### Cohere — *free trial keys*
1. <https://dashboard.cohere.com/api-keys> → copy your **Trial key**.
2. `export COHERE_API_KEY=...`

   Trial keys are limited to 1,000 API calls a month in total and 20 requests/minute
   per chat model ([rate limits](https://docs.cohere.com/docs/rate-limits)). The cap is
   per key, not per model, so the catalog sets no per-route `rpd` hint; a key that
   has used its month answers 429 on every route.

### SambaNova — *free tier, two models*
1. <https://cloud.sambanova.ai/apis> → **Generate API key**.
2. `export SAMBANOVA_API_KEY=...`

   The [rate-limit page](https://docs.sambanova.ai/docs/en/models/rate-limits) lists
   a Free tier of `gpt-oss-120b` and `gemma-4-31B-it` at 20 requests/minute, 20
   requests/day, and 200,000 tokens/day, applied only while no payment method is
   linked to the account. The catalog keeps every SambaNova route disabled: the
   2026-12-15 refresh key was rejected (HTTP 401), so neither route could be probed.

### NVIDIA NIM — *free credits, smaller catalog*
1. <https://build.nvidia.com> → sign in → pick a model → **Get API Key**.
2. `export NVIDIA_API_KEY=nvapi-...`

   NVIDIA has retired most of its hosted catalog: 95 of the 102 cataloged ids answer
   HTTP 410 (with an end-of-life date) or 404 in the 2026-12-15 refresh. For the models it
   still lists, NVIDIA returned HTTP 403 "Authorization failed", the same body it returns
   for a deliberately invalid key, so a 403 there means the key lacks access (or has
   expired), not that the model is gone.

### Z.ai / Zhipu GLM — *free GLM flash models*
1. <https://z.ai> → sign in → API keys.
2. `export ZHIPU_API_KEY=...`

   Only `GLM-4.7-Flash` and `GLM-4.5-Flash` (plus the vision model `GLM-4.6V-Flash`)
   are priced at zero on the [pricing page](https://docs.z.ai/guides/overview/pricing);
   the other GLM ids in Z.ai's model list are paid, so freellmpool does not route to them.

### Ollama Cloud — *free tier*
1. <https://ollama.com/settings/keys> → **Create key**.
2. `export OLLAMA_API_KEY=...`

   As of 2026-12-15 the refresh key answered HTTP 402 ("add usage credits") on
   every current model, so treat Ollama's free usage as account-dependent.

### Hugging Face router — *no free monthly credit*
1. <https://huggingface.co/settings/tokens> → create a fine-grained token with
   permission to call Inference Providers.
2. `export HF_TOKEN=hf_...`

   Free accounts receive **no** monthly inference credit; PRO accounts receive
   $2/month and Team/Enterprise organizations $2 per seat, and everyone can buy
   credit ([pricing](https://huggingface.co/docs/inference-providers/pricing)). Without
   credit the router answers HTTP 402. freellmpool keeps its Hugging Face routes enabled
   for accounts that do have credit; a free account will see 402 on all of them.

### Aion Labs — *20K free tokens/day, no card*
1. <https://api.aionlabs.ai> → create an account and API key.
2. `export AION_API_KEY=...`

   The free account tier is 15 requests/minute and 20,000 tokens/day. The
   allowance is shared across Aion's priced models and renews daily.

### ModelScope API Inference — *2,000 free calls/day*
1. <https://modelscope.cn/my/myaccesstoken> → create a long-lived access token.
2. `export MODELSCOPE_API_KEY=...`

   API-Inference-enabled models receive dynamic free quotas: currently 2,000
   calls/day in total and up to 200 calls/day for one model. Availability and
   per-model caps can change with platform capacity.

### Morph — *priced routes; disabled pending cost-safe eligibility evidence*
1. <https://www.morphllm.com/dashboard/api-keys> → create an account and API key.
2. `export MORPH_API_KEY=...`

   Morph's cataloged routes currently have non-zero pricing and are disabled in
   freellmpool. Setting a key does not make them automatic capacity. Use Morph
   only after checking current pricing and explicitly revisiting the catalog's
   cost-safety policy.

### Vercel AI Gateway — *$5 recurring monthly Hobby credit*
1. <https://vercel.com/ai-gateway> → create or select a free Hobby team.
2. Complete Vercel's customer verification. As of the 2026-08-23 live check,
   the gateway requires a valid card on file before it will serve requests,
   even for a Hobby account and an explicitly zero-priced model.
3. Create an AI Gateway API key with a monthly spend quota no larger than the
   included $5 credit.
4. `export AI_GATEWAY_API_KEY=...`
5. Confirm automatic top-up is disabled. Vercel documents key budgets as soft
   caps: the request that crosses a limit may finish before later requests are
   rejected, so leave headroom below the included credit.

   A configured key currently adds no automatic routes: Vercel withdrew the
   zero-priced `poolside/laguna-s-2.1-free` route on 2026-12-16, and the
   verifier below reports `no_automatic_models` until another zero-price route
   is verified. The priced
   `deepseek/deepseek-v4-flash-0731` and unsuffixed
   `nvidia/nemotron-3.5-lightning` routes require explicit pins. The zero-price
   Ling and MiniMax candidates remain disabled pending provenance, completion,
   and cost canaries. Prices can change; the local RPD value is a request-count
   hint, not a monetary ceiling.

   A card on file is not itself proof that credits were purchased. The Hobby
   team receives $5 of gateway credit each month. Do not purchase
   credits or enable automatic top-ups if you want to remain on the free tier;
   purchasing credits transitions the team to paid usage. Check current public
   model and endpoint pricing without using the key:

   ```bash
   python3 scripts/verify_vercel_gateway.py --public-only
   ```

   After Vercel has cleared any required customer verification, and once the
   catalog has an automatic Vercel route again, run the bounded acceptance
   canary. Until then both commands report `no_automatic_models`: the verifier
   only accepts automatic routes, so there is nothing to verify.

   ```bash
   python3 scripts/verify_vercel_gateway.py
   ```

   A priced canary is blocked unless `--attest-credit-spend` is supplied. See
   [the dated Vercel acceptance audit](VERCEL_ACCEPTANCE_2026-08-23.md) for
   pricing, provenance, privacy, and the current public-verification status.

### SiliconFlow — *free models, identity verification required*
1. <https://cloud.siliconflow.cn/account/ak> → sign in and create an API key.
2. Complete identity verification to unlock the platform's free models.
3. `export SILICONFLOW_API_KEY=...`

   Free models have fixed rate limits and zero usage cost. They do not require
   a payment card, but the identity-verification requirement may make this
   provider unsuitable for some users or regions.

### Pollinations, OVHcloud, Kilo Gateway & LLM7 — *no signup needed*
Nothing to do — OVHcloud and Kilo Gateway are anonymous (Pollinations is too, but
its routes are disabled while its endpoint is broken), and LLM7
works without a key. For higher LLM7 limits you can optionally grab a token at
<https://token.llm7.io> and `export LLM7_API_KEY=...`.

**Kilo Gateway** is a keyless OpenAI-compatible aggregator of free models
(~200 req/hour per IP). Heads up: its free routes may log prompts — don't send
confidential data through Kilo models (`kilo/…`).

**OpenCode Zen** is cataloged as a keyless OpenAI-compatible gateway, but its
routes are disabled by default pending explicit opt-in and provider policy
review. Treat it like other anonymous routes: not for confidential prompts. Its
[docs](https://opencode.ai/docs/zen) now say free chat models require OpenCode, and
anonymous requests from other clients answered HTTP 429 "Free usage limit reached"
in the 2026-12-15 refresh.

**Pollinations'** legacy anonymous endpoint (`text.pollinations.ai`) answered HTTP
400 for every selector on 2026-12-15, so its routes are disabled until it recovers;
the newer `gen.pollinations.ai` API needs a key that freellmpool does not catalog.

### Cloudflare Workers AI — *needs two values*
1. Account ID: Cloudflare dashboard → **Workers & Pages** (right sidebar shows
   your Account ID), or **Workers AI** → **Use REST API**.
2. API token: <https://dash.cloudflare.com/profile/api-tokens> → **Create
   Token** → use the **Workers AI** template (read is enough to run models).
3. `export CLOUDFLARE_ACCOUNT_ID=...` and `export CLOUDFLARE_API_TOKEN=...`

---

## Keeping keys around

Rather than re-exporting every shell, drop them in a `.env` file at your project
root (it's gitignored by default in this repo):

```bash
cp .env.example .env
# edit .env, fill in the keys you have
```

`freellmpool` reads from the **environment**, so load the file however you like —
e.g. `set -a; source .env; set +a`, or a tool like
[`direnv`](https://direnv.net/).

## A note on free-tier limits

Free tiers change. The per-day hints in
[`providers.toml`](../src/freellmpool/providers.toml) are conservative guesses
used only to spread load; `freellmpool` reacts to real `429` rate limits at call
time regardless. If a provider changes its limits, a one-line PR to
`providers.toml` keeps everyone current — see [CONTRIBUTING.md](../CONTRIBUTING.md).
