# SPDX-License-Identifier: 0BSD
"""rev-h10 R1: error rows must be clearable, and their repair commands must repair."""

import json
import shlex
import subprocess

import pytest
from test_h10c import profiles as profiles  # noqa: F401
from test_h10c import snapshot

from dot_bridge import hosts, updater


@pytest.mark.parametrize(
    "entry",
    [
        {"type": "http", "url": "http://127.0.0.1:18426/mcp"},
        {"command": "uvx", "args": ["--from", "dot-bridge", "dot_bridge", "mcp"]},
    ],
    ids=["http", "uvx"],
)
def test_non_launcher_entry_is_skipped(profiles, entry):  # noqa: F811
    home, profile, repair = profiles
    good = profile("good")
    other = profile("other")
    (other / ".claude.json").write_text(json.dumps({"mcpServers": {"dot_bridge": entry}}))
    before = snapshot(other)
    for apply in (False, True):
        report = repair(apply)
        row = report[str(other)]
        assert row.get("skipped") == "not_local_launcher", row
        assert "error" not in row
        assert "error" not in report[str(good)]
    assert snapshot(other) == before


def _repair_argv(command):
    # command_line quotes for the platform shell; only the words matter here.
    return [w.strip("'\"") for w in shlex.split(command.replace("& ", "", 1), posix=False)]


def test_imported_guidance_repair_points_at_source_and_clears(profiles):  # noqa: F811
    home, profile, repair = profiles
    profile("good")
    root = profile("a")
    source = home.parent / ".claude/CLAUDE.md"
    source.parent.mkdir()
    source.write_text("<!-- dot_bridge:begin -->\nolder guidance\n<!-- dot_bridge:end -->\n")
    (root / "CLAUDE.md").write_text("@~/.claude/CLAUDE.md\n")
    row = repair(False)[str(root)]
    assert row["error"]
    words = _repair_argv(row["repair"])
    assert "install-skill" in words and "install-mcp" not in words
    assert str(source.parent) in words and str(home) in words
    # Run what the repair command names, through the same code the CLI uses.
    hosts.install_skill(home, "claude-code", source.parent, False, force="--force" in words)
    assert "error" not in repair(False)[str(root)]


def test_launcher_info_keeps_the_released_timeout(monkeypatch, tmp_path):
    seen = {}

    def check_output(argv, **kw):
        seen["timeout"] = kw.get("timeout")
        return json.dumps({"version": "0.1.16"})

    monkeypatch.setattr(subprocess, "check_output", check_output)
    updater.launcher_info(str(tmp_path / "dot_bridge.exe"))
    assert seen["timeout"] == 30
