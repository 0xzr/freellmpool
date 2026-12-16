from __future__ import annotations

import re
import struct
import tomllib
import xml.dom.minidom
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

REQUIRED_P9_TOPICS = {
    "anthropic",
    "claude",
    "cursor",
    "speech-to-text",
    "rate-limiting",
}

CURRENT_TOPICS = {
    "anthropic",
    "claude",
    "codex",
    "cursor",
    "failover",
    "free-llm",
    "free-llm-api",
    "gemini",
    "groq",
    "llm-gateway",
    "llm-router",
    "mcp",
    "mcp-server",
    "model-context-protocol",
    "openai",
    "openai-proxy",
    "openrouter",
    "python",
    "rate-limiting",
    "speech-to-text",
}


def test_github_discovery_checklist_has_current_topic_set():
    doc = (ROOT / "docs/GITHUB_DISCOVERY.md").read_text(encoding="utf-8")

    for topic in REQUIRED_P9_TOPICS:
        assert topic in doc

    current = doc.split("Current 20-topic set:", 1)[1].split("The previous P9 gap", 1)[0]
    for topic in CURRENT_TOPICS:
        assert f"`{topic}`" in current

    assert len(CURRENT_TOPICS) == 20
    assert "The previous P9 gap topics are now present" in doc


def test_github_discovery_description_stays_within_about_limit():
    doc = (ROOT / "docs/GITHUB_DISCOVERY.md").read_text(encoding="utf-8")
    match = re.search(r"Current About description \((\d+) chars\):\n\n> (.+)", doc)

    assert match is not None
    expected_len = int(match.group(1))
    description = match.group(2)
    assert len(description) == expected_len
    assert len(description) <= 120
    assert "keyless start when available" in description
    assert "24 LLM providers" in description
    assert "119 enabled chat routes" in description
    assert "469 cataloged chat models" in description


def test_about_description_command_and_package_summary_agree():
    """The release checklist applies the documented `gh repo edit --description`
    line, so it must carry the same text as the quoted About description and the
    PyPI summary; the live About text once sat on 0.12 counts for months."""
    doc = (ROOT / "docs/GITHUB_DISCOVERY.md").read_text(encoding="utf-8")
    checklist = (ROOT / "docs/RELEASE_CHECKLIST.md").read_text(encoding="utf-8")
    quoted = re.search(r"Current About description \(\d+ chars\):\n\n> (.+)", doc)
    # The option must be the continuation line of the gh repo edit command itself.
    commands = re.findall(
        r'^gh repo edit 0xzr/freellmpool \\\n  --description "(.+)"$',
        doc,
        flags=re.MULTILINE,
    )
    detached = re.findall(r'^  --description "(.+)"$', doc, flags=re.MULTILINE)
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    assert quoted is not None
    assert commands == [quoted.group(1)]
    assert detached == commands  # no second, unattached --description line
    assert pyproject["project"]["description"] == quoted.group(1)
    # The release checklist reads that exact line and applies it to GitHub.
    assert "docs/GITHUB_DISCOVERY.md" in checklist
    assert '"$release_gh" repo edit 0xzr/freellmpool --description "$about"' in checklist


def test_github_discovery_includes_operator_only_actions():
    doc = (ROOT / "docs/GITHUB_DISCOVERY.md").read_text(encoding="utf-8")

    assert "gh repo edit 0xzr/freellmpool" in doc
    assert "--description" in doc
    assert "assets/social-preview.svg" in doc
    assert "assets/social-preview.png" in doc
    assert "Pin `0xzr/freellmpool`" in doc


def test_social_preview_svg_matches_github_preview_requirements():
    svg_path = ROOT / "assets/social-preview.svg"
    preview = svg_path.read_text(encoding="utf-8")
    parsed = xml.dom.minidom.parseString(preview)
    root = parsed.documentElement

    assert root.tagName == "svg"
    assert root.getAttribute("viewBox") == "0 0 1280 640"
    assert root.getAttribute("width") == "1280"
    assert root.getAttribute("height") == "640"
    assert svg_path.stat().st_size < 1_000_000

    for text in (
        "keyless start",
        "24 cataloged",
        "119 chat routes",
        "OpenAI proxy",
        "exp. Anthropic",
        "failover",
        "quota tracking",
        "quotas",
        "transcription",
    ):
        assert text in preview


def test_social_preview_png_is_upload_ready():
    png_path = ROOT / "assets/social-preview.png"
    data = png_path.read_bytes()

    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    assert png_path.stat().st_size < 1_000_000
    width, height = struct.unpack(">II", data[16:24])
    assert (width, height) == (1280, 640)
