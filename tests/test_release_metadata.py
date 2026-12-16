from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from xml.etree import ElementTree

from freellmpool import __version__, client

ROOT = Path(__file__).resolve().parents[1]


def test_release_metadata_versions_match_package() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    version = pyproject["project"]["version"]
    server = json.loads((ROOT / "server.json").read_text())
    docs = (ROOT / "docs" / "index.html").read_text()
    demo = (ROOT / "assets" / "demo.svg").read_text()
    readme = (ROOT / "README.md").read_text()

    assert version == "0.14.5"
    assert __version__ == version
    assert server["version"] == version
    assert server["packages"][0]["version"] == version
    project_description = pyproject["project"]["description"]
    provider_count = re.search(r"(\d+) LLM providers", project_description)
    model_count = re.search(r"(\d+) cataloged chat models", project_description)
    enabled_route_count = re.search(r"\b(\d+) enabled chat routes\b", readme)
    assert provider_count is not None
    assert model_count is not None
    assert enabled_route_count is not None
    assert f"{provider_count.group(1)} LLM providers" in server["description"]
    assert f"{provider_count.group(1)} LLM providers" in readme
    assert f"{model_count.group(1)} cataloged" in readme
    assert f"{enabled_route_count.group(1)} enabled chat routes" in docs
    assert f"{model_count.group(1)} cataloged" in docs
    assert f"Latest release: {version}" in docs
    assert f'"softwareVersion": "{version}"' in docs
    assert "installed from current checkout" in demo.lower()
    assert f"{provider_count.group(1)} cataloged providers" in demo


def test_client_user_agent_uses_package_version() -> None:
    assert f"freellmpool/{__version__}" in client._USER_AGENT


def test_runtime_dependencies_guard_stdlib_first_contract() -> None:
    """The stdlib-first contract only allows httpx as a required runtime dependency."""
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert pyproject["project"]["dependencies"] == ["httpx>=0.27"]


def test_build_backend_is_reproducibly_pinned() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())

    (requirement,) = pyproject["build-system"]["requires"]
    assert re.fullmatch(r"hatchling==\d+(\.\d+)+", requirement)


def test_readme_has_copy_pastable_tailnet_and_metaswarm_paths() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "freellmpool tailnet serve --port 8080" in readme
    assert "freellmpool tailnet connect <tailnet-ip> --port 8080" in readme
    assert "freellmpool init --yes --agent metaswarm --tailnet" in readme
    assert "freellmpool profile doctor metaswarm --dry-run" in readme


def test_readme_has_current_adoption_paths_and_pinned_comparison_sources() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    integrations = (ROOT / "docs" / "INTEGRATIONS.md").read_text(encoding="utf-8")

    assert 'uvx freellmpool ask --max-tokens 32' in readme
    assert "Comparison snapshot: 2026-07-19" in readme
    assert (
        "tashfeenahmed/freellmapi/blob/"
        "759de8e7ed1edc1cd513c9777cd0a807fb5ceee3/README.md"
    ) in readme
    assert (
        "diegosouzapw/OmniRoute/blob/"
        "d8ff51874c8add566d43225988b9bc67e0542d65/README.md"
    ) in readme
    assert "28 free LLM providers" in readme
    assert "MCP (Streamable HTTP)" in readme
    assert "OmniRoute" in readme

    for text in (readme, integrations):
        assert "freellmpool profile install hermes" in text
        assert "provider: custom" in text
        assert "default: quality" in text
        assert "http://localhost:8080/v1" in text
        assert "/livez" in text
        assert "/readyz" in text
        assert "/v1/providers" in text
        assert "/v1/models?ready=true" in text


