# SPDX-License-Identifier: 0BSD
"""What a program without a person reads: one JSON object, a stable code and the next step. It never reads the words."""

import argparse
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from contextlib import contextmanager, suppress
from types import SimpleNamespace

import pytest
from ports import free_port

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
        command = answer["next"]["command"].replace("dot_bridge analytics", f"dot_bridge {words[0]}").split()  # Alias.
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


@pytest.mark.parametrize(
    "line, said",
    [
        ("version --bad", "Unknown option '--bad'. See dot_bridge version --help."),
        ("version --api-key=MARKER", "Unknown option '--api-key=[redacted]'."),
        ("version surplus", "Extra positional argument 'surplus'. See dot_bridge version --help."),
        ("compute status", "HANDLE is missing."),
        ("compute job wait one", "JOB is missing."),
        ("env ls", "PATH is missing."),
        ("env stop", "--worker is missing."),
        ("env", "Add a command, one of docker, start,"),
        ("env docker", "Add a command, one of start, configure."),
        ("compute job", "Add a command, one of start,"),
        ("compute nonsense", "Unknown command 'nonsense'. Use one of up,"),
        ("gateway", "ACTION is missing. Use one of start, status,"),
        ("gateway nonsense", "ACTION takes one of start, status,"),
        ("mcp --tool-set nope", "--tool-set takes one of workers, full, compute. Rejected value 'nope'."),
        ("mcp --tool-set=", "Rejected value ''."),
        ("mcp --max-result-chars 1.5", "--max-result-chars expected int. Rejected value '1.5'."),
        ("mcp --max-result-chars a/b", "Rejected value '[redacted]'."),
    ],
)
def test_the_words_name_what_is_missing_and_what_is_allowed(capsys, line, said):
    assert cli.main([*line.split(), "--json"]) == 2
    text = json.loads(capsys.readouterr().out)["error"]
    assert said in text and "MARKER" not in text and text.endswith(" No work was admitted.")


# --- refusals and partial answers of compute ---


@pytest.mark.parametrize(
    "line, exit_code, code",
    [
        ("status missing", 1, "no_active_record"),
        ("status bad/name", 2, "invalid_handle"),
        ("status", 2, "validation_error"),
        ("status missing --bad", 2, "validation_error"),
        ("status missing --profile nobody", 1, "profile_isolation_error"),
        ("list --offline", 1, "auth_error"),
        ("list", 1, "auth_error"),
        ("extend missing --ttl 1h", 1, "no_active_record"),
        ("extend missing other --ttl 1h", 1, "no_active_record"),
        ("keep missing", 1, "no_active_record"),
        ("quiet missing --until 30m", 1, "no_active_record"),
        ("down missing", 1, "no_active_record"),
        ("down missing other", 1, None),
        ("save missing saved", 1, "no_active_record"),
        ("checkpoint missing", 1, "no_active_record"),
        ("reap missing", 1, "no_active_record"),
        ("repair missing", 1, None),
        ("grow missing 80", 1, None),
        ("guest restart missing", 1, None),
        ("ssh missing -- true", 1, None),
        ("attach missing", 1, None),
        ("job list missing", 1, None),
        ("job start missing -- true", 1, None),
        ("job wait missing build", 1, None),
        ("copy missing.dbr:/workspace/a here", 1, None),
        ("share missing --to bob", 1, None),
        ("group missing --join team", 1, None),
        ("check missing", 1, None),
        ("measure missing", 1, None),
        ("unsaved missing", 1, None),
        ("up dev", 1, None),
        ("up dev other", 1, None),
        ("up dev --count 2", 1, None),
    ],
)
def test_every_refusal_of_compute_has_a_code(tmp_path, line, exit_code, code):
    words, dashes, rest = line.partition(" -- ")
    done = launch(tmp_path, "compute", *words.split(), "--json", *(["--", *rest.split()] if dashes else []))
    answer = json.loads(done.stdout)
    assert done.returncode == exit_code, answer
    assert isinstance(answer["code"], str) and answer["code"].replace("_", "").isalnum(), answer
    if code:
        assert answer["code"] == code
    if isinstance(answer.get("reason"), str) and answer.get("state") == "refused":
        assert answer["code"] == answer["reason"]


