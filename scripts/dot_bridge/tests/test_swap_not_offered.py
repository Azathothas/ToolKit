# SPDX-License-Identifier: 0BSD
"""Check the released gate and the fallback when replacement is disabled."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from dot_bridge import cli, compute_copy, compute_replace, compute_replace_gate as gate, compute_replace_plan

FORMS = [
    ["dev"],
    ["dev", "--dry-run"],
    ["dev", "--yes"],
    ["dev", "--end-old", "--yes"],
    ["--unfit"],
    ["--unfit", "--yes"],
    ["dev", "--trial", "check.sh", "--input", "a", "--expect", "out", "--yes"],
    ["--help"],
    [],
]


@pytest.fixture
def untouched(tmp_path, monkeypatch):
    """A home without anything, and an error for everything that would look at a lease."""

    monkeypatch.setattr(gate, "OFFERED", False)

    def never(*args, **options):
        raise AssertionError("a closed command looked at something")

    monkeypatch.setattr(compute_replace, "snapshot", never)
    monkeypatch.setattr(compute_replace, "Plan", never)
    monkeypatch.setattr(cli, "resolve_profile", never)
    before = sorted(tmp_path.rglob("*"))
    yield
    assert sorted(tmp_path.rglob("*")) == before


def printed(name=None, profile=()):
    return [compute_copy.command_text(words) for _, words in gate.steps(name, profile)]


@pytest.mark.parametrize("words", FORMS, ids=" ".join)
@pytest.mark.parametrize("as_json", [False, True])
def test_every_form_is_refused_before_anything_is_read(untouched, capsys, words, as_json):
    argv = ["compute", "replace", *words] if not as_json else ["--json", "compute", "replace", *words]
    assert cli.main(argv) == 2
    out, err = capsys.readouterr()
    commands = printed("dev" if "dev" in words else None)
    if as_json:
        report = json.loads(out)
        assert report["code"] == gate.CODE == "not_in_this_version" and report["steps"] == commands
        text = report["error"]
    else:
        assert not out
        text = err
    # A person, or a program, takes each command as it stands: whole, on a line of its own, with the name filled in.
    assert [line for line in text.splitlines() if line.startswith("dot_bridge compute")] == commands
    assert "not in this version" in text and ("NAME" in text) == ("dev" not in words)
    assert "only when tar has reported no error" in text and "as much free room as the workspace" in text


@pytest.mark.parametrize("shell", [{}, {"MSYSTEM": "MINGW64"}], ids=["any shell", "Git Bash"])
def test_a_real_process_refuses_without_a_traceback(tmp_path, shell):
    """Under Git Bash another parser reads the words before main() does."""
    home = tmp_path / "home"
    closed = "from dot_bridge import compute_replace_gate as g; g.OFFERED=False; import runpy; runpy.run_module('dot_bridge',run_name='__main__')"
    argv = [sys.executable, "-c", closed, "--codex-home", str(home), "compute", "replace", "dev", "--yes"]
    done = subprocess.run(argv, env={**os.environ, **shell}, capture_output=True, text=True, timeout=60)
    assert done.returncode == 2 and not done.stdout and "Traceback" not in done.stderr and not home.exists()
    assert done.stderr.splitlines()[-1] == printed("dev", ["--codex-home", str(home)])[-1]


@pytest.mark.parametrize(
    "before, after, name, profile",
    [
        ([], ["--profile", "work", "dev"], "dev", ["--profile", "work"]),
        (["--profile", "work"], ["dev", "--yes"], "dev", ["--profile", "work"]),
        ([], ["--profile=work", "dev"], "dev", ["--profile", "work"]),
        ([], ["--log-level", "debug", "my-dev"], "my-dev", []),
        ([], ["--address-family", "4", "--trial", "check.sh", "--input", "data", "box.dbr"], "box", []),
        (["--codex-home", "/homes/a b"], ["dev"], "dev", ["--codex-home", "/homes/a b"]),
        (
            [],
            ["--config", "mine.json", "--profile", "work", "dev"],
            "dev",
            ["--config", "mine.json", "--profile", "work"],
        ),
        ([], ["env-" + "a" * 32], "env-" + "a" * 32, []),
        # No name is certain in these. The profile still is.
        ([], ["--unfit", "--profile", "work"], "NAME", ["--profile", "work"]),
        ([], ["--profile", "work"], "NAME", ["--profile", "work"]),
        ([], ["--input", "dev"], "NAME", []),
        ([], ["dev", "other"], "NAME", []),
        ([], ["--no-such-option", "work", "dev"], "NAME", []),
        ([], ["$(id)"], "NAME", []),
    ],
)
def test_the_real_parser_says_which_word_is_the_name(untouched, capsys, before, after, name, profile):
    """Seen by a reader: with --profile work dev the last step was compute down work."""
    assert cli.main(["--json", *before, "compute", "replace", *after]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["steps"] == printed(name, profile)
    parser = cli._build_parser()
    for command in gate.steps(name, profile):
        args = parser.parse_args(command[1][1:])  # Each command goes to the profile of the refused one.
        for option, dest in (("--profile", "profile"), ("--codex-home", "codex_home"), ("--config", "cg_config")):
            assert getattr(args, dest) == (profile[profile.index(option) + 1] if option in profile else None)
    assert parser.parse_args(gate.steps(name, profile)[-1][1][1:]).handle == name


@pytest.mark.parametrize("options", [{}, {"dry_run": True}, {"yes": True}, {"yes": True, "end_old": True}])
@pytest.mark.parametrize("target", ["dev", "--unfit", None])
def test_every_other_caller_is_refused_too(untouched, target, options):
    with pytest.raises(gate.NotOffered):
        compute_replace.command(object(), target, **options)


@pytest.mark.parametrize("tool_set", ["compute", "full", "workers"])
def test_no_client_sees_or_can_call_the_tool(untouched, tmp_path, tool_set):
    from dot_bridge.mcp_stdio import McpDispatcher
    from dot_bridge.profiles import ProfileContext

    server = McpDispatcher(ProfileContext("test", tmp_path, "test"), tool_set=tool_set)
    ask = dict(jsonrpc="2.0", id=1)
    listed = server.handle_message(dict(ask, method="tools/list", params={}))["result"]["tools"]
    assert "compute_replace" not in {tool["name"] for tool in listed}
    assert "compute replace" not in json.dumps(listed) and "compute_replace" not in json.dumps(listed)
    params = dict(name="compute_replace", arguments=dict(lease="dev", yes=True))
    reply = server.handle_message(dict(ask, method="tools/call", params=params))
    assert "error" in reply or reply["result"]["isError"]


def test_released_commands_and_guides(capsys):
    assert gate.OFFERED
    with pytest.raises(SystemExit):
        cli.main(["compute", "--help"])
    help_text = capsys.readouterr().out
    assert "replace" in help_text and "clone" not in help_text
    root = Path(__file__).resolve().parents[1]
    skills = root.parents[1] / "skills"
    for path in [root / "README.md", *(skills.glob("*/SKILL.md"))]:
        text = path.read_text(encoding="utf8")
        for word in ("compute clone", "compute_clone", "clone_inventory_failed", "compute-clone-{digest}"):
            assert word not in text, f"{path.name}: {word}"
        if path == root / "README.md" or path.parent.name == "dot-bridge-compute":
            assert "compute replace" in text and "compute_replace" in text and "--end-old" in text


def test_closed_help(monkeypatch, capsys):
    monkeypatch.setattr(gate, "OFFERED", False)
    with pytest.raises(SystemExit):
        cli.main(["compute", "--help"])
    assert "replace" not in capsys.readouterr().out.replace("replaced", "")


def test_an_unfit_machine_is_named_with_the_way_by_hand(monkeypatch):
    monkeypatch.setattr(gate, "OFFERED", False)
    text = compute_replace_plan.notice(
        "dev", {"since": 0, "causes": {"slow": {"seconds": 9.0, "ratio": 2.0, "since": 0}}}
    )
    assert "compute replace" not in text
    assert all(f"dot_bridge compute {word}" in text for word in ("up NEW", "copy", "down dev"))
    guide = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf8")
    assert "The guide has every command under Move your work to another machine." in text
    assert "**Move your work to another machine**" in guide
    assert all(" ".join(words) in guide for words in commands())


def commands():
    return [[word.replace("NEW", "dev-2") for word in words] for _, words in gate.steps("dev")]


def test_the_steps_are_commands_of_today():
    parser = cli._build_parser()
    for program, *words in commands():
        args = parser.parse_args(words)
        assert program == "dot_bridge" and args.command == "compute"
        if args.compute_action == "copy":
            ends = [compute_copy.endpoint(end) for end in (args.source, args.destination)]
            assert [(end.kind, end.host) for end in ends] == [("lease", "dev.dbr"), ("lease", "dev-2.dbr")]
    assert [words[2] for words in commands()] == ["up", "ssh", "copy", "ssh", "ssh", "down"]


def test_what_belongs_to_one_machine_is_left_out():
    from dot_bridge.guest_kit.save_rules import RUNTIME_WORK

    left_out = {w.removeprefix("--exclude=./") for w in commands()[1] if w.startswith("--exclude=")}
    assert left_out == set(RUNTIME_WORK)


@pytest.mark.skipif(sys.platform == "win32", reason="Runs on a Linux lease")
def test_the_steps_carry_links_and_programs_and_leave_the_mark_of_the_new_disk(tmp_path):
    """compute copy takes no links and drops executable bits. The mark of the old disk would make the new one unknown."""
    old, new, file = tmp_path / "old", tmp_path / "new", tmp_path / "work.tar"
    for root in (old, new):
        root.mkdir()
        (root / ".dot-bridge-lease").write_text(root.name)
        (root / "compute-guest-in").mkdir()
        (root / "compute-guest-in" / root.name).write_text("")
    (old / "app").mkdir()
    (old / ".env").write_text("hidden")
    (old / "app/run.sh").write_text("#!/bin/sh\n")
    (old / "app/run.sh").chmod(0o755)
    (old / "app/link").symlink_to("run.sh")
    old.chmod(0o755)
    new.chmod(0o700)
    for words, root in ((commands()[1], old), (commands()[3], new)):
        argv = [w.replace("/tmp/dot-bridge-move-dev.tar", str(file)) for w in words[words.index("--") + 1 :]]
        # A machine can have a strict umask. A container with another user must read the files there as before.
        subprocess.run([str(root) if w == "/workspace" else w for w in argv], check=True, umask=0o077)
    assert os.readlink(new / "app/link") == "run.sh" and (new / "app/run.sh").stat().st_mode & 0o777 == 0o755
    assert (new / ".env").read_text() == "hidden" and new.stat().st_mode & 0o777 == 0o700
    assert (new / ".dot-bridge-lease").read_text() == "new" and os.listdir(new / "compute-guest-in") == ["new"]


def test_without_a_replacement_the_end_of_a_lease_reads_only_its_record(tmp_path):
    """compute down asks two questions of the replacement. Without one they make no file and ask no machine."""
    from types import SimpleNamespace

    row = dict(state="running", compute={"alias": "dev"})
    manager = SimpleNamespace(
        home=tmp_path, path=tmp_path / "leases.json", record=lambda h: row, records=lambda: {"h": row}
    )
    said = []
    assert compute_replace.only_copy(manager, "h") is None
    compute_replace.after_end(manager, "h", said.append)
    assert not said and not list(tmp_path.iterdir())


def test_named_journals_follow_the_document_gate(monkeypatch):
    from dot_bridge import docs, registry

    names = [n for n in registry.FILES if n.startswith("D/env/compute-replace")]
    assert len(names) >= 5
    monkeypatch.setattr(gate, "OFFERED", False)
    assert not any(docs.printed(n) for n in names)
    monkeypatch.setattr(gate, "OFFERED", True)
    assert all(docs.printed(n) for n in names)


def test_only_offered_operations_publish_their_registry_entries(monkeypatch):
    from dot_bridge import compute_clone, docs, registry

    names = [n for n in (*registry.FILES, *registry.FAILURES) if n.startswith("clone_") or "-clone" in n]
    assert names and not any(map(docs.printed, names))
    monkeypatch.setattr(compute_clone, "OFFERED", True)
    assert all(map(docs.printed, names))
