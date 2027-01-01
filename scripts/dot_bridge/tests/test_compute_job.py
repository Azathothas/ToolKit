# SPDX-License-Identifier: 0BSD
"""Long jobs on a leased machine. The first part runs the real program of the machine, the second the side of the PC."""

import base64
import io
import json
import os
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from dot_bridge import cli, compute_calls, compute_job, compute_machine
from dot_bridge.errors import BridgeError, ValidationError

LINUX = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="The program of the machine needs Linux.")
PYTHON = sys.executable


def until(state, seconds=20):
    end = time.monotonic() + seconds
    while not (found := state()):
        assert time.monotonic() < end, "timed out"
        time.sleep(0.05)
    return found


class Machine:
    """A home of its own, and the same command line that goes through SSH."""

    def __init__(self, home):
        self.home, self.mark = home, f"job-test-{home.name}-{os.getpid()}"
        self.env = {"HOME": str(home), "PATH": os.environ["PATH"], "MARK": self.mark}
        self.change = ()

    def argv(self, verb, spec):
        argv = compute_job.remote_argv(verb, {"dir": str(self.home), **spec} if verb == "start" else spec)
        if self.change:
            source = Path(compute_job.__file__).with_name("job_remote.py").read_text(encoding="utf8")
            for old, new in self.change:
                assert old in source
                source = source.replace(old, new)
            argv = [PYTHON, "-IB", "-c", source, *argv[-2:]]
        return [PYTHON, *argv[1:]]

    def __call__(self, verb, **spec):
        done = subprocess.run(self.argv(verb, spec), env=self.env, capture_output=True, text=True, timeout=60)
        assert not done.stderr and done.returncode == 0, done.stderr
        lines = [json.loads(line) for line in done.stdout.splitlines()]
        return lines if verb == "follow" else lines[0]

    def sh(self, script, **spec):
        return self("start", argv=["sh", "-c", script], **spec)

    def text(self, name, **spec):
        return base64.b64decode(self("log", name=name, **spec)["output"]["data"]).decode()

    def state(self, name):
        return self("log", name=name)["job"]

    def ended(self, name):
        return until(lambda: (job := self.state(name))["state"] != "running" and job)

    def folder(self, name):
        return self.home / ".local/state/dot-bridge/jobs" / name

    def left(self):
        """Every process of this machine, the ended ones that nobody collected too."""
        found = []
        for entry in Path("/proc").iterdir():
            if entry.name.isdigit():
                try:
                    if f"MARK={self.mark}".encode() in (entry / "environ").read_bytes():
                        found.append(int(entry.name))
                except OSError:
                    continue
        return found


