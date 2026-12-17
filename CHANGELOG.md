# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/), and the project aims to follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Fixed
- Dependabot bumps of bandit, pip-audit, or zizmor no longer fail CI until
  someone copies the new version into the workflows by hand, as the zizmor
  1.33.1 bump (#178) did. The Security and Release evidence workflows now
  install each scanner's exact pin from the `security` extra in
  `pyproject.toml` (new `scripts/security_tool_pin.py`, which fails closed on a
  missing, duplicate, or inexact pin), and a test rejects any scanner version
  written into a workflow.

## [0.14.5] — 2026-12-16

Two routes their providers withdrew leave automatic routing (Hugging Face
`c4ai-command-r-08-2024` and Vercel's zero-price Laguna route), the Vercel
public check works again, and a linter release can no longer break every
pull request at once.

### Changed
- Hugging Face `CohereLabs/c4ai-command-r-08-2024` leaves automatic routing (it
  can still be pinned). On 2026-12-16 the router answered 400 "not supported by
  any provider" in three passes, while Command-A on the same key returned the
  account's 402. The id is gone from the router listing, and the Hub shows no
  inference provider for it. Cohere's own `command-r-08-2024` route is
  unaffected.
- Workflow actions (setup-node 7.2.0, CodeQL 4.39.6, docker/login-action 4.8.0,
  anchore/sbom-action 0.24.4) and the zizmor workflow scanner (1.33.1) were
  updated (#178, #179).

### Fixed
- Vercel AI Gateway's only automatic route, `poolside/laguna-s-2.1-free`, is
  disabled: Vercel withdrew it (absent from the public listing since
  2026-12-15, and its model endpoint answered 404 `model_not_found` in two
  passes on 2026-12-16). A Vercel key now adds no automatic routes. The
  documented `scripts/verify_vercel_gateway.py --public-only` check failed for
  everyone (`invalid_model_listing`); it now reports `no_automatic_models`, and
  the credentialed canary defaults to the first automatic catalog route instead
  of a hard-coded id. The catalog now has 118 enabled chat routes.
- A new mypy or ruff release can no longer fail every open pull request (and a
  release-evidence run) at once, as mypy 2.5.0 did on 2026-12-16. The `dev`
  extra pins both linters exactly, and Dependabot's weekly pip update proposes
  linter bumps in their own pull request, apart from other dependency updates.

## [0.14.4] — 2026-12-16

Three free routes join automatic routing (GLM-5.3 on Kilo and OpenRouter,
Solar Mini 4.5 on keyless Kilo), and GLM-5 models get reasoning-token headroom.

### Added
- `z-ai/glm-5.3:free` on Kilo and OpenRouter joins automatic routing. On
  2026-12-15 both answered 429 "Provider returned error"; on 2026-12-16 each
  returned three sequential non-empty completions (slowest 2.1 s on Kilo, 2.6 s
  on OpenRouter).
- `upstage/solar-mini-4-5-free` (Solar Mini 4.5, 34B MoE with 3B active, 524K
  context) on keyless Kilo joins automatic routing. The weekly catalog sentinel
  flagged it in #172; Kilo lists it at $0, and it returned three sequential
  non-empty completions on 2026-12-16 (slowest 0.9 s). The paid
  `upstage/solar-mini-4-5` twin is not cataloged. The catalog now has 120
  enabled chat routes (135 capability routes).

### Changed
- The release checklist now applies the documented GitHub About description,
  and a test keeps that description, its `gh repo edit --description` command,
  and the PyPI summary on one string. The live About text had stayed on 0.12-era
  counts (22 providers, 178 routes) while the docs said the refresh was applied;
  it now matches the docs again.

### Fixed
- The strict type check passes again under mypy 2.5.0, released on 2026-12-16,
  which asked for an explicit type on the Responses stream's `created` event
  body. CI installs the newest mypy, so every pull request failed it.
- GLM-5 family models (`glm-5`, `glm-5.2`, `glm-5.3` and their gateway
  spellings) now get the client's reasoning-token floor, like GLM-4.7. They
  reason before answering, so a small `max_tokens` (24 in the probe) came back
  with no content and the request failed over.

## [0.14.3] — 2026-12-16

A request no longer waits out one provider's Retry-After while another can
answer, and the retired free Muse Ember routes are disabled.

### Changed
- `meta/muse-ember-1.1:free` is disabled on Kilo and OpenRouter. Both answered
  404 in two passes on 2026-12-16 (Kilo: "does not exist"; OpenRouter:
  "unavailable for free", only the paid slug is left), and both free listings
  dropped it. The catalog now has 117 enabled chat routes (132 capability
  routes).
- The results card (`assets/tokenmax-results.svg`) shows 24 cataloged providers;
  since Vaaya it still showed 23. The count gate and the card test only checked
  the SVG description, so they now also check the visible metrics.

### Fixed
- A request no longer sleeps on one provider's Retry-After while another
  provider's model is ready. When every first-choice route failed, the router
  waited out the earliest 429 (LLM7's free tier asks for 25 to 60 seconds)
  before trying a second model on a provider that had not rate-limited the
  request. A cold keyless `freellmpool ask` took 26 to 61 seconds and could
  hit the 25-second quickstart limit in CI; it now answers in about 3 seconds.
  A second model on the provider that sent the 429, or on one already cooling
  down or backed off, still waits for the retry.
- The release check `check_release_ready.py --check-pypi` no longer fails
  right after an upload when pip is served an older index page. Waiting for
  the simple index was not enough: on 0.14.1 and 0.14.2 the index already
  listed the new version, and pip still got a page without it ("No matching
  distribution found"). That answer is now retried for up to three minutes;
  any other install failure stops at once and prints pip's output.

## [0.14.2] — 2026-12-16

Adds the Vaaya provider and fixes protocol canaries for reasoning models.

### Added
- **Vaaya provider.** A `VAAYA_API_KEY` adds four free chat routes
  (`openai/gpt-oss-120b:free`, `openai/gpt-oss-20b:free`,
  `deepseek/deepseek-v4-flash:free`, `google/gemma-4-26b-a4b-it:free`) and a free
  Whisper transcriber (`openai/whisper-large-v3-turbo:free`). The free allowance
  is 200,000 tokens a day and 30 requests a minute per account, and the key
  needs a GitHub account at least 90 days old. The same key reaches paid models,
  so only `:free` ids are cataloged, and catalog discovery keeps only `:free`
  Vaaya ids. The catalog now has 24 providers, 119 enabled chat routes and 467
  cataloged chat models.

### Fixed
- `conformance run` no longer records false failures for reasoning models.
  Every canary allowed 16 output tokens, and a reasoning model such as gpt-oss
  or Nemotron spent them all on hidden reasoning. The reply came back empty,
  and Groq answered the forced tool call with 400 `tool_use_failed`, which was
  recorded as `unsupported`. That removed Groq's gpt-oss-120b from every tool
  request on a machine that had run the canaries. Reasoning models now get a
  512-token canary budget; other models keep 16. Results a reasoning model
  got from the old 16-token canary are no longer read, so the route is eligible
  again without a rerun; run `freellmpool conformance run` to record fresh ones.

## [0.14.1] — 2026-12-16

A bug-fix release. Thank you to [@ujjwalD16](https://github.com/ujjwalD16) for
spotting the `NO_PROXY` failure.

### Fixed
- A `NO_PROXY` entry that httpx can't parse, such as a bracketed IPv6 address
  (`[::1]`, `[::1]:8080`), an IPv6 range, or a non-ASCII host name, no longer
  stops every provider call. httpx refused to build the HTTP client, so each
  call failed before it was sent. Bracketed addresses and non-ASCII host names
  now work as written. An entry httpx still can't match is skipped and named
  in a warning. Working proxy settings are handled exactly as before. Spotted
  by @ujjwalD16 while re-testing #155 (#158).
- The release check `check_release_ready.py --check-pypi` waits up to two
  minutes for PyPI's install index to list a fresh upload, instead of failing
  in the short window after the upload appears in PyPI's JSON API. It then
  installs once, with a timeout, so a real install failure shows at once.
- A `config.toml`, `keys.toml` or `providers.toml` saved with a UTF-8 BOM
  (some Windows editors add one) is read normally. Before, settings, aliases
  and the user catalog were silently ignored, and `keys add` and local-runtime
  import refused the file. Files rewritten by freellmpool are saved without
  the BOM. A real TOML syntax error is still reported at its own line (#161).
- Every proxy response gets its own ID. Chat Completions, Responses and
  Messages replies reused one ID per provider (`chatcmpl-freellmpool-groq`),
  so a client that keys turns by ID could merge two separate replies. A
  stream keeps one ID from its first event to its last. Tool calls the
  provider sent without an ID get unique ones too: Messages replies gave all
  of them `toolu_0`, so a reply with parallel calls could not match each
  result to its call (#160).

## [0.14.0] — 2026-12-15

Thank you to everyone who contributed to this release.
[Marcos Hebestreit](https://github.com/mafph) ported the OpenCode plugins to
OpenCode v2 (#149, #150). [Sara Salem](https://github.com/SaraSalemAI)
contributed the Claude Code plugin and marketplace (#151), whole-package strict
typing, and a container CA fix (#152).
[@ujjwalD16](https://github.com/ujjwalD16) reported the MCP recipe file-read
issue and asked the jail password question that led to clearer docs (#155).
Dependabot kept the workflow actions and dev tools current (#148, #154).

### Security
- The MCP `free_llm_recipe` tool's `path` glob now only reads inside the project
  root (`FREELLMPOOL_PROJECT_ROOT`, else the server's working directory), never
  reads credential files (`.env*`, SSH/GPG/cloud credential directories,
  `*.pem`/`*.key`, freellmpool's own config directory), and stops at 200 files
  or 1 MiB. CLI and job recipe paths keep the credential deny list and caps.
  Reported by @ujjwalD16 (#155).
- A proxy without a key now refuses requests that other websites make through
  the browser: cross-site `Origin`s (including `null`), cross-site fetch
  metadata, and browser requests addressed to a public DNS name (DNS
  rebinding). Native clients, local pages and link clicks to the dashboard are
  unaffected; `FREELLMPOOL_ALLOWED_HOSTS` adds host names, and a proxy key keeps
  the previous behavior.
- The Docker image pins certifi 2026.10.23, which drops the emSign roots named
  in GHSA-6q48-6c7w-9gw2. Contributed by Sara Salem (#152).
- The metaswarm adapter also scrubs literal provider key values from its raw
  logs, since some providers echo the key in an error body.

### Added
- A Claude Code plugin and marketplace: `claude plugin marketplace add
  0xzr/freellmpool`, then `claude plugin install freellmpool@freellmpool`. It
  connects the MCP server and adds `/free-ask`, `/second-opinion`,
  `/free-panel` and `/free-quota`, a usage skill, and a `free-reviewer` agent.
  Contributed by Sara Salem (#151).
- Requesty (`REQUESTY_API_KEY`) as a keyed provider limited to its zero-priced
  models. Five routes with repeat non-empty keyed completions are enabled; two
  zero-priced candidates stay disabled and pin-only until their canaries pass.
  `scripts/vet_catalog.py` discovers Requesty routes by zero input and output
  price.

### Changed
- The OpenCode server and TUI plugins target OpenCode v2 (`@opencode/cli`) and
  are versioned 0.2.0: provider defaults merge instead of overwriting user
  config, toasts are hardened, and the jailed config follows the v2 layout.
  Contributed by Marcos Hebestreit (#149, #150). OpenCode v1 users can keep the
  v0.13.0 plugin.
- The whole package is type-checked with strict mypy in CI, which also fixed
  several Optional and narrowing issues in `cli.py` and `proxy.py`. Contributed
  by Sara Salem (#152).
- The catalog-sentinel workflow runs keyless public discovery only. Keyed
  completion probes and catalog refreshes run on a maintainer machine with its
  local key configuration, so no provider key is stored in GitHub;
  `scripts/catalog_sentinel.py probe` now reads those local keys instead of a
  JSON secret.
- Public discovery accepts listings up to 4 MB; Requesty's listing is just
  over the previous 1 MB cap and was reported as invalid.
- Catalog refresh from local keyed probes
  ([audit](docs/MODEL_ACTIVITY_AUDIT_2026-10-07.md)): 17 routes that returned
  404/410, an invalid-model error, or a paywall or sign-in gate in two passes
  are disabled; 7 recovered routes are re-enabled and 5 new free routes added
  after three fresh non-empty completions. The catalog then had 23 providers,
  178 enabled chat routes, and 443 cataloged chat models.
- Catalog refresh from local keyed probes
  ([audit](docs/MODEL_ACTIVITY_AUDIT_2026-12-15.md)): 47 routes that returned
  404/410 or an invalid-model error in two or more passes are disabled
  (including Pollinations' four legacy routes, whose endpoint returns 400 for
  every model), as are the other 25 Mistral routes (free mode no longer includes
  API usage; 402 in two passes) and Gemini `gemini-2.5-flash` (doc-based
  shutdown). Mistral's embedding and transcription rows are disabled too. Ten new free
  routes were added after three fresh non-empty completions and ten more as
  disabled pins. OpenRouter `rpd` hints now use the 50/day free floor. The
  catalog now has 23 providers, 115 enabled chat routes, and 463 cataloged chat
  models. 402 and 403 account-state results (Hugging Face, Ollama, Vercel,
  NVIDIA, Cerebras) were documented, not disabled.
- The metaswarm adapter's default review panel now spans five providers that
  answered in the 2026-12-15 refresh (OpenRouter and Kilo nemotron-3-ultra,
  OVHcloud Qwen3.5-397B, Cohere command-a-plus, Groq gpt-oss-120b), replacing
  four routes that were retired or no longer free.
- Workflow actions and dev tooling were updated (#148, #154), including zizmor
  1.32.0; pin tests now check that every pin is immutable rather than matching
  exact versions.

### Fixed
- Requests that need tools, streaming, JSON mode, vision, the Responses API or
  Anthropic Messages no longer fail with "no candidate (provider, model)
  matched" on installs that have no recorded conformance results, which
  affected OpenCode, Claude Code gateway mode and Codex since 0.12.0. A route
  is skipped only when it was recorded as unsupported, and verified routes are
  tried first.
- The metaswarm adapter forwarded only Mistral, NVIDIA and OpenRouter keys to
  its child process; it now forwards every catalog credential variable, and
  `health` reports ready only when `review` would run.
- The OpenAI-style stream parser skips non-object keep-alive events instead of
  failing mid-stream, and an error event followed by `[DONE]` is reported as a
  retryable failure instead of a complete answer.
- The catalog cache notices a same-size config rewrite within one filesystem
  timestamp tick (it now keys on file content).
- The Claude Code plugin's reviewer agent uses the plugin-scoped MCP tool names
  so its tools resolve when the plugin is installed.
- Proxy `/status` recent-request entries carry timestamps, which the OpenCode
  dashboard uses (#150).
- The OpenCode jail docs state that the `--serve` password is readable inside
  the jail and grants nothing beyond it (#155).
- `freellmpool keys add` no longer overwrites a `config.toml` or key inventory
  it cannot parse, which dropped every other key and setting; it stops with an
  error before writing. A `config.toml` that is not UTF-8 is reported as a
  config diagnostic instead of crashing every command. It also keeps dotted
  and colon alias keys intact, refuses a layout it cannot rewrite unchanged,
  replaces both files atomically at mode 0600, and never drops existing
  inventory records; provider add refuses a catalog it would make invalid.

The fixes below came from five rounds of independent audit of this release
by GPT-6.3 Astra.

- Answers cut off at the token limit or by a content filter are reported as
  such on every protocol (`finish_reason: length`, Anthropic `max_tokens` or
  `refusal`, Responses `incomplete`), streamed or not, and are not cached.
- Responses `text.format` `json_object` and `json_schema` reach the provider
  as `response_format` (unknown formats get a 400), and a JSON request only
  succeeds with an answer that parses; one surrounding code fence is removed.
- OpenRouter's free allowance is one 50/day cap per account. A new
  provider-level catalog `rpd` counts it once in headroom, wise mode, routing
  and `/status` (instead of 50 per model), and its `free-models-per-day` 429
  backs off the whole provider. More account-wide exhaustion messages are
  recognized too.
- Routing aliases apply only to bare names or `freellmpool/…`, so an explicit
  `provider/model` pin is never rerouted.
- Malformed tool calls are dropped, and a reply with no text and no tool call,
  or no tool call when `tool_choice` requires one, fails over instead of
  counting as a success. So does a call to a tool that was not offered (even
  with a malformed `tools` list), a forced function the model did not call,
  arguments that are not a JSON object, a tool call cut off at the token limit
  or by a content filter, or any call under Anthropic `tool_choice: none`.
  Plugin tool calls are normalized before they are converted. JSON answers
  parse strictly, and cache entries from older versions, removed routes, or
  an endpoint whose URL or adapter has changed are not replayed.
- Embedding vectors are matched to inputs by index, and a count mismatch fails
  over. Malformed usage counters no longer turn a good reply into an error,
  and async chat accepts multipart text like sync chat.
- The Responses bridge keeps the assistant's own earlier answers in later
  turns. Anthropic image blocks become image parts (inline data for Gemini; a
  remote image URL is rejected there instead of dropped), and tool results
  come before follow-up text in the same message.
- Verified routes come before provider diversity; live Responses and
  Anthropic streams check protocol conformance; a deferred retry waits only
  for the rest of its `Retry-After`.
- One interrupted stream records one failure, a stream counts as a success
  (in events, route health and `/status`) only once it is fully read and
  delivered (replayed tool streams included), and local connection-pool
  saturation is not blamed on the provider. An explicit upstream error fails
  the attempt, in a stream or in a buffered reply (`finish_reason: error` or
  an `error` object).
- An explicit model-and-provider pin can use a disabled embedding or
  transcription route.
- Two concurrent job runners no longer run the same job; quota and stats keep
  their counters through a transient read error; route-health cleanup keeps
  long cooldowns; a conformance canary makes one request at most; valid JSON
  with wrong field types no longer breaks the stores; and stores flush once at
  exit.
- A project-local config file no longer blocks ordinary project files from
  recipes, and `second-opinion` fails when no model answered.
- The metaswarm adapter works when the optional config path variables are
  unset.
- The OpenCode served-model toast only names the reply it belongs to, and
  stays quiet for other providers, for messages without a provider id, or
  when the match is ambiguous (builds on #150).
- A deferred retry is dropped once its account runs out of credit. A streamed
  request falls back to a buffered answer when its streamable routes fail
  before anything is sent (Gemini-only pools returned 503, and a context
  overflow returned 413 even when a larger buffered-only route existed).
  Parallel Responses function calls replay as one assistant turn, and
  multipart text outputs are kept. Plugin adapters, including one registered
  over a built-in name, are used by the async pool and never streamed
  natively.
- Images inside Anthropic `tool_result` blocks reach the model (after the tool
  results, labelled with their tool call, routed to a vision model) instead of
  becoming empty text; an image source the pool cannot carry is a 400.
  Chunked request bodies get a 411 instead of being read as empty.
- Shared daily caps count once in readiness, capacity, the dashboard and
  `/v1/providers` (which now has provider `used_today`, `daily_limit` and
  `remaining`); usage summaries count unmetered models too; a model with no
  cap of its own can use what a shared allowance has left; and wise-mode
  TOKENMAX and second opinions stop picking a provider whose shared allowance
  is spent.
- An invalid `max_models`, including an explicit `null`, is rejected instead
  of fanning out to every model.
  The MCP panel, second-opinion, battle and TOKENMAX tools report an error
  when every model fails, and CLI `tokenmax` exits 4.
- `ask --model provider/model` accepts every provider in the running pool,
  including plugins, and a model paired with a named provider (CLI
  `--providers` or MCP) is used exactly as given, even when its name contains
  a slash; `local import` prints a pin that works.
- `providers health` probes only enabled catalog models, with an exact
  8-token budget for reasoning models too, and lists a provider with nothing
  to probe as skipped. A quota lock that cannot be set up no longer fails a
  completed request, and quota snapshots are copies.
- Release tooling: the wheel smoke test checks the installed wheel rather
  than the checkout, catalog vetting calls a model retired only on removal
  evidence (not rate limits, plan or parameter errors), and the catalog
  sentinel's first successful listing sets its baseline.
- The job runner refuses to run when it cannot take its lock (with a Windows
  lock as well), a job cancelled during its final step counts as cancelled,
  and a recipe job interrupted after saving its result finishes from that
  record instead of calling the provider again, waiting if that record cannot
  be read yet. `local import` never writes a
  catalog it cannot parse back, and route health and conformance never save
  over state they failed to read.
- Two `keys add` runs at once no longer lose a key, and a `keys` entry that is
  not a table gets the "add it by hand" message instead of a traceback.
  `doctor` reports a user provider catalog that is not valid TOML or UTF-8.
- `providers health` without `-m` never spends a pin-only model (such as a
  trial credit), and a run record appended after a cut-off line is kept.
- Queued recipe jobs read relative `--input` and `--path` files from the
  directory they were queued in, and queued ask jobs use their whole role
  (tokens, routing, temperature, task); an unknown role, or the
  `second-opinion` panel role, is refused when queued.
- Wise mode treats `--model auto` (and aliases for it) as unpinned, so its
  shared-allowance checks apply. A provider-only alias (`quick = "llm7"`)
  means any model on that provider in the CLI and MCP, as in the proxy.
- `init` and `profile install --base-url` carry a custom port or address into
  every setup snippet, and name `FREELLMPOOL_PROXY_KEY` when the proxy needs
  a key; the Codex profile check accepts its probe's expected 400 with a key.
- Cached answers are keyed by the endpoint actually called (two Cloudflare
  accounts no longer share answers), and plugin adapters are not cached.
- Tool calls get unique ids, non-function tools are refused (400) and never
  authorize a call, and `parallel_tool_calls: false` (or Anthropic
  `disable_parallel_tool_use`) keeps one call. The Responses bridge returns a
  400 for inputs it cannot carry (`previous_response_id`, item references,
  files, audio) instead of dropping them.
- NVIDIA's own `nvidia/...` model names work as bare model ids. Embedding
  vectors must be finite numbers of one length or the provider fails over;
  `encoding_format: base64` is supported, and `dimensions` gets a 400. A
  truncated-JSON or HTML "success" from a transcription provider fails over
  instead of becoming the transcript.
- A model name that is in the catalog (`gpt-oss-120b`) is kept instead of
  being rerouted to `auto` like other `gpt-` names, in the CLI, MCP and every
  proxy protocol.
- The Responses bridge returns a 400 for a `conversation` reference, a
  function call or output without its `call_id`, and hosted-tool items,
  instead of answering without them; `developer` messages become system
  messages. Live Responses streams report `parallel_tool_calls` as sent.
- Anthropic server tools (`web_search_20250305` and similar) are no longer
  offered to pooled models as empty functions; a request with only server
  tools gets a 400. A `tool_choice` that no offered tool can meet, or a
  function choice that names no function, is a 400 on every protocol,
  streamed or not.
- Reasoning models get the same token headroom whether a request is
  buffered, streamed or async, and the context-window check counts it.
- Transcription reads the response media type properly (no error objects,
  problem reports or binary bodies as transcripts), and `verbose_json` keeps
  language, duration, segments and words.
- Recipe files named with `--input` or `--validation-output-file` (CLI and
  queued jobs) get the same credential deny list and 1 MiB cap as `--path`.
- `conformance run` without `--model` never spends a pin-only model, counts
  every canary answer against the daily quota, and stops a target once its
  allowance is spent. Conformance evidence (and the response cache) follow
  the Cloudflare account in use.
- Key writers lock both `config.toml` and `keys.toml`, a journal whose last
  line cannot be read still gets a separator before the next record, and
  `doctor` reports a catalog it cannot even inspect. Catalog vetting no
  longer treats data-policy, plan, account, access or parameter errors, or
  temporary outages (maintenance, retry later), as retirement.
- The OpenCode plugin's tools and toast use the configured `freellmpool`
  provider's address and key (its own `Authorization` header, then its
  `apiKey`, then `FREELLMPOOL_PROXY_KEY`), so they reach the same proxy as
  the chats (builds on #150). `profile install opencode` writes the OpenCode v2
  `providers`/`package`/`settings` config the plugin documents and exports
  `FREELLMPOOL_PROXY_URL`; the metaswarm Tailnet snippet follows
  `--base-url`, HTTPS included.
- `ask` says when an answer stopped early, and `ask --json` exits 4 when the
  answer is not standard JSON (NaN and Infinity included); MCP `free_llm_ask`
  flags a cut-off answer as an error. The MCP server rejects malformed
  JSON-RPC requests (non-object params or arguments too) and wrongly typed
  model, provider or routing arguments instead of running them, and
  negotiates a protocol version it supports.
- Docker Compose passes provider keys only when they are set on the host, so
  keys saved in the mounted config are no longer hidden by empty values.
  `/v1/models?ready=true` lists routing aliases only while automatic routing
  can serve, and the dashboard counts ready models from the provider list.

## [0.13.0] — 2026-08-29

### Added
- Explicit, bounded discovery and reversible import for Ollama, LM Studio, and
  llama.cpp on canonical literal-loopback endpoints. Imported routes are
  credential-free, pin-only, collision-safe, and excluded from automatic
  routing.
- A unified local browser shell for the dashboard and playground, with
  header-only authentication for protected inventory, capacity, and battle
  calls and strict no-storage token handling.
- Genuine incremental text streaming for the OpenAI Responses and Anthropic
  Messages proxy surfaces, while structured tool and rich-content responses
  retain completed-reply framing.
- Strict, secret-safe config diagnostics, authenticated profile health checks,
  guarded disabled-route conformance probes, and actionable key-add health
  guidance.
- Groq's Preview `qwen/qwen3.8-27b` route as an explicit text/streaming pin
  after three sequential completion canaries and a separate streaming pass.
  It remains outside automatic routing because its forced tool canary was
  unsupported.

### Changed
- Multi-provider retries now prefer provider diversity before retrying a failed
  provider, while exact pins and direct single-provider transports preserve
  their existing retry behavior.
- Quota, route-health, and success telemetry now use bounded count/age batches
  with explicit flush/close lifecycle hooks and immediate in-memory snapshots.
  Under sustained success traffic, the default 32-operation batches reduce
  persistence commits by up to 32× versus immediate persistence; the one-second
  maximum age and failure/circuit transitions still force earlier writes.
  Forked children rebase inherited buffers and locks without retaining
  short-lived immediate-write stores in the parent.
  The [committed write-count contract](benchmarks/persistence-batching-v1.json)
  is deterministic, while wall-clock improvement varies by filesystem and host.
- Catalog parsing is cached against full file identity and local-provider opt-in
  state; returned collections remain isolated from caller mutation.
- `capacity status` is cache-first and offline by default; catalog refresh is
  now an explicit `--refresh` action.
- `init`, profile quickstarts, browser onboarding, README guidance, and GitHub
  Pages now separate long-running server commands from client setup and reflect
  the current 22-provider, 178-enabled-route, 431-model catalog.

### Fixed
- Timeout saturation no longer poisons provider health, deferred retry leases
  cannot overwrite newer circuit generations, and failure state is persisted
  before retry deferral.
- Browser and doctor probes no longer forward proxy bearer credentials through
  redirects or environment-configured HTTP proxies.
- Local provider validation now accepts only managed canonical loopback URLs,
  and `doctor` accepts those imported routes without weakening remote URL
  validation.
- Local model identifiers are allowlisted and shell-quoted before display;
  catalog mutations use bounded per-user serialization, validate existing TOML,
  refuse symlink and non-regular targets, detect parent/file substitutions,
  preserve concurrent updates, and fsync descriptor-anchored replacements.
- Corrupt or hostile external-catalog cache fields are size-bounded and
  terminal-safe, including invalid UTF-8, control characters, and malformed
  provider containers.
- Browser battles and dashboard refreshes are single-flight, duplicate quota
  spend is blocked, stale authentication results cannot displace a newer token,
  and users can visibly forget the in-memory proxy token.
- Profile doctor now uses a non-inference authenticated Claude health probe and
  rejects malformed base URLs and non-finite or non-positive timeouts without
  tracebacks or secret disclosure.

## [0.12.3] — 2026-08-29

This release includes the maintenance changes below. Versions 0.12.1 and 0.12.2
were tagged but not published to PyPI or GitHub Releases. The 0.12.1 container
no-clobber guard correctly stopped an implicit mutable `latest` tag; 0.12.2 then
published only its scanned immutable versioned container before a final evidence
audit caught contradictory Vercel completion wording. Every exposed tag and
container remains unchanged and is superseded rather than moved or reused.

### Added
- A dated, source-backed model-activity audit covering every packaged chat,
  embedding, and transcription route, with explicit distinctions between
  listing evidence, keyless canaries, credentialed canaries, and pending
  verification.
- Deterministic bounded catalog-sentinel batches across all automatic routes,
  safe lifecycle-state persistence, and fail-closed handling when the protected
  credential bundle is absent or malformed.
- Release gates for GitHub Pages links/sitemap targets, generated SVG/PNG asset
  integrity, exact MCP Registry manifest reproduction, and the bundled
  `llm-freellmpool` plugin's registration, build, and blocked-network smoke.
- Protected manual workflows that publish from an exact immutable release
  source commit (which must remain an ancestor of `main`), then compare the MCP
  record and `llm-freellmpool` artifact digests with their local inputs.
- A draft-first immutable GitHub release flow with all five release assets
  attached before publication, digest-scanned versioned container tags, and a
  release-authoritative workflow that promotes only the current immutable
  release image to `latest`.

### Changed
- Reconciled provider/model IDs and routing eligibility against current
  first-party listings and bounded completion evidence. Retired, paid-only,
  missing, or unverified routes are now disabled or pin-only instead of being
  used by automatic free-tier fan-out.
- Removed the retired GitHub Models chat/embedder integrations and the obsolete
  LongCat provider; refreshed Groq, Kilo, NVIDIA, Gemini, Cloudflare, Vercel,
  Cerebras, Mistral, OpenRouter, and the remaining packaged catalogs.
- Restricted Vercel automatic routing to the sole Poolside route with verified
  public aggregate and endpoint zero pricing. Its credentialed completion,
  serving-provider provenance, and response-cost acceptance remain blocked by
  Vercel customer verification; other zero-price candidates remain disabled
  pending equivalent evidence.
- Upgraded the digest-pinned Python container base and installed Alpine security
  updates while removing build-only packaging tools from the runtime image.
- Bumped CodeQL actions to the current pinned v4 release and made Python and
  container tag workflows re-run catalog, metadata, coverage, and open
  high/critical code-scanning gates before publication.
- Refreshed README, FAQ, account/privacy guidance, release metadata, generated
  cards, and GitHub Pages to describe the packaged catalog rather than retired
  or unverified capacity.

### Fixed
- Bounded individual streamed SSE lines to 1 MiB in sync and async consumers,
  closing the upstream response and returning a retryable failure on overflow.
- Gemini 3.6/3.7 requests now omit the unsupported sampling temperature and use
  the required thinking-token floor in both sync and async adapters.
- Aion sentinel discovery now accepts the provider's top-level `models` listing
  shape through the shared normalized parser.
- Tailnet setup output no longer passes live bearer tokens through reusable
  banner/log formatters; generated credentials are disclosed only once on an
  interactive terminal, while non-interactive use requires an explicit key.
- The bundled `llm-freellmpool` examples now pin an enabled Groq route and its
  package metadata points to the maintained monorepo source.

## [0.12.2] — 2026-08-29

This version was tagged and its scanned immutable versioned container was
published to GHCR, but it was not published to PyPI or GitHub Releases. A final
evidence audit found contradictory Vercel completion wording, so the exposed tag
and container were preserved and superseded by 0.12.3.

## [0.12.1] — 2026-08-29

This version was tagged but was not published to PyPI or GitHub Releases. It was
superseded without moving or reusing the exposed tag.

## [0.12.0] — 2026-08-23

### Added
- A bounded Vercel AI Gateway acceptance verifier that checks every automatic
  route's aggregate and endpoint pricing before credential use, performs
  single-attempt secret-safe canaries, and fails closed on missing provenance
  or cost evidence.
- Provider-neutral task-aware quality routing for grounded Markdown reading,
  including a local classifier, explicit CLI/MCP/proxy task hints, a faithful
  reader role, sanitized versioned regression fixture, and exact-identity
  multi-trial evidence that preserves existing ordering when no candidate is
  measured.
- Deterministic, quota-bounded per-model protocol conformance canaries for
  chat, streaming, tools, JSON object/schema, vision, Responses, and Anthropic Messages,
  with sanitized persisted evidence, model/status visibility, protected
  scheduled probes, and feature-aware routing.
- A weekly, manually dispatchable catalog sentinel with bounded public
  discovery, environment-protected completion probes, sanitized lifecycle
  artifacts, and advisory drift issues that never mutate routing.
- Advisory proxy operations APIs: public `/livez` and `/readyz`, an
  authenticated secret-free `/v1/providers` inventory, and
  `/v1/models?ready=true` filtering.
- A print-only Hermes Agent custom-endpoint profile and setup documentation.
- Registry-ready OpenCode server/TUI packages with clean tarball install/load
  validation and a protected manual publication workflow.
- Experimental metaswarm review adapter integration, with setup docs and no-key
  smoke coverage for fail-closed `auth_missing` behavior.
- A dated [live model-activity audit](docs/MODEL_ACTIVITY_AUDIT_2026-07-14.md)
  covering discovery and completion probes across 18 configured providers.
- A dated [provider refresh](docs/MODEL_ACTIVITY_AUDIT_2026-07-16.md) with
  primary sources and explicit live-test caveats.
- An [exhaustive live catalog audit](docs/MODEL_ACTIVITY_AUDIT_2026-07-17.md)
  covering 381 chat routes and every embedding/transcription route that ships.
- Aion Labs, ModelScope API Inference, and SiliconFlow free-tier routes, plus
  OVHcloud's Qwen3 embedding route and LLM7's `gpt-oss:20b` chat route.
- Weekly Dependabot coverage for Python, GitHub Actions, and container images.

### Changed
- Vercel AI Gateway now activates when `AI_GATEWAY_API_KEY` is configured. Its
  automatic set favors two currently zero-priced routes plus low-cost DeepSeek
  V4 Flash; five costlier frontier routes remain explicitly pinnable but are
  excluded from automatic fan-out. Public catalog metadata now reports 226
  enabled chat routes and 410 cataloged chat models.
- Refreshed Pollinations against its authoritative public listing and repeat
  anonymous completion probes: added the working `gpt-oss` selector, removed
  the retired `mistral` row, and synchronized the 223-route metadata and assets.
- Kept Pollinations aliases available for exact pins while deduplicating them
  from automatic failover and multi-model fan-out.
- Pinned the build backend and upgraded distribution metadata validation to
  Twine 7 across local readiness, pull-request CI, and tag evidence.
- Updated the pinned Zizmor workflow scanner and security extra to 1.29.0.
- Corrected the OpenCode integrations to use the proxy's actual port 8080
  default and refreshed the dated competitor comparison from pinned sources.
- Refreshed the provider catalog to 239 enabled chat routes and 397 cataloged
  chat models, adding live-verified current models and disabling stale, retired,
  empty, degraded, or repeatedly timing-out routes.
- Added six completion-verified CohereLabs routes exposed by the Hugging Face
  router after an exhaustive second-pass catalog-gap probe.
- Updated CI action majors and made the Docker image non-root and health-checked.
  Docker Compose now binds to localhost, enables Open WebUI authentication by
  default, and pins Open WebUI to a released version.
- Reconciled live catalog state after repeat probes: added Kilo Kat Coder and two
  NVIDIA routes, re-enabled six recovered routes, and disabled retired,
  degraded, or repeat-timeout Ollama, GitHub, and NVIDIA routes.

### Fixed
- Non-streaming OpenAI-compatible chat responses now include the required Unix
  `created` timestamp used by strict clients such as the Vercel AI SDK.
- The bounded proxy server now allows a brief worker-slot rollover at its
  128-connection cap, preventing spurious 503s and broken pipes under the
  built-in 2,400-request soak profile without relaxing the hard cap.
- The OpenCode plugin now registers its provider and named routing aliases
  through the runtime config hook without rewriting user configuration, while
  preserving existing provider options and authentication.
- Public README, integration, agent, and Pages documentation now distinguishes
  released 0.11.4 from post-tag changes on `main`; the jailed OpenCode launcher
  also uses the proxy's actual port 8080 default.
- The catalog vetter now filters paid Kilo/OpenRouter/OpenCode discovery rows,
  requires non-empty completion text, gives reasoning models enough output
  budget to answer, and classifies 410/retirement responses correctly.
- External catalog sync no longer follows redirects, closing a server-side
  redirect-to-private-network path.
- The published container command now passes the proxy's explicit LAN and
  no-auth acknowledgements, so its documented keyless local startup works.
- NVIDIA embeddings now send the required `input_type`, and embedding and
  transcription routing now skips catalog models marked disabled.
- Catalog-vetter classification recognizes GitHub's `Unknown model` response as
  a definitive dead-model result.

## [0.11.4] — 2026-06-17

MCP Registry verification metadata release.

### Added
- Hidden `mcp-name: io.github.0xzr/freellmpool` README metadata so the official
  MCP Registry can verify PyPI package ownership.
- Test coverage that `freellmpool tokenmax --timeout` is also honored by the
  synthesis request.

## [0.11.3] — 2026-06-11

Launch polish and packaging metadata release.

### Added
- A CI-backed 30-second quickstart check that installs from a clean venv and
  requires a keyless first reply.
- `FAQ.md` with prompt-destination, privacy, ToS, failover, ban-risk, and
  comparison answers.
- Above-the-fold README demo assets for `tokenmax`, plus an upload-ready GitHub
  social preview asset and local GitHub discovery checklist.
- Contributor templates, PR template, and ready-to-file good-first-issue drafts
  for newcomer-sized tasks.
- Release checklist for the operator-run tag/build/publish flow.
- `freellmpool ask --timeout` and `freellmpool tokenmax --timeout` so slow
  upstreams can be bounded explicitly from the CLI.

### Changed
- Public provider/model counts are now checked from the provider catalog by
  `scripts/check-counts`, reducing drift across README/docs/release metadata.
- README comparison copy is more explicit and gracious about OpenRouter,
  LiteLLM, and FreeLLMAPI.
- PyPI metadata now has a shorter launch description, broader keywords,
  project URLs, and more complete classifiers.

## [0.11.2] — 2026-06-10

### Fixed
- The local proxy now aligns its listen backlog with its 128-request worker cap,
  so short mixed-traffic bursts queue cleanly instead of occasionally resetting
  connections before the proxy can accept and handle them. The existing hard cap
  still bounds worker threads and process resources under sustained floods.

## [0.11.1] — 2026-06-10

Hardening and operations release after the 0.11 capacity tooling.

### Added
- **`freellmpool doctor`** — a no-network local diagnostics command that reports
  package version, config paths, configured provider count, routing mode,
  quota/cache paths, external catalog cache age, and bundled catalog validity.
- **Local catalog validation and hot-path benchmarks.** `scripts/validate_catalog.py`
  validates bundled provider metadata in CI, while `scripts/bench_hotpaths.py`
  and `scripts/compare_benchmarks.py` track routing/cache/quota hot paths.
- CI now runs catalog validation, focused mypy checks, coverage with a minimum
  threshold, and a built-wheel smoke test including `freellmpool doctor`.

### Changed
- Routing now normalizes mode names consistently and indexes provider/model
  targets so large catalogs avoid repeated scans and metric lock churn.
- Response cache keys include the active routing mode, preventing cross-mode
  cache hits between `fast`, `quality`, and `fair` routing.
- Cache storage uses SQLite WAL mode, prunes expired rows, and supports a
  `FREELLMPOOL_CACHE_MAX_ENTRIES` cap.
- Quota counters can batch writes with `FREELLMPOOL_QUOTA_FLUSH_EVERY=N` while
  still flushing on snapshots and shutdown paths.

### Fixed
- Sync and async HTTP transports now honor bounded retries with `Retry-After`
  support without losing the last provider response when the retry delay consumes
  the request deadline.
- POST retries no longer replay read-phase transport errors after a request may
  have reached the provider; only connect/pool-acquisition failures are retried.
- The async transport now streams and caps response bodies like the sync path,
  enforcing response-size and wall-clock deadline guards.
- Async retry attempts keep the original request headers instead of accidentally
  reusing a provider response's headers.
- Cache, quota, and stats persistence paths handle disk/SQLite failures as
  best-effort operations instead of crashing hot paths.

## [0.11.0] — 2026-06-06

Capacity management — see what's usable right now and keep your free tiers
healthy. From [#7](https://github.com/0xzr/freellmpool/pull/7) by
[@arthurlacoste](https://github.com/arthurlacoste), with maintainer hardening.

### Added
- **`freellmpool capacity status`** — a local-first summary of every provider:
  configured vs missing a key, enabled-model count, today's usage against the
  daily quota hint, and a `healthy` / `low_quota` / `exhausted` / `invalid_key` /
  `missing` status. `--target N` flags when you're below N healthy providers;
  `--all` includes missing ones and external-only candidates. See
  [docs/CAPACITY.md](docs/CAPACITY.md).
- **`freellmpool providers health`** — sends one tiny request to each configured
  provider and reports latency / failure (so you can tell a missing key from a
  rate-limited or down provider). `-p` to filter, `--timeout`, `-m` to pin a model.
- **`freellmpool keys status` / `keys checklist` / `keys add`** — an optional,
  metadata-only key inventory (`~/.config/freellmpool/keys.toml`; never stores raw
  secrets) plus an interactive `keys add` that writes the key to `config.toml`,
  records metadata, and can create a provider — matching a typo or model name
  against the external catalog, or building an OpenAI-compatible stub and
  autodiscovering its models from `GET /models`.
- **`freellmpool catalog sync` / `catalog status`** — sync an advisory external
  provider catalog ([mnfst/awesome-free-llm-apis](https://github.com/mnfst/awesome-free-llm-apis))
  into a local cache to surface free providers you could add next. Advisory only:
  the executable routing config remains `providers.toml`; the network sync falls
  back to the cache when offline.
- **Dashboard capacity panel** — the proxy `/dashboard` now shows a healthy-provider
  count and a per-provider capacity/usage table.
- **Context-aware failover.** When a model rejects an input as too long, freellmpool
  learns that model's window (and honors an optional `context = N` hint per model in
  `providers.toml`), stops routing oversized requests to models it knows can't fit,
  and raises a clear `ContextWindowExceeded` (estimated input size included; a `413`
  over the proxy) instead of a generic exhaustion. It never truncates your input.

### Changed
- `benchmark` failures now include the exception message, not just its type.

### Hardening (maintainer follow-up)
- `toml_escape` escapes control characters, so an external-catalog value
  containing a newline can't corrupt the generated user `providers.toml`.
- Base URLs that become routing targets are validated before use: the external
  import is https-only; the user-provided stub requires an http(s) scheme (http
  kept for localhost) and rejects whitespace/control characters; model discovery
  fetches http(s) only (no `file://`).
- External-catalog and model-discovery downloads are size-capped.

### Robustness (full-codebase audit)
- **Never crash on a provider's response shape.** OpenAI-style list `content`
  (content-parts), `null` content, and malformed `choices`/`message`/Gemini parts
  are coerced or rejected cleanly instead of throwing — so a valid completion is
  no longer discarded and the provider penalized.
- **A typo in the user `providers.toml` no longer bricks the tool.** Catalog
  parsing is tolerant: a bad row (missing id/name/base_url, non-int `rpd`/`context`)
  is skipped and a broken-TOML user catalog is ignored, instead of an uncaught
  traceback across every CLI command, the proxy, and MCP. `context = 0` reads as
  unknown, not "too long".
- **CLI no longer dumps a traceback on EOF/Ctrl-D** (piped/CI stdin) in the
  interactive `keys add` flow.
- Learned context limits ignore implausibly-small figures (can't be poisoned by
  one bad error); the input estimate now counts `tool_calls`.
- **Security:** the proxy auth compare is constant-time (`hmac.compare_digest`);
  the key inventory writes secrets at `0o600` atomically (no world-readable
  window); model discovery no longer follows redirects (can't forward the Bearer
  key); `sync_external_catalog` validates the source scheme.
- The proxy caps concurrent connections (slowloris-resistant), rejects truncated
  bodies, won't write an HTTP status line into an open SSE stream, and emits a
  string (never `null`) for Responses `output_text`. The response cache prunes
  expired rows and refuses to cache non-JSON requests. The async path off-loads
  blocking quota/cache I/O.

### Catalog
- Re-vetted the live model set against every provider: 22 models that moved to a
  paid tier (402), were removed (404), or became tier-gated (403) are now
  `enabled = false` (still callable when pinned); 8 that recovered are
  re-enabled; added NVIDIA's `nemotron-3-ultra-550b-a55b` (on NVIDIA NIM and
  OpenRouter). 223 of 331 catalog entries are auto-routable. SambaNova's free
  chat tier is gone (all models 402) — kept in the catalog, off.
- New maintainer tool `scripts/vet_catalog.py`: lists each provider's live
  `/models`, diffs it against the catalog, and pings every entry through the
  real client to flag dead vs rate-limited models.

## [0.10.1] — 2026-06-03

A full-project review (Codex + a manual pass), reconciled to consensus, plus the
last of the rename.

### Changed
- Renamed the base exception `BuffetError` → `FreeLLMPoolError` (the last vestige
  of the old `llmbuffet` name). `BuffetError` stays as a deprecated alias for now.

### Fixed
- **Proxy resource safety.** Request sockets now have a read timeout (75s) and
  worker threads are daemons, so a slow/stalled client can't pin a thread+fd or
  block shutdown.
- **Streaming + tools no longer drops `tool_calls`.** A `stream:true` request
  that asked for tools now emits the tool calls (each with the per-call `index`
  OpenAI streaming requires) and a `tool_calls` finish reason instead of
  silently returning an empty `stop`.
- **Mid-stream upstream errors** no longer try to write a JSON 500 into an open
  SSE response; the event stream is closed cleanly.
- **`content: null`** on assistant tool-call turns is no longer stringified to
  the literal `"None"`, which had corrupted multi-turn tool history.
- **Embeddings** honor a pinned `provider/model` (or `provider`) id instead of
  ignoring any model containing `/`.
- **Anthropic `/v1/messages`** validates the request and returns an
  Anthropic-shaped error envelope (not an OpenAI one) on bad input.
- **Quota counters are cross-process safe.** `record()` reloads under a POSIX
  file lock before writing, and `snapshot()` re-reads, so a proxy + CLI + MCP
  server sharing one quota file no longer clobber each other's increments.
- **MCP JSON-RPC conformance.** Parse errors (-32700), invalid requests
  (-32600), and batch requests are handled per spec (a batch returns one JSON
  array of responses) instead of being dropped.
- **SQLite cache connections are explicitly closed** (`contextlib.closing`) —
  `with sqlite3.connect()` only manages the transaction, so each get/put had
  been leaking a file handle until GC.

## [0.10.0] — 2026-06-03

### Added
- **Async API.** `from freellmpool import AsyncPool` — `await pool.aask(...)` /
  `await pool.achat(...)` over `httpx.AsyncClient`, with the same failover,
  cooldown, quota, and metrics as the sync `Pool`. Use it as an async context
  manager (`async with AsyncPool.from_default_config() as pool:`). Imported lazily
  so the sync path never pulls in the async stack.
- **Per-provider metrics + metrics-aware routing.** Every call records latency
  (EWMA) and success/failure per `provider/model`. Default `fair` routing now
  sinks a currently-failing target to the back; opt into `fast` routing
  (`FREELLMPOOL_ROUTING=fast` or `routing="fast"`) to prefer the lowest measured
  latency. The dashboard shows a "measured latency" table.
- **`freellmpool benchmark`** — times one call per configured provider
  concurrently and prints a latency/success table (and warms the routing
  metrics). `-m` to pin a model, `-p` to filter providers.
- **Observability hooks.** Pass `on_event=...` to `Pool`/`AsyncPool` to receive
  structured event dicts (`attempt`/`success`/`error`/`cooldown`/`exhausted`) for
  tracing/metrics. Set `FREELLMPOOL_LOG=info|debug` to log them from the CLI/proxy.
  The library never configures logging handlers itself.
- **Plugin system.** `register_provider(...)` adds a custom endpoint to the
  routing catalog; `register_adapter(name, fn)` teaches the client a new request
  shape. Providers can also be contributed via a `freellmpool.providers` entry
  point (discovered lazily; a broken plugin is skipped, never fatal).

### Hardening (post-review)
From a Codex adversarial review of the above:
- Client/capability errors (4xx other than 408/429 — bad request, auth, 402
  payment, unknown model, gemini "tools unsupported") no longer count against a
  target's health metrics; only availability failures (429/5xx/network) do, so a
  tool request can't poison routing for later non-tool traffic.
- `AsyncPool` now routes plugin-registered adapters through the adapter registry
  (via a worker thread), matching the sync `Pool`, and applies the response cache
  on the async path.
- The async `httpx.AsyncClient` is created under an async lock and rebound per
  event loop (no leaked clients on concurrent first calls or reuse across
  `asyncio.run`).
- Stats counters update under a lock (the proxy is multi-threaded); each target's
  cooldown state is read once per request so a concurrent 429 can't
  double-schedule it; plugin providers merge by id; entry-point loading is locked
  so no reader sees a partial list.
- `fast` routing no longer prefers an unmeasured provider over a measured-fast one
  (unknown targets get a neutral baseline: behind healthy, ahead of failing).

## [0.9.3] — 2026-06-03

### Fixed
- Thread-safe lazy init of the pooled httpx client (double-checked lock). Under
  the threaded proxy, two concurrent first requests could each create a client
  and orphan one. Also registers `atexit` close for graceful FD cleanup. (Found
  in a Codex review of the 0.9.2 pooling change.)

## [0.9.2] — 2026-06-03

### Changed (performance)
- **Connection pooling.** Requests now reuse a process-wide keep-alive httpx
  client instead of opening a fresh TCP+TLS connection per call. Big latency win
  for repeated calls to the same provider (agent loops, the proxy): ~0.15s/call
  warm vs a full handshake each time.
- **Fast-fail connect timeout (10s)** so a dead/unreachable provider fails over
  quickly instead of waiting the full read timeout.
- `_order` snapshots quota once per request instead of a locked read per
  candidate — matters now that the catalog has 300+ models.

## [0.9.1] — 2026-06-03

### Changed
- **Every model live-validated; broken ones off by default.** All 324 catalog
  models were reachability-tested; 94 that failed (404/403/402, persistent
  errors, timeouts) are now `enabled = false` — skipped by auto-routing so users
  don't hit dead models, but still callable when pinned explicitly (`-m`).
  `Model.enabled` added; `freellmpool providers` shows `N models (+M off)` and
  `freellmpool models --all` lists the disabled ones.

### Fixed
- Reasoning-model token floor lowered from 8192 to 4096 — 8192 exceeded some
  providers' caps (e.g. Groq's gpt-oss), which made those models error/return
  empty. Groq's `gpt-oss-120b`/`-20b` work again.

## [0.9.0] — 2026-06-03

### Added
- **Catalog expanded from 56 to 300+ chat models.** Model lists are now
  discovered from each provider's `/models` endpoint and filtered to chat models
  (embeddings/rerank/audio/safety models excluded). The embedder catalog grew to
  23. Not every advertised model is callable on every free tier — freellmpool
  fails over.
- **`free_llm_quota` MCP tool** — shows today's per-provider usage, daily-limit
  headroom, session totals, and estimated cost avoided.

## [0.8.1] — 2026-06-03

### Fixed
- Streaming connection lifecycle: the httpx stream/client is now always closed —
  on non-200 failover, on early client disconnect, and on exhaustion (was leaking
  sockets/fds on exactly the failover paths streaming exercises).
- Proxy rejects negative `Content-Length` and caps request bodies at 16 MB.
- Model names that contain `/` but aren't provider-prefixed now route correctly
  (e.g. a client sending `openai/gpt-oss-120b` as the model).
- Response cache key now includes `tool_choice`.
- 429 cooldown is stamped with a fresh timestamp instead of the request-start time.
- The Anthropic `/v1/messages` shim no longer 500s on malformed input (bad
  `max_tokens`/`temperature`, null text blocks).
- `/dashboard` and `/v1/models` are gated behind the proxy key when one is set.
- Responses tolerate broken pipes; reasoning models (incl. `gpt-oss`) get token
  headroom so they don't return empty content.

### Changed
- Rewrote the README and docs in a plainer style (less emoji, less marketing).

## [0.8.0] — 2026-06-03

### Added
- **Anthropic Messages shim (`/v1/messages`)** — run **Claude Code** (and any
  Anthropic-API tool) on free models via `ANTHROPIC_BASE_URL`. Translates text +
  tools (tool_use/tool_result) and emits Claude's exact streaming event sequence;
  `claude-*` model names auto-route to free models. `freellmpool code claude`
  prints the setup. Experimental (no vision yet). Live-verified end to end.
- **Response caching (sqlite, opt-in).** Set `FREELLMPOOL_CACHE_TTL` (or
  `[settings] cache_ttl`) to cache identical requests — saves quota on dev/test
  loops and answers instantly. Off by default.
- **Web dashboard** at **`/dashboard`** — a self-contained page showing
  configured providers, today's per-provider usage, requests served, cache hits,
  and "$ not paid to OpenAI". Auto-refreshes.

## [0.7.0] — 2026-06-03

### Added
- **True token streaming.** The proxy now streams tokens from the provider in
  real time (`stream: true`) instead of buffering — with failover *before* the
  first byte. `Pool.stream_chat()` exposed for library use. Live-verified (15
  incremental chunks on Groq). Tool-calling requests still use the buffered path.
- **`freellmpool code <agent>`** — prints one-command setup to wire a coding
  agent (codex, aider, cline, continue, cursor, opencode) to the free proxy.

## [0.6.0] — 2026-06-03

### Added
- **MCP server** — `freellmpool mcp` runs a Model Context Protocol server over
  stdio (zero extra deps), so **Claude Desktop / Claude Code / Cursor** can
  offload subtasks to free models. Tools: `free_llm_ask`, `free_llm_models`.
  Works with no API keys. See [docs/MCP.md](docs/MCP.md). Live-verified end to end.

## [0.5.0] — 2026-06-03

### Added
- **Pooled free embeddings** — `pool.embed(...)` and a proxy `/v1/embeddings`
  route over Cohere / GitHub Models / Cloudflare / Mistral / NVIDIA free tiers,
  with failover. (Free RAG, not just chat.) Live-verified.
- **`llm-freellmpool` plugin** for Simon Willison's [`llm`](https://llm.datasette.io)
  CLI — `llm install llm-freellmpool` → `llm -m freellmpool "..."` (zero keys).
- **`config.toml`** support: `[keys]` (filled under env), `[aliases]`, `[settings]`
  (`cooldown_seconds`, `proxy_key`). See `config.toml.example`.
- **Docker**: image + GHCR build/push workflow + `docker-compose.yml` (freellmpool
  + Open WebUI). Built and run-tested locally.
- **"$ saved vs OpenAI" metric** — `freellmpool ask -v` and the proxy shutdown
  line show avoided GPT-4o cost.
- README repositioned around the developer wedge (CLI + library + proxy + `llm`
  plugin, keyless) with a "correct by design" section; terminal demo at the top.

## [0.4.0] — 2026-06-03

### Added
- **Model aliasing.** Common OpenAI/Anthropic names (`gpt-4o-mini`, `gpt-4o`,
  `claude-3-5-sonnet`, …) auto-resolve to free models, so existing code runs
  against freellmpool unchanged. Override with `FREELLMPOOL_ALIAS_<name>=...`.
- **Tool / function-calling passthrough.** `tools` / `tool_choice` are forwarded
  to providers that support them and `tool_calls` are returned — unlocking
  aider, Continue, and other agentic tools. Live-verified on Groq.
- **Observability headers** on proxy responses: `X-Freellmpool-Provider`,
  `X-Freellmpool-Model`, `X-Freellmpool-Attempts`.
- **[docs/INTEGRATIONS.md](docs/INTEGRATIONS.md)** — copy-paste setup for opencode,
  aider, Continue, Cline, Cursor, Open WebUI, LibreChat, LangChain, LlamaIndex,
  Vercel AI SDK, `llm` CLI, shell-gpt, n8n, and more.

## [0.3.0] — 2026-06-03

### Changed
- **Renamed `llmbuffet` → `freellmpool`** (clearer, keyword-rich, no name
  collision). Python API is now `from freellmpool import Pool`; CLI is
  `freellmpool` (with `ffp` as a short alias); config lives under
  `~/.config/freellmpool/`; env vars are `FREELLMPOOL_*`.

### Added
- **Codex / Responses API shim** — the proxy now serves `POST /v1/responses`
  (non-streaming + typed SSE events), so OpenAI Codex CLI and other
  Responses-based agents can run on pooled free inference.
- **Pollinations** — a second keyless provider (16 providers / 56 models total),
  strengthening the zero-config path.
- Agent docs for Codex CLI in `docs/AGENTS.md`; honest **Limitations** section
  in the README.

## [0.2.0] — 2026-06-03

### Added
- **Six more providers** (15 total / 53 models): NVIDIA NIM, OVHcloud AI
  Endpoints, LLM7, Ollama Cloud, Z.ai/Zhipu GLM, LongCat; expanded model lists
  for Groq, Cerebras, OpenRouter, GitHub Models, SambaNova, Mistral, Gemini.
- **Keyless / zero-setup providers.** OVHcloud works with no API key
  (anonymous); LLM7's key is optional. `pip install freellmpool && freellmpool ask`
  now works with no signup at all. Catalog gains `auth` and `key_optional`.
- **Model selection.** New `freellmpool models` lists every `provider/model` id;
  `ask -m provider/model` pins an exact model on an exact provider.
- **Streaming proxy.** The proxy honors `stream: true` with a buffered
  OpenAI-style SSE stream, so stream-only clients (chat UIs, agents) work.
- **429 cooldown.** A rate-limited provider is deprioritized for a cooldown
  window instead of being retried immediately.
- **Reasoning-model handling.** Thinking models get a `max_tokens` floor and
  `<think>…</think>` blocks are stripped from output.
- `freellmpool ask --json` requests JSON and strips code fences.

### Hardening (post-review)
- Proxy now validates all request fields and returns OpenAI-style `400`s for
  malformed input; a catch-all ensures no request can kill a server thread.
- Optional proxy auth: `--api-key` / `FREELLMPOOL_PROXY_KEY` requires a Bearer
  token; a warning fires when binding to a non-loopback host without one.
- Quota store is now thread-safe (lock + unique temp file) and best-effort, so
  a persistence hiccup can't abort a successful completion.
- A provider that returns `429` has its remaining models skipped for that
  request; cooldowns update under a lock with `max()`.
- Verified live against 11 providers + the OpenAI SDK (non-streaming & SSE).
  Fixed the LongCat model id (`LongCat-2.0-Preview`); LLM7 leads the keyless
  pool (most reliable zero-key provider).

## [0.1.0] — 2026-06-02

Initial release.

### Added
- Provider catalog (`providers.toml`) covering 9 free-tier providers and 24
  models: Groq, Cerebras, OpenRouter, Google Gemini, GitHub Models, Cloudflare
  Workers AI, Mistral, Cohere, SambaNova.
- Quota-aware, least-used-first router with automatic failover across providers.
- Persistent per-provider/day quota tracking (`~/.config/freellmpool/quota.json`,
  resets at UTC midnight).
- OpenAI-compatible proxy server (`freellmpool proxy`) exposing
  `/v1/chat/completions` and `/v1/models` — a drop-in `OPENAI_BASE_URL`.
- CLI: `ask`, `providers`, `quota`, `proxy`.
- Python API: `from freellmpool import Pool`.
- Three request/response adapters (openai, gemini, cloudflare) and per-user
  catalog overrides via `~/.config/freellmpool/providers.toml`.
- Full unit-test suite with a faked transport (no network) and CI on Python
  3.11–3.13.
