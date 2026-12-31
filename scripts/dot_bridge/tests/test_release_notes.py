# SPDX-License-Identifier: 0BSD
"""Check the notes of the next release: every command parses, and each sentence is short."""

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


def test_release_sections_and_replacement():
    assert NOTES.startswith("# dot-bridge 0.2.5\n")
    assert re.findall(r"^## (.+)$", NOTES, re.M) == [
        "Faster",
        "New",
        "Repaired",
        "What changes on update",
        "Known limits",
    ]
    assert (
        NOTES.split("## New\n")[1]
        .strip()
        .splitlines()[0]
        .startswith("- Replace a slow or unreliable machine. First preview the move")
    )
    assert NOTES.index("compute replace NAME --dry-run") < NOTES.index("With `--yes` it buys four machines")
    assert "This version has no `compute clone` command." in NOTES


def test_each_note_uses_short_sentences():
    entries = [line[2:] for line in NOTES.splitlines() if line.startswith("- ")]
    assert entries
    for entry in entries:
        assert entry.endswith((".", "!", "?")), entry
        for sentence in re.split(r"(?<=[.!?])\s+", re.sub(r"`[^`]*`", "X", entry)):
            assert len(sentence.split()) <= 25, sentence


def test_the_notes_name_what_the_guides_name():
    root = Path(__file__).resolve().parents[3]
    guides = [root / "scripts/dot_bridge/README.md", *sorted((root / "skills").glob("dot-bridge*/SKILL.md"))]
    text = "\n".join(path.read_text(encoding="utf8") for path in guides)
    for term in (
        "--setup-timeout",
        "--download-url",
        "--allow-last",
        "--dot-model-member",
        "skip_copy",
        "setup_timeout",
        "compute replace",
    ):
        assert term in NOTES and term in text, term


def test_upgrade_from_git_based_updater():
    notes = NOTES.split("# dot-bridge 0.2.2")[0]
    assert "0.2.5" in notes and "0.2.2" in notes and "Git" in notes
    assert "ZIP" in notes and "install.ps1 -Ref dot-bridge-v0.2.5 -Yes" in notes
