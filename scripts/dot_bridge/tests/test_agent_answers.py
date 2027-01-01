# SPDX-License-Identifier: 0BSD
"""What a program without a person reads: one JSON object, a stable code and the next step. It never reads the words."""

import argparse
import json
import os
import subprocess
import sys

import pytest

from dot_bridge import cli


def launch(tmp_path, *args, stdin=subprocess.DEVNULL):
    """The command as a program starts it, in an empty profile without a sign-in."""
    home = tmp_path / "home"
    (home / "codex").mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("DOT_BRIDGE_", "CG_PROFILE", "CODEX_"))}
    env.update(HOME=str(home), USERPROFILE=str(home), CODEX_HOME=str(home / "codex"), DOT_BRIDGE_NO_NOTICES="1")
    return subprocess.run(
        [sys.executable, "-m", "dot_bridge", *args], stdin=stdin, capture_output=True, text=True, env=env, timeout=120
    )


def leaves(parser, words=()):
    branches = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    if not branches:
        yield words
    for branch in branches:
        for name, child in branch.choices.items():
            yield from leaves(child, (*words, name))


# --- argument errors ---


@pytest.mark.parametrize(
    "line",
    [
        "gateway status --port nope --json",
        "--json gateway status --port",
        "gateway --json status --address-family bad",
        "serve --port nope --json",
        "serve --test-faults --host 192.0.2.1 --json",
        "compute status --json",
        "env ls --json",
        "version --bad --json",
        "compute up --count nope --json",
    ],
)
def test_a_refused_command_line_is_one_json_object(tmp_path, line):
    done = launch(tmp_path, *line.split())
    answer = json.loads(done.stdout)
    assert done.returncode == 2 and not done.stderr
    assert answer["code"] == "validation_error" and answer["error"]
    assert answer["next"]["command"].startswith("dot_bridge ") and answer["next"]["command"].endswith(" --help")


def test_every_command_refuses_its_line_in_the_same_form(capsys):
    """One place in the parser answers for all of them, so a new command cannot forget it."""
    lines = list(leaves(cli._build_parser()))
    assert len(lines) > 150
    for words in lines:
        assert cli.main([*words, "--no-such-option=1", "--json"]) == 2, words
        seen = capsys.readouterr()
        answer = json.loads(seen.out)
        assert not seen.err and answer["code"] and answer["error"] and answer["pre_admission"], words
        command = answer["next"]["command"].split()
        assert command[0] == "dot_bridge" and command[-1] == "--help", words
        assert command[1:-1] == list(words)[: len(command) - 2], words


def test_an_argument_that_is_refused_later_has_a_next_step_too(tmp_path):
    done = launch(tmp_path, "gateway", "status", "--port", "-1", "--json")
    answer = json.loads(done.stdout)
    assert done.returncode == 1 and answer["code"] == "validation_error"
    assert answer["next"] == {"command": "dot_bridge gateway --help"}
    done = launch(tmp_path, "gateway", "status", "--profile", "missing", "--json")
    answer = json.loads(done.stdout)
    assert done.returncode == 1 and answer["code"] == "profile_isolation_error"
    assert answer["next"] == {"command": "dot_bridge profiles"}


def test_the_words_for_a_person_stay(tmp_path):
    done = launch(tmp_path, "gateway", "status", "--port", "nope")
    assert done.returncode == 2 and not done.stdout and "usage: dot_bridge gateway" in done.stderr
    assert done.stderr.count("Rejected value 'nope'. No work was admitted.") == 1


def test_json_behind_the_dashes_belongs_to_the_command_of_the_user(tmp_path):
    done = launch(tmp_path, "compute", "ssh", "--bad", "one", "--", "tool", "--json")
    assert done.returncode == 2 and not done.stdout and "--bad" in done.stderr


def test_a_refused_feed_tells_its_reader(tmp_path):
    done = launch(tmp_path, "events", "--until", "nonsense", "--json")
    answer = json.loads(done.stdout)
    assert done.returncode == 1 and answer["code"] == "validation_error"
    assert answer["next"] == {"command": "dot_bridge events --help"}
    assert json.loads(done.stderr)["code"] == "validation_error"  # Where it was up to 0.2.5.


def test_stdout_of_the_feed_has_events_only(tmp_path, capsys):
    """An expired cursor is the end of a reader that did nothing wrong. Its stdout gets no line that is no event."""
    from dot_bridge import events

    events.publish(tmp_path, "machine.back", "unit")
    events._flush(5)
    home = ["events", "--codex-home", str(tmp_path), "--json"]
    assert events.quick(home) == 0
    cursor = json.loads(capsys.readouterr().out)["cursor"]
    events.journal(tmp_path).unlink()
    assert events.quick([*home, "--since", cursor]) == 1
    seen = capsys.readouterr()
    assert not seen.out and json.loads(seen.err)["code"] == "validation_error"
