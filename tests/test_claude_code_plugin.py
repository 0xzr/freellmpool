"""The Claude Code plugin (contributed by Sara Salem in #151/#152) stays wired to real tools."""

from __future__ import annotations

import json
import re
from pathlib import Path

from freellmpool.mcp_server import TOOLS

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "integrations" / "claude-code"
TOOL_NAMES = {tool["name"] for tool in TOOLS}
# Claude Code namespaces a plugin's MCP tools as mcp__plugin_<plugin>_<server>__<tool>.
PLUGIN_TOOL_PREFIX = "mcp__plugin_freellmpool_freellmpool__"


def test_marketplace_points_at_the_plugin_directory() -> None:
    marketplace = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text())
    (entry,) = marketplace["plugins"]
    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text())

    assert (ROOT / entry["source"]).resolve() == PLUGIN.resolve()
    assert entry["name"] == manifest["name"] == "freellmpool"
    assert entry["version"] == manifest["version"]
    assert manifest["author"]["name"] == "Sara Salem"


def test_mcp_server_launch_command() -> None:
    config = json.loads((PLUGIN / ".mcp.json").read_text())
    assert config["mcpServers"]["freellmpool"] == {"command": "uvx", "args": ["freellmpool", "mcp"]}


def test_every_referenced_tool_exists() -> None:
    texts = [path.read_text(encoding="utf-8") for path in PLUGIN.rglob("*.md")]
    referenced = set()
    for text in texts:
        referenced.update(re.findall(r"\b(free_llm_[a-z_]+|tokenmax)\b", text))
    assert referenced, "plugin docs should name the tools they call"
    assert referenced <= TOOL_NAMES, sorted(referenced - TOOL_NAMES)


def test_agent_tool_allowlist_uses_plugin_namespace() -> None:
    agent = (PLUGIN / "agents" / "free-reviewer.md").read_text(encoding="utf-8")
    tools_line = next(line for line in agent.splitlines() if line.startswith("tools:"))
    mcp_tools = [t.strip() for t in tools_line.split(":", 1)[1].split(",") if "mcp__" in t]
    assert mcp_tools
    for name in mcp_tools:
        assert name.startswith(PLUGIN_TOOL_PREFIX), name
        assert name[len(PLUGIN_TOOL_PREFIX) :] in TOOL_NAMES, name
