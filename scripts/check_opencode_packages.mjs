#!/usr/bin/env node

import {
  mkdtempSync,
  mkdirSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs"
import { tmpdir } from "node:os"
import { dirname, join, resolve } from "node:path"
import { fileURLToPath } from "node:url"
import { spawnSync } from "node:child_process"

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const work = mkdtempSync(join(tmpdir(), "freellmpool-opencode-packages-"))
const bun = process.env.BUN_BIN || "bun"

const packages = [
  {
    directory: "opencode",
    name: "opencode-freellmpool",
    files: [
      "LICENSE",
      "README.md",
      "freellmpool.js",
      "package.json",
    ],
  },
  {
    directory: "opencode-tui",
    name: "opencode-freellmpool-tui",
    files: ["LICENSE", "README.md", "index.tsx", "package.json"],
  },
]

function run(command, args, options = {}) {
  const result = spawnSync(command, args, {
    cwd: options.cwd || root,
    encoding: "utf8",
    env: { ...process.env, ...(options.env || {}) },
  })
  if (result.status !== 0) {
    throw new Error(
      [`command failed: ${command} ${args.join(" ")}`, result.stdout, result.stderr]
        .filter(Boolean)
        .join("\n"),
    )
  }
  return result.stdout
}

function writePackage(directory, name, source) {
  const packageDir = join(directory, "node_modules", ...name.split("/"))
  mkdirSync(packageDir, { recursive: true })
  writeFileSync(
    join(packageDir, "package.json"),
    JSON.stringify({ name, version: "0.0.0-smoke", type: "module", exports: "./index.js" }),
  )
  writeFileSync(join(packageDir, "index.js"), source)
}

// Minimal stand-ins for the OpenCode v2 plugin SDK. They only mirror the surface the
// plugins use (Plugin.define, Provider/Model ids + defaults, and the tui entrypoint).
function writeHostSdk(installDir) {
  writePackage(
    installDir,
    "@opencode/plugin",
    [
      "export const Plugin = { define: (definition) => definition }",
      "export const Provider = {",
      "  ID: { make: (id) => id },",
      "  Info: { empty: (id) => ({ id, models: new Map() }) },",
      "}",
      "export const Model = {",
      "  ID: { make: (id) => id },",
      "  Info: { default: (providerID, id) => ({ providerID, id }) },",
      "}",
    ].join("\n"),
  )
  const tuiDir = join(installDir, "node_modules", "@opencode", "plugin")
  writeFileSync(
    join(tuiDir, "package.json"),
    JSON.stringify({
      name: "@opencode/plugin",
      version: "2.0.0",
      type: "module",
      exports: { ".": "./index.js", "./tui": "./tui.js" },
    }),
  )
  writeFileSync(join(tuiDir, "tui.js"), "export const Plugin = { define: (definition) => definition }\n")
}

function smokeServer(installDir) {
  writeHostSdk(installDir)
  const script = `
process.env.FREELLMPOOL_TOAST = "0"
process.env.FREELLMPOOL_MODELS_DISCOVERY = "1"
process.env.FREELLMPOOL_PROXY_URL = "http://127.0.0.1:7777"
delete process.env.FREELLMPOOL_PROXY_KEY
const mod = await import("opencode-freellmpool")
if (mod.default?.id !== "freellmpool" || typeof mod.default?.setup !== "function") throw new Error("server plugin did not load")

const ALIASES = ["agent", "spread", "auto", "fast", "quality", "fair"]
const fail = (message) => { throw new Error(message) }

// Fake host: a provider registry whose editor.update really mutates the stored provider.
async function setup({ seed, integrationFails = false, plugin = mod.default, events }) {
  const providers = new Map()
  const modelLists = new Map()
  if (seed) {
    providers.set("freellmpool", { provider: structuredClone(seed.provider), models: seed.models || [] })
  }
  const tools = new Map()
  const editor = {
    get: (id) => {
      const entry = providers.get(id)
      if (!entry) return undefined
      const list = modelLists.get(id) ?? entry.models
      return { provider: entry.provider, models: new Map(list.map((model) => [model.id, model])) }
    },
    add: ({ info, models }) => { providers.set(info.id, { provider: info, models }) },
    update: (id, fn) => { fn(providers.get(id).provider) },
    models: { set: (id, list) => { modelLists.set(id, list) } },
  }
  const ctx = {
    integration: {
      transform: async (fn) => {
        if (integrationFails) throw new Error("integration registry unavailable")
        fn({ get: () => undefined, update: () => {}, method: { update: () => {} } })
      },
    },
    provider: { transform: async (fn) => fn(editor) },
    tool: { transform: async (fn) => fn({ add: (tool) => tools.set(tool.name, tool) }) },
    event: { subscribe: () => (async function* () {})() },
    ...events,
  }
  const cleanup = await plugin.setup(ctx)
  if (typeof cleanup !== "function") fail("server plugin setup did not return a cleanup function")
  if (events) return cleanup
  cleanup()
  const entry = providers.get("freellmpool")
  return {
    tools,
    provider: entry?.provider,
    modelIDs: (modelLists.get("freellmpool") ?? entry?.models ?? []).map((model) => model.id),
  }
}

// 1. fresh host: provider, aliases, tools and the discovery opt-in are registered
const fresh = await setup({})
for (const name of ["freellmpool_status", "freellmpool_models", "freellmpool_tokenmax"]) {
  if (typeof fresh.tools.get(name)?.execute !== "function") fail("server plugin did not register " + name)
}
for (const alias of ALIASES) {
  if (!fresh.modelIDs.includes(alias)) fail("server plugin did not register provider model " + alias)
}
if (fresh.provider?.integrationID !== "freellmpool") fail("fresh provider was not linked to its integration")
if (!fresh.provider?.settings?.baseURL?.endsWith("/v1")) fail("fresh provider has no baseURL")
if (fresh.provider?.settings?.modelsDiscovery?.enabled !== true) fail("fresh provider ignored FREELLMPOOL_MODELS_DISCOVERY")

// 2. host already has a customised provider (no package, no integration): defaults are merged,
//    configured values and models survive
const existing = await setup({
  seed: {
    provider: {
      id: "freellmpool",
      name: "Custom pool",
      settings: { apiKey: "custom-api-key", extra: 1, modelsDiscovery: { enabled: true, endpoint: "/models" } },
    },
    models: [{ id: "custom" }],
  },
})
const p = existing.provider
if (p.name !== "Custom pool" || p.settings.apiKey !== "custom-api-key" || p.settings.extra !== 1) {
  fail("server plugin replaced existing provider configuration")
}
if (p.settings.modelsDiscovery?.endpoint !== "/models" || p.settings.modelsDiscovery?.enabled !== true) {
  fail("server plugin did not merge modelsDiscovery into the existing provider")
}
if (!p.package) fail("server plugin did not fill the missing provider package")
if (!p.settings.baseURL) fail("server plugin did not fill the missing baseURL")
if (p.integrationID !== "freellmpool") fail("server plugin did not attach the integration to the existing provider")
if (!existing.modelIDs.includes("custom")) fail("server plugin dropped an existing model")
for (const alias of ALIASES) {
  if (!existing.modelIDs.includes(alias)) fail("server plugin did not add alias " + alias + " to the existing provider")
}

// 3. integration registration fails: the provider must not reference a missing integration
const broken = await setup({ integrationFails: true })
if (broken.provider?.integrationID !== undefined) fail("provider was linked to an integration that failed to register")
if (!broken.modelIDs.includes("agent")) fail("provider models were lost when the integration failed")

// A swarm can include early stops or fail completely. Do not offer
// unlabelled fragments (or no evidence at all) as complete answers.
async function swarm(answers) {
  const payload = { answers, failed: ["demo/failed"], total: answers.length + 1, n_providers: 1 }
  globalThis.fetch = async () => ({ ok: true, status: 200, text: async () => JSON.stringify(payload) })
  const result = await fresh.tools.get("freellmpool_tokenmax").execute({ prompt: "List birds" })
  return result.content
}
const partial = await swarm([
  { model: "demo/a", text: "One", finish_reason: "length" },
  { model: "demo/b", text: "Two", finish_reason: "content_filter" },
  { model: "demo/c", text: "Three" },
])
if (!partial.includes("### demo/a · incomplete (length)\\nOne") ||
    !partial.includes("### demo/b · incomplete (content_filter)\\nTwo") ||
    !partial.includes("### demo/c\\nThree")) fail("tokenmax lost the answer finish reasons")
const empty = await swarm([])
if (empty.includes("Synthesize") || !empty.includes("demo/failed")) fail("tokenmax requested synthesis without answers")

// A delayed proxy reply must not leave a lookup or toast alive after unload.
// Resolve retry sleeps without waiting for a real event stream or backoff.
process.env.FREELLMPOOL_TOAST = "1"
const live = (await import(import.meta.resolve("opencode-freellmpool") + "?toasts")).default
process.env.FREELLMPOOL_TOAST = "0"
const { getEventListeners } = await import("node:events")
let lookups = 0, notifications = 0, respond, lookupSignal, lifetime
const originalTimeout = globalThis.setTimeout
globalThis.setTimeout = (fn, ms) => ms < 5000 ? setImmediate(fn) : originalTimeout(fn, ms)
globalThis.fetch = async (_, { signal }) => {
  if (++lookups <= 4) return { ok: true, text: async () => "{}" }
  lookupSignal = signal
  return new Promise((resolve) => { respond = resolve })
}
const dispose = await setup({ plugin: live, events: {
  event: { subscribe: async function* ({ signal }) {
    lifetime = signal
    for (const id of ["unmatched", "late"]) {
      const info = { id, role: "assistant", finish: "stop", providerID: "freellmpool" }
      yield { type: "message.updated", properties: { info } }
    }
  } },
  ui: { toast: { show: () => { notifications++ } } },
} })
for (let i = 0; i < 12 && !respond; i++) await new Promise((r) => setImmediate(r))
globalThis.setTimeout = originalTimeout
if (!respond) fail("event lookup did not start")
const pending = getEventListeners(lifetime, "abort").length
dispose()
respond({ ok: true, text: async () => JSON.stringify({ recent: [{ provider: "demo", model: "a" }] }) })
await new Promise((r) => setImmediate(r))
if (pending > 1 || !lookupSignal.aborted || notifications) fail("event lookups outlived retry or plugin disposal")

// 4. the tools reach the proxy the provider uses: its configured baseURL and key, else the env
const requests = []
globalThis.fetch = async (url, init) => {
  requests.push(String(url) + " " + (init?.headers?.Authorization ?? "no-auth"))
  return { ok: true, status: 200, text: async () => "{}" }
}
async function toolRequests(seed, plugin = mod.default) {
  requests.length = 0
  const { tools } = await setup({ seed, plugin })
  await tools.get("freellmpool_status").execute({})
  await tools.get("freellmpool_models").execute({})
  await tools.get("freellmpool_tokenmax").execute({ prompt: "hi" })
  return requests.join(" | ")
}
const expected = (origin, auth) =>
  ["/status", "/v1/models", "/tokenmax"].map((path) => origin + path + " " + auth).join(" | ")
const remote = await toolRequests({
  provider: { id: "freellmpool", settings: { baseURL: "http://100.64.0.42:9090/v1/", apiKey: "remote-key" } },
})
if (remote !== expected("http://100.64.0.42:9090", "Bearer remote-key")) {
  fail("tools ignored the configured provider proxy: " + remote)
}
const local = await toolRequests(undefined)
if (local !== expected("http://127.0.0.1:7777", "no-auth")) fail("tools ignored FREELLMPOOL_PROXY_URL: " + local)

// 5. with FREELLMPOOL_PROXY_KEY set (a fresh module instance reads it), chats and tools use one
//    key: an explicit Authorization header in any case, then the provider's apiKey, then the env
process.env.FREELLMPOOL_PROXY_KEY = "env-key"
const keyed = (await import(import.meta.resolve("opencode-freellmpool") + "?env-key")).default
const keyedRemote = { id: "freellmpool", settings: { baseURL: "http://100.64.0.42:9090/v1", apiKey: "remote-key" } }
const remoteWithEnv = await toolRequests({ provider: structuredClone(keyedRemote) }, keyed)
if (remoteWithEnv !== expected("http://100.64.0.42:9090", "Bearer remote-key")) {
  fail("tools sent the environment key to the configured provider proxy: " + remoteWithEnv)
}
const keyedProvider = (await setup({ seed: { provider: structuredClone(keyedRemote) }, plugin: keyed })).provider
if (keyedProvider.settings.apiKey !== "remote-key" || Object.keys(keyedProvider.headers ?? {}).length) {
  fail("the environment key overrode the provider's apiKey: " + JSON.stringify(keyedProvider))
}
const headerSeed = { ...structuredClone(keyedRemote), headers: { Authorization: "Bearer header-key" } }
const withHeader = await toolRequests({ provider: headerSeed }, keyed)
if (withHeader !== expected("http://100.64.0.42:9090", "Bearer header-key")) {
  fail("tools ignored the provider's Authorization header: " + withHeader)
}
const keyless = await toolRequests({ provider: { id: "freellmpool", settings: { baseURL: "http://100.64.0.42:9090/v1" } } }, keyed)
if (keyless !== expected("http://100.64.0.42:9090", "Bearer env-key")) {
  fail("tools did not fall back to FREELLMPOOL_PROXY_KEY: " + keyless)
}
const emptyKey = { id: "freellmpool", settings: { baseURL: "http://100.64.0.42:9090/v1", apiKey: "" } }
const withEmptyKey = await toolRequests({ provider: structuredClone(emptyKey) }, keyed)
if (withEmptyKey !== expected("http://100.64.0.42:9090", "Bearer env-key")) {
  fail("an empty provider apiKey did not fall back to FREELLMPOOL_PROXY_KEY: " + withEmptyKey)
}
if ((await setup({ seed: { provider: structuredClone(emptyKey) }, plugin: keyed })).provider.settings.apiKey !== "env-key") {
  fail("an empty provider apiKey was not filled with FREELLMPOOL_PROXY_KEY")
}
const literalDummy = await toolRequests(
  { provider: { id: "freellmpool", settings: { baseURL: "http://100.64.0.42:9090/v1", apiKey: "dummy-key" } } },
  keyed,
)
if (literalDummy !== expected("http://100.64.0.42:9090", "Bearer dummy-key")) {
  fail("tools dropped a configured apiKey that equals the placeholder: " + literalDummy)
}
const localWithEnv = await toolRequests(undefined, keyed)
if (localWithEnv !== expected("http://127.0.0.1:7777", "Bearer env-key")) {
  fail("tools did not send FREELLMPOOL_PROXY_KEY to the env proxy: " + localWithEnv)
}
`
  run(process.execPath, ["--input-type=module", "-e", script], { cwd: installDir })
}

function smokeTui(installDir) {
  writeHostSdk(installDir)
  writePackage(
    installDir,
    "solid-js",
    [
      "export const createEffect = () => {}",
      "export const createRoot = (fn) => fn(() => {})",
      "export const createSignal = (value) => [() => value, () => {}]",
      "export const onCleanup = () => {}",
      "export const For = () => null",
      "export const Show = () => null",
    ].join("\n"),
  )
  const openTuiDir = join(installDir, "node_modules", "@opentui", "solid")
  mkdirSync(openTuiDir, { recursive: true })
  writeFileSync(
    join(openTuiDir, "package.json"),
    JSON.stringify({
      name: "@opentui/solid",
      version: "0.0.0-smoke",
      type: "module",
      exports: {
        ".": "./index.js",
        "./jsx-runtime": "./jsx-runtime.js",
        "./jsx-dev-runtime": "./jsx-runtime.js",
      },
    }),
  )
  writeFileSync(join(openTuiDir, "index.js"), "export {}\n")
  writeFileSync(
    join(openTuiDir, "jsx-runtime.js"),
    [
      "export const Fragment = Symbol.for('fragment')",
      "export const jsx = (type, props) => ({ type, props })",
      "export const jsxs = jsx",
      "export const jsxDEV = jsx",
    ].join("\n"),
  )
  run(
    bun,
    [
      "--eval",
      [
        'import plugin from "opencode-freellmpool-tui/tui"',
        'if (plugin?.id !== "freellmpool-tui" || typeof plugin?.setup !== "function") throw new Error("TUI plugin did not load")',
      ].join(";"),
    ],
    { cwd: installDir },
  )
}

// Stand-in for the registry's @opencode/plugin so the clean install stays offline and
// the tarball's ">=2.0.0" dependency is already satisfied (replaced by writeHostSdk()).
const hostStub = join(work, "host-stub")
mkdirSync(hostStub, { recursive: true })
writeFileSync(
  join(hostStub, "package.json"),
  JSON.stringify({ name: "@opencode/plugin", version: "2.0.0", type: "module", main: "index.js" }),
)
writeFileSync(join(hostStub, "index.js"), "export {}\n")

try {
  for (const spec of packages) {
    const packageDir = join(root, "integrations", spec.directory)
    // Contract: npm pack --json, followed by a clean npm install --ignore-scripts --omit=peer.
    const packed = JSON.parse(
      run("npm", ["pack", "--json", "--pack-destination", work], { cwd: packageDir }),
    )
    if (!Array.isArray(packed) || packed.length !== 1) {
      throw new Error(`${spec.name}: npm pack returned an unexpected result`)
    }
    const actualFiles = packed[0].files.map((entry) => entry.path).sort()
    const expectedFiles = [...spec.files].sort()
    if (JSON.stringify(actualFiles) !== JSON.stringify(expectedFiles)) {
      throw new Error(
        `${spec.name}: packed files ${JSON.stringify(actualFiles)} != ${JSON.stringify(expectedFiles)}`,
      )
    }
    const tarball = join(work, packed[0].filename)
    const installDir = join(work, `install-${spec.directory}`)
    mkdirSync(installDir)
    writeFileSync(
      join(installDir, "package.json"),
      JSON.stringify({
        name: "freellmpool-package-smoke",
        private: true,
        type: "module",
        dependencies: { "@opencode/plugin": `file:${hostStub}` },
      }),
    )
    run(
      "npm",
      ["install", "--ignore-scripts", "--omit=peer", "--no-audit", "--no-fund", tarball],
      { cwd: installDir },
    )
    const installed = JSON.parse(
      readFileSync(join(installDir, "node_modules", spec.name, "package.json"), "utf8"),
    )
    if (installed.name !== spec.name) throw new Error(`${spec.name}: clean install failed`)
    if (spec.directory === "opencode") smokeServer(installDir)
    else smokeTui(installDir)
    process.stdout.write(`validated ${spec.name}@${installed.version}\n`)
  }
} finally {
  rmSync(work, { recursive: true, force: true })
}
