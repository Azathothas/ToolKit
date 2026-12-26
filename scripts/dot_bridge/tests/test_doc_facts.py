"""Counts, tool lists and numbers in the docs come from code, and docs --check fails on drift (GitHub issue 57).

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from dot_bridge import agent_spec, doc_spec, docs
from dot_bridge.doc_spec import Tool
from dot_bridge.mcp_stdio import McpDispatcher
from dot_bridge.profiles import ProfileContext

ROOT = Path(__file__).resolve().parents[3]
README = ROOT / "scripts/dot_bridge/README.md"


@pytest.fixture(scope="module")
def spec():
    return SimpleNamespace(tools=doc_spec.tools())


def _served(tool_set):
    server = McpDispatcher(ProfileContext("docs", docs.HERE, "docs"), tool_set=tool_set)
    reply = server.handle_message({"jsonrpc": "2.0", "method": "tools/list", "params": {}, "id": 1})
    return [tool["name"] for tool in reply["result"]["tools"]]


def test_57_readme_counts_match_tools_list(spec):
    """Reporter's check: len(tools/list) for --tool-set full and workers against the README numbers."""
    full, agents = _served("full"), _served("workers")
    readme = README.read_text(encoding="utf-8")
    known = docs.facts(spec)
    assert known["tools.full"] == len(full) and known["tools.agents"] == len(agents)
    assert f"The `full` set serves {len(full)}:" in readme
    assert f"serves {len(agents)} tools" in readme
    env = [name for name in full if name.startswith("env_")]
    assert f"{len(env)} `env_*` tools" in readme
    row = next(line for line in readme.splitlines() if line.startswith("| Environments |"))
    assert sorted(name.strip("` ") for name in row.split("|")[2].split(",")) == sorted(env)
    assert docs.toolsets_text(known) in readme and docs.toolgroups_text(known) in readme


def test_57_overhead_is_an_estimate_with_its_source():
    overhead = agent_spec.limits(max_wait=30, page_chars=6000)["overhead_input_tokens"]
    assert overhead["estimate"] is True and overhead["measured"] and overhead["varies_with"]
    skill = (ROOT / "skills/dot-bridge/SKILL.md").read_text(encoding="utf-8")
    row = next(line for line in skill.splitlines() if line.startswith("| Overhead |"))
    assert row.startswith("| Overhead | An estimate.") and overhead["measured"] in row
    assert "preamble alone is about" not in skill


def _files(readme_lines):
    files = {docs.BRIDGE / "README.md": "\n".join(readme_lines) + "\n", docs.PROFILE / "README.md": "# x\n"}
    return files


@pytest.mark.parametrize(
    ("line", "problem"),
    [
        ("The `full` set serves 51: the 8 `worker_*` tools.", "hand-written tool count"),
        ("The MCP `full` set adds `env_exec`, `env_read`, `env_write` and `env_status`.", "hand-written tool list"),
        ("Install Codex CLI 0.177.4 or newer.", "hand-written value of codex.minimum"),
        ("The first line is capped at 160 characters.", "hand-written value of agents.wait_preview_chars"),
    ],
)
def test_57_check_rejects_hand_written_facts(spec, line, problem):
    known = docs.facts(spec)
    with pytest.raises(ValueError, match=problem):
        docs.check_facts(spec, known, _files(["# x", line]))
    # The same fact through a marker passes, and the marker refreshes a stale value.
    marked = docs.render_facts("A page holds <!--fact:agents.page_chars-->1<!--/fact--> characters.", known)
    assert marked == f"A page holds <!--fact:agents.page_chars-->{known['agents.page_chars']}<!--/fact--> characters."
    docs.check_facts(
        spec,
        known,
        _files(["# x", marked, "<!-- bridge-docs:begin toolsets -->", line, "<!-- bridge-docs:end toolsets -->"]),
    )


def test_57_unknown_fact_and_description_drift(spec):
    known = docs.facts(spec)
    with pytest.raises(ValueError, match="Unknown fact"):
        docs.fill_facts("{fact:no.such}", known)
    listing = {
        "name": "worker_list",
        "description": "Wait up to 77 seconds.",
        "inputSchema": {"type": "object", "properties": {"timeout": {"type": "number", "maximum": 120}}},
        "annotations": {},
    }
    fake = SimpleNamespace(tools={"worker_list": Tool("worker_list", "dot-bridge", {json.dumps(listing): set()}, {})})
    with pytest.raises(ValueError, match="description number 77"):
        docs.check_facts(fake, known, _files(["# x"]))
    listing["description"] = "Wait up to 120 seconds."
    fake.tools["worker_list"].variants.clear()
    fake.tools["worker_list"].variants[json.dumps(listing)] = set()
    docs.check_facts(fake, known, _files(["# x"]))


def test_57_tool_groups_cover_the_full_set(spec, monkeypatch):
    from dot_bridge import reference

    groups = tuple((g, tuple(n for n in names if n != "env_stop")) for g, names in reference.TOOL_GROUPS)
    monkeypatch.setattr(docs, "TOOL_GROUPS", groups)
    with pytest.raises(ValueError, match="missing \\['env_stop'\\]"):
        docs.facts(spec)