def test_public_docs_describe_the_current_release() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    version = pyproject["project"]["version"]
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    agents = (ROOT / "docs" / "AGENTS.md").read_text(encoding="utf-8")
    integrations = (ROOT / "docs" / "INTEGRATIONS.md").read_text(encoding="utf-8")
    index = (ROOT / "docs" / "index.html").read_text(encoding="utf-8")

    source_docs = (
        readme,
        (ROOT / "README.es.md").read_text(encoding="utf-8"),
        agents,
        integrations,
        index,
        (ROOT / "docs" / "llms.txt").read_text(encoding="utf-8"),
        (ROOT / "docs" / "run-coding-agents-on-free-models.html").read_text(
            encoding="utf-8"
        ),
        (ROOT / "docs" / "run-opencode-on-free-models.html").read_text(
            encoding="utf-8"
        ),
    )

    for text in source_docs:
        normalized = text.casefold().replace("`", "")
        assert version in text
        assert "pip install" in text
        assert "unreleased" not in normalized
        assert re.search(r"\bcurrent[- ]+main\b", normalized) is None
        assert "0.11.4" not in text

    for text in (readme, agents, integrations, index):
        assert f"Latest release: {version}" in text

    assert f'"softwareVersion": "{version}"' in index

    for text in (
        readme,
        (ROOT / "docs" / "AGENTS.md").read_text(encoding="utf-8"),
        (ROOT / "docs" / "INTEGRATIONS.md").read_text(encoding="utf-8"),
        index,
        (ROOT / "docs" / "llms.txt").read_text(encoding="utf-8"),
        (ROOT / "docs" / "run-opencode-on-free-models.html").read_text(
            encoding="utf-8"
        ),
    ):
        assert "OpenCode v2" in text


def test_vercel_acceptance_claims_match_the_recorded_evidence() -> None:
    def section(text: str, start: str, end: str) -> str:
        start_at = text.index(start)
        return text[start_at : text.index(end, start_at + len(start))]

    def compact(text: str) -> str:
        return " ".join(text.replace("`", "").replace("#", " ").split())

    catalog_source = (ROOT / "src/freellmpool/providers.toml").read_text(
        encoding="utf-8"
    )
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    spanish = (ROOT / "README.es.md").read_text(encoding="utf-8")
    acceptance = (ROOT / "docs/VERCEL_ACCEPTANCE_2026-08-23.md").read_text(
        encoding="utf-8"
    )
    activity = (ROOT / "docs/MODEL_ACTIVITY_AUDIT_2026-08-29.md").read_text(
        encoding="utf-8"
    )
    accounts = (ROOT / "docs/ACCOUNTS.md").read_text(encoding="utf-8")
    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    provider_page = (ROOT / "docs/free-llm-api-providers-list.html").read_text(
        encoding="utf-8"
    )

    catalog_policy = section(catalog_source, "# Vercel AI Gateway:", "[[provider]]")
    release_notes = section(changelog, "## [0.12.3]", "## [0.12.2]")
    credentialed_evidence = section(
        acceptance, "## Credentialed evidence", "## Terms and privacy"
    )
    activity_record = section(
        activity, "### Vercel AI Gateway (`vercel`)", "### SiliconFlow"
    )
    account_guidance = section(
        accounts, "### Vercel AI Gateway", "### SiliconFlow"
    )
    readme_row = next(line for line in readme.splitlines() if "| Vercel AI Gateway |" in line)
    spanish_row = next(
        line for line in spanish.splitlines() if "| Vercel AI Gateway |" in line
    )
    provider_row = next(
        line for line in provider_page.splitlines() if 'data-provider="vercel"' in line
    )
    compact_credentialed_evidence = compact(credentialed_evidence)

    assert acceptance.startswith(
        "# Vercel AI Gateway acceptance audit — 2026-08-23\n"
    )
    assert "Updated through 2026-08-29" in acceptance
    assert "## Credentialed evidence" in acceptance
    assert "All three failed with HTTP 403" in compact_credentialed_evidence
    assert "customer_verification_required" in compact_credentialed_evidence
    assert (
        "No completion was returned and this is not acceptance evidence"
        in compact_credentialed_evidence
    )

    assert (
        "public aggregate and endpoint prices are verified as zero"
        in compact(catalog_policy)
    )
    assert (
        "Credentialed completion, serving-provider provenance, and response-cost "
        "acceptance remain blocked by Vercel customer verification"
        in compact(catalog_policy)
    )
    assert (
        "sole Poolside route with verified public aggregate and endpoint zero pricing"
        in compact(release_notes)
    )
    assert (
        "credentialed completion, serving-provider provenance, and response-cost "
        "acceptance remain blocked by Vercel customer verification"
        in compact(release_notes)
    )
    assert "no automatic route since Vercel withdrew the zero-price Poolside route" in readme_row
    assert "sin ruta automática desde que Vercel retiró la ruta gratuita de Poolside" in spanish_row
    assert "customer verification" in account_guidance.casefold()
    assert "After Vercel has cleared" in account_guidance
    assert "Customer verification/card may be required" in env_example
    assert "disabled candidates await canaries" in provider_row
    assert (
        "no completion, provenance, or response-cost acceptance was proven"
        in compact(activity_record)
    )
    assert (
        "catalog policy disposition, not a successful current credentialed canary"
        in compact(activity_record)
    )

    vercel_surfaces = (
        catalog_policy,
        release_notes,
        readme_row,
        spanish_row,
        credentialed_evidence,
        activity_record,
        account_guidance,
        env_example,
        provider_row,
    )
    unsupported_claims = (
        r"\bcompletion[- ]verified\b",
        r"\bcredentialed completion/provenance evidence\b",
        r"\bcredentialed (?:completion|canary) "
        r"(?:succeeded|passed|was successful)\b",
    )
    semantic_claims = (
        r"\b(?:completion|provenance|response-cost) acceptance "
        r"(?:was|is|has been) (?:proven|verified|complete|accepted)\b",
        r"\bsuccessful current credentialed canary\b",
    )
    negative_qualifiers = ("no ", "not ", "blocked", "failed", "pending")
    for surface in vercel_surfaces:
        normalized = compact(surface).casefold()
        for unsupported in unsupported_claims:
            assert re.search(unsupported, normalized) is None
        for claim in semantic_claims:
            for match in re.finditer(claim, normalized):
                context = normalized[max(0, match.start() - 80) : match.end() + 80]
                assert any(qualifier in context for qualifier in negative_qualifiers)


