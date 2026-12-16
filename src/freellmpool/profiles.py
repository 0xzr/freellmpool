"""Installable agent profiles for `freellmpool profile` and `freellmpool code`.

Each profile records how to wire a coding agent, an orchestration framework, or a
Metaswarm lane to freellmpool. Profiles are stdlib-only dataclasses and stay
independent of provider SDKs.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import urllib.error
import urllib.request
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal
from urllib.parse import urlsplit

_CLIENT_KINDS = ("openai", "anthropic", "mcp", "shell")
_COST_CLASSES = ("free", "metered", "paid")

ClientKind = Literal["openai", "anthropic", "mcp", "shell"]
CostClass = Literal["free", "metered", "paid"]
DoctorStatus = Literal["ok", "warn", "fail"]

_DEFAULT_PROXY = "http://localhost:8080"
# Shell value for a client key: the proxy key when FREELLMPOOL_PROXY_KEY holds it
# (proxy authentication on), otherwise any placeholder the proxy ignores.
_SHELL_PROXY_KEY = '"${FREELLMPOOL_PROXY_KEY:-anything}"'
_TAILNET_AGENT = "Tailnet remote agent"


def _tailnet_agent_snippet(origin: str) -> str:
    """Shell setup that points a remote agent at the Tailnet proxy at ``origin``."""
    parts = urlsplit(origin)
    exports = f"export OPENAI_BASE_URL={origin}/v1\nexport OPENAI_API_KEY={_SHELL_PROXY_KEY}"
    if parts.scheme == "https":  # `tailnet connect` prints http:// URLs only
        return "# On the agent machine, point at the Tailnet proxy:\n" + exports
    return (
        "# On the agent machine, point at the Tailnet proxy\n"
        f"# (`freellmpool tailnet connect {parts.hostname} --port {parts.port or 80}`"
        " prints the full setup):\n" + exports
    )


@dataclass(frozen=True)
class DoctorCheck:
    """One sanity check a profile doctor can report (dry-run) or perform.

    Attributes:
        kind: ``binary`` (executable on PATH), ``env`` (env var set),
            or ``url`` (HTTP GET reachable).
        name: Human label for the check.
        target: Executable name, env var name, or full URL.
        path: Optional path appended to ``target`` when ``kind == "url"`` and
            ``target`` is a base URL. Ignored for other kinds.
        optional: If True, a failure is reported but does not make the doctor exit non-zero.
        method: HTTP method for URL checks. POST checks use an empty JSON body by
            default; 400 means the route exists and rejected an intentionally
            minimal request.
    """

    kind: Literal["binary", "env", "url"]
    name: str
    target: str
    path: str | None = None
    optional: bool = False
    method: Literal["GET", "POST"] = "GET"
    body: Mapping[str, object] | None = None

    def url(self) -> str:
        """Return the full URL this check would request."""
        if self.kind != "url":
            raise ValueError(f"{self.kind} check has no URL")
        if self.path:
            return f"{self.target.rstrip('/')}/{self.path.lstrip('/')}"
        return self.target


@dataclass(frozen=True)
class Profile:
    """A reusable wiring recipe for a coding agent or orchestration client.

    Attributes:
        name: Short profile id used on the CLI (e.g. ``opencode``).
        label: Human-readable name.
        client_kind: Whether the tool speaks OpenAI, Anthropic, MCP, or shell.
        base_url: The base URL the tool should point at.
            OpenAI profiles include ``/v1``; Anthropic profiles do not.
        model_family: Logical model family or routing keyword (e.g. ``auto``).
        cost_class: Who pays: ``free`` (freellmpool pool), ``metered``, or ``paid``.
        role_map: Mapping from ask-role / orchestration role to a one-line note
            explaining why the profile fits the role.
        config_snippets: Copy-pastable config blocks keyed by a short label.
        doctor_checks: Checks the doctor reports or runs for this profile.
        notes: Optional caveat / extra context.
    """

    name: str
    label: str
    client_kind: ClientKind
    base_url: str
    model_family: str
    cost_class: CostClass
    role_map: Mapping[str, str]
    config_snippets: Mapping[str, str]
    doctor_checks: Sequence[DoctorCheck]
    notes: str | None = None


_COST_PRECEDENCE: dict[CostClass, int] = {"free": 0, "metered": 1, "paid": 2}

_PROFILES: tuple[Profile, ...] = (
    Profile(
        name="opencode",
        label="opencode",
        client_kind="openai",
        base_url=f"{_DEFAULT_PROXY}/v1",
        model_family="agent",
        cost_class="free",
        role_map={
            "coder": "default free worker lane; uses pool routing and avoids 429 storms",
            "fast": "lowest-latency free model for quick iterations",
        },
        config_snippets={
            "opencode.json": json.dumps(
                {
                    "$schema": "https://opencode.ai/config.json",
                    "model": "freellmpool/agent",
                    # OpenCode v2 provider shape, as integrations/opencode documents it.
                    "providers": {
                        "freellmpool": {
                            "name": "freellmpool (free pool)",
                            "package": "@opencode/ai/providers/openai-compatible",
                            "settings": {
                                "baseURL": f"{_DEFAULT_PROXY}/v1",
                                "apiKey": "{env:FREELLMPOOL_PROXY_KEY}",
                                "headerTimeout": 600_000,
                                "timeout": 600_000,
                                "chunkTimeout": 120_000,
                            },
                            "models": {
                                "agent": {"name": "Agent — strongest healthy tier"},
                                "spread": {"name": "Spread — maximum pool breadth"},
                                "auto": {"name": "Auto — proxy default routing"},
                                "fast": {"name": "Fast — lowest latency"},
                                "quality": {"name": "Quality — capability matched"},
                                "fair": {"name": "Fair — provider quota spread"},
                            },
                        }
                    },
                },
                indent=2,
            ),
            "env exports": (
                f"export OPENAI_BASE_URL={_DEFAULT_PROXY}/v1\n"
                f"export OPENAI_API_KEY={_SHELL_PROXY_KEY}\n"
                "# the freellmpool OpenCode plugins read the proxy address from here\n"
                f"export FREELLMPOOL_PROXY_URL={_DEFAULT_PROXY}"
            ),
        },
        doctor_checks=[
            DoctorCheck("binary", "opencode CLI", "opencode"),
            DoctorCheck("binary", "freellmpool CLI", "freellmpool"),
            DoctorCheck("url", "proxy /v1/models", _DEFAULT_PROXY, path="/v1/models"),
        ],
        notes=(
            "Use freellmpool/agent for long-running tool work: it stays on the "
            "strongest benchmark tier and spreads usage within that tier."
        ),
    ),
    Profile(
        name="hermes",
        label="Hermes Agent",
        client_kind="openai",
        base_url=f"{_DEFAULT_PROXY}/v1",
        model_family="quality",
        cost_class="free",
        role_map={
            "coder": "agentic custom-endpoint lane using capability-aware free routing",
        },
        config_snippets={
            "~/.hermes/config.yaml": (
                "model:\n"
                "  provider: custom\n"
                "  default: quality\n"
                f"  base_url: {_DEFAULT_PROXY}/v1\n"
                "  api_key: anything"
            ),
        },
        doctor_checks=[
            DoctorCheck("binary", "hermes CLI", "hermes"),
            DoctorCheck("binary", "freellmpool CLI", "freellmpool"),
            DoctorCheck("url", "proxy /v1/models", _DEFAULT_PROXY, path="/v1/models"),
        ],
        notes=(
            "Hermes supports this as a custom OpenAI-compatible endpoint. "
            "Run 'hermes model' for the interactive setup instead."
        ),
    ),
    Profile(
        name="codex",
        label="OpenAI Codex CLI",
        client_kind="openai",
        base_url=f"{_DEFAULT_PROXY}/v1",
        model_family="auto",
        cost_class="paid",
        role_map={
            "escalation": "user-owned paid tool; route through freellmpool only when explicitly pointed",
        },
        config_snippets={
            "shell": (
                f"export OPENAI_BASE_URL={_DEFAULT_PROXY}/v1\n"
                f"export OPENAI_API_KEY={_SHELL_PROXY_KEY}\n"
                "codex --model auto --config model_provider=openai"
            ),
            "~/.codex/config.toml": (
                "# Select for one invocation without changing the default provider:\n"
                "# codex --model auto --config model_provider=freellmpool\n"
                "[model_providers.freellmpool]\n"
                'name = "freellmpool"\n'
                f'base_url = "{_DEFAULT_PROXY}/v1"\n'
                'wire_api = "responses"\n'
                "# If the proxy requires authentication, uncomment the next line:\n"
                '# env_key = "FREELLMPOOL_PROXY_KEY"\n'
            ),
        },
        doctor_checks=[
            DoctorCheck("binary", "codex CLI", "codex"),
            DoctorCheck("binary", "freellmpool CLI", "freellmpool"),
            DoctorCheck("url", "proxy /v1/models", _DEFAULT_PROXY, path="/v1/models"),
            DoctorCheck(
                "url",
                "proxy /v1/responses",
                _DEFAULT_PROXY,
                path="/v1/responses",
                method="POST",
                body={},
            ),
        ],
        notes=(
            "Codex is a user-owned paid tool. The profile wires it through freellmpool "
            "only when explicitly selected; it is never chosen silently."
        ),
    ),
    Profile(
        name="cline",
        label="Cline / Roo Code (VS Code)",
        client_kind="openai",
        base_url=f"{_DEFAULT_PROXY}/v1",
        model_family="auto",
        cost_class="free",
        role_map={
            "coder": "OpenAI-compatible VS Code extension; point at the free pool",
        },
        config_snippets={
            "VS Code settings": (
                "Settings → API Provider: 'OpenAI Compatible'\n"
                f"  Base URL: {_DEFAULT_PROXY}/v1\n"
                "  API Key: anything\n"
                "  Model: auto"
            ),
        },
        doctor_checks=[
            DoctorCheck("binary", "VS Code", "code"),
            DoctorCheck("binary", "freellmpool CLI", "freellmpool"),
            DoctorCheck("url", "proxy /v1/models", _DEFAULT_PROXY, path="/v1/models"),
        ],
    ),
    Profile(
        name="cursor",
        label="Cursor / Windsurf",
        client_kind="openai",
        base_url=f"{_DEFAULT_PROXY}/v1",
        model_family="auto",
        cost_class="paid",
        role_map={
            "escalation": "paid editor frontier access; explicit model selection only",
        },
        config_snippets={
            "settings": (
                "Settings → Models → enable 'Override OpenAI Base URL':\n"
                f"  {_DEFAULT_PROXY}/v1   API key: anything   "
                "(free-tier models are slower than paid)"
            ),
        },
        doctor_checks=[
            DoctorCheck("binary", "Cursor", "cursor"),
            DoctorCheck("binary", "freellmpool CLI", "freellmpool"),
            DoctorCheck("url", "proxy /v1/models", _DEFAULT_PROXY, path="/v1/models"),
        ],
        notes="Cursor itself is a paid product; use the OpenAI-compatible override only when you explicitly choose it.",
    ),
    Profile(
        name="continue",
        label="Continue (VS Code / JetBrains)",
        client_kind="openai",
        base_url=f"{_DEFAULT_PROXY}/v1",
        model_family="auto",
        cost_class="free",
        role_map={
            "cheap": "lightweight continuation tasks on pooled free models",
        },
        config_snippets={
            "~/.continue/config.yaml": (
                "models:\n"
                "  - name: freellmpool\n"
                "    provider: openai\n"
                "    model: auto\n"
                f"    apiBase: {_DEFAULT_PROXY}/v1\n"
                "    apiKey: anything"
            ),
        },
        doctor_checks=[
            DoctorCheck("binary", "VS Code or JetBrains IDE", "code"),
            DoctorCheck("binary", "freellmpool CLI", "freellmpool"),
            DoctorCheck("url", "proxy /v1/models", _DEFAULT_PROXY, path="/v1/models"),
        ],
    ),
    Profile(
        name="claude",
        label="Claude Code",
        client_kind="anthropic",
        base_url=_DEFAULT_PROXY,
        model_family="auto",
        cost_class="paid",
        role_map={
            "final-review": "user-owned Opus/Claude final review; explicit model selection required",
        },
        config_snippets={
            "shell": (
                f"export ANTHROPIC_BASE_URL={_DEFAULT_PROXY}\n"
                f"export ANTHROPIC_AUTH_TOKEN={_SHELL_PROXY_KEY}\n"
                f"export ANTHROPIC_API_KEY={_SHELL_PROXY_KEY}\n"
                "export ANTHROPIC_MODEL=auto\n"
                "export ANTHROPIC_SMALL_FAST_MODEL=auto\n"
                "export CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY=1\n"
                "claude"
            ),
        },
        doctor_checks=[
            DoctorCheck("binary", "claude CLI", "claude"),
            DoctorCheck("binary", "freellmpool CLI", "freellmpool"),
            DoctorCheck(
                "url",
                "proxy /v1/models",
                _DEFAULT_PROXY,
                path="/v1/models",
            ),
        ],
        notes="Pin a model with ANTHROPIC_MODEL=provider/model, e.g. alibaba_cloud_model_studio/qwen3-plus.",
    ),
    Profile(
        name="aider",
        label="aider",
        client_kind="openai",
        base_url=f"{_DEFAULT_PROXY}/v1",
        model_family="auto",
        cost_class="free",
        role_map={
            "coder": "terminal pair-programmer using pooled free models",
        },
        config_snippets={
            "shell": (
                f"export OPENAI_API_BASE={_DEFAULT_PROXY}/v1\n"
                f"export OPENAI_API_KEY={_SHELL_PROXY_KEY}\n"
                "aider --model openai/auto"
            ),
        },
        doctor_checks=[
            DoctorCheck("binary", "aider CLI", "aider"),
            DoctorCheck("binary", "freellmpool CLI", "freellmpool"),
            DoctorCheck("url", "proxy /v1/models", _DEFAULT_PROXY, path="/v1/models"),
        ],
    ),
    Profile(
        name="metaswarm",
        label="Metaswarm",
        client_kind="mcp",
        base_url=f"{_DEFAULT_PROXY}/v1",
        model_family="auto",
        cost_class="free",
        role_map={
            "worker": "free/cheap worker lane through the pooled proxy",
            "reviewer": "larger reviewer lane via freellmpool quality routing",
            "second-opinion": "adversarial review using a strong free model",
        },
        config_snippets={
            ".metaswarm/external-tools.yaml": (
                "adapters:\n"
                "  freellmpool-worker:\n"
                "    type: shell\n"
                "    role: implement\n"
                "    command: opencode\n"
                "    env:\n"
                f"      OPENAI_BASE_URL: {_DEFAULT_PROXY}/v1\n"
                "      OPENAI_API_KEY: anything\n"
                "  freellmpool-reviewer:\n"
                "    type: shell\n"
                "    role: review\n"
                "    command: freellmpool\n"
                "    args: [ask, --role, critic, --routing, quality]\n"
                "  codex-escalation:\n"
                "    type: shell\n"
                "    role: escalation\n"
                "    command: codex\n"
                "    # user-owned paid tool; configure your own OpenAI key\n"
                "  opus-final-review:\n"
                "    type: shell\n"
                "    role: final-review\n"
                "    command: claude\n"
                "    # user-owned paid tool; configure your own Anthropic key"
            ),
            _TAILNET_AGENT: _tailnet_agent_snippet("http://<tailnet-host>:8080"),
        },
        doctor_checks=[
            DoctorCheck("binary", "freellmpool CLI", "freellmpool"),
            DoctorCheck("binary", "opencode CLI (worker lane)", "opencode", optional=True),
            DoctorCheck("binary", "tailscale CLI (Tailnet)", "tailscale", optional=True),
            DoctorCheck("url", "proxy /v1/models", _DEFAULT_PROXY, path="/v1/models"),
        ],
        notes=(
            "Codex and Opus are documented as user-owned paid escalation lanes. "
            "They are never silently routed through freellmpool."
        ),
    ),
)

PROFILES: dict[str, Profile] = {p.name: p for p in _PROFILES}


def _profile_by_role_sort_key(profile: Profile) -> tuple[int, str]:
    return (_COST_PRECEDENCE.get(profile.cost_class, 99), profile.name)


def profile_names() -> tuple[str, ...]:
    """Return all registered profile names."""
    return tuple(PROFILES.keys())


def get_profile(name: str) -> Profile | None:
    """Look up a profile by id, returning ``None`` if it is unknown."""
    return PROFILES.get(name.lower())


def compatible_profiles(
    role: str, *, profiles: Iterable[Profile] | None = None
) -> tuple[Profile, ...]:
    """Return all profiles that advertise a given role, cheapest first.

    ``cost_class`` ordering is ``free < metered < paid`` so roles never silently
    upgrade to a more expensive profile.
    """
    if profiles is None:
        profiles = _PROFILES
    role = role.lower()
    matches = [p for p in profiles if role in {r.lower() for r in p.role_map}]
    return tuple(sorted(matches, key=_profile_by_role_sort_key))


def resolve_profile_for_role(
    role: str,
    *,
    explicit_model: str | None = None,
    explicit_profile: str | None = None,
    profiles: Iterable[Profile] | None = None,
) -> Profile | None:
    """Pick the safest (cheapest) profile for a role.

    Rules:

    * If the user passed an explicit model or profile name, use that profile
      when it exists.  This is the escape hatch.
    * Otherwise choose the cheapest compatible profile.
    * Paid profiles are never chosen silently; if the only matches are paid,
      return ``None`` so the caller can ask the user to pick explicitly.
    """
    requested = explicit_profile or (explicit_model.partition("/")[0] if explicit_model else None)
    if requested is not None:
        if profiles is None:
            return get_profile(requested)
        name = requested.lower()
        return next((profile for profile in profiles if profile.name.lower() == name), None)

    candidates = compatible_profiles(role, profiles=profiles)
    if not candidates:
        return None
    if candidates[0].cost_class == "paid":
        return None
    return candidates[0]


def render_profile(profile: Profile) -> str:
    """Render a profile for ``freellmpool profile show <name>``."""
    lines = [
        f"Profile: {profile.name}",
        f"  label:        {profile.label}",
        f"  client_kind:  {profile.client_kind}",
        f"  base_url:       {profile.base_url}",
        f"  model_family:   {profile.model_family}",
        f"  cost_class:     {profile.cost_class}",
        "",
        "  role map:",
    ]
    for role, note in sorted(profile.role_map.items()):
        lines.append(f"    {role:<16} {note}")
    lines.append("")
    lines.append("  config snippets:")
    keys = sorted(profile.config_snippets.keys())
    for key in keys:
        lines.append(f"    --- {key} ---")
        for ln in profile.config_snippets[key].splitlines():
            lines.append(f"    {ln}")
        lines.append("")
    lines.append("  doctor checks:")
    for check in profile.doctor_checks:
        suffix = " (optional)" if check.optional else ""
        target = check.url() if check.kind == "url" else check.target
        method = f" {check.method}" if check.kind == "url" else ""
        lines.append(f"    [{check.kind}{method}] {check.name}: {target}{suffix}")
    if profile.notes:
        lines.append("")
        lines.append(f"  note: {profile.notes}")
    return "\n".join(lines)


def render_profile_quickstart(profile: Profile) -> str:
    """Render the concise copy-paste block used by ``freellmpool code <agent>``."""
    lines = [f"Wire {profile.label} to free models via freellmpool:\n"]
    parts = urlsplit(profile.base_url)
    if parts.scheme == "http" and parts.hostname in {"localhost", "127.0.0.1"} and parts.port:
        lines.extend(
            (
                "  Terminal 1 — keep the proxy running:",
                f"    freellmpool proxy --port {parts.port}",
                "",
                "  Terminal 2 — configure and launch the client:",
            )
        )
    else:
        # Starting a local HTTP server cannot supply a remote or HTTPS URL.
        lines.extend((
            f"  Use the existing proxy at {profile.base_url}.",
            "",
            "  Configure and launch the client:",
        ))
    if "shell" in profile.config_snippets:
        lines.append("    Shell setup:")
        for ln in profile.config_snippets["shell"].splitlines():
            lines.append(f"      {ln}")
    elif profile.config_snippets:
        # Fall back to the first snippet if no shell block exists.
        first_key = next(iter(profile.config_snippets))
        lines.append(f"    {first_key}:")
        for ln in profile.config_snippets[first_key].splitlines():
            lines.append(f"      {ln}")
        lines.append("")
    else:
        # A custom profile may supply connection details without ready-made code.
        lines.append(f"    Base URL: {profile.base_url}")
        lines.append(f"    Model family: {profile.model_family}")
    if profile.notes:
        lines.append(f"\n  ℹ {profile.notes}")
    lines.append("\n  More tools + details: docs/INTEGRATIONS.md")
    return "\n".join(lines)


def render_profile_list() -> str:
    """Render ``freellmpool profile list``."""
    lines = ["Available profiles:", ""]
    lines.append(f"  {'name':<12} {'kind':<10} {'cost':<8} {'label'}")
    for name in sorted(PROFILES):
        p = PROFILES[name]
        lines.append(f"  {name:<12} {p.client_kind:<10} {p.cost_class:<8} {p.label}")
    return "\n".join(lines)


def _root_base_url(base_url: str) -> str:
    """Validate and return a proxy origin from a root or OpenAI ``/v1`` URL."""
    if (
        not isinstance(base_url, str)
        or not base_url
        or len(base_url) > 2_048
        or any(character.isspace() or ord(character) < 32 for character in base_url)
    ):
        raise ValueError("invalid proxy base URL")
    try:
        parts = urlsplit(base_url)
        hostname = parts.hostname
        _port = parts.port
    except ValueError:
        raise ValueError("invalid proxy base URL") from None
    if (
        parts.scheme not in {"http", "https"}
        or not hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or parts.path.rstrip("/") not in {"", "/v1"}
    ):
        raise ValueError("invalid proxy base URL")
    return f"{parts.scheme}://{parts.netloc}"


def profile_with_base_url(profile: Profile, base_url: str) -> Profile:
    """Return ``profile`` with its proxy base URL, config snippets and URL checks
    pointed at ``base_url`` instead of its previous proxy."""
    root = _root_base_url(base_url)
    previous = _root_base_url(profile.base_url)
    if profile.client_kind in {"openai", "mcp"}:
        profile_base = f"{root}/v1"
    else:
        profile_base = root
    snippets = {
        label: (
            _tailnet_agent_snippet(root)
            if label == _TAILNET_AGENT
            else snippet.replace(previous, root)
        )
        for label, snippet in profile.config_snippets.items()
    }
    checks = tuple(
        replace(check, target=root) if check.kind == "url" else check
        for check in profile.doctor_checks
    )
    return replace(
        profile, base_url=profile_base, config_snippets=snippets, doctor_checks=checks
    )


def render_doctor_plan(profile: Profile) -> str:
    """Render the checks ``doctor --dry-run`` would perform."""
    lines = [f"doctor plan for '{profile.name}' (dry-run; no network calls):"]
    for check in profile.doctor_checks:
        suffix = " optional" if check.optional else ""
        target = check.url() if check.kind == "url" else check.target
        method = f" {check.method}" if check.kind == "url" else ""
        lines.append(f"  [{check.kind}{method}{suffix}] {check.name}: {target}")
    return "\n".join(lines)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Keep a configured proxy token on the exact endpoint the user selected."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> Any:  # noqa: D102
        return None


def _build_doctor_opener() -> urllib.request.OpenerDirector:
    """Build a direct opener so environment proxies cannot receive proxy credentials."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