@pytest.fixture
def machine(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    made = Machine(home)
    yield made
    for pid in made.left():
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


@LINUX
def test_a_job_goes_on_after_the_login_and_keeps_its_output_and_exit_code(machine):
    gate = machine.home / "finish"
    os.mkfifo(gate)
    with gate.open("r+b", buffering=0) as release:
        try:
            job = machine.sh('echo one; read -r line < finish; echo two >&2; echo "$DOT_BRIDGE_JOB $PWD"; exit 7')
            assert (job["name"], job["state"]) == ("job-1", "running")
            assert machine("list")["jobs"][0]["last_line"] in ("one", "")
        finally:
            release.write(b"go\n")
    end = machine.ended("job-1")
    assert (end["state"], end["exit_code"]) == ("ended", 7) and end["bytes"] == len(machine.text("job-1"))
    assert machine.text("job-1") == f"one\ntwo\njob-1 {machine.home}\n"
    assert machine("list")["jobs"][0]["last_line"] == f"job-1 {machine.home}"
    until(lambda: not machine.left())  # The keeper is gone too.
    folder = machine.folder("job-1")
    assert folder.parent.stat().st_mode & 0o777 == 0o700 and {p.stat().st_mode & 0o77 for p in folder.iterdir()} == {0}


@LINUX
def test_a_running_name_is_refused_and_an_ended_one_keeps_its_output(machine):
    machine.sh("sleep 30", name="build")
    refused = machine.sh("echo new", name="build")
    assert refused["code"] == "job_runs" and "'build' already runs" in refused["error"]
    assert machine("stop", name="build")["state"] == "stopped"
    first = machine.sh("echo second", name="build")
    machine.ended("build")
    machine.sh("echo third", name="build")
    machine.ended("build")
    assert machine.text("build") == "third\n" and machine.text("build.2") == "second\n"
    assert machine.state("build.2")["id"] == first["id"] and machine.state("build.1")["state"] == "stopped"
    assert {row["name"] for row in machine("list")["jobs"]} == {"build", "build.1", "build.2"}
    older = machine("follow", name="build", id=first["id"])
    assert older[-1]["job"]["id"] == first["id"] and older[-1]["job"]["name"] == "build"


@LINUX
def test_what_a_job_leaves_in_its_group_ends_with_it_and_nothing_stays_dead(machine):
    machine.sh("sleep 300 & (trap '' TERM; sleep 301) & (sleep 0.1; true) & echo started; exit 0")
    end = machine.ended("job-1")
    assert end["exit_code"] == 0 and end["ended"] - end["started"] < 6
    until(lambda: not machine.left())


@LINUX
def test_a_server_with_a_session_of_its_own_stays_as_the_guide_says(machine):
    wait = 'while [ ! -f "$HOME/finished" ]; do sleep 0.05; done'
    script = (
        f"setsid sh -c 'touch detached; {wait}; touch \"$HOME/server\"' </dev/null >server.log 2>&1 & "
        f'child=$!; ({wait}; touch "$HOME/background") & '
        'while test ! -f detached; do kill -0 "$child" || exit 1; sleep .05; done; echo started'
    )
    machine.sh(script, name="s")
    assert machine.ended("s")["exit_code"] == 0 and machine.text("s") == "started\n"
    (machine.home / "finished").touch()
    until(lambda: (machine.home / "server").exists(), 10)
    until(lambda: not machine.left())
    assert not (machine.home / "background").exists()


@LINUX
def test_stop_ends_a_job_that_ignores_the_friendly_signal(machine):
    machine.change = [("STOP_S = 10", "STOP_S = 0.5")]
    machine.sh("trap '' TERM; echo deaf; while :; do sleep 0.1; done", name="deaf")
    until(lambda: machine.text("deaf") == "deaf\n")
    end = machine("stop", name="deaf")
    assert (end["state"], end["exit_code"], end["signal"]) == ("stopped", 137, 9)
    assert machine("stop", name="deaf")["already"] is True


@LINUX
def test_the_output_is_capped_and_a_reader_learns_what_is_gone(machine):
    machine.change = [("PART_BYTES = 100 << 20", "PART_BYTES = 100_000")]
    machine("start", argv=[PYTHON, "-c", "for n in range(60000): print(f'{n:09d}')"], name="loud")
    end = machine.ended("loud")
    sizes = [p.stat().st_size for p in machine.folder("loud").glob("log-*")]
    assert end["bytes"] == 600_000 and len(sizes) == 2 and max(sizes) <= 100_000
    page = machine("log", name="loud", since=0)["output"]
    assert page["dropped"] == page["at"] == 400_000 and page["end"] == 600_000 and page["next"] == 400_000 + 65536
    tail = machine.text("loud")
    assert tail.endswith("000059999\n") and len(tail.splitlines()[0]) == 9  # It begins with a whole line.


@LINUX
def test_a_restart_and_a_lost_keeper_are_never_called_running_or_done(machine):
    machine.sh("sleep 60", name="a")
    machine.sh("sleep 61", name="b")
    record = machine.folder("a") / "job.json"
    meta = json.loads(record.read_text())
    record.write_text(json.dumps(meta | {"boot": "another"}))
    lost = machine.state("a")
    assert lost["state"] == "lost" and "restarted" in lost["reason"] and "still_runs" not in lost
    meta = json.loads((machine.folder("b") / "job.json").read_text())
    os.kill(meta["keeper"], signal.SIGKILL)
    lost = until(lambda: (job := machine.state("b"))["state"] == "lost" and job)
    assert lost["still_runs"] and "keeper" in lost["reason"]
    assert machine.sh("true", name="b")["code"] == "job_runs"
    assert "still_runs" not in machine("stop", name="b")


@LINUX
def test_follow_goes_on_at_the_byte_where_the_last_connection_stopped(machine):
    machine.sh("for n in 1 2 3 4 5 6 7 8; do echo line $n; sleep 0.2; done; exit 3", name="slow")
    argv = machine.argv("follow", {"name": "slow", "since": 0})
    with subprocess.Popen(argv, env=machine.env, stdout=subprocess.PIPE) as first:
        page = json.loads(first.stdout.readline())["output"]
        first.kill()
    rest = machine("follow", name="slow", since=page["next"])
    said = [page, *(line["output"] for line in rest if "output" in line)]
    assert b"".join(base64.b64decode(p["data"]) for p in said) == b"".join(b"line %d\n" % n for n in range(1, 9))
    assert rest[-1]["job"]["exit_code"] == 3
    assert [set(line) for line in machine("follow", name="slow", output=False)] == [{"job"}]


@LINUX
def test_a_full_disk_costs_output_and_neither_the_exit_code_nor_the_rest_of_the_log(machine):
    full = 'def full():\n    if (Path.home() / "full").exists():\n        raise OSError(28, "No space left")\n\n\n'
    machine.change = [
        ("class Log:", full + "class Log:"),
        ("done = os.write(self.fd, piece)", "done = full() or os.write(self.fd, piece)"),
        ("    stage = path.with_name(", "    full()\n    stage = path.with_name("),
    ]
    script = "echo one; sleep .4; touch $HOME/full; echo two; sleep .4; rm $HOME/full; echo three; sleep .4; "
    machine.sh(script + "touch $HOME/full; exit 4", name="disk")
    lines = machine("follow", name="disk", since=0)
    assert b"".join(base64.b64decode(p["output"]["data"]) for p in lines if "output" in p) == b"one\nthree\n"
    assert (lines[-1]["job"]["state"], lines[-1]["job"]["exit_code"], lines[-1]["job"]["output_lost"]) == (
        "ended",
        4,
        4,
    )
    assert machine("start", argv=["true"], name="more")["code"] in ("not_started", "machine_error")
    (machine.home / "full").unlink()
    until(lambda: not machine.left())


@LINUX
def test_a_watcher_stays_with_its_run_when_the_name_is_used_again(machine):
    first = machine.sh("sleep 1; echo old; exit 5", name="x")
    machine.change = [("        time.sleep(0.25)\n", "        time.sleep(2)\n")]  # It misses the moment of the change.
    argv = machine.argv("follow", {"name": "x", "since": 0, "id": first["id"]})
    with subprocess.Popen(argv, env=machine.env, stdout=subprocess.PIPE) as watcher:
        machine.ended("x")
        second = machine.sh("echo new; sleep 30", name="x")
        said = [json.loads(line) for line in watcher.stdout.read().splitlines()]
    assert second["id"] != first["id"] == said[-1]["job"]["id"] and said[-1]["job"]["exit_code"] == 5
    assert b"".join(base64.b64decode(p["output"]["data"]) for p in said if "output" in p) == b"old\n"
    machine.change = ()
    assert machine("follow", name="x", id=first["id"])[-1]["job"]["exit_code"] == 5
    assert machine("follow", name="x", id="none")[0]["code"] == "another_run"


@LINUX
def test_a_quiet_job_beats_and_a_long_watch_comes_back(machine):
    machine.change = [("BEAT_S = 15", "BEAT_S = 0.3")]
    machine.sh("sleep 30", name="quiet")
    lines = machine("follow", name="quiet", output=False, for_s=1)
    assert lines[-1] == {"again": True} and {"beat": True} in lines


@LINUX
def test_fifty_jobs_at_once_and_only_so_many_ended_ones_stay(machine):
    with ThreadPoolExecutor(16) as pool:
        names = [job["name"] for job in pool.map(lambda n: machine.sh(f"sleep 1; echo {n}; exit {n}"), range(50))]
    assert sorted(names, key=lambda n: int(n[4:])) == [f"job-{n}" for n in range(1, 51)]
    until(lambda: all(job["state"] == "ended" for job in machine("list")["jobs"]), 40)
    jobs = machine("list")["jobs"]
    assert len(jobs) == 50 and sorted(job["exit_code"] for job in jobs) == list(range(50))
    machine.change = [("KEPT_JOBS = 50", "KEPT_JOBS = 5")]
    machine.sh("true")
    assert len(machine("list")["jobs"]) == 6
    until(lambda: not machine.left())


@LINUX
def test_what_cannot_start_says_why_and_leaves_nothing(machine):
    assert "No such file" in machine("start", argv=["no-such-program"])["error"]
    assert machine("start", argv=["true"], dir="/no/such")["code"] == "no_such_folder"
    for name in ("", "../up", "a b", "-x", "x" * 49, "a.1", 7):
        assert machine("start", argv=["true"], name=name)["code"] == "invalid_name", name
    assert machine("log", name="../../x")["code"] == "invalid_name"
    missing = machine("log", name="nobody")
    assert missing["code"] == "no_such_job" and "compute job list" in missing["error"]
    assert "ASCII letter or digit" in machine("start", argv=["true"], name="-x")["error"]
    assert "list" in machine("log", name="../up")["error"]
    assert "--dir" in machine("start", argv=["true"], dir="/no/such")["error"]
    assert "argv" in machine("start", argv=[])["error"]
    assert machine("list")["jobs"] == []


@LINUX
def test_relative_job_directory_is_resolved_before_the_keeper_changes_directory(machine, monkeypatch):
    monkeypatch.chdir(machine.home)
    (machine.home / "project").mkdir()
    job = machine("start", argv=["pwd"], dir="project")
    machine.ended(job["name"])
    assert machine.text(job["name"]).strip() == str(machine.home / "project")


@LINUX
def test_the_look_of_the_timer_names_the_jobs(machine):
    machine.sh("exit 4", name="done")
    machine.ended("done")
    machine.sh("sleep 60", name="busy")
    machine.sh("sleep 60", name="cut")
    record = machine.folder("cut") / "job.json"
    record.write_text(json.dumps(json.loads(record.read_text()) | {"boot": "another"}))
    (machine.folder("cut").parent / "broken").mkdir()
    (machine.folder("broken") / "job.json").write_text("{}")
    argv = [PYTHON, "-IB", "-c", compute_machine.OBSERVE]
    seen = json.loads(subprocess.run(argv, env=machine.env, capture_output=True, check=True, timeout=30).stdout)
    assert sorted(compute_machine.told_jobs(seen["jobs"]).values()) == [
        ["busy", "running"],
        ["cut", "lost"],
        ["done", 4],
    ]


# --- the side of the PC -----------------------------------------------------------------------------------------------


JOB = dict(name="build", id="0011aabb", argv=["make"], dir="/workspace", started=1000.0)
ENDED = dict(JOB, state="ended", exit_code=3, ended=1090.0, bytes=5)


def page(data, at=0, end=None, dropped=0):
    encoded = base64.b64encode(data).decode()
    return dict(at=at, next=at + len(data), end=at + len(data) if end is None else end, dropped=dropped, data=encoded)


@pytest.fixture
def lease(tmp_path, monkeypatch):
    """The login is a stand-in: `answers` has what each one brings, and `asked` what went out."""
    this = SimpleNamespace(
        manager=SimpleNamespace(home=tmp_path, records=lambda **options: {}), answers=[], asked=[], slept=[]
    )

    from dot_bridge import compute_fleet_look

    member = {}

    def change(manager, handle, edit):
        edit(member)
        return {"compute": member}

    monkeypatch.setattr(compute_fleet_look, "change", change)

    def spec(argv):
        assert argv[:4] == ["/usr/bin/python3", "-IB", "-c", compute_job.LOADER]
        return argv[-2], json.loads(base64.b64decode(argv[-1]))

    def run(manager, name, argv, **options):
        this.asked.append(spec(argv))
        if this.asked[-1][0] == "setup_history":
            return dict(handle="h", exit_code=0, stdout=json.dumps({"history": "1" * 32}), stderr=""), 0
        answer = this.answers.pop(0)
        if isinstance(answer, dict) and "refuse" in answer:
            return answer["refuse"], 1
        if isinstance(answer, dict) and "raw" in answer:
            return answer["raw"], 0
        return dict(handle="h", exit_code=0, stdout=json.dumps(answer) + "\n", stderr=""), 0

    def connect(manager, name, argv, route, capture):
        this.asked.append(spec(argv))
        answer = this.answers.pop(0)
        if isinstance(answer, dict):
            return answer["refuse"], 1, None, None
        raw = b"".join(json.dumps(line).encode() + b"\n" for line in answer)
        for at in range(0, len(raw), 7):  # A line can come in pieces.
            capture.sink(raw[at : at + 7])
        return None, 0, SimpleNamespace(returncode=0, sink_error=None), "h"

    monkeypatch.setattr(compute_calls, "run", run)
    monkeypatch.setattr(compute_calls, "_connect", connect)
    this.clock = SimpleNamespace(time=time.time, monotonic=time.monotonic, sleep=this.slept.append)
    monkeypatch.setattr(compute_job, "time", this.clock)

    def job(*words, as_json=False):
        args = cli._build_parser().parse_args(["compute", "job", *words, *(["--json"] if as_json else [])])
        return compute_job.command(this.manager, args)

    this.job = job
    return this


def test_start_sends_the_command_and_says_what_comes_next(lease, capsys):
    lease.answers = [dict(JOB, state="running")] * 2
    assert lease.job("start", "dev", "--name", "build", "--dir", "/x", "--", "make", "-j", "4 5") == (None, 0)
    assert len(lease.asked[0][1].pop("request_id")) == 32
    assert lease.asked[0] == ("start", {"argv": ["make", "-j", "4 5"], "name": "build", "dir": "/x"})
    assert "compute job log dev build" in capsys.readouterr().out
    assert lease.job("start", "dev", "--json", "--", "make")[0]["state"] == "running"
    assert len(lease.asked[1][1].pop("request_id")) == 32
    assert lease.asked[1] == ("start", {"argv": ["make"]})


def test_the_whole_command_fits_into_a_windows_command_line():
    argv = compute_job.remote_argv("start", {"argv": ["x" * 4000]})
    assert sum(len(word) + 3 for word in argv) < 24_000


def test_wait_ends_with_the_exit_code_of_the_job(lease, capsys):
    for found, code in ((ENDED, 3), (dict(ENDED, exit_code=0), 0), (dict(JOB, state="lost", reason="gone"), 70)):
        lease.answers = [[{"beat": True}, {"job": found}]]
        assert lease.job("wait", "dev", "build") == (None, code)
    assert "build ended with exit 3 after 90 s" not in capsys.readouterr().out  # It goes to stderr, after 1 min.
    lease.answers = [[{"job": ENDED}]]
    assert lease.job("wait", "dev", "build", as_json=True) == ({"job": ENDED}, 3)


def test_a_broken_connection_goes_on_and_nothing_comes_twice(lease, capsysbinary):
    head = {"job": dict(JOB, state="running"), "output": page(b"", at=4, end=4)}
    lease.answers = [
        head,
        [{"output": page(b"one\n")}],  # Then the connection broke.
        {"refuse": {"reason": "portal_closed", "error_class": "transient"}},
        [{"output": page(b"two\n", at=4)}, {"again": True}],
        [{"output": page(b"three\n", at=20, dropped=12)}, {"job": ENDED}],
    ]
    assert lease.job("log", "dev", "build", "--follow", "--since-last") == (None, 0)
    out, err = capsysbinary.readouterr()
    assert out == b"one\ntwo\nthree\n" and b"12 older bytes" in err and b"exit 3" in err
    assert [spec["since"] for verb, spec in lease.asked if verb == "follow"] == [0, 4, 4, 8]
    assert all(spec["id"] == JOB["id"] for verb, spec in lease.asked if verb == "follow") and len(lease.slept) == 2
    assert compute_job.seen(lease.manager.home, "dev/" + JOB["id"]) == 26


def test_job_connection_failure_says_to_check_before_restarting(lease):
    lease.answers = [{"error": "No space", "code": "machine_error"}]
    with pytest.raises(BridgeError, match="free space"):
        lease.job("list", "dev")
    for raw, reason in (
        ({"exit_code": 255, "transport_failure": True}, "connection_lost"),
        ({"exit_code": 1, "stdout": "[]"}, "job_failed"),
    ):
        lease.answers = [{"raw": raw}]
        with pytest.raises(BridgeError, match="compute status dev") as error:
            lease.job("list", "dev")
        assert error.value.code == reason


def test_a_refusal_that_no_repeat_helps_ends_the_wait(lease):
    refusal = {"reason": "lease_gone", "error_class": "permanent"}
    lease.answers = [{"refuse": refusal}]
    assert lease.job("wait", "dev", "build") == (refusal, 1) and not lease.slept
    lease.answers = [[{"error": "This machine has no job 'x'.", "code": "no_such_job"}]]
    with pytest.raises(BridgeError) as error:
        lease.job("wait", "dev", "x")
    assert error.value.code == "no_such_job"


def test_a_machine_that_stays_away_ends_the_wait_and_says_how_to_go_on(lease):
    clock = iter(range(0, 100_000, 400))
    lease.clock.monotonic = lambda: next(clock)
    lease.answers = [{"refuse": {"reason": "x", "error_class": "transient"}} for _ in range(9)]
    with pytest.raises(BridgeError, match="compute job wait dev build") as error:
        lease.job("wait", "dev", "build")
    assert error.value.code == "connection_lost"
    line = str(error.value).partition("Look again with: ")[2]
    assert line == compute_job._compute_command(lease.manager, "job", "wait", "dev", "build")
    # On Windows one line serves PowerShell, cmd and Git Bash: no call operator and no path of the program.
    assert os.name != "nt" or line.startswith("dot_bridge --codex-home")


def test_a_time_limit_ends_the_wait_and_not_the_job(lease, capsys):
    clock = iter([0, 1, 100])
    lease.clock.monotonic = lambda: next(clock)
    lease.answers = [[{"again": True}]]
    assert lease.job("wait", "dev", "build", "--timeout", "1m") == (None, 75)
    assert "expired after 1m" in capsys.readouterr().err and lease.asked[0][1]["for_s"] == 59
    with pytest.raises(ValidationError):
        lease.job("wait", "dev", "build", "--timeout", "soon")


def test_a_log_is_a_page_and_since_last_brings_the_next_one(lease, capsysbinary):
    running = dict(JOB, state="running")
    lease.answers = [{"job": running, "output": page(b"end\n", at=96, end=100)}]
    assert lease.job("log", "dev", "build") == (None, 0)
    out, err = capsysbinary.readouterr()
    assert out == b"end\n" and b"the end of 100 bytes" in err and lease.asked[0] == ("log", {"name": "build"})
    second = {"job": running, "output": page(b"more", at=100, end=170)}
    lease.answers = [second, second]
    found, code = lease.job("log", "dev", "build", "--since-last", as_json=True)
    assert (found["text"], found["left"], found["next_since"], code) == ("more", 66, 104, 0)
    assert lease.asked[-1] == ("log", {"name": "build", "since": 100, "id": JOB["id"]})


def test_the_tool_of_an_agent_names_the_next_call_each_time(lease):
    running = dict(JOB, state="running")

    def tool(action, *answers, **more):
        lease.answers = list(answers)
        found, code = compute_job.tool(lease.manager, "dev", action, **more)
        step = found.pop("next", None)
        assert step is None or step["tool"] == "compute_job" and step["arguments"].pop("lease") == "dev"
        return found, code, step and step["arguments"]

    assert tool("start", running, argv=["make"], directory="/x") == (
        running,
        0,
        dict(action="wait", name="build", id=JOB["id"]),
    )
    assert len(lease.asked[-1][1].pop("request_id")) == 32
    assert lease.asked[-1] == ("start", {"argv": ["make"], "dir": "/x"})
    found, code, step = tool("log", {"job": running, "output": page(b"abc", end=9)}, name="build")
    assert (found["text"], found["left"], code, step) == (
        "abc",
        6,
        0,
        dict(action="log", name="build", since=3, id=JOB["id"]),
    )
    assert lease.asked[-1] == ("log", {"name": "build", "limit": compute_job.PAGE_BYTES})
    assert tool("log", {"job": running, "output": page(b"abc")}, name="build", since=0)[2]["action"] == "wait"
    assert tool("log", {"job": ENDED, "output": page(b"abc")}, name="build")[2] is None
    assert tool("wait", [{"job": ENDED}], name="build") == (
        {"job": ENDED},
        0,
        dict(action="log", name="build", id=JOB["id"]),
    )
    late = dict(name="build", state="unknown")
    assert tool("wait", name="build", timeout_s=0) == (
        {"job": late, "reason": "wait_timeout"},
        0,
        dict(action="wait", name="build"),
    )
    refusal = {"reason": "unknown_lease"}
    assert tool("wait", {"refuse": refusal}, name="build") == (refusal, 1, None)
    assert tool("stop", ENDED, name="build")[0] == ENDED and tool("list", {"jobs": []})[0] == {"jobs": []}
    for action in ("start", "log", "wait", "stop"):
        with pytest.raises(ValidationError):
            compute_job.tool(lease.manager, "dev", action)


def test_a_wait_with_a_limit_never_sleeps_past_it(lease):
    lease.clock.monotonic = iter([0, 0, 1, 1, 9, 9, 26, 26, 27]).__next__
    lease.answers = [{"refuse": {"reason": "portal_closed", "error_class": "transient"}}] * 3
    assert compute_job.tool(lease.manager, "dev", "wait", name="build")[0]["job"]["state"] == "unknown"
    assert all(pause <= 25 for pause in lease.slept)


@pytest.mark.parametrize("first", ["#!/bin/bash", "set -e"])
def test_a_setup_script_is_sent_runs_and_is_waited_for(lease, monkeypatch, tmp_path, first):
    file, sent, shown = tmp_path / "my tools.sh", [], []
    file.write_bytes(first.encode() + b"\r\necho hi\r\n")
    data = compute_job.setup_script(file)
    assert b"\r" not in data

    def push(manager, name, local, remote):
        sent.append((Path(local).read_bytes(), remote))
        return {"sha256": "x"}, 0

    monkeypatch.setattr(compute_calls, "push", push)
    lease.answers = [dict(JOB, name="setup", state="running"), [{"output": page(b"hi\n")}, {"job": ENDED}]]
    out = compute_job.setup(lease.manager, "dev", file.name, data, lambda text, dropped: shown.append(text))
    assert out == {"state": "ended", "exit_code": 3} and shown == [b"hi\n"]
    assert sent[0][0] == data and sent[0][1].endswith("/my tools.sh")
    import hashlib

    verb, spec = lease.asked[1]
    assert lease.asked[0] == (
        "setup_history",
        {"request_id": spec["request_id"], "digest": hashlib.sha256(data).hexdigest()},
    )
    assert spec["expected_history"] == "1" * 32
    assert verb == "start" and spec["name"] == "setup" and spec["argv"][-1] == sent[0][1]
    assert spec["argv"][0] == "sh" and (len(spec["argv"]) == 2) == (first == "set -e")
    lease.answers = [{"refuse": {"reason": "lease_busy"}}]
    assert compute_job.setup(lease.manager, "dev", "x", data) == {
        "state": "not_started",
        "reason": "lease_busy",
        "detail": "lease_busy",
    }


def test_a_wrong_setup_script_costs_no_machine(tmp_path):
    (tmp_path / "empty").write_bytes(b" \n")
    (tmp_path / "program").write_bytes(b"\x7fELF\0\0")
    for name in ("missing", "empty", "program", "."):
        hint = "readable local" if name in ("missing", ".") else "without NUL"
        with pytest.raises(ValidationError, match=hint):
            compute_job.setup_script(tmp_path / name)


def test_no_text_of_a_machine_steers_the_terminal(lease):
    evil = dict(JOB, state="running", last_line="a\x1b]0;x\x07\x9b2Jb")
    assert not set(compute_job.table([{"name": "dev", "jobs": [evil]}])) & set("\x1b\x07\x9b")


@LINUX
def test_a_page_can_be_small(machine):
    machine.sh("printf 0123456789", name="ten")
    machine.ended("ten")
    whole = machine("log", name="ten", since=2, limit=3)["output"]
    assert base64.b64decode(whole["data"]) == b"234" and (whole["next"], whole["end"]) == (5, 10)


def test_job_list_reports_unreadable_records(lease):
    def records(*, errors):
        errors["lease (invalid handle)"] = "invalid_registry"
        return {}

    lease.manager.records = records
    report, code = lease.job("list", as_json=True)
    assert code == 1
    (row,) = report["machines"]
    assert row["reason"] == "invalid_registry"
    assert "backup" in compute_job.table([row])


def test_one_silent_machine_hides_nothing_of_the_others(lease, monkeypatch):
    monkeypatch.setattr(compute_job, "running_leases", lambda manager, errors: [("a", "h1"), ("b", "h2")])
    monkeypatch.setattr(compute_job, "ThreadPoolExecutor", lambda max_workers: ThreadPoolExecutor(1))
    lease.answers = [{"raw": {"exit_code": 255, "transport_failure": True, "stderr": "cut"}}, {"jobs": [ENDED]}]
    found, code = lease.job("list")
    assert code == 1 and found["machines"][0]["reason"] == "connection_lost" and found["machines"][1]["jobs"] == [ENDED]
    shown = compute_job.table(
        [{"name": "a", "reason": "connection_lost"}, {"name": "b", "jobs": [ENDED | {"last_line": "x"}]}]
    )
    assert "unavailable: connection_lost" in shown and "ended with exit 3 after 90" not in shown.splitlines()[1]


def test_the_note_of_the_last_reader_is_private_and_bounded(tmp_path):
    for n in range(compute_job.CURSORS + 5):
        compute_job.note_seen(tmp_path, f"{n:08x}", n)
    path = tmp_path / ".dot_bridge/job-cursors.json"
    assert len(json.loads(path.read_text())) == compute_job.CURSORS and compute_job.seen(tmp_path, "00000001") == 0
    path.write_text("broken")
    assert compute_job.seen(tmp_path, "00000008") == 0


def test_a_lost_job_is_one_sentence_with_one_full_stop(lease, capsys):
    lost = dict(JOB, state="lost", reason="The keeper of the job was ended.")
    for job, end in ((lost, "job was ended."), ({**lost, "still_runs": True}, "compute job stop dev build.")):
        lease.answers = [[{"job": job}]]
        assert lease.job("wait", "dev", "build") == (None, 70)
        assert capsys.readouterr().err.endswith(f"{end}\n") and ".." not in compute_job.verdict(job) + "."


LOG_CALLS = {"page": ("--since-last",), "follow": ("--since-last", "--follow")}


def answers_of(way, at=0):
    head = {"job": ENDED, "output": page(b"text\n"[at:], at=at)}
    return [head, [{"output": page(b"text\n"[at:], at=at)}, {"job": ENDED}] if way == "follow" else head]


@pytest.mark.parametrize("way", LOG_CALLS)
def test_a_place_that_cannot_be_saved_costs_a_sentence_and_not_the_log(lease, monkeypatch, capsysbinary, way):
    def held(*args, **options):
        raise PermissionError(13, "The file is being used by another process")

    monkeypatch.setattr(compute_job, "atomic_write_bytes", held)
    lease.answers = answers_of(way)
    assert lease.job("log", "dev", "build", *LOG_CALLS[way]) == (None, 0)
    out, err = capsysbinary.readouterr()
    assert out == b"text\n" and b"build ended with exit 3" in err
    assert b"could not save the log offset (The file is being used by another process)" in err


@pytest.mark.parametrize("before", [False, True])
@pytest.mark.parametrize("held_s", [0.5, None])
def test_the_save_of_a_place_waits_for_a_program_that_holds_the_files(tmp_path, monkeypatch, capsys, held_s, before):
    """Windows refuses the new name while another program has the new file, and any write to a file without sharing."""
    if before:
        compute_job.note_seen(tmp_path, "b/00000002", 7)
    elapsed = 0.0

    def advance(seconds):
        nonlocal elapsed
        assert seconds > 0
        elapsed += seconds
        assert elapsed < 3, "save exceeded its sharing-violation budget"

    monkeypatch.setattr(compute_job, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=advance))
    write, over = compute_job.atomic_write_bytes, compute_job._write_over

    def behind(call):
        def refused(*args, **options):
            if held_s is None or elapsed < held_s:
                fault = PermissionError(13, "The file is being used by another process")
                fault.winerror = 32
                raise fault
            return call(*args, **options)

        return refused

    monkeypatch.setattr(compute_job, "atomic_write_bytes", behind(write))
    monkeypatch.setattr(compute_job, "_write_over", behind(over))
    compute_job.save_place(tmp_path, "a/00000001", 5)
    assert elapsed < 3
    assert compute_job.seen(tmp_path, "a/00000001") == (5 if held_s else 0)
    assert compute_job.seen(tmp_path, "b/00000002") == (7 if before else 0)
    assert ("could not save the log offset" in capsys.readouterr().err) == (held_s is None)