def test_the_ssh_settings_are_json_without_a_file_too(tmp_path):
    """--json printed the settings as they are, and a program failed at the first letter."""
    said = launch(tmp_path, "compute", "ssh-config", "--json")
    answer = json.loads(said.stdout)
    assert said.returncode == 0 and answer["hosts"] == [] and answer["route"] == "auto"
    assert (
        answer["config"].startswith("Host *.dbr")
        and answer["config"] == launch(tmp_path, "compute", "ssh-config").stdout
    )


def test_a_list_of_answers_names_each_part_and_the_whole():
    from dot_bridge.compute_errors import PARTIAL, with_codes

    gone = {"name": "a", "state": "refused", "reason": "no_active_record", "exit_code": 1}
    well = {"name": "b", "state": "ready", "reason": "lease_extended", "exit_code": 0}
    report = with_codes({"machines": [dict(gone), dict(well)]}, 1)
    assert [row.get("code") for row in report["machines"]] == ["no_active_record", None]
    assert report["code"] == "no_active_record"
    other = {"name": "c", "reason": "the line broke, see stderr", "exit_code": 1}
    report = with_codes({"receivers": [dict(gone), other]}, 1, "copy")
    assert other["code"] == "copy_failed" and report["code"] == PARTIAL
    ended = {"name": "d", "state": "found", "end": {"state": "refused", "reason": "lease_busy", "detail": "-"}}
    report = with_codes({"schema": "compute-down/1", "state": "pending", "machines": [ended]}, 1, "down")
    assert ended["end"]["code"] == "lease_busy" and report["code"]


def test_a_code_never_takes_the_place_of_another_field():
    from dot_bridge.compute_errors import with_codes

    assert with_codes({"state": "ready", "reason": "ready"}, 0) == {"state": "ready", "reason": "ready"}
    # The command of the user failed on the machine. The bridge refused nothing.
    assert "code" not in with_codes({"job": {"state": "ended", "exit_code": 3}}, 3, "job")
    assert (
        "code" not in with_codes({"machines": [{"name": "a", "exit_code": 3, "stdout": ""}]}, 0, "each")["machines"][0]
    )
    setup = {"state": "ready", "reason": "ready", "setup": {"state": "ended", "exit_code": 2}}
    assert with_codes(setup, 1, "up")["code"] == "setup_failed" and setup["reason"] == "ready"
    short = {"state": "degraded", "reason": "short_grant", "code": "short_grant"}
    assert with_codes(dict(short), 1) == short
    assert with_codes({"state": "partial", "path": "-"}, 2, "save")["code"] == "save_partial"
    assert with_codes("a table", 1) == "a table"


def test_a_copy_that_lost_its_line_says_so_in_json(monkeypatch):
    """It ended with 75 and an empty stdout."""
    from contextlib import nullcontext

    from dot_bridge import compute_copy

    monkeypatch.setattr(compute_copy, "endpoint", lambda *a: SimpleNamespace(kind="ssh", host="h", path="/a"))
    monkeypatch.setattr(compute_copy, "routes", lambda *a, **kw: nullcontext((["ssh"], None)))
    monkeypatch.setattr(compute_copy, "one", lambda *a, **kw: (None, 75))
    args = SimpleNamespace(source="h:/a", destination="k:/b", copy_to=[], as_json=True, streams=1, via=None)
    args.replacement_copy = None
    report, code = compute_copy.command(None, args)
    assert code == 75 and report["reason"] == "connection_lost"
    args.as_json = False
    assert compute_copy.command(None, args) == (None, 75)


def test_a_preview_that_went_well_has_no_code():
    from dot_bridge.compute_errors import with_codes

    row = {"schema": "compute/1", "state": "pending", "reason": "would_recheck"}
    assert "code" not in with_codes(dict(row), 0, "reap")
    assert "code" not in with_codes({"state": "observed", "results": [dict(row)]}, 0, "reap")["results"][0]
    assert with_codes(dict(row), 1, "reap")["code"] == "would_recheck"