_DOCTOR_OPENER = _build_doctor_opener()


def run_doctor_check(
    check: DoctorCheck,
    *,
    timeout: float = 2.0,
    opener: Any = None,
    env: Mapping[str, str] | None = None,
    proxy_key: str | None = None,
) -> tuple[DoctorStatus, str]:
    """Execute a single doctor check and return ``(status, message)``.

    URL checks distinguish an authenticated success from a reachable endpoint
    whose authentication could not be verified. Secrets are sent only to the
    exact requested URL (redirects are disabled) and are never returned.
    """
    if check.kind == "binary":
        path = shutil.which(check.target)
        ok = path is not None
        msg = f"found at {path}" if ok else "not on PATH"
        return ("ok" if ok else "fail"), msg

    if check.kind == "env":
        value = (env if env is not None else os.environ).get(check.target)
        ok = value is not None and value != ""
        # Never echo the real value.
        msg = "set" if ok else "not set"
        return ("ok" if ok else "fail"), msg

    if check.kind == "url":
        url = check.url()
        if not math.isfinite(timeout) or timeout <= 0:
            return "fail", "invalid timeout"
        try:
            data = None
            headers = {"User-Agent": "freellmpool-doctor/1.0"}
            if proxy_key:
                headers["Authorization"] = f"Bearer {proxy_key}"
            if check.method == "POST":
                data = json.dumps(check.body or {}).encode("utf-8")
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(
                url,
                data=data,
                method=check.method,
                headers=headers,
            )
            open_request = opener or _DOCTOR_OPENER.open
            with open_request(req, timeout=timeout) as resp:
                status = int(resp.status)
            if 200 <= status < 300:
                suffix = "; authentication verified" if proxy_key else ""
                return "ok", f"reachable ({status}{suffix})"
            return "fail", f"unexpected HTTP {status}"
        except urllib.error.HTTPError as exc:
            if exc.code in {401, 403}:
                if proxy_key:
                    return "fail", f"configured authentication rejected (HTTP {exc.code})"
                return "warn", f"reachable; authentication unverified (HTTP {exc.code})"
            # A minimal POST may be rejected before a provider call while still
            # proving that the expected proxy route is present. The proxy checks
            # its key first, so with a configured key this 400 also means accepted.
            if check.method == "POST" and exc.code == 400:
                return "ok", "reachable (HTTP 400 rejected minimal probe)"
            return "fail", f"responded HTTP {exc.code}"
        except (ValueError, TypeError):
            return "fail", "invalid endpoint"
        except OSError as exc:
            return "fail", f"unreachable ({type(exc).__name__})"

    return "fail", f"unknown check kind: {check.kind}"