@pytest.mark.skipif(os.name != "nt", reason="Only Windows refuses to rename an open file.")
def test_a_place_is_saved_while_a_scanner_holds_each_new_file(tmp_path, monkeypatch, capsys):
    from dot_bridge import fileio

    compute_job.note_seen(tmp_path, "b/00000002", 70000)
    held, sync = [], os.fsync

    def scan(fd):  # As a scanner: it opens the new file before it gets its name, and does not share deletion.
        sync(fd)
        held.extend(path.open("rb") for path in (tmp_path / ".dot_bridge").glob("*.tmp"))

    monkeypatch.setattr(fileio.os, "fsync", scan)
    try:
        for offset in (5, 6, 123456):
            compute_job.save_place(tmp_path, "a/00000001", offset)
            assert compute_job.seen(tmp_path, "a/00000001") == offset
    finally:
        for stream in held:
            stream.close()
    assert held and compute_job.seen(tmp_path, "b/00000002") == 70000 and not capsys.readouterr().err

    def refused(*args, **options):
        raise PermissionError(13, "held")

    monkeypatch.setattr(compute_job, "atomic_write_bytes", refused)
    compute_job.save_place(tmp_path, "a/00000001", 123457)
    assert not list((tmp_path / ".dot_bridge").glob(".*.tmp"))  # What the scanner has given back goes away.


