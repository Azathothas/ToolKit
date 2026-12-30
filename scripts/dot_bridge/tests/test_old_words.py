# SPDX-License-Identifier: 0BSD
"""A command line that an earlier release wrote or documented still works: on a user's disk nobody renames its words."""

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys

import history
import pytest

from dot_bridge import cli, client_entries, install_mcp
from dot_bridge.new_names import COMMANDS

HELLO = json.dumps({"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}) + "\n"
# Every command of a parser with its options: number of values and choices.
DUMP = """import argparse, json, sys
sys.path.insert(0, sys.argv[1])
from dot_bridge import cli
assert cli.__file__.startswith(sys.argv[1]), cli.__file__
def walk(parser, path=()):
    options = {}
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items(): yield from walk(child, (*path, name))
        else:
            for name in action.option_strings or [""]:
                options.setdefault(name, []).append([str(action.nargs), [str(c) for c in action.choices or ()]])
    yield " ".join(path), options
print(json.dumps(dict(walk(cli._build_parser()))))
"""


def parse(*words):
    parser = cli._build_parser(json_errors=True)
    return vars(parser.parse_args(list(words))), parser.old_names


def commands(parser, path=""):
    yield path, parser
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                yield from commands(child, f"{path} {name}".strip())


@pytest.mark.parametrize("release", ["0.1.17", "0.1.18", "0.1.19", "0.1.20", "0.2.0"])
def test_no_word_of_a_release_is_refused(tmp_path, release):
    """Commands, options and choices. A later rename fails here until new_names.py has its old word."""
    source = history.unpack(tmp_path, "dot-bridge-v" + release, "src") / "src"
    argv = [sys.executable, "-B", "-c", DUMP, str(source)]
    old = json.loads(subprocess.run(argv, check=True, capture_output=True, encoding="utf-8", timeout=120).stdout)
    now = dict(commands(cli._build_parser()))
    assert len(old) > 100
    refused = []
    for path, options in old.items():
        words = path.split()
        for size in range(len(words), 0, -1):
            if new := COMMANDS.get(" ".join(words[:size])):
                words = [*new.split(), *words[size:]]
                break
        parser = now.get(" ".join(words))
        if parser is None:
            refused.append(path)
            continue
        for name, shapes in options.items():
            if not name or (path, name) == ("environment", "--action"):  # A word without an option now: SAMPLES.
                continue
            action = parser._option_string_actions.get(name)
            for nargs, choices in shapes:
                if action is None or str(action.nargs) != nargs:
                    refused.append(f"{path} {name}")
                    continue
                for value in choices:
                    try:
                        parser._get_values(action, [value])
                    except argparse.ArgumentError:
                        refused.append(f"{path} {name} {value}")
    assert refused == []


@pytest.mark.parametrize("command", ["mcp", "install-mcp", "setup-profile", "serve"])
@pytest.mark.parametrize("joined", [False, True])
def test_the_old_tool_set_selects_the_new_one(command, joined):
    option = "--mcp-tool-set" if command == "serve" else "--tool-set"
    old, notes = parse(command, *([option + "=agents"] if joined else [option, "agents"]))
    assert old == parse(command, option, "workers")[0]
    assert notes == [f"{option} agents is now {option} workers"]
    assert parse(command, option, "workers")[1] == []


SAMPLES = [
    ("list --json", "dot list --json"),
    (
        "--codex-home /h read --dot Intern --after M --wait 60",
        "--codex-home /h dot read --dot Intern --after M --wait 60",
    ),
    ("watch --dot Intern --route-to-thread T --json", "dot watch --dot Intern --route-to-thread T --json"),
    ("send list --dot Intern", "dot send list --dot Intern"),
    ("runtime pause", "dot runtime pause"),
    ("environment", "dot cloud-computer"),
    ("environment --action wake --dot Intern", "dot cloud-computer wake --dot Intern"),
    ("environment --dot Intern --action=recreate", "dot cloud-computer recreate --dot Intern"),
    ("computer serve", "local-work serve"),
    ("cloudenv pool add 1", "configuration pool add 1"),
    ("cloudenv verify --json", "configuration verify --json"),
    ("compute ls --offline", "compute list --offline"),
    ("workers gc --dry-run", "dot-worker gc --dry-run"),
]


@pytest.mark.parametrize("old, new", SAMPLES)
def test_a_line_of_an_old_script_means_the_same(old, new):
    parsed, notes = parse(*old.split())
    assert parsed == parse(*new.split())[0] and len(notes) == 1


@pytest.mark.parametrize("old, new", COMMANDS.items())
def test_each_old_command_reaches_the_new_one(capsys, old, new):
    texts = []
    for words in (old, new):
        with pytest.raises(SystemExit) as done:
            cli._build_parser().parse_args([*words.split(), "--help"])
        assert not done.value.code
        texts.append(capsys.readouterr().out)
    assert texts[0] == texts[1]


def test_an_old_word_is_one_line_on_stderr(isolated_env, capsys):
    home = isolated_env / "home"
    home.mkdir()
    assert cli.main(["--codex-home", str(home), "--json", "install-mcp", "--tool-set", "agents", "--dry-run"]) == 0
    seen = capsys.readouterr()
    assert "agents" not in json.dumps(json.loads(seen.out)["results"][0]["entry"]["args"])
    (line,) = seen.err.splitlines()
    assert "--tool-set agents is now --tool-set workers" in line


def server(home, *words):
    argv = [sys.executable, "-P", "-m", "dot_bridge", "--codex-home", str(home), "mcp", *words]
    env = {**os.environ, "CODEX_HOME": str(home)}
    return subprocess.run(argv, input=HELLO, capture_output=True, encoding="utf-8", timeout=120, env=env)


def test_a_saved_server_line_answers_and_only_json_is_on_stdout(isolated_env):
    done = server(isolated_env, "--tool-set", "agents", "--allow-codex-credits")
    (reply,) = done.stdout.splitlines()
    assert done.returncode == 0 and json.loads(reply)["result"]["serverInfo"]
    migration, closed = done.stderr.splitlines()
    assert "--tool-set agents is now --tool-set workers" in migration
    assert closed == "MCP server closed: standard input reached EOF."


@pytest.mark.parametrize(
    "words, cause",
    [
        (["--tool-set", "everything"], "--tool-set does not accept 'everything', use workers, full or compute"),
        (["--gone-option"], "unknown option --gone-option"),
        (["--tool-set"], "--tool-set expected one argument"),
        (["--max-wait-seconds", "soon"], "--max-wait-seconds expected"),
        (["surplus"], "extra argument 'surplus'"),
    ],
)
def test_a_server_that_cannot_start_says_it_in_one_line(isolated_env, words, cause):
    """Clients show the end of stderr, if anything. A page of usage hides the cause."""
    done = server(isolated_env, *words)
    assert done.returncode == 2 and done.stdout == ""
    (line,) = done.stderr.splitlines()
    assert line.startswith("dot_bridge mcp cannot start: ") and cause in line
    assert "client entry" in line and len(line) < 220


def test_a_wrong_option_before_the_command_is_named_too(isolated_env):
    err = io.StringIO()
    with contextlib.redirect_stderr(err), pytest.raises(SystemExit) as done:
        cli._build_parser().parse_args(["--gone-option", "mcp"])
    assert done.value.code == 2 and err.getvalue().count("\n") == 1 and "--gone-option" in err.getvalue()


def test_the_page_of_usage_stays_for_other_commands(capsys):
    with pytest.raises(SystemExit):
        cli._build_parser().parse_args(["install-mcp", "--tool-set", "everything"])
    assert capsys.readouterr().err.startswith("usage: ")


def test_doctor_names_the_old_word_and_the_repair(isolated_env, monkeypatch, capsys):
    home = isolated_env / "home"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("CG_PROFILES_CONFIG", str(isolated_env / "profiles.json"))
    install_mcp.update_codex_config(home)
    path = home / "config.toml"
    path.write_text(path.read_text("utf-8").replace('"mcp"', '"mcp", "--tool-set", "agents"'), "utf-8")
    cli.main(["--codex-home", str(home), "--json", "doctor", "--local-only"])
    report = json.loads(capsys.readouterr().out)
    (note,) = [n for n in report["advisories"] if n and "--tool-set agents" in n]
    assert "codex" in note and "--tool-set workers" in note and "dot_bridge update" in note
    assert "does not start" not in note and not any("install-mcp" in n for n in report["issues"])


def test_the_repair_keeps_the_other_options(isolated_env):
    words = ["--codex-home", str(isolated_env), "mcp", "--tool-set", "agents", "--allow-codex-credits"]
    entry = {"command": sys.executable, "args": ["-P", "-m", "dot_bridge", *words], "env": {"KEEP": "1"}}
    row, new = client_entries.examine(entry, sys.executable)
    assert row["action"] == "repair" and row["problem"] is None
    assert new == {**entry, "args": ["-P", "-m", "dot_bridge", *words[:3], "--allow-codex-credits"]}
    (line,) = client_entries.advice({"f": [dict(name="work", **row)]})
    assert "It still starts." in line and "--tool-set workers" in line and "dot_bridge update" in line
