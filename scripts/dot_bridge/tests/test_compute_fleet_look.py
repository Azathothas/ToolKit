# SPDX-License-Identifier: 0BSD
"""What `compute measure`, `compute check`, `compute unsaved` and the end of `compute down` tell about machines."""

import http.server
import io
import json
import os
import subprocess
import sys
import threading
import time

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_lease_locks import live  # noqa: F401
from test_safe_stop import EMPTY, WORK, box  # noqa: F401

from dot_bridge import cli, compute_calls, compute_fleet_end, compute_guest, compute_lifecycle
from dot_bridge import compute_fleet_look as look
from dot_bridge.errors import BridgeError

linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the program runs on the machine")
SEEN = {
    "missing": [],
    "web": {"github": 200, "pypi": 200},
    "docker": {"installed": True, "driver": "vfs"},
    "disk_free_bytes": 60 * 10**9,
    "memory_free_bytes": 30 * 10**9,
    "files": 16384,
    "load": 0.1,
    "machine_id": "m",
    "workspace": "w",
}
PLAIN = {"compute": {"workspace_id": "w"}}
GUEST = {"compute": {"guest_options": {}, "uml_identity": {"machine_id": "m"}}}


# --- the programs, as they run on a machine ---------------------------------------------------------------------------


def program(source, *args, home, **env):
    env = {"PATH": os.environ["PATH"], "HOME": str(home), **env}
    argv = [sys.executable, "-IB", "-c", source, *args]
    done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return done.stdout


@linux
def test_the_measurement_runs_twice_on_all_processors(tmp_path):
    source = look.SPEED.replace("range(6000)", "range(200)").replace("range(6000000)", "range(200000)")
    assert source != look.SPEED
    speed = look.read_speed(program(source, home=tmp_path))
    assert len(speed["rounds"]) == 2 and speed["cpus"] <= len(os.sched_getaffinity(0)) and speed["boot"]
    assert speed["disk_mb_s"] is None or speed["disk_mb_s"] > 0
    assert not list(tmp_path.iterdir())


@linux
def test_the_check_tells_what_is_missing_and_which_way_is_closed(tmp_path):
    class Answer(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Answer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    web = {"github": f"http://127.0.0.1:{server.server_port}/", "pypi": "http://127.0.0.1:9/"}
    asked = json.dumps({"tools": ["sh", "no-such-program"], "web": web})
    try:
        seen = json.loads(program(look.CHECK, asked, home=tmp_path))
    finally:
        server.shutdown()
    assert seen["missing"] == ["no-such-program"] and seen["web"]["github"] == 204
    assert isinstance(seen["web"]["pypi"], str) and seen["files"] and seen["disk_free_bytes"] > 0
    faults = look.judge({"compute": {}}, seen, ["sh"])
    assert any("missing: no-such-program" in text for text in faults) and any("no way to pypi" in t for t in faults)


@linux
def test_the_look_before_the_end_names_containers_volumes_and_large_new_files(tmp_path):
    home, bin_, volume = tmp_path / "home", tmp_path / "bin", tmp_path / "volume"
    for path in (home / "etl", home / ".cache", bin_, volume):
        path.mkdir(parents=True)
    key = home / ".local/state/dot-bridge-cloud-worker/leases" / HANDLE / "host"
    key.parent.mkdir(parents=True)
    key.write_text("key")
    old, now = time.time() - 9000, time.time()
    (home / "etl/results.tar").write_bytes(b"x" * 21_000_000)
    (home / ".cache/wheel").write_bytes(b"x" * 21_000_000)
    os.utime(key, (now - 60, now - 60))
    os.utime(home / "etl/results.tar", (old, old))  # Unpacked with its old date: its place here is new all the same.
    (volume / "db").write_bytes(b"x" * 300_000)
    docker = bin_ / "docker"
    docker.write_text(
        "#!/bin/sh\ncase \"$1 $2\" in 'ps --format') echo 'web (nginx)';; 'volume ls') echo pgdata;; "
        f"*) printf 'pgdata\\t{volume}\\n';; esac\n"
    )
    docker.chmod(0o755)
    path = f"{bin_}:{os.environ['PATH']}"
    found = json.loads(program(compute_fleet_end.HOLDINGS, HANDLE, "30", home=home, PATH=path))
    assert "web (nginx)" in found["containers"] and ["pgdata"] == [name for name, _ in found["volumes"]][:1]
    assert found["volumes"][0][1] >= 300_000
    names = [name for name, _ in found["files"]]
    assert str(home / "etl/results.tar") in names and not any(".cache" in name for name in names)


# --- how the answers are read -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    ["", "[]", "{}", '{"rounds":[1],"cpus":4}', '{"rounds":[0,1],"cpus":4}', '{"rounds":[1,1],"cpus":0}'],
)
def test_a_senseless_speed_is_none(answer):
    with pytest.raises((ValueError, TypeError, KeyError)):
        look.read_speed(answer)