def test_pages_describe_current_main_agent_and_operations_surfaces() -> None:
    index = (ROOT / "docs" / "index.html").read_text(encoding="utf-8")
    agents = (ROOT / "docs" / "run-coding-agents-on-free-models.html").read_text(
        encoding="utf-8"
    )
    opencode = (ROOT / "docs" / "run-opencode-on-free-models.html").read_text(
        encoding="utf-8"
    )
    llms = (ROOT / "docs" / "llms.txt").read_text(encoding="utf-8")

    for marker in ("Hermes", "/livez", "/readyz", "/v1/providers", "/v1/models?ready=true"):
        assert marker in index
        assert marker in agents

    for text in (index, opencode, llms):
        assert "freellmpool/agent" in text
        assert "spread" in text

    for text in (index, opencode):
        assert "Registry publication status: pending" in text
        assert "opencode-freellmpool" in text
        assert "opencode-freellmpool-tui" in text


def test_pages_dates_match_current_documentation_pass() -> None:
    sitemap = (ROOT / "docs" / "sitemap.xml").read_text(encoding="utf-8")
    index = (ROOT / "docs" / "index.html").read_text(encoding="utf-8")
    agent_guide = (ROOT / "docs" / "run-coding-agents-on-free-models.html").read_text(
        encoding="utf-8"
    )
    opencode_guide = (ROOT / "docs" / "run-opencode-on-free-models.html").read_text(
        encoding="utf-8"
    )
    assert "Page updated 2026-12-16" in index
    assert "Updated 2026-12-16" in agent_guide
    assert "Updated 2026-12-16" in opencode_guide
    assert (
        "<loc>https://0xzr.github.io/freellmpool/</loc>"
        "<lastmod>2026-12-16</lastmod>"
    ) in sitemap
    assert (
        "<loc>https://0xzr.github.io/freellmpool/run-coding-agents-on-free-models.html</loc>"
        "<lastmod>2026-12-16</lastmod>"
    ) in sitemap
    assert (
        "<loc>https://0xzr.github.io/freellmpool/run-opencode-on-free-models.html</loc>"
        "<lastmod>2026-12-16</lastmod>"
    ) in sitemap
    assert (
        "<loc>https://0xzr.github.io/freellmpool/free-llm-api-providers-list.html</loc>"
        "<lastmod>2026-12-16</lastmod>"
    ) in sitemap


