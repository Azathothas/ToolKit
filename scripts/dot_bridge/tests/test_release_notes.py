# SPDX-License-Identifier: 0BSD
"""Check the notes of the next release: every command parses, and each entry is one short sentence."""

import re
import shlex
from pathlib import Path

from dot_bridge import cli, doc_spec

NOTES = (Path(__file__).resolve().parents[1] / "NOTES-new.md").read_text(encoding="utf8")


def test_release_note_commands_parse():
    parser = cli._build_parser()
    commands = re.findall(r"(?:^|`)dot_bridge ([^\n`]+)", NOTES, re.MULTILINE)
    assert commands
    for command in commands:
        doc_spec.parse(parser, shlex.split(command))


def test_each_note_is_one_sentence():
    entries = [line[2:] for line in NOTES.splitlines() if line.startswith("- ")]
    assert entries
    for entry in entries:
        assert len(re.split(r"(?<=[.!?])\s+", entry)) == 1, entry
        assert len(re.sub(r"`[^`]*`", "X", entry).split()) <= 25, entry


def test_the_notes_name_what_the_guides_name():
    root = Path(__file__).resolve().parents[3]
    guides = [root / "scripts/dot_bridge/README.md", *sorted((root / "skills").glob("dot-bridge*/SKILL.md"))]
    text = "\n".join(path.read_text(encoding="utf8") for path in guides)
    for term in ("--probe-url", "--download-url", "machine.unfit", "lease_writer_active", '{"builtin": false}'):
        assert term in NOTES and term in text, term


def test_upgrade_from_git_based_updater():
    notes = NOTES.split("# dot-bridge 0.2.2")[0]
    assert "0.2.3" in notes and "0.2.2" in notes and "Git" in notes
    assert "ZIP" in notes and "install.ps1 -Yes" in notes