def run_doctor(
    profile: Profile,
    *,
    timeout: float = 2.0,
    opener: Any = None,
    env: Mapping[str, str] | None = None,
    proxy_key: str | None = None,
) -> tuple[int, list[str]]:
    """Run every doctor check for a profile and return ``(exit_code, lines)``.

    Optional checks do not affect the exit code. Messages never include secrets.
    """
    lines = [f"doctor results for '{profile.name}':"]
    failed = 0
    warned = 0
    for check in profile.doctor_checks:
        outcome, msg = run_doctor_check(
            check,
            timeout=timeout,
            opener=opener,
            env=env,
            proxy_key=proxy_key,
        )
        status = {"ok": "ok", "warn": "WARN", "fail": "FAIL"}[outcome]
        target = check.url() if check.kind == "url" else check.target
        line = f"  [{status}] {check.name} ({target}): {msg}"
        lines.append(line)
        if outcome == "fail" and not check.optional:
            failed += 1
        elif outcome == "warn" and not check.optional:
            warned += 1
    if failed:
        lines.append(f"\n{failed} required check(s) failed.")
        return 3, lines
    if warned:
        lines.append(f"\n{warned} required check(s) need attention; authentication is unverified.")
        return 1, lines
    lines.append("\nAll required checks passed.")
    return 0, lines


__all__ = [
    "ClientKind",
    "CostClass",
    "DoctorCheck",
    "DoctorStatus",
    "Profile",
    "PROFILES",
    "compatible_profiles",
    "get_profile",
    "profile_names",
    "profile_with_base_url",
    "render_doctor_plan",
    "render_profile",
    "render_profile_list",
    "render_profile_quickstart",
    "resolve_profile_for_role",
    "run_doctor",
    "run_doctor_check",
]
