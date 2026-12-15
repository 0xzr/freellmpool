# freellmpool plugin for OpenCode

See which free provider/model is actually serving you, check usage and rate-limits,
and control routing quality — all from inside [OpenCode](https://opencode.ai).

It talks to a running [freellmpool](https://github.com/0xzr/freellmpool) proxy
(`freellmpool proxy`, default `http://localhost:8080`).

> **Requires OpenCode v2** (`@opencode/cli`). For OpenCode v1 (`opencode-ai`), use the plugin from
> [freellmpool v0.13.0](https://github.com/0xzr/freellmpool/tree/v0.13.0/integrations/opencode).

## What it adds

- **`freellmpool_status` tool** — usage and estimated $ saved, per-provider quota /
  rate-limit / cooldown / latency, the current routing mode, and the most-recently
  served provider+model. Pass `verbose: true` for per-model detail. Ask the agent
  things like *"check freellmpool status"* or *"how much quota is left?"*.
- **`freellmpool_models` tool** — lists the model ids the proxy exposes (including the
  routing aliases `agent` / `auto` / `spread` / `fast` / `quality` / `fair`).
- **`freellmpool_tokenmax` tool** 🌈 — fan the same prompt out to automatically eligible
  ranked targets across configured providers (hard cap 256; a max or routing policy may
  narrow the swarm), then the agent synthesizes the returned responses. Ask
  *"tokenmax: &lt;hard question&gt;"*. While the swarm runs, the companion **embedded TUI
  dashboard** (`../opencode-tui`) throbs a live rainbow `TOKENMAXXING` animation with
  `N/total` progress — install it too for the show.
- **served-model toast** — after each reply, a small toast shows which provider+model
  actually answered. OpenCode itself only knows the alias you picked
  (`freellmpool/auto`), so the real target is read back from the proxy. Silence it with
  `FREELLMPOOL_TOAST=0`.

## Controlling routing (quality)

Routing is chosen by the **model name** in OpenCode's model picker — no extra config:

| Model | Routing |
| --- | --- |
| `freellmpool/agent` | **default for long agentic work** — stay in the strongest healthy benchmark tier, then spread quota and prefer fast targets inside that tier. |
| `freellmpool/spread` | spread across the *whole* pool (least-used tier first), with a latency/health tie-break. Use when breadth and maximum aggregate quota matter more than capability. |
| `freellmpool/auto` | proxy default (whatever `FREELLMPOOL_ROUTING` is set to) |
| `freellmpool/fast` | lowest-latency provider first (concentrates load → can rate-limit under sustained loops) |
| `freellmpool/quality` | match the model's capability to the prompt's difficulty |
| `freellmpool/fair` | spread load across providers (preserve quota), latency-blind |

**For agentic coding, pick `freellmpool/agent`.** It prevents weak-model stalls while
rotating among similarly capable targets. `spread` reaches deeper into the pool when
aggregate quota matters more than keeping every turn in the strongest tier.

(Advanced: send an `X-Freellmpool-Routing: agent|spread|fast|quality|fair` header instead.)

## Install

> **Registry publication status: pending.** `opencode-freellmpool` and its
> companion `opencode-freellmpool-tui` are pack/install/load-tested in CI, but
> neither package was published on npm as of 2026-12-15.
> The OpenCode v2 plugin sources (0.2.0) are included in freellmpool 0.14.0.
> Use the local-file path below until verified registry versions exist.

**Option A — local package (recommended until registry publication):**

```sh
cd /absolute/path/to/integrations/opencode
npm pack
npm install --prefix ~/.config/opencode ./opencode-freellmpool-0.2.0.tgz
```

Then reference the plugin in your `opencode.json` (v2 syntax):

```jsonc
{
  "plugins": ["opencode-freellmpool"]
}
```

Or copy the single plugin file for zero-install auto-discovery (needs
`@opencode/plugin` resolvable from `~/.config/opencode`):

```sh
mkdir -p ~/.config/opencode/plugins
cp freellmpool.js ~/.config/opencode/plugins/
```

> **Note:** In OpenCode v2 the auto-discovery directory is `plugins/` (plural).
> Tools are registered by the plugin itself during setup; no separate tool files exist.

Then make sure the proxy is running (`freellmpool proxy`) and restart OpenCode.
The plugin's config hook adds the `freellmpool` provider and six routing aliases
to the resolved configuration without replacing your existing defaults.

Verify what the picker can see with `opencode models freellmpool`. If an older
OpenCode version does not support the config hook, copy the provider block
below into its configuration. The plugin never rewrites that file.

```jsonc
{
  "providers": {
    "freellmpool": {
      "name": "freellmpool (free pool)",
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "http://localhost:8080/v1",
        "apiKey": "{env:FREELLMPOOL_PROXY_KEY}"
      },
      "models": {
        "agent":   { "name": "Agent — strongest healthy tier" },
        "spread":  { "name": "Spread — maximum pool breadth" },
        "auto":    { "name": "Auto — proxy default routing" },
        "fast":    { "name": "Fast — lowest latency" },
        "quality": { "name": "Quality — capability matched" },
        "fair":    { "name": "Fair — provider quota spread" }
      }
    }
  }
}
```

## Configuration (env)

| Variable | Default | Purpose |
| --- | --- | --- |
| `FREELLMPOOL_PROXY_URL` | `http://localhost:8080` | proxy base URL |
| `FREELLMPOOL_PROXY_KEY` | _(none)_ | sent as `Authorization: Bearer <key>` if your proxy requires one |
| `FREELLMPOOL_TOAST` | on | set to `0`/`false`/`off` to silence the served-model toast |
| `FREELLMPOOL_MODELS_DISCOVERY` | off | set to `1`/`true`/`on` to merge `modelsDiscovery: { enabled: true }` into the provider settings, new or already configured; your own `modelsDiscovery` values win (for `opencode-models-discovery`) |

If a `freellmpool` provider is already configured, the plugin only fills in what is missing
(package, `baseURL`, `apiKey`, integration) and never overwrites your values. The tools and the
toast then use that provider's `baseURL` (minus `/v1`) and key, so they reach the same proxy as
your chats; the variables above apply only where the provider does not set them. An
`Authorization` entry in the provider's `headers` (any case) wins over its `apiKey`, for chats
and tools alike. The served-model
toast matches the proxy's `recent[].ts` timestamps against the message's creation and
completion times, so it needs the proxy and OpenCode clocks to be roughly in sync. It only
appears for messages OpenCode attributes to the `freellmpool` provider, and stays quiet when
no single proxy entry fits the message.

The plugin never throws on a down proxy — the tools return a short message and the
toast hook stays quiet.