def test_processors_have_short_names():
    assert look.processor("INTEL(R) XEON(R) PLATINUM 8573C") == "Intel Xeon Platinum 8573C"
    assert look.processor("AMD EPYC 9V74 80-Core Processor") == "AMD EPYC 9V74 80-Core"
    assert look.processor("UML") is None and look.processor(None) is None and "\x1b" not in look.processor("a\x1bb")


def test_slow_is_a_word_about_the_machines_of_the_same_call():
    speeds = {"a": {"seconds": 1.0}, "b": {"seconds": 1.1}, "c": {"seconds": 4.0}, "d": None}
    ratio = look.compare(speeds)
    assert ratio["c"] > look.SLOW > ratio["b"] and "d" not in ratio and look.compare({"a": None}) == {}
    assert look.compare({"a": {"seconds": 40.0}}) == {"a": 1.0}


@pytest.mark.parametrize(
    "row,changed,words",
    [
        (PLAIN, {}, None),
        (GUEST, {}, None),
        ({"compute": {}}, {"workspace": None}, None),  # Nothing was noted to compare with.
        (PLAIN, {"workspace": None}, "NEW DISK: everything that was on it is gone"),
        (GUEST, {"machine_id": "n"}, "NEW DISK"),
        (PLAIN, {"missing": ["git", "jq"]}, "missing: git, jq"),
        (PLAIN, {"disk_free_bytes": 10**9}, "only 1.0 GB of disk free"),
        (PLAIN, {"memory_free_bytes": 10**8}, "only 0.1 GB of memory free"),
        (PLAIN, {"files": 256}, "only 256 open files"),
        (PLAIN, {"files": -1}, None),
        (PLAIN, {"web": {"github": 200}}, "no way to pypi: no answer"),
        (PLAIN, {"web": {"github": 503, "pypi": 200}}, "no way to github: 503"),
        (PLAIN, {"docker": {"installed": True, "why": "permission denied"}}, "docker does not answer: permission"),
        (PLAIN, {"docker": {"installed": False}}, None),  # The image of a plain lease need not have it.
        (GUEST, {"docker": {"installed": False}}, "missing: docker"),
    ],
)
def test_the_faults_of_a_machine(row, changed, words):
    faults = look.judge(row, {**SEEN, **changed}, ["git"])
    assert (faults == []) if words is None else (len(faults) == 1 and words in faults[0]), faults


# --- the commands -----------------------------------------------------------------------------------------------------


@pytest.fixture
def ask(box, monkeypatch):  # noqa: F811
    """The machine `dev` of `box`, and the command line."""
    box.login = {"exit_code": 0, "stdout": json.dumps(SEEN)}
    box.logins = []

    def run(manager, handle, argv, **options):
        box.logins.append(argv)
        if isinstance(box.login, Exception):
            raise box.login
        return box.login, 0

    monkeypatch.setattr(compute_calls, "run", run)
    box.run = lambda *argv: cli.main(["--codex-home", str(box.m.home), "compute", *argv])
    return box


def test_measure_keeps_the_speed_in_the_record(ask, capsys):
    found = dict(rounds=[0.7, 0.8], disks=[900], cpus=4, cpu="AMD EPYC 9V74 80-Core Processor", load=0, boot="b1")
    ask.reply = {"exit_code": 0, "stdout": json.dumps(found)}
    assert ask.run("measure", "dev") == 0
    speed = ask.m.record(HANDLE)["compute"]["speed"]
    assert (speed["seconds"], speed["boot"], speed["cpu"]) == (0.75, "b1", "AMD EPYC 9V74 80-Core")
    text = capsys.readouterr().out
    assert "0.75 s x1.0" in text and "900 MB/s" in text
    ask.reply = {"exit_code": 1, "stdout": ""}
    assert ask.run("measure", "dev", "--json") == 1
    assert json.loads(capsys.readouterr().out)["machines"][0]["reason"] == "env_command_failed"
    assert ask.m.record(HANDLE)["compute"]["speed"] == speed