def test_every_sitemap_lastmod_is_visible_on_its_page() -> None:
    sitemap_path = ROOT / "docs" / "sitemap.xml"
    root = ElementTree.fromstring(sitemap_path.read_text(encoding="utf-8"))
    namespace = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    base = "https://0xzr.github.io/freellmpool/"

    for entry in root.findall("s:url", namespace):
        location = entry.findtext("s:loc", namespaces=namespace)
        lastmod = entry.findtext("s:lastmod", namespaces=namespace)
        assert location is not None and location.startswith(base)
        assert lastmod is not None
        relative = location.removeprefix(base)
        page = ROOT / "docs" / (relative or "index.html")
        assert lastmod in page.read_text(encoding="utf-8"), page


def test_compose_matches_catalog_credentials_and_persists_runtime_state() -> None:
    catalog = tomllib.loads((ROOT / "src" / "freellmpool" / "providers.toml").read_text())
    credential_names = {
        row["key_env"]
        for section in ("provider", "embedder", "transcriber")
        for row in catalog.get(section, [])
        if row.get("key_env")
    }
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    # A bare name passes a credential only when the host sets it. An empty
    # default (`NAME: ${NAME:-}`) would hide a key saved in the data volume.
    for name in credential_names:
        assert f"      - {name}\n" in compose
    assert ":-}" not in compose
    for retired in ("GITHUB_TOKEN", "LONGCAT_API_KEY"):
        assert retired not in compose
    assert "freellmpool-data:/home/freellmpool/.config/freellmpool" in compose
    assert "condition: service_healthy" in compose


def test_pages_expose_search_and_llm_discovery_metadata() -> None:
    index = (ROOT / "docs" / "index.html").read_text(encoding="utf-8")
    assert '<meta name="robots" content="index,follow,max-image-preview:large">' in index
    assert '<link rel="alternate" type="text/plain" href="llms.txt"' in index
    assert '<meta name="twitter:title"' in index
    assert '"@type": "WebSite"' in index


def test_roadmap_reflects_kimi_m3_addendum() -> None:
    roadmap = (ROOT / "docs/ROADMAP.md").read_text(encoding="utf-8")
    assert "Top 10 feature map" in roadmap
    assert "Kimi/M3 Top-10 Planning Addendum" in roadmap
    assert "PYTHONPATH=src" in roadmap
    assert "No rate-limit bypass" in roadmap


def test_pypi_metadata_has_launch_surfaces() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    project = pyproject["project"]
    discovery = (ROOT / "docs/GITHUB_DISCOVERY.md").read_text(encoding="utf-8")
    promotion = (ROOT / "docs/promotion/README.md").read_text(encoding="utf-8")

    assert len(project["description"]) <= 120
    assert f"> {project['description']}" in discovery
    assert (
        "Catalog on `main`: 24 cataloged providers, 118 enabled chat routes, 470"
        in promotion
    )

    urls = project["urls"]
    for name in ("Docs", "Changelog", "Issues", "Repository"):
        assert name in urls

    for keyword in (
        "anthropic",
        "claude",
        "cursor",
        "mcp",
        "model-context-protocol",
        "rate-limiting",
        "speech-to-text",
    ):
        assert keyword in project["keywords"]

    for classifier in (
        "Framework :: AsyncIO",
        "Operating System :: OS Independent",
        "Topic :: Scientific/Engineering :: Artificial Intelligence",
    ):
        assert classifier in project["classifiers"]

    dev_deps = project["optional-dependencies"]["dev"]
    assert any(dep.startswith("build>=") for dep in dev_deps)
    assert "twine==7.0.0" in dev_deps
