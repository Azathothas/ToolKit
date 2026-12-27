# SPDX-License-Identifier: 0BSD
"""Check the commands readers can copy from the 0.2.1 notes."""

import re
import shlex
from pathlib import Path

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