def test_a_shorter_text_over_the_old_one_is_whole(tmp_path):
    path = tmp_path / "places.json"
    path.write_bytes(b'{"a/00000001": 123456, "b/00000002": 7}')
    compute_job._write_over(path, b'{"a/00000001": 5}')
    assert json.loads(path.read_bytes()) == {"a/00000001": 5}


@pytest.mark.skipif(os.name != "nt", reason="Only Windows refuses to replace an open file.")
@pytest.mark.parametrize("shares", [True, False])
@pytest.mark.parametrize("way", LOG_CALLS)
def test_a_log_is_whole_while_another_program_holds_the_saved_places(lease, monkeypatch, capsysbinary, way, shares):
    import ctypes
    from ctypes import wintypes

    home, key = lease.manager.home, "dev/" + JOB["id"]
    compute_job.note_seen(home, key, 2)
    compute_job.note_seen(home, "other/00000001", 9)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = wintypes.HANDLE
    path = str(home / ".dot_bridge" / "job-cursors.json")
    # Reading, without delete sharing, as some scanners do. The other one shares only reading.
    handle = kernel.CreateFileW(path, wintypes.DWORD(0x80000000), 3 if shares else 1, None, 3, 0, None)
    assert handle != wintypes.HANDLE(-1).value
    try:
        lease.answers = answers_of(way, at=2)
        began = time.monotonic()
        assert lease.job("log", "dev", "build", *LOG_CALLS[way]) == (None, 0)
        assert time.monotonic() - began < 4
    finally:
        kernel.CloseHandle(wintypes.HANDLE(handle))
    out, err = capsysbinary.readouterr()
    assert out == b"xt\n" and b"build ended with exit 3" in err
    assert (b"could not save the log offset" in err) == (not shares)
    assert compute_job.seen(home, key) == (5 if shares else 2) and compute_job.seen(home, "other/00000001") == 9
    if not shares:
        lease.answers = answers_of(way, at=2)
        assert lease.job("log", "dev", "build", *LOG_CALLS[way]) == (None, 0)
        assert compute_job.seen(home, key) == 5


def test_a_refused_read_of_the_places_keeps_those_of_the_other_logs(tmp_path, monkeypatch, capsys):
    compute_job.note_seen(tmp_path, "a/00000001", 5)
    read = compute_job.read_shared

    def held(path):
        raise PermissionError(13, "The file is being used by another process")

    monkeypatch.setattr(compute_job, "read_shared", held)
    assert compute_job.seen(tmp_path, "a/00000001") == 0 and "could not read" in capsys.readouterr().err
    compute_job.save_place(tmp_path, "b/00000002", 7)
    monkeypatch.setattr(compute_job, "read_shared", read)
    assert compute_job.seen(tmp_path, "a/00000001") == 5


def test_the_feed_tells_each_end_once_and_no_stop(monkeypatch):
    from dot_bridge.event_sources import lease_changes

    def told(before, after):
        old = {"alias": "dev", "machine": before}
        return [c for c in lease_changes("h", old, {"alias": "dev", "machine": after}, 0) if c[0].startswith("job.")]

    first = {
        "at": 1,
        "jobs": {"0000000a": ["build", "running"], "0000000b": ["old", 0], "0000000c": ["mine", "running"]},
    }
    ended = {
        "0000000a": ["build", 2],
        "0000000b": ["old", 0],
        "0000000c": ["mine", "stopped"],
        "0000000d": ["quick", 0],
    }
    second = {"at": 2, "jobs": ended | {"0000000e": ["cut", "lost"]}}
    assert told(first, second) == [
        ("job.finished", "dev/build", 2),
        ("job.finished", "dev/quick", 0),
        ("job.lost", "dev/cut", None),
    ]
    assert told(second, second) == told(second, second | {"at": 3}) == []
    assert len(told({}, second)) == 4


def test_a_machine_in_other_hands_cannot_write_the_news():
    good = {"0000000a": ["build", 0], "0000000b": ["b.1", "lost"]}
    bad = {"x": ["a", 0], "0000000c": ["a b", 0], "0000000d": ["a", 999], "0000000e": ["a", "gone"], "0000000f": "a"}
    assert compute_machine.told_jobs(bad | good) == good
    assert compute_machine.told_jobs(["a"]) == compute_machine.told_jobs(None) == {}
    many = {f"{n:08x}": ["a", 0] for n in range(100)}
    assert len(compute_machine.told_jobs(many)) == 71


def test_pc_capture_fits_a_full_binary_page(lease, monkeypatch):
    payload = json.dumps({"job": ENDED, "output": page(bytes(range(256)) * 256)})

    def run(manager, name, argv, **options):
        cap = options.get("output_bytes_cap", compute_calls.DEFAULT_OUTPUT_CAP)
        return {"exit_code": 0, "stdout": payload[:cap]}, 0

    monkeypatch.setattr(compute_calls, "run", run)
    assert compute_job.ask(lease.manager, "dev", "log", name="build")[0]["output"]["end"] == 65536


@LINUX
def test_rotation_enospc_preserves_the_job_exit(machine):
    machine.change = [
        ("PART_BYTES = 100 << 20", "PART_BYTES = 4"),
        ("        flags = os.O_CREAT", "        if self.at: raise OSError(28, 'full')\n        flags = os.O_CREAT"),
    ]
    machine.sh("printf abcdefghi; exit 6")
    end = machine.ended("job-1")
    assert (end["state"], end["exit_code"], end["bytes"], end["output_lost"]) == ("ended", 6, 4, 5)


@LINUX
def test_starter_killed_between_forks_does_not_lose_job(machine):
    machine.change = [
        ("            if os.fork():", "            os.kill(os.getppid(), signal.SIGKILL)\n            if os.fork():")
    ]
    proc = subprocess.run(
        machine.argv("start", {"name": "keep", "argv": ["sh", "-c", "sleep .2; exit 9"]}),
        env=machine.env,
        capture_output=True,
        timeout=5,
    )
    assert proc.returncode == -9
    machine.change = ()
    assert machine.ended("keep").get("exit_code") == 9
    assert machine.sh("true")["id"]


@LINUX
def test_relative_working_directory_survives_detach(machine):
    machine.sh("pwd", dir=".")
    assert machine.text("job-1").strip() == os.getcwd()


@LINUX
def test_retention_preserves_lost_live_process(machine):
    machine.change = [("KEPT_JOBS = 50", "KEPT_JOBS = 1")]
    machine.sh("exec sleep 60", name="held")
    meta = json.loads((machine.folder("held") / "job.json").read_text())
    os.kill(meta["keeper"], signal.SIGKILL)
    for _ in range(3):
        job = machine.sh("true")
        machine.ended(job["name"])
    assert machine("stop", name="held").get("state") == "lost"


@LINUX
def test_list_names_address_the_run_listed(machine):
    first = machine.sh("exit 3", name="build")
    machine.ended("build")
    machine.sh("exit 0", name="build")
    old = next(j for j in machine("list")["jobs"] if j["id"] == first["id"])
    assert machine.state(old["name"])["id"] == first["id"]


def test_second_setup_cannot_replace_the_first_script(lease, monkeypatch):
    sent = []

    def push(manager, lease, local, remote):
        sent.append(remote)
        return {"sha256": "ok"}, 0

    monkeypatch.setattr(compute_calls, "push", push)
    lease.answers = [{"refuse": {"reason": "busy"}}] * 2
    for data in (b"exit 2", b"exit 0"):
        compute_job.setup(lease.manager, "dev", "same name", data)
    assert sent[0] != sent[1]


def test_wait_never_claims_an_unobserved_job_is_running(lease):
    lease.clock.monotonic = iter([0, 1, 2, 100]).__next__
    lease.answers = [{"refuse": {"reason": "timeout", "error_class": "transient"}}]
    found, code = lease.job("wait", "dev", "build", "--timeout", "1m", as_json=True)
    assert code == 75 and found["state"] == "unknown"


def test_capture_delivers_short_frame_before_writer_exits():
    received = []

    class Pipe(io.RawIOBase):
        def readable(self):
            return True

        def readinto(self, buffer):
            if self.sent:
                # The writer closes only after the caller receives its short frame.
                assert received == [b"data\n"]
                return 0
            self.sent = True
            buffer[:5] = b"data\n"
            return 5

        sent = False

    with io.BufferedReader(Pipe()) as reader:
        compute_calls._Drain(reader, 0, received.append).run()
    assert received == [b"data\n"]


def test_wait_reconnects_to_the_run_it_saw(lease):
    lease.answers = [[{"watching": JOB["id"]}], [{"job": ENDED}]]
    assert lease.job("wait", "dev", "build", as_json=True)[1] == 3
    assert lease.asked[1][1]["id"] == JOB["id"]