# --- options of the servers ---


@pytest.mark.parametrize(
    "line, code, said",
    [
        ("mcp --max-wait-seconds 0", "validation_error", "--max-wait-seconds must be from 1 to 120, not 0."),
        (
            "mcp --max-result-chars 100001",
            "validation_error",
            "--max-result-chars must be from 1 to 100000, not 100001.",
        ),
        (
            "mcp --result-root @file",
            "result_file_refused",
            "--result-root: @file is no folder. Name an existing folder.",
        ),
        ("mcp --result-root @file-no", "result_file_refused", "--result-root: @file-no does not exist."),
        ("serve --token-file @folder", "validation_error", "The token file is a folder: "),
        ("mcp --profiles nobody", "validation_error", "dot_bridge profiles lists them."),
        ("profiles --config @file-no", "validation_error", "Correct --config or CG_PROFILES_CONFIG"),
    ],
)
def test_a_server_that_cannot_start_names_its_option(tmp_path, line, code, said):
    (tmp_path / "file").write_text("x")
    place = {"@file": str(tmp_path / "file"), "@folder": str(tmp_path)}
    for word, path in place.items():
        line, said = line.replace(word, path), said.replace(word, path)
    done = launch(tmp_path, *line.split(), "--json")
    answer = json.loads(done.stdout)
    assert done.returncode == 1 and answer["code"] == code and said in answer["error"]
    assert answer["next"]["command"].startswith("dot_bridge ")


def test_a_wrong_folder_for_files_stops_no_server(tmp_path):
    """It started up to 0.2.5, too, and workers need no folder. Now it says what will not work."""
    (tmp_path / "file").write_text("x")
    done = launch(tmp_path, "mcp", "--allowed-file-root", str(tmp_path / "file"))
    first, last = done.stderr.splitlines()
    assert done.returncode == 0 and "is no folder. The file tools refuse until it is a folder." in first
    assert last == "MCP server closed: standard input reached EOF."


@contextmanager
def serving(tmp_path, *more, stdout=subprocess.PIPE):
    """A real server without a sign-in on a port that it chooses, and its first line on stdout if that is a pipe."""
    (tmp_path / "token").write_text("made-up-for-this-test")
    (tmp_path / "home/codex").mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("DOT_BRIDGE_", "CG_PROFILE", "CODEX_"))}
    env.update(HOME=str(tmp_path / "home"), USERPROFILE=str(tmp_path / "home"), CODEX_HOME=str(tmp_path / "home/codex"))
    words = ["serve", "--json", "--token-file", str(tmp_path / "token"), *more]
    server = subprocess.Popen(
        [sys.executable, "-m", "dot_bridge", *words], stdout=stdout, stderr=subprocess.DEVNULL, env=env
    )
    limit = threading.Timer(90, server.kill)  # A server without the line would leave this waiting for ever.
    limit.start()
    try:
        yield server, json.loads(server.stdout.readline()) if server.stdout else None
    finally:
        limit.cancel()
        server.terminate()
        try:
            server.wait(30)
        finally:
            server.kill()
            if server.stdout:
                server.stdout.close()


def healthy(url, within=60):
    """The server answers, at the latest after `within` seconds."""
    ask = urllib.request.Request(url + "/healthz", headers={"Authorization": "Bearer made-up-for-this-test"})
    end = time.monotonic() + within
    while True:
        try:
            with urllib.request.urlopen(ask, timeout=20) as answer:
                return answer.status == 200
        except OSError:
            if time.monotonic() > end:
                return False
            time.sleep(0.1)


@pytest.mark.parametrize("more", [[], ["--force-plane", "echo"]])
def test_a_server_tells_its_port_as_json(tmp_path, more):
    """With --port 0 a program had to read a sentence on stderr, and the two servers had different ones."""
    with serving(tmp_path, "--port", "0", *more) as (_, said):
        assert said["status"] == "listening" and said["url"].endswith(f":{said['port']}") and said["port"] > 0
        assert healthy(said["url"])