def test_the_processor_of_a_guest_is_that_of_its_container(ask, monkeypatch):
    found = dict(rounds=[0.7, 0.8], disks=[], cpus=4, cpu="UML", load=0, boot="b1")
    ask.change(guest_options={})
    monkeypatch.setattr(compute_guest, "direct", lambda *a, **k: {"exit_code": 0, "stdout": json.dumps(found)})
    ask.reply = {"exit_code": 0, "stdout": "model name\t: INTEL(R) XEON(R) PLATINUM 8573C\n"}
    assert look.measure(ask.m, "dev")[1]["cpu"] == "Intel Xeon Platinum 8573C"


def test_check_is_good_only_if_all_are_good(ask, capsys):
    assert ask.run("check") == 0  # Without a name: every running lease of the profile.
    out = capsys.readouterr().out
    assert out.splitlines()[1].split()[:2] == ["dev", "yes"] and "1 of 1 are good." in out
    assert json.loads(ask.logins[0][-1])["tools"] == list(look.TOOLS)
    ask.login = {"exit_code": 0, "stdout": json.dumps({**SEEN, "missing": ["node"]})}
    assert ask.run("check", "dev", "--tools", "node,git", "--json") == 1
    report = json.loads(capsys.readouterr().out)
    assert not report["good"] and report["machines"][0]["faults"] == ["missing: node"]
    assert json.loads(ask.logins[1][-1])["tools"] == ["node", "git"]


@pytest.mark.parametrize(
    "login,words",
    [
        (BridgeError("The lease is repaired now.", code="lease_busy"), "no login: The lease is repaired now."),
        ({"exit_code": 255, "stderr": "timed out", "transport_failure": True}, "no login: timed out"),
        ({"reason": "lease_restarted", "detail": "It restarted."}, "no login: It restarted."),
        ({"exit_code": 127, "stdout": ""}, "python3 is missing"),
        ({"exit_code": 0, "stdout": "welcome"}, "did not finish"),
        ({"exit_code": 0, "stdout": "{}"}, "did not finish"),
    ],
)
def test_a_machine_that_cannot_be_checked_is_not_good(ask, capsys, login, words):
    ask.login = login
    assert ask.run("check", "dev") == 1
    out = capsys.readouterr().out
    assert words in out and "Not good: dev." in out


def test_a_new_disk_that_the_timer_found_needs_no_login(ask, monkeypatch, capsys):
    def found(member):
        raise BridgeError("NEW DISK: everything that was on it is gone.", code="environment_replaced")

    monkeypatch.setattr("dot_bridge.compute_session.require_same_disk", found, raising=False)
    assert ask.run("check", "dev") == 1 and not ask.logins
    assert "NEW DISK" in capsys.readouterr().out
    assert compute_fleet_end.remains(ask.m, "dev")["state"] == "gone" and not ask.asked


HELD = {
    "containers": ["web (nginx)"],
    "volumes": [["pgdata", 2_000_000]],
    "files": [["/home/agent/etl.tar", 4_900_000_000]],
    "large_files": 1,
    "missed": [],
}


def answers(held, work):
    def reply(env, argv, **options):
        return {"exit_code": 0, "stdout": json.dumps(held if compute_fleet_end.HOLDINGS in argv else work)}

    return reply


def test_unsaved_shows_one_table_and_ends_nothing(ask, capsys):
    ask.m.service.execute.side_effect = answers(HELD, WORK)
    assert ask.run("unsaved", "dev") == 0 and not ask.stopped
    out = capsys.readouterr().out
    for words in ("3 files, 2 commits, 1 stash", "3.4 GB", "runs web (nginx)", "volume pgdata 2.0 MB"):
        assert words in out
    assert "/home/agent/etl.tar 4.9 GB" in out


def test_unsaved_says_when_it_does_not_know(ask, capsys):
    ask.m.service.execute.side_effect = answers("x", "x")
    assert ask.run("unsaved") == 1 and "is unknown, because" in capsys.readouterr().out