def test_follow_rejects_an_oversized_unterminated_frame(lease, monkeypatch):
    def connect(manager, name, argv, route, capture):
        for _ in range(160):
            capture.sink(b"x" * 65536)
        pytest.fail("accepted an unbounded frame")

    monkeypatch.setattr(compute_calls, "_connect", connect)
    with pytest.raises(BridgeError) as err:
        lease.job("wait", "dev", "build")
    assert err.value.code == "job_failed"


def test_binary_json_page_can_be_read_losslessly():
    raw = b"a\xff\x00"
    value = compute_job._page({"job": ENDED, "output": page(raw)})
    assert base64.b64decode(value["data_base64"]) == raw and value["next_since"] == 3


def test_oversized_windows_job_is_a_structured_refusal():
    with pytest.raises(ValidationError) as err:
        compute_calls._check_windows_command(["ssh", *compute_job.remote_argv("start", {"argv": ["z" * 32000]})])
    assert err.value.code == "command_too_long"


def test_job_output_keeps_text_and_filters_terminal_controls():
    import io

    class Terminal(io.BytesIO):
        def isatty(self):
            return True

    stream = Terminal()
    show = compute_job._printer(stream)
    data = "snow \u2603\b\x1b\x07\u009b\n".encode()
    for b in data:
        show(bytes([b]), 0)
    show(b"", 0)
    assert stream.getvalue().decode() == "snow \u2603????\n"
    bad = {"name": "test", "reason": "cut", "detail": "a\bb"}
    assert "\b" not in compute_job.table([bad])
    assert "\b" not in compute_job.verdict(dict(JOB, state="lost", reason="a\bb"))


@LINUX
def test_exit_record_and_command_are_private_on_setup_failure(machine):
    machine.change = [
        ('        (job / "end.json").write_bytes(b" " * END_BYTES)', '        time.sleep(.3); raise OSError(28,"full")')
    ]
    # Fault injection follows the reserve operation after the implementation moves it.
    if machine.change[0][0] not in Path(compute_job.__file__).with_name("job_remote.py").read_text():
        machine.change = [('        stream.write(b" " * END_BYTES)', "        raise OSError(28,'full')")]
    assert machine.sh("touch marker")["code"] in ("not_started", "machine_error")
    assert not (machine.home / "marker").exists()


@LINUX
def test_long_line_ending_in_newline_has_a_readable_tail(machine):
    machine.sh("printf abcdefghijklmnop; echo")
    machine.ended("job-1")
    page = machine("log", name="job-1", limit=4)["output"]
    assert base64.b64decode(page["data"]) == b"nop\n"


def test_since_last_pins_the_run_between_requests(lease):
    head = {"job": ENDED, "output": page(b"first")}
    lease.answers = [head, head]
    assert lease.job("log", "dev", "build", "--since-last", as_json=True)[1] == 0
    assert lease.asked[-1][1]["id"] == JOB["id"]


@LINUX
def test_keeper_death_during_publication_never_launches_untracked_work(machine):
    machine.change = [
        ('        put(job / "job.json", meta)', "        time.sleep(.2); os.kill(os.getpid(),signal.SIGKILL)")
    ]
    result = machine.sh("touch ran; exec sleep 3")
    assert result["code"] == "not_started"
    assert not (machine.home / "ran").exists()
    until(lambda: not machine.left())


def test_start_reports_a_command_that_already_ended(lease, capsys):
    lease.answers = [ENDED]
    assert lease.job("start", "dev", "--", "true") == (None, 0)
    assert "ended with exit 3" in capsys.readouterr().out


@LINUX
def test_elapsed_time_survives_backward_clock_step(machine):
    machine.change = [('"ended": time.time()', '"ended": time.time()-10800')]
    machine.sh("sleep 1.1; exit 7")
    job = machine.ended("job-1")
    assert job["ended"] < job["started"] and "after 1 s" in compute_job.verdict(job)


@LINUX
def test_log_stays_in_its_directory_during_name_reuse(machine):
    first = machine.sh("printf old", name="reuse")
    machine.ended("reuse")
    machine.change = [
        (
            "    limit = min(READ_BYTES",
            '    (Path.home() / "reading").touch(); time.sleep(.6)\n    limit = min(READ_BYTES',
        )
    ]
    proc = subprocess.Popen(machine.argv("log", {"name": "reuse"}), env=machine.env, stdout=subprocess.PIPE)
    until(lambda: (machine.home / "reading").exists())
    machine.change = ()
    machine.sh("printf new", name="reuse")
    result = json.loads(proc.communicate(timeout=3)[0])
    assert result["job"]["id"] == first["id"] and base64.b64decode(result["output"]["data"]) == b"old"


@pytest.mark.parametrize(
    "bad",
    [
        {"state": "ended", "exit_code": 256},
        {"state": "ended", "exit_code": False},
        {"state": "gone", "exit_code": 0},
        {"state": "running"},
    ],
)
def test_wait_requires_a_valid_final_outcome(lease, bad):
    lease.answers = [[{"job": ENDED | bad}]]
    with pytest.raises(BridgeError) as err:
        lease.job("wait", "dev", "build", as_json=True)
    assert err.value.code == "job_failed"


def test_next_tool_call_identifies_the_run(lease):
    lease.answers = [dict(JOB, state="running"), [{"job": ENDED}]]
    start, _ = compute_job.tool(lease.manager, "dev", "start", argv=["make"])
    args = start["next"]["arguments"]
    assert args["id"] == JOB["id"]
    end, _ = compute_job.tool(lease.manager, **args)
    assert lease.asked[-1][1]["id"] == end["next"]["arguments"]["id"] == JOB["id"]


@LINUX
def test_signal_suspension_is_visible_in_job_status(machine):
    machine.sh("exec sleep 60", name="pause")
    pid = json.loads((machine.folder("pause") / "job.json").read_text())["pid"]
    os.kill(pid, signal.SIGSTOP)
    j = machine.state("pause")
    assert j.get("phase") == "suspended" and "suspended" in compute_job.verdict(j)
    os.kill(pid, signal.SIGKILL)
    assert machine.ended("pause")["exit_code"] == 137


def test_git_bash_preserves_remote_operands_matching_local_paths():
    from dot_bridge.msys_paths import convert_argv

    argv = ["--codex-home", "/c/work", "compute", "job", "start", "dev", "--", "echo", "/c/work"]
    out = convert_argv(argv, cli._build_parser())
    assert out[1] == r"C:\work" and out[-1] == "/c/work"


def test_log_rejects_an_invalid_remote_cursor_before_saving(lease):
    bad = {"job": ENDED, "output": page(b"ok") | {"next": -1}}
    lease.answers = [bad]
    with pytest.raises(BridgeError) as err:
        lease.job("log", "dev", "build", as_json=True)
    assert err.value.code == "job_failed" and not (lease.manager.home / ".dot_bridge/job-cursors.json").exists()


@LINUX
def test_keeper_escalates_after_the_leader_has_exited(machine):
    machine.sh("(trap '' TERM; echo ok > ready; exec sleep 60) & while test ! -f ready; do sleep .01; done; exit 6")
    end = machine.ended("job-1")
    assert end.get("exit_code") == 6
    keeper = json.loads((machine.folder("job-1") / "job.json").read_bytes())["keeper"]
    assert set(machine.left()) <= {keeper}
    until(lambda: not machine.left())


def test_lost_setup_has_no_invented_process_exit_code(lease, monkeypatch):
    monkeypatch.setattr(compute_calls, "push", lambda *a: ({"sha256": "ok"}, 0))
    lost = dict(JOB, name="setup", state="lost", reason="restarted")
    lease.answers = [dict(JOB, name="setup", state="running"), [{"job": lost}]]
    out = compute_job.setup(lease.manager, "dev", "file", b"true")
    assert out["state"] == "lost" and "exit_code" not in out and out["id"] == JOB["id"]


def test_failed_log_destination_leaves_the_cursor_unchanged(lease, monkeypatch):
    lease.answers = [{"job": ENDED, "output": page(b"abc")}]

    def broken(*args):
        raise BrokenPipeError()

    monkeypatch.setattr(compute_job, "_printer", lambda stream: broken)
    with pytest.raises(BrokenPipeError):
        lease.job("log", "dev", "build")
    assert compute_job.seen(lease.manager.home, "dev/" + JOB["id"]) == 0


def test_mcp_read_wait_read_keeps_the_unread_offset(lease):
    lease.answers = [{"job": dict(JOB, state="running"), "output": page(b"abc")}, [{"job": ENDED}]]
    out, _ = compute_job.tool(lease.manager, "dev", "log", name="build", since=0)
    again, _ = compute_job.tool(lease.manager, **out["next"]["arguments"])
    assert again["next"]["arguments"]["since"] == 3


def test_equal_remote_ids_on_two_leases_have_independent_offsets(lease):
    head = {"job": ENDED, "output": page(b"abc")}
    lease.answers = [head, head, head]
    lease.job("log", "first", "build", as_json=True)
    lease.job("log", "second", "build", "--since-last", as_json=True)
    assert lease.asked[-1][1]["since"] == 0


@LINUX
def test_final_record_retry_stays_with_the_archived_run(machine):
    from dot_bridge.job_remote import birth

    sync = "            os.fsync(stream.fileno())\n    except OSError:"
    machine.change = [
        (
            sync,
            """            (Path.home() / 'retrying').touch()
            while (Path.home() / 'delay').exists():
                time.sleep(0.01)
            raise OSError('final sync failed')
    except OSError:""",
        )
    ]
    marker = machine.home / "delay"
    marker.touch()
    try:
        machine.sh("exit 0", name="build")
        until(lambda: (machine.home / "retrying").exists())
        keeper = json.loads((machine.folder("build") / "job.json").read_text())["keeper"]
        machine.change = []
        machine.sh("exec sleep 60", name="build")
    finally:
        marker.unlink()
    until(lambda: birth(keeper) is None)
    assert machine.state("build")["state"] == "running"
    assert machine.state("build.1")["exit_code"] == 0


def test_parallel_log_readers_preserve_each_jobs_offset(tmp_path, monkeypatch):
    read = compute_job._cursors

    def delayed(home):
        snapshot = read(home)
        time.sleep(0.05)
        return snapshot

    monkeypatch.setattr(compute_job, "_cursors", delayed)
    keys = ["lease/00000001", "lease/00000002"]
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda key: compute_job.note_seen(tmp_path, key, 7), keys))
    assert read(tmp_path)[1] == dict.fromkeys(keys, 7)
    compute_job.note_seen(tmp_path, keys[0], 3)
    assert read(tmp_path)[1][keys[0]] == 7