@pytest.mark.skipif(os.name == "nt", reason="POSIX descriptors")
@pytest.mark.parametrize("more", [[], ["--force-plane", "echo"]])
@pytest.mark.parametrize("stdout", ["nobody reads", "full", "held"])
def test_a_server_lives_without_a_reader_of_its_line(tmp_path, stdout, more):
    """The line is a service for the program that started it, and no reason to end or to stand still."""
    if stdout == "full":
        place = held = os.open("/dev/full", os.O_WRONLY)
    else:
        held, place = os.pipe()
        if stdout == "nobody reads":
            os.close(held)
            held = place
        else:  # A pipe that takes no byte more, and a reader that takes none out.
            os.set_blocking(place, False)
            with suppress(BlockingIOError):
                while True:
                    os.write(place, b"x" * 4096)
            os.set_blocking(place, True)
    port = free_port()
    try:
        with serving(tmp_path, "--port", str(port), *more, stdout=place) as (server, _):
            assert healthy(f"http://127.0.0.1:{port}") and server.poll() is None
    finally:
        for number in {place, held}:
            os.close(number)


def test_a_graceful_restart_needs_no_reader_of_the_line(tmp_path):
    """The program read the port and closed the pipe. Each later process of the server says the line again."""
    from dot_bridge.gateway_restart import request_restart

    with serving(tmp_path, "--port", "0") as (server, said):
        server.stdout.close()
        assert healthy(said["url"])
        marker = tmp_path / f"home/codex/.dot_bridge/restart-{said['port']}.json"
        end = time.monotonic() + 60
        while not marker.exists() and time.monotonic() < end:
            time.sleep(0.05)
        assert request_restart(tmp_path / "home/codex", said["port"])["restarted"]
        assert healthy(said["url"]) and server.poll() is None


def test_the_address_of_a_server_is_a_url(monkeypatch):
    reader, writer = os.pipe()
    monkeypatch.setattr(sys, "stdout", os.fdopen(writer, "w"))
    try:
        for host, url in (("::1", "http://[::1]:7"), ("127.0.0.1", "http://127.0.0.1:7")):
            cli.tell_listening(host, 7)
            assert json.loads(os.read(reader, 4096))["url"] == url
    finally:
        sys.stdout.close()
        os.close(reader)


@pytest.mark.parametrize("option, code", [("--allowed-file-root", None), ("--mcp-result-root", "result_file_refused")])
def test_a_gateway_with_a_wrong_folder(tmp_path, option, code):
    (tmp_path / "file").write_text("x")
    if code:
        (tmp_path / "token").write_text("made-up-for-this-test")
        words = ["--port", "0", "--token-file", str(tmp_path / "token"), option, str(tmp_path / "file")]
        done = launch(tmp_path, "serve", *words, "--json")
        answer = json.loads(done.stdout)
        assert done.returncode == 1 and answer["code"] == code and option in answer["error"]
    else:
        with serving(tmp_path, "--port", "0", option, str(tmp_path / "file")) as (_, said):
            assert healthy(said["url"])


# --- answers that left out the one thing that mattered ---


def test_a_missing_home_is_not_an_empty_one(tmp_path):
    done = launch(tmp_path, "--codex-home", str(tmp_path / "absent"), "status", "--json")
    answer = json.loads(done.stdout)
    assert done.returncode == 0 and answer["profile_home"] == "missing" and "post-install" in answer["next_command"]
    assert not (tmp_path / "absent").exists()
    answer = json.loads(launch(tmp_path, "status", "--json").stdout)
    assert "profile_home" not in answer
    # The requests of a gateway are not in any of the three diagnostic files.
    assert answer["gateway_access_log_file"].endswith("gateway-access.jsonl")


def test_a_watcher_names_the_file_that_is_not_there(tmp_path):
    (tmp_path / "one.jsonl").write_text("")
    done = launch(tmp_path, "watch-codex", str(tmp_path / "one.jsonl"), str(tmp_path / "two.jsonl"), "--once", "--json")
    answer = json.loads(done.stdout)
    assert done.returncode == 1 and "two.jsonl" in answer["error"] and "one.jsonl" not in answer["error"]