def test_down_says_at_the_end_what_was_not_saved(ask, capsys):
    home = {
        **EMPTY,
        "data": [dict(path="/user/etl", files=12, bytes=80_000_000), dict(path="/user/n", files=1, bytes=10_000_000)],
    }
    ask.reply = {"exit_code": 0, "stdout": json.dumps(home)}
    assert ask.main("--yes") == 0 and ask.stopped
    out, err = capsys.readouterr()
    words = "NOT saved, and gone with the machine: 90.0 MB in /user (13 files, largest: etl 80.0 MB, n 10.0 MB)."
    assert words in err and json.loads(out)["not_saved"] == words


def test_down_says_after_a_yes_at_the_terminal_what_was_lost(ask, monkeypatch, capsys):
    keyboard = io.StringIO("y\n")
    keyboard.isatty = lambda: True
    monkeypatch.setattr(sys, "stdin", keyboard)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True, raising=False)
    assert ask.main() == 0
    assert "3.4 GB in /workspace" in json.loads(capsys.readouterr().out)["not_saved"]


def test_down_with_nothing_left_says_nothing(ask, capsys):
    ask.reply = {"exit_code": 0, "stdout": json.dumps(EMPTY)}
    assert ask.main("--yes") == 0 and "not_saved" not in json.loads(capsys.readouterr().out)


@pytest.fixture
def two(ask, monkeypatch):
    """Two machines. The ends are counted by the stand-in of `box`."""
    monkeypatch.setattr(compute_fleet_end.fleet_look, "named", lambda manager, names: list(names))
    ask.left = {"dev": {"state": "empty"}, "web": {"state": "empty"}}
    monkeypatch.setattr(compute_fleet_end, "remains", lambda manager, name, **options: dict(ask.left[name]))
    monkeypatch.setattr("dot_bridge.compute_share.tell_before_end", lambda *a: None)
    return ask


def test_down_of_several_asks_once_and_ends_none_without_an_answer(two, capsys):
    two.left["web"] = {"state": "found", "unsaved": WORK, "holdings": HELD}
    assert two.run("down", "dev", "web") == 1 and not two.stopped
    out, err = capsys.readouterr()
    report = json.loads(out)
    assert report["reason"] == "unsaved_work" and "because of web" in report["detail"] and "etl.tar" in err
    assert two.run("down", "dev", "web", "--yes") == 0 and sorted(name for name, _ in two.stopped) == ["dev", "web"]
    out, err = capsys.readouterr()
    rows = {row["name"]: row for row in json.loads(out)["machines"]}
    assert "NOT saved" in rows["web"]["not_saved"] and "not_saved" not in rows["dev"] and "2 of 2 machines ended" in err


def test_down_of_several_needs_no_question_when_nothing_is_left(two):
    assert two.run("down", "dev", "web", "--skip-copy") == 0
    assert sorted(two.stopped) == [("dev", {"skip_copy": True}), ("web", {"skip_copy": True})]


def test_one_end_that_fails_hides_no_other(two, monkeypatch, capsys):
    done = compute_lifecycle.down

    def down(manager, name, progress, **options):
        if name == "dev":
            raise BridgeError("The service does not answer.", code="upstream_unavailable")
        return done(manager, name, progress, **options)

    monkeypatch.setattr(compute_lifecycle, "down", down)
    assert two.run("down", "dev", "web") == 1 and [name for name, _ in two.stopped] == ["web"]
    ends = {row["name"]: row["end"] for row in json.loads(capsys.readouterr().out)["machines"]}
    assert ends["dev"]["reason"] == "upstream_unavailable" and ends["web"]["state"] == "released"


def test_side_by_side_keeps_every_result_and_its_limit():
    now, most, guard = [0], [0], threading.Lock()

    def call(item):
        with guard:
            now[0] += 1
            most[0] = max(most[0], now[0])
        time.sleep(0.01)
        with guard:
            now[0] -= 1
        if item == 3:
            raise ValueError("three")
        return item * 2

    done = look.side_by_side(call, range(20), 5)
    assert len(done) == 20 and done[4] == 8 and isinstance(done[3], ValueError) and most[0] <= 5
    assert look.side_by_side(call, [], 5) == {}