@pytest.mark.parametrize(
    "reply",
    [
        {"raw": {"transport_failure": True, "exit_code": 255, "stderr": "disconnected"}},
        {"refuse": {"reason": "timeout"}},
        {"refuse": {"state": "unknown", "reason": "command_outcome_unknown"}},
        {"raw": {"exit_code": 0, "stdout": "{", "stderr": ""}},
    ],
)
def test_missing_start_acknowledgement_offers_inspection(lease, monkeypatch, reply):
    lease.answers = [reply, reply, reply]
    out, code = lease.job("start", "dev", "--json", "--", "make")
    assert code and out["state"] == "unknown" and out["reason"] == "start_unconfirmed"
    assert out["request_id"] == lease.asked[0][1]["request_id"]
    args = cli._build_parser().parse_args(out["next_argv"][1:])
    assert args.codex_home and Path(args.codex_home) == lease.manager.home
    assert out["next_argv"][-5:] == ["compute", "job", "list", "dev", "--json"]
    lease.answers.insert(0, {"jobs": []})
    report, code = compute_job.command(lease.manager, args)
    assert code == 0 and report["machines"] == [{"name": "dev", "jobs": []}]
    out, code = compute_job.tool(lease.manager, "dev", "start", argv=["make"])
    assert code and out["next"] == {"tool": "compute_job", "arguments": {"action": "list", "lease": "dev"}}
    monkeypatch.setattr(compute_calls, "push", lambda *args: ({"sha256": "ok"}, 0))
    assert compute_job.setup(lease.manager, "dev", "setup.sh", b"true")["state"] == "unknown"


@LINUX
def test_short_final_write_preserves_the_exit_status(machine):
    machine.change = [("stream.write(data)", "stream.write(data[:6])")]
    machine.sh("exit 31", name="short")
    assert machine.ended("short").get("exit_code") == 31


@LINUX
def test_observed_job_name_opens_the_same_run_after_reuse(machine):
    first = machine.sh("exit 9", name="build")
    machine.ended("build")
    machine.sh("exit 0", name="build")
    seen = json.loads(subprocess.check_output([PYTHON, "-IB", "-c", compute_machine.OBSERVE], env=machine.env))
    name, code = compute_machine.told_jobs(seen["jobs"])[first["id"]]
    assert machine.state(name)["id"] == first["id"] and code == 9


def test_wait_help_describes_what_timeout_observed(capsys):
    from dot_bridge.reference import COMPUTE

    with pytest.raises(SystemExit):
        cli._build_parser().parse_args(["compute", "job", "wait", "--help"])
    for guide in (capsys.readouterr().out, COMPUTE):
        assert "without a final status" in " ".join(guide.split())


@LINUX
def test_observation_never_attributes_a_successor_exit_to_its_predecessor(machine):
    first = machine.sh("exit 19", name="build")
    machine.ended("build")
    source = compute_machine.OBSERVE.replace(
        "done=json.loads",
        """
        (Path.home() / "sampling").touch()
        while not (Path.home() / "resume").exists():
            __import__("time").sleep(.01)
        done=json.loads""",
    )
    with subprocess.Popen([PYTHON, "-IB", "-c", source], env=machine.env, stdout=subprocess.PIPE) as observer:
        try:
            until(lambda: (machine.home / "sampling").exists())
            machine.sh("exit 0", name="build")
            machine.ended("build")
        finally:
            (machine.home / "resume").touch()
        facts = json.loads(observer.communicate(timeout=10)[0])
    old = facts["jobs"].get(first["id"])
    assert old is None or old[1] == 19


@LINUX
def test_list_reads_the_exit_and_output_from_one_run(machine):
    first = machine.sh("echo first; exit 12", name="build")
    machine.ended("build")
    # Pause after selecting the directory. A second starter may be waiting for the lock.
    machine.change = [
        (
            "def last_line(job):",
            """def last_line(job):
    (Path.home() / 'listing').touch()
    until = time.monotonic() + 1
    while not (Path.home() / 'reused').exists() and time.monotonic() < until:
        time.sleep(.01)""",
        )
    ]
    with subprocess.Popen(machine.argv("list", {}), env=machine.env, stdout=subprocess.PIPE) as reader:
        until(lambda: (machine.home / "listing").exists())
        machine.change = []
        machine.sh("echo second; touch reused", name="build")
        old = next(j for j in json.loads(reader.communicate(timeout=5)[0])["jobs"] if j["id"] == first["id"])
    assert old["last_line"] == "first" and old["exit_code"] == 12


def test_wait_timeout_keeps_the_run_seen_during_the_call(lease):
    lease.clock.monotonic = iter([0, 1, 30]).__next__
    lease.answers = [[{"watching": JOB["id"]}, {"again": True}]]
    result, _ = compute_job.tool(lease.manager, "dev", "wait", name="build")
    assert result["next"]["arguments"]["id"] == JOB["id"]


@pytest.mark.parametrize("action", ["log", "stop"])
def test_pinned_reply_belongs_to_the_requested_job(lease, action):
    lease.answers = [{"job": ENDED, "output": page(b"done")} if action == "log" else ENDED]
    with pytest.raises(BridgeError) as exc:
        compute_job.tool(lease.manager, "dev", action, name="build", id="eeeeeeee")
    assert exc.value.code == "job_failed"


@LINUX
def test_unacknowledged_unnamed_start_can_be_found_by_request_id(machine, monkeypatch):
    def disconnected(manager, lease, argv, **options):
        spec = json.loads(base64.b64decode(argv[-1]))
        machine("start", **spec)
        return {"exit_code": 255, "stderr": "connection closed", "transport_failure": True}, 0

    monkeypatch.setattr(compute_calls, "run", disconnected)
    reports = [compute_job.tool(SimpleNamespace(home=machine.home), "dev", "start", argv=["true"])[0] for _ in range(2)]
    jobs = machine("list")["jobs"]
    assert len({r["request_id"] for r in reports}) == 2
    for report in reports:
        assert len([j for j in jobs if j["request_id"] == report["request_id"]]) == 1


def test_remote_log_limits_match_the_guide():
    import pytest

    pytest.importorskip("fcntl")
    from dot_bridge import job_remote, reference

    assert f"{job_remote.READ_BYTES >> 10} KiB" in reference.COMPUTE
    assert f"{job_remote.PART_BYTES >> 20} MiB" in reference.COMPUTE


def test_silent_transport_respects_the_wait_deadline(lease, monkeypatch):
    deadlines = []
    clock = [0.0]

    def silent(manager, lease, argv, route, capture):
        deadlines.append(capture.timeout_s)
        clock[0] += capture.timeout_s
        return {"reason": "timeout"}, 1, None, None

    lease.clock.monotonic = lambda: clock[0]
    monkeypatch.setattr(compute_calls, "_connect", silent)
    out, _ = compute_job.tool(lease.manager, "dev", "wait", name="build", timeout_s=2)
    assert out["reason"] == "wait_timeout"
    assert deadlines == [2]


def test_setup_reads_only_enough_to_check_the_size_limit(tmp_path):
    from tracemalloc import get_traced_memory, start, stop

    path = tmp_path / "large.sh"
    with path.open("wb") as stream:
        stream.truncate(16 * compute_job.SETUP_BYTES)
    start()
    try:
        with pytest.raises(ValidationError):
            compute_job.setup_script(path)
        _, peak = get_traced_memory()
    finally:
        stop()
    assert peak < 4 * compute_job.SETUP_BYTES


@LINUX
def test_machine_report_counts_running_jobs_beyond_the_details(machine):
    from dot_bridge.job_remote import birth, boot

    keeper = os.getpid()
    meta = dict(keeper=keeper, keeper_birth=birth(keeper), boot=boot(), started=1)
    for index in range(200):
        path = machine.folder(f"job-{index}")
        path.mkdir(parents=True)
        (path / "job.json").write_text(json.dumps(dict(meta, id=f"{index:08x}")))

    def execute(environment, argv, **kwargs):
        return dict(exit_code=0, stdout=subprocess.check_output(argv, env=machine.env))

    manager = SimpleNamespace(service=SimpleNamespace(execute=execute))
    facts = compute_machine.look(manager, {"compute": {}, "environment_id": "test"})
    assert len(facts["jobs"]) == 20
    assert compute_machine.report({"machine": facts}, facts["at"])["jobs_running"] == 200


@LINUX
def test_replayed_start_runs_once_even_after_log_pruning(machine):
    request = dict(request_id="a" * 32, argv=["sh", "-c", "echo once >> calls"])
    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(lambda _: machine("start", **request), range(2)))
    assert sum("id" in reply for reply in replies) == 1
    assert any(reply.get("code") == "request_used" for reply in replies)
    machine.ended("job-1")
    machine.change = [("KEPT_JOBS = 50", "KEPT_JOBS = 1")]
    for name in ("another", "third"):
        machine.sh("true", name=name)
        machine.ended(name)
    assert not machine.folder("job-1").exists()
    assert machine("start", **request)["code"] == "request_used"
    assert (machine.home / "calls").read_text() == "once\n"


@LINUX
def test_explicit_stop_collects_children_that_started_new_sessions(machine):
    script = (
        """setsid sh -c 'trap "" TERM; echo ready > ready; exec sleep 90' </dev/null >log 2>&1 & """
        "echo $! > child; exec sleep 90"
    )
    with subprocess.Popen(["sleep", "90"]) as unrelated:
        try:
            machine.sh(script, name="tree")
            until(lambda: (machine.home / "ready").exists())
            child = int((machine.home / "child").read_text())
            assert machine("stop", name="tree")["state"] == "stopped"
            assert not Path(f"/proc/{child}").exists()
            assert unrelated.poll() is None
        finally:
            unrelated.terminate()


def test_callers_can_repeat_their_own_start_request_id(lease):
    request = "a" * 32
    lease.answers = [dict(JOB, state="running")] * 2
    lease.job("start", "dev", "--request-id", request, "--json", "--", "make")
    compute_job.tool(lease.manager, "dev", "start", argv=["make"], request_id=request)
    assert [spec["request_id"] for _, spec in lease.asked] == [request, request]


@LINUX
def test_replay_of_a_pre_receipt_start_survives_pruning(machine):
    from dot_bridge.job_remote import boot

    path = machine.folder("build")
    path.mkdir(parents=True)
    request = "f" * 32
    record = dict(
        name="build",
        id="12345678",
        started=1,
        boot=boot(),
        argv=["true"],
        dir=str(machine.home),
        keeper=0,
        keeper_birth=None,
        pid=0,
        pid_birth=None,
        request_id=request,
    )
    (path / "job.json").write_text(json.dumps(record))
    (path / "end.json").write_text(json.dumps(dict(ended=2, exit_code=0)))
    machine.change = [("KEPT_JOBS = 50", "KEPT_JOBS = 1")]
    for name in ("second", "third"):
        machine.sh("true", name=name)
        machine.ended(name)
    assert not path.exists()
    assert machine("start", argv=["true"], request_id=request)["code"] == "request_used"


