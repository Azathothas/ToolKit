# SPDX-License-Identifier: 0BSD
"""Check the commands readers can copy from the 0.2.1 notes."""

import re
import shlex
from pathlib import Path

import pytest

from dot_bridge import cli, doc_spec


def test_release_note_commands_and_job_names():
    notes = (Path(__file__).resolve().parents[1] / "NOTES-new.md").read_text(encoding="utf8")
    parser = cli._build_parser()
    started = set()
    for command in re.findall(r"(?:^|`)dot_bridge ([^\n`]+)", notes, re.MULTILINE):
        words = shlex.split(command)
        args = doc_spec.parse(parser, words)
        if words[:3] == ["compute", "job", "start"]:
            started.add((args.lease, args.name))
        elif words[:3] in (["compute", "job", "log"], ["compute", "job", "wait"]):
            assert (args.lease, args.name) in started, command
    assert started


def test_release_decisions_and_visible_repairs():
    notes = (Path(__file__).resolve().parents[1] / "NOTES-new.md").read_text(encoding="utf8")
    for term in (
        "--codex-model",
        "share set --codex",
        "gateway_share_limit",
        "reader_timeout",
        "--drain-seconds",
        "unreachable",
        "--cancel LIST",
        "publication_deferred",
    ):
        assert term in notes
    repairs = notes.split("## Repaired\n")[1].split("\n## ")[0]
    for symptom in ("smaller context window", "non-ASCII", "broken stream"):
        assert symptom in repairs
    for line in repairs.splitlines():
        if line.startswith("- "):
            assert len(re.split(r"(?<=[.!?])\s+", line)) == 1


@pytest.mark.parametrize(
    ("heading", "term"),
    [
        ("Keep work when a connection breaks", "--request-id"),
        ("Keep work when a connection breaks", "stop_unconfirmed"),
        ("Keep work when a connection breaks", "--include-credentials"),
        ("Keep work when a connection breaks", "receiver dies"),
        ("Share profiles and control costs", "x-dot-bridge-history-entries-omitted"),
        ("Share profiles and control costs", "machine worker streams"),
        ("Upgrade", "in full"),
        ("Upgrade", "every gateway"),
        ("Upgrade", "auth_error"),
        ("Upgrade", "settings links"),
        ("Upgrade", "sign-in line"),
    ],
)
def test_upgrade_and_recovery_decisions(heading, term):
    notes = (Path(__file__).resolve().parents[1] / "NOTES-new.md").read_text(encoding="utf8")
    section = notes.split(f"## {heading}\n", 1)[1].split("\n## ", 1)[0]
    assert term in section