@LINUX
def test_stop_collects_detached_children_without_creating_a_disk_entry(machine):
    machine.sh("setsid sleep 90 </dev/null >log 2>&1 & echo $! > child; exec sleep 90", name="space")
    until(lambda: (machine.home / "child").exists())
    child = int((machine.home / "child").read_text())
    until(lambda: os.getsid(child) == child)
    machine.change = [
        (
            "def main():",
            """
original_touch = Path.touch
def limited_touch(path, *args, **kwargs):
    if path.name == 'stop':
        raise OSError(28, 'No space left on device')
    return original_touch(path, *args, **kwargs)
Path.touch = limited_touch


def main():""",
        )
    ]
    assert machine("stop", name="space")["state"] == "stopped"
    assert not Path(f"/proc/{child}").exists()


@LINUX
def test_log_page_survives_rotation_between_listing_and_open(tmp_path, monkeypatch):
    from dot_bridge import job_remote

    monkeypatch.setattr(job_remote, "PART_BYTES", 4)
    log = job_remote.Log(tmp_path)
    try:
        log.write(b"abcd")
        parts = job_remote.parts

        def rotate(job):
            files = parts(job)
            monkeypatch.setattr(job_remote, "parts", parts)
            log.write(b"efghijkl")
            return files

        monkeypatch.setattr(job_remote, "parts", rotate)
        page = job_remote.read(tmp_path, 0)
        assert (page["dropped"], page["at"], page["next"], page["end"]) == (4, 4, 12, 12)
        assert base64.b64decode(page["data"]) == b"efghijkl"
    finally:
        os.close(log.fd)


def test_setup_reports_the_signal_that_ended_the_script(lease, monkeypatch):
    monkeypatch.setattr(compute_calls, "push", lambda *args: ({"sha256": "ok"}, 0))
    lease.answers = [dict(JOB, state="running"), [{"job": dict(ENDED, exit_code=143, signal=15)}]]
    outcome = compute_job.setup(lease.manager, "dev", "setup.sh", b"exec sleep 90")
    assert outcome == {"state": "ended", "exit_code": 143, "signal": 15}


@LINUX
def test_stop_after_keeper_loss_does_not_confirm_descendants_ended(machine, lease):
    from dot_bridge.job_remote import birth

    machine.change = [("STOP_S = 10", "STOP_S = 0.3")]
    machine.sh(
        """setsid sh -c 'trap "" TERM; echo $$ > child; exec sleep 90' </dev/null >/dev/null 2>&1 &
while test ! -e finish; do sleep .05; done""",
        name="tree",
    )
    until(lambda: (machine.home / "child").exists())
    child = int((machine.home / "child").read_text())
    meta = json.loads((machine.folder("tree") / "job.json").read_text())
    os.kill(meta["keeper"], signal.SIGKILL)
    (machine.home / "finish").touch()
    until(lambda: birth(meta["pid"]) is None)
    assert machine.state("tree").get("still_runs")
    with subprocess.Popen(["sleep", "60"], env={**machine.env, "DOT_BRIDGE_JOB": "tree"}) as unrelated:
        try:
            lost = machine("stop", name="tree")
            assert birth(child) is None and unrelated.poll() is None
        finally:
            unrelated.terminate()
    assert not lost.get("already") and not lost.get("still_runs")
    lease.answers = [lost, lost]
    report, code = lease.job("stop", "dev", "tree")
    assert code == compute_job.LOST and "descendants" in report["reason"]
    assert compute_job.tool(lease.manager, "dev", "stop", name="tree")[1] == compute_job.LOST


@LINUX
def test_lost_keeper_with_an_unmarked_leader_still_stops_marked_children(machine):
    from dot_bridge.job_remote import birth

    machine.change = [("STOP_S = 10", "STOP_S = 0.3")]
    machine.sh(
        """setsid sh -c 'trap "" TERM; echo $$ > child; exec sleep 90' </dev/null >/dev/null 2>&1 &
exec env -u DOT_BRIDGE_JOB_RUN sh -c 'touch ready; exec sleep 90' >/dev/null 2>&1""",
        name="tree",
    )
    until(lambda: (machine.home / "ready").exists() and (machine.home / "child").exists())
    child = int((machine.home / "child").read_text())
    meta = json.loads((machine.folder("tree") / "job.json").read_text())
    os.kill(meta["keeper"], signal.SIGKILL)
    until(lambda: birth(meta["keeper"]) is None)
    lost = machine("stop", name="tree")
    assert birth(child) is None and birth(meta["pid"]) == meta["pid_birth"]
    assert lost["stop_unconfirmed"] and lost["still_runs"]


@LINUX
def test_uploaded_setup_script_is_owner_only(tmp_path, monkeypatch):
    destination = tmp_path / "received"
    script = b"# setup with a private fixture value\n"

    def local_transport(manager, lease, argv, route, capture):
        command = list(argv)
        command[-3] = str(destination)
        return None, 0, capture(command, os.environ.copy()), lease

    monkeypatch.setattr(compute_calls, "_connect", local_transport)
    previous = os.umask(0o022)
    try:
        compute_job.upload_setup(None, "dev", "setup.sh", script, "unit")
    finally:
        os.umask(previous)
    assert destination.read_bytes() == script
    assert destination.stat().st_mode & 0o777 == 0o600


def printed(argv):
    """A command as this PC shows it: on Windows one line for all shells there."""
    from dot_bridge.msys_paths import windows_line
    from dot_bridge.owned_compute import _display_command

    return windows_line(["dot_bridge", *argv[1:]]) if os.name == "nt" else _display_command(argv)["action"]


@pytest.mark.parametrize("home", ["C:/A Person/x", "C:/it's here"])
def test_job_followup_on_windows_is_one_line_for_every_shell(lease, monkeypatch, home):
    monkeypatch.setattr(compute_job, "os", SimpleNamespace(name="nt"))
    launcher = "C:/Program Files/dot_bridge.exe"
    monkeypatch.setattr(
        "dot_bridge.compute_admission.prefix", lambda manager: [launcher, "--codex-home", home, "compute"]
    )
    lease.answers = [dict(JOB, state="running")]
    monkeypatch.setattr(sys, "stdout", shown := io.StringIO())
    lease.job("start", "dev", "--", "make")
    assert f'dot_bridge --codex-home "{home}" compute job wait dev build\n' in shown.getvalue()
    assert "&" not in shown.getvalue() and launcher not in shown.getvalue()


@pytest.mark.parametrize("source", ["start", "timeout", "setup"])
def test_job_followup_keeps_selected_home(lease, capsys, monkeypatch, source):
    from dot_bridge.compute_admission import prefix

    if source == "start":
        lease.answers = [dict(JOB, state="running")]
        lease.job("start", "dev", "--", "make")
        text = capsys.readouterr().out
        actions = ["log", "wait"]
    elif source == "timeout":
        monkeypatch.setattr(compute_job, "follow", lambda *a, **k: (None, 75))
        result, code = lease.job("wait", "dev", "build", "--timeout", "1m", as_json=True)
        assert code == 75
        text = result["detail"]
        actions = ["wait"]
    else:
        monkeypatch.setattr(compute_calls, "push", lambda *args: ({"sha256": "ok"}, 0))
        monkeypatch.setattr(compute_job, "follow", lambda *a, **k: (None, 75))
        lease.answers = [dict(JOB, name="setup", state="running")]
        text = compute_job.setup(lease.manager, "dev", "setup.sh", b"true")["detail"]
        actions = ["wait"]
    for verb in actions:
        argv = [*prefix(lease.manager), "job", verb, "dev", "setup" if source == "setup" else "build"]
        assert printed(argv) in text
        args = cli._build_parser().parse_args(argv[1:])
        assert Path(args.codex_home) == lease.manager.home and args.job_action == verb


@pytest.mark.parametrize("action", ["list", "log", "stop"])
@pytest.mark.parametrize("mcp", [False, True])
def test_unreadable_job_reply_has_distinct_inspection(lease, action, mcp):
    from dot_bridge.compute_admission import prefix

    lease.answers = [{"raw": {"exit_code": 1, "stdout": "invalid"}}]
    with pytest.raises(BridgeError) as error:
        if mcp:
            compute_job.tool(lease.manager, "dev", action, name="build")
        else:
            lease.job(action, "dev", *([] if action == "list" else ["build"]))
    message = str(error.value)
    if mcp:
        expected = 'compute_status(lease="dev")' if action == "list" else 'compute_job(lease="dev", action="list")'
        assert expected in message and "dot_bridge" not in message
    else:
        words = ["status", "dev"] if action == "list" else ["job", "list", "dev"]
        argv = [*prefix(lease.manager), *words]
        assert printed(argv) in message
        assert cli._build_parser().parse_args(argv[1:]).compute_action == words[0]


@pytest.mark.parametrize(
    "action,code", [("wait", "no_such_job"), ("log", "another_run"), ("stop", "still_runs"), ("log", "machine_error")]
)
def test_job_refusal_points_to_the_same_lease_in_mcp(lease, action, code):
    reply = dict(
        error="Unavailable." if code == "machine_error" else "Inspect with dot_bridge compute job list.", code=code
    )
    lease.answers = [[reply] if action == "wait" else reply, dict(jobs=[])]
    with pytest.raises(BridgeError) as exc:
        compute_job.tool(lease.manager, "dev", action, name="build")
    assert exc.value.code == code and "dot_bridge" not in str(exc.value)
    assert 'compute_job(lease="dev", action="list")' in str(exc.value)
    assert compute_job.tool(lease.manager, "dev", "list") == ({"jobs": []}, 0)


@pytest.mark.parametrize("mcp", [False, True])
def test_used_start_request_points_to_the_same_lease(lease, mcp):
    from dot_bridge.compute_admission import prefix

    request = "a" * 32
    text = "Start request was already received. Inspect the retained runs with dot_bridge compute job list --json."
    lease.answers = [dict(error=text, code="request_used")]
    with pytest.raises(BridgeError) as exc:
        if mcp:
            compute_job.tool(lease.manager, "dev", "start", argv=["true"], request_id=request)
        else:
            lease.job("start", "dev", "--request-id", request, "--", "true")
    listing = (
        'compute_job(lease="dev", action="list")'
        if mcp
        else printed([*prefix(lease.manager), "job", "list", "dev"]) + " --json"
    )
    assert exc.value.code == "request_used" and str(exc.value).endswith(f"with {listing}.")


def test_log_finishes_while_another_process_holds_the_cursor_lock(lease, capsysbinary):
    directory = lease.manager.home / ".dot_bridge"
    directory.mkdir(exist_ok=True)
    holder = (
        "import sys; from filelock import FileLock\n"
        "with FileLock(sys.argv[1]):\n"
        " print('locked', flush=True); sys.stdin.read()\n"
    )
    with (
        subprocess.Popen(
            [PYTHON, "-c", holder, str(directory / "job-cursors.lock")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        ) as proc,
        ThreadPoolExecutor(1) as pool,
    ):
        try:
            assert proc.stdout.readline().strip() == b"locked"
            lease.answers = answers_of("page")
            read = pool.submit(lease.job, "log", "dev", "build", "--since-last")
            assert read.result(timeout=4) == (None, 0)
        finally:
            proc.stdin.close()
    out, err = capsysbinary.readouterr()
    assert out == b"text\n" and b"could not save the log offset" in err
    assert compute_job.seen(lease.manager.home, "dev/" + JOB["id"]) == 0


@pytest.mark.parametrize("contents", ["", "{", "[]", "[" * 1200 + "]" * 1200, '{"dev/0011aabb": 99}'])
@pytest.mark.parametrize("follow_log", [False, True])
def test_damaged_cursor_replays_available_text_and_repairs_position(
    lease, monkeypatch, capsysbinary, contents, follow_log
):
    path = lease.manager.home / ".dot_bridge" / "job-cursors.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(contents)

    def answer(since):
        start = min(since or 0, 5)
        return {"job": ENDED, "output": page(b"text\n"[start:], at=start)}

    def ask(manager, handle, verb, **spec):
        return answer(spec.get("since")), 0

    def follow(manager, handle, name, output, *, since, job_id):
        output(compute_job.page_bytes(answer(since)["output"]), 0)
        return ENDED, 0

    monkeypatch.setattr(compute_job, "ask", ask)
    monkeypatch.setattr(compute_job, "follow", follow)
    flags = ["--follow"] if follow_log else []
    assert lease.job("log", "dev", "build", "--since-last", *flags) == (None, 0)
    out, err = capsysbinary.readouterr()
    assert out == b"text\n" and b"offset" in err
    assert compute_job.seen(lease.manager.home, "dev/" + JOB["id"]) == 5


@pytest.mark.parametrize("mcp", [False, True])
def test_remote_listing_io_failure_points_to_lease_status(lease, mcp):
    import shlex

    lease.answers = [{"error": "Cannot read job records.", "code": "machine_error"}]
    with pytest.raises(BridgeError) as caught:
        if mcp:
            compute_job.tool(lease.manager, "dev", "list")
        else:
            lease.job("list", "dev")
    message = str(caught.value)
    assert caught.value.code == "machine_error" and "permissions" in message
    if mcp:
        assert 'compute_status(lease="dev")' in message
    else:
        line = message.split("Check the lease with ")[1].removesuffix(".")
        if os.name != "nt":
            args = cli._build_parser().parse_args(shlex.split(line)[1:])
            assert args.compute_action == "status" and Path(args.codex_home) == lease.manager.home


def test_lost_job_stop_advice_selects_its_lease_and_archived_name(lease, capsys):
    import shlex

    lost = dict(JOB, state="lost", still_runs=True, reason="Its keeper stopped.")
    lease.answers = [[{"job": lost}], dict(ENDED, state="stopped")]
    assert lease.job("wait", "dev", "build.1") == (None, 70)
    line = capsys.readouterr().err.rsplit("run ", 1)[-1].strip().removesuffix(".")
    args = cli._build_parser().parse_args(shlex.split(line)[1:])
    assert Path(args.codex_home) == lease.manager.home and args.lease == "dev" and args.name == "build.1"
    assert compute_job.command(lease.manager, args)[1] == 0
    assert lease.asked[-1] == ("stop", {"name": "build.1"})


def test_short_in_place_cursor_write_never_skips_unread_bytes(tmp_path, monkeypatch):
    import builtins
    from contextlib import contextmanager

    key = "build/00000001"
    compute_job.note_seen(tmp_path, key, 1990)

    def held(*args, **kwargs):
        raise PermissionError("rename refused")

    @contextmanager
    def short_write(path, *args, **kwargs):
        with builtins.open(path, *args, **kwargs) as stream:

            class Writer:
                seek = stream.seek

                def write(self, data):
                    # Only the first new digit reaches the disk. The old suffix still says 990.
                    limit = data.index(b"2200") + 1
                    return stream.write(data[:limit])

            yield Writer()

    monkeypatch.setattr(compute_job, "atomic_write_bytes", held)
    monkeypatch.setattr(compute_job, "open", short_write, raising=False)
    compute_job.save_place(tmp_path, key, 2200)
    assert compute_job.seen(tmp_path, key) in (0, 1990, 2200)


@LINUX
def test_stop_rejects_an_unmarked_process_named_in_job_metadata(tmp_path, monkeypatch):
    from dot_bridge import job_remote as remote

    monkeypatch.setenv("HOME", str(tmp_path))
    job = remote.folder() / "example"
    job.mkdir()
    pid = os.getpid()
    meta = dict(
        boot=remote.boot(),
        keeper=1,
        keeper_birth="absent",
        pid=pid,
        pid_birth=remote.birth(pid),
        name=job.name,
        id="test",
        argv=[],
        dir=str(tmp_path),
        started=1,
    )
    (job / "job.json").write_text(json.dumps(meta))
    monkeypatch.setattr(remote, "group", lambda *_: pytest.fail("unrelated process group selected"))
    with pytest.raises(remote.Refused, match="ownership"):
        remote.stop({"name": job.name})


def without_keeper(machine, *argv):
    """A job whose keeper was killed, with the process that leads it."""
    from dot_bridge.job_remote import birth

    machine("start", argv=list(argv), name="alone")
    meta = json.loads((machine.folder("alone") / "job.json").read_text())
    command = Path(f"/proc/{meta['pid']}/cmdline")
    until(lambda: b"300" in command.read_bytes().split(b"\0"))
    os.kill(meta["keeper"], signal.SIGKILL)
    until(lambda: birth(meta["keeper"]) is None)
    return lambda: birth(meta["pid"]) == meta["pid_birth"]


@LINUX
@pytest.mark.parametrize("streams", ["", ">/dev/null", "2>/dev/null", ">&-"])
def test_stop_after_keeper_loss_knows_a_job_without_its_environment(machine, streams):
    lives = without_keeper(machine, "sh", "-c", f"exec env -i sleep 300 {streams}")
    lost = machine("stop", name="alone")
    assert lost.get("stop_unconfirmed") and not lives()


@LINUX
def test_stop_after_keeper_loss_refuses_a_job_that_nothing_proves(machine):
    lives = without_keeper(machine, "sh", "-c", "exec env -i sleep 300 >/dev/null 2>&1")
    try:
        refused = machine("stop", name="alone")
        assert refused["code"] == "still_runs" and "ownership" in refused["error"] and lives()
    finally:
        os.kill(json.loads((machine.folder("alone") / "job.json").read_text())["pid"], signal.SIGKILL)


# What the system answers a user about a program of root.
OF_ROOT = """
def refusing(real):
    def asked(path, *args, **kwargs):
        if re.search(r"/proc/[0-9]+/(environ|fd/[12])$", str(path)):
            raise PermissionError(13, "Permission denied")
        return real(path, *args, **kwargs)
    return asked
def killpg(pid, number):
    raise PermissionError(1, "Operation not permitted")
Path.read_bytes, os.stat, os.killpg = refusing(Path.read_bytes), refusing(os.stat), killpg


def main():"""


@LINUX
@pytest.mark.parametrize("command", ["exec sleep 300", "exec env -i sleep 300"])
def test_stop_after_keeper_loss_asks_sudo_about_a_program_of_root(machine, command):
    programs = machine.home / "programs"
    programs.mkdir()
    (programs / "sudo").write_text('#!/bin/sh\n[ "$1" = -n ] && shift && exec "$@"\n')
    (programs / "sudo").chmod(0o700)
    lives = without_keeper(machine, "sh", "-c", command)
    machine.change = [("def main():", OF_ROOT)]
    machine.env["PATH"] = f"{programs}:{machine.env['PATH']}"
    lost = machine("stop", name="alone")
    assert lost.get("stop_unconfirmed") and not lives()


def sudo_can(script):
    return sys.platform.startswith("linux") and not subprocess.run(["sh", "-c", script], capture_output=True).returncode


SUDO = sudo_can("sudo -n true")
# sudo hides its process. Root reads it all the same, but not in a container without CAP_SYS_PTRACE.
SEEN = sudo_can("sudo -n sh -c 'cat /proc/$PPID/environ'")


@LINUX
@pytest.mark.skipif(not SUDO, reason="Needs sudo without a password.")
@pytest.mark.parametrize(
    "keeper", [True, pytest.param(False, marks=pytest.mark.skipif(not SEEN, reason="Root cannot read sudo here."))]
)
def test_stop_ends_a_job_that_sudo_leads(machine, keeper):
    if keeper:
        machine("start", argv=["sudo", "-n", "sleep", "300"], name="alone")
        assert machine("stop", name="alone")["state"] == "stopped"
    else:
        lives = without_keeper(machine, "sudo", "-n", "sleep", "300")
        assert machine("stop", name="alone").get("stop_unconfirmed") and not lives()


@LINUX
def test_an_ended_job_keeps_no_pipe_in_its_folder(machine):
    machine.sh("read -r _; echo out; echo err >&2; test -p /dev/stdout", name="done")
    assert machine.ended("done")["exit_code"] == 0 and sorted(machine.text("done").split()) == ["err", "out"]
    assert not any(path.is_fifo() for path in machine.folder("done").iterdir())


@LINUX
def test_nested_job_keeper_has_an_independent_environment(machine):
    inherited = "1" * 32
    machine.env["DOT_BRIDGE_JOB_RUN"] = inherited
    job = machine.sh("exec sleep 60", name="inner")
    try:
        assert job["state"] == "running"
        meta = json.loads((machine.folder("inner") / "job.json").read_bytes())
        environ = Path(f"/proc/{meta['keeper']}/environ").read_bytes().split(b"\0")
        assert f"DOT_BRIDGE_JOB_RUN={inherited}".encode() not in environ
    finally:
        machine("stop", name="inner")


@LINUX
def test_marked_processes_respect_login_ownership(tmp_path, monkeypatch):
    from dot_bridge import job_remote

    token = "a" * 32
    procs = tmp_path / "proc"
    procs.mkdir()
    owner = os.getuid()
    for pid, uid in ((101, owner), (102, owner + 1)):
        proc = procs / str(pid)
        proc.mkdir()
        (proc / "environ").write_bytes(b"DOT_BRIDGE_JOB_RUN=" + token.encode() + b"\0")
        (proc / "status").write_text(f"Uid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
    sent = []
    with monkeypatch.context() as patch:
        patch.setattr(job_remote, "Path", lambda _: procs)
        patch.setattr(os, "pidfd_open", lambda pid: os.open(procs / str(pid), os.O_DIRECTORY))
        patch.setattr(signal, "pidfd_send_signal", lambda fd, sig: sent.append(Path(f"/proc/self/fd/{fd}").resolve()))
        assert job_remote.marked_processes({"process_mark": token}, signal.SIGTERM)
    assert sent == [procs / "101"]
