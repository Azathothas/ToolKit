"""Audit round 11 (L1 = round 11, finding 1; S1 and T1 were seen live), offline.

Helpers come from the lifecycle tests: a fake Colab behind every code path. A few tests run real processes:
interpreters started from a directory with a planted module (L1), a detached driver with no console (S1,
Windows), pythonw with a planted import failure (L10, Windows), a sleeping child the leftover check must
find (T1). None of them reaches past this machine: tests/offline guards every Python a test starts (L11).
"""

import json
import os
import re
import socket
import subprocess
import sys
import sysconfig
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from gcprofile import cli, compat, envcheck, keepalive, kernel, ledger, runtimes, spawn, upstream
from gcprofile.config import data_dir, profile_dir, sessions_path
from gcprofile.errors import GcError, redact
from gcprofile.fsutil import write_json
from gcprofile.output import Output
from gcprofile.spawn import _wmi_spawn as REAL_WMI_SPAWN  # before conftest swaps it for a refusal

import procutil
from test_lifecycle import FakeApi, colab, events, profile, session  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
OFFLINE = Path(__file__).resolve().parent / "offline"
WINDOWS = sys.platform == "win32"


def _gc(who="alpha") -> Path:
    """gc_profile's own copy of the sessions (round 12; it replaced sessions.json.bak)."""
    return sessions_path(who).with_name("sessions.gc.json")


def _gc_sessions(who="alpha") -> dict:
    return json.loads(_gc(who).read_text(encoding="utf-8"))["sessions"]


def _plant(directory: Path, module: str) -> Path:
    """A module named `module` in `directory` that leaves a marker file when imported."""
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / f"{module}-was-imported"
    (directory / f"{module}.py").write_text(f"open({str(marker)!r}, 'w').write('planted')\n", encoding="utf-8")
    return marker


def _child_env(**extra) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GC_PROFILE")}
    env["PYTHONPATH"] = os.pathsep.join([str(OFFLINE), str(ROOT / "src")])
    return {**env, **extra}


# ---- L1: nothing is imported from the current directory -----------------------------------------------------

def test_the_supervisor_runs_with_safe_path_in_its_profiles_directory(colab, monkeypatch, tmp_path):  # L1
    session("dev", "m-s-1")
    started = []
    monkeypatch.setattr(spawn, "spawn_detached",
                        lambda argv, **kwargs: started.append((argv, kwargs)) or {"pid": os.getpid(), "path": "detached"})
    keepalive.start(profile(), "dev", interval_minutes=20, mode="exec", max_hours=1)
    argv, kwargs = started[0]
    assert argv[1:4] == ["-P", "-m", "gcprofile"] and kwargs["cwd"] == str(profile_dir("alpha"))
    # The same interpreter options, run from a directory with a planted module: it is never imported.
    work = tmp_path / "work"
    marker = _plant(work, "filelock")
    result = subprocess.run([sys.executable, *argv[1:4], "version", "--json"], cwd=work, env=_child_env(),
                            capture_output=True, timeout=120)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert not marker.exists()
    result = subprocess.run([sys.executable, "-m", "gcprofile", "version", "--json"], cwd=work, env=_child_env(),
                            capture_output=True, timeout=120)
    assert marker.exists()  # what -P prevents: -m alone imports the planted module


def test_the_wmi_bootstrap_and_the_official_cli_run_with_safe_path(colab, monkeypatch, tmp_path):  # L1
    seen = {}

    def run(argv, **kwargs):
        seen.update(kwargs["env"])
        return SimpleNamespace(returncode=0, stdout="0 4242", stderr="")

    monkeypatch.setattr(spawn.subprocess, "run", run)
    REAL_WMI_SPAWN(["prog"], log_path=tmp_path / "x.log", env={}, cwd=str(tmp_path), handoff_dir=tmp_path / "spawn")
    assert re.search(r"pythonw?(\.exe)?\"? -P -m gcprofile\.spawn ", seen["GC_PROFILE_SPAWN_COMMAND"])
    assert upstream.colab_command("sessions")[1:4] == ["-P", "-m", "colab_cli.cli"]
    assert runtimes._launcher_argv()[1:] == ["-P", "-m", "gcprofile"]  # ssh-config's ProxyCommand
    # The official CLI's own ProxyCommand (`python -m colab_cli.cli`, run by ssh from the user's directory)
    # inherits PYTHONSAFEPATH: a module planted there is not imported either.
    env = upstream.profile_env(profile())
    assert env["PYTHONSAFEPATH"] == "1"
    work = tmp_path / "work"
    marker = _plant(work, "timeit")
    result = subprocess.run([sys.executable, "-m", "timeit", "-n", "1", "pass"], cwd=work, env=env,
                            capture_output=True, timeout=120)
    assert result.returncode == 0 and not marker.exists(), result.stderr.decode(errors="replace")


# ---- L2, L9: the official CLI's removal of the last session stays; a write cut short is finished -------------
# (Round 12 replaced the backup with gc_profile's own copy; round 14 takes no removal from sessions.json.)

def test_a_passthrough_stop_of_the_last_session_stays_stopped(colab, monkeypatch):  # L2
    from colab_cli.state import StateStore

    monkeypatch.setattr("gcprofile.oauth.load_credentials", lambda p: None)
    session("dev", "m-s-1")

    def official_cli(p, argv):  # `colab stop dev`: upstream's own plain store removes the last one
        StateStore(str(sessions_path("alpha"))).remove("dev")
        return 0

    monkeypatch.setattr(upstream, "_call", official_cli)
    assert cli.main(["colab", "--", "stop", "dev"]) == 0
    assert json.loads(sessions_path("alpha").read_text(encoding="utf-8")) == {}
    assert _gc_sessions() == {}  # gc_profile's copy takes the official CLI's removal
    assert runtimes._local_sessions(profile()) == {}
    monkeypatch.setattr(upstream, "_call", lambda p, argv: 0)
    assert cli.main(["colab", "--", "sessions"]) == 0  # the next pass-through has nothing to undo
    assert json.loads(sessions_path("alpha").read_text(encoding="utf-8")) == {}
    assert runtimes._local_sessions(profile()) == {}


def test_an_emptied_plain_file_removes_nothing(colab):  # L2, round 14: no removal is taken from it
    session("dev", "m-s-1")
    sessions_path("alpha").write_text("{}", encoding="utf-8")
    assert set(runtimes._local_sessions(profile())) == {"dev"}


def test_a_write_cut_short_between_our_copy_and_the_plain_file_is_finished(colab, monkeypatch):  # L9
    from gcprofile.sessionstore import store_class

    session("dev", "m-s-1")
    real = store_class()._write_plain

    def killed(self, sessions):
        raise KeyboardInterrupt  # as if killed after gc_profile's copy (dev, w2), before the plain file

    monkeypatch.setattr(store_class(), "_write_plain", killed)
    with pytest.raises(KeyboardInterrupt):
        session("w2", "m-s-2")
    monkeypatch.setattr(store_class(), "_write_plain", real)
    assert set(json.loads(sessions_path("alpha").read_text(encoding="utf-8"))) == {"dev"}
    assert set(runtimes._local_sessions(profile())) == {"dev", "w2"}
    assert set(compat.read_sessions(runtimes._store(profile()))) == {"dev", "w2"}
    session("w3", "m-s-3")  # the next write starts from gc_profile's copy: w2 is not lost
    assert set(json.loads(sessions_path("alpha").read_text(encoding="utf-8"))) == {"dev", "w2", "w3"}
    assert set(_gc_sessions()) == {"dev", "w2", "w3"}


def test_the_official_clis_own_add_is_taken(colab):  # L9
    session("dev", "m-s-1")
    data = json.loads(sessions_path("alpha").read_text(encoding="utf-8"))
    data["gpu"] = {**data["dev"], "name": "gpu", "endpoint": "m-g-1"}
    sessions_path("alpha").write_text(json.dumps(data), encoding="utf-8")
    assert set(runtimes._local_sessions(profile())) == {"dev", "gpu"}


# ---- L8: pass-throughs that may assign are refused while sessions cannot be read -----------------------------

@pytest.mark.parametrize("words", [["new"], ["run", "job.py"], ["ssh"], ["exec", "print(1)"], ["--auth", "adc", "new"]],
                         ids=["new", "run", "ssh", "exec", "global-option"])
def test_passthroughs_that_may_assign_wait_for_readable_sessions(colab, monkeypatch, capsys, words):  # L8
    monkeypatch.setattr("gcprofile.oauth.load_credentials", lambda p: None)
    session("dev", "m-s-1")
    for path in (sessions_path("alpha"), _gc()):
        path.write_text('{"dev": {"na', encoding="utf-8")
    called = []
    monkeypatch.setattr(upstream, "exec_passthrough", lambda p, argv: called.append(argv) or 0)
    monkeypatch.setattr(upstream, "run_teeing_stderr", lambda *a, **k: called.append(a) or (0, ""))
    assert cli.main(["--json", "colab", "--", *words]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["reason"] == "sessions_unreadable" and called == []
    assert cli.main(["colab", "--", "sessions"]) == 0 and called == [["sessions"]]  # reading is still fine


# ---- L3: the WMI handoff is sealed, allowlisted and kept apart; status reads only records ---------------------

def test_the_wmi_handoff_is_sealed_allowlisted_and_in_its_own_directory(monkeypatch, tmp_path):  # L3
    monkeypatch.setenv("GCP_TEST_SECRET_TOKEN", "sekrit-value-123")
    seen = {}

    def run(argv, **kwargs):
        seen.update(kwargs["env"])
        return SimpleNamespace(returncode=0, stdout="0 4242", stderr="")

    monkeypatch.setattr(spawn.subprocess, "run", run)
    env = {"PATH": os.environ["PATH"], "GCP_TEST_SECRET_TOKEN": "sekrit-value-123", "GC_PROFILES_CONFIG": "c.json",
           "COLAB_CLI_REQUEST_TIMEOUT": "5", "AWS_SECRET_ACCESS_KEY": "aws-sekrit-456", "https_proxy": "http://p:1"}
    log = tmp_path / "keepalive" / "dev.log"
    assert REAL_WMI_SPAWN(["prog", "arg"], log_path=log, env=env, cwd=str(tmp_path),
                          handoff_dir=tmp_path / "spawn") == 4242
    [handoff] = list((tmp_path / "spawn").iterdir())
    assert handoff.suffix == ".handoff" and not (tmp_path / "keepalive").exists()
    raw = handoff.read_bytes()
    assert b"sekrit" not in raw
    if WINDOWS:
        assert b"PATH" not in raw and b"prog" not in raw  # DPAPI-sealed, not plaintext JSON
    data = spawn.read_handoff(handoff)
    assert set(data["env"]) == {"PATH", "GC_PROFILES_CONFIG", "COLAB_CLI_REQUEST_TIMEOUT", "https_proxy"}
    assert data["argv"] == ["prog", "arg"] and data["log"] == str(log)
    assert "GCP_TEST_SECRET_TOKEN" not in seen  # nor in the environment powershell.exe gets
    assert str(handoff) in seen["GC_PROFILE_SPAWN_COMMAND"] and str(log) in seen["GC_PROFILE_SPAWN_COMMAND"]


def test_every_spawn_path_passes_the_allowlisted_environment(monkeypatch, tmp_path):  # L3
    monkeypatch.setenv("GCP_TEST_SECRET_TOKEN", "sekrit-value-123")
    monkeypatch.setenv("GC_PROFILE_X", "kept")
    given = []

    class Child:
        pid = 1

        def __init__(self, argv, **kwargs):
            given.append(kwargs)

    monkeypatch.setattr(spawn.subprocess, "Popen", Child)
    spawn.spawn_detached(["prog"], log_path=tmp_path / "x.log")
    assert "GCP_TEST_SECRET_TOKEN" not in given[0]["env"] and given[0]["env"]["GC_PROFILE_X"] == "kept"
    assert given[0]["cwd"] == str(tmp_path)


def test_keepalive_status_lists_records_only(colab, run_cli):  # L3
    folder = profile_dir("alpha") / "keepalive"
    folder.mkdir(parents=True, exist_ok=True)
    write_json(folder / ".spawn-0123.json", {"argv": ["x"], "env": {"SECRET": "sekrit-value-123"}, "log": "l"})
    write_json(folder / "notes.json", {"anything": True})
    write_json(folder / "dev.json", {"state": "stopped", "stopReason": "requested", "pings": 3})
    assert [row["name"] for row in keepalive.all_status(profile())] == ["dev"]
    code, out, _, data = run_cli("keepalive", "status", json_out=True)
    assert code == 0 and "sekrit" not in out
    # A supervisor stopped on request is history: listed with --history (round 28), not by default.
    code, out, err, _ = run_cli("keepalive", "status", "--history")
    assert code == 0 and "dev" in out and "Traceback" not in err
    code, out, _, _ = run_cli("keepalive", "status")
    assert code == 0 and "dev" not in out


def test_start_sweeps_stale_handoffs(colab, monkeypatch):  # L3
    session("dev", "m-s-1")
    spawn_dir, legacy_dir = profile_dir("alpha") / "spawn", profile_dir("alpha") / "keepalive"
    spawn_dir.mkdir(parents=True, exist_ok=True)
    legacy_dir.mkdir(parents=True, exist_ok=True)
    old, fresh, legacy = spawn_dir / "a.handoff", spawn_dir / "b.handoff", legacy_dir / ".spawn-c.json"
    for path in (old, fresh, legacy):
        path.write_bytes(b"x")
    past = time.time() - 600
    os.utime(old, (past, past))
    os.utime(legacy, (past, past))
    monkeypatch.setattr(spawn, "spawn_detached", lambda argv, **kwargs: {"pid": os.getpid(), "path": "detached"})
    keepalive.start(profile(), "dev", interval_minutes=20, mode="exec", max_hours=1)
    assert not old.exists() and not legacy.exists() and fresh.exists()


def test_the_bootstrap_writes_its_own_failure_to_the_log(tmp_path):  # L3
    log = tmp_path / "dev.log"
    assert spawn._bootstrap(str(tmp_path / "gone.handoff"), str(log)) == 1
    text = log.read_text(encoding="utf-8")
    assert "spawn bootstrap failed" in text and "FileNotFoundError" in text
    sealed = spawn.write_handoff(tmp_path / "spawn", {"argv": [str(tmp_path / "no-such-program")], "env": {},
                                                      "log": str(log), "cwd": None})
    assert spawn._bootstrap(str(sealed), str(log)) == 1 and not sealed.exists()
    assert log.read_text(encoding="utf-8").count("spawn bootstrap failed") == 2


# ---- L4: real WMI processes only on request ----------------------------------------------------------------

def test_a_child_that_runs_the_real_spawn_path_refuses_wmi_too(tmp_path):  # L4
    from test_round10 import WMI_GUARD

    code = WMI_GUARD + ("\ntry:\n    spawn._wmi_spawn(['x'], log_path='l', env={}, cwd='.', handoff_dir='h')\n"
                        "except OSError as error:\n    print('refused:', error)\n")
    result = subprocess.run([sys.executable, "-c", code], env=_child_env(), capture_output=True, timeout=120)
    assert b"refused: tests do not create processes through WMI" in result.stdout, result.stderr


# ---- L5: a kernel listing that cannot be read never starts a kernel -----------------------------------------

@pytest.mark.parametrize("reply, expected", [
    ((200, [{"id": "k-1"}, {"id": "k-2"}]), ("found", "k-1")),
    ((200, []), ("none", None)),
    ((503, []), ("unknown", None)),
    ((200, {"kernels": []}), ("unknown", None)),
    ((200, ValueError("not JSON")), ("unknown", None)),
    (TimeoutError, ("unknown", None)),
], ids=["found", "none", "5xx", "not-a-list", "not-json", "timeout"])
def test_the_kernel_listing_has_three_answers(monkeypatch, reply, expected):  # L5
    import requests

    def get(url, **kwargs):
        if reply is TimeoutError:
            raise requests.Timeout("slow")
        status, body = reply

        def json_():
            if isinstance(body, Exception):
                raise body
            return body

        return SimpleNamespace(status_code=status, json=json_)

    monkeypatch.setattr(requests, "get", get)
    assert kernel._first_kernel("https://u", "T") == expected


@pytest.mark.parametrize("listed", ["unknown", "none"])
def test_execute_direct_starts_a_kernel_only_when_there_is_none(monkeypatch, listed):  # L5
    made = []

    class Runtime:
        store_history = True

        def __init__(self, url, token, **kwargs):
            made.append(kwargs["kernel_id"])

        def execute_code(self, code, output_hook=None, timeout=None):
            return []

        def stop(self):
            pass

    monkeypatch.setattr(kernel, "_runtime_class", lambda: Runtime)
    monkeypatch.setattr(kernel, "_first_kernel", lambda url, token: (listed, None))
    if listed == "unknown":
        with pytest.raises(GcError) as caught:
            kernel.execute_direct("https://u", "T", "pass")
        assert caught.value.reason == "kernel_unknown" and made == []  # no runtime, so no new kernel
    else:
        assert kernel.execute_direct("https://u", "T", "pass").exit_code == 0 and made == [None]


# ---- L6, L15: in test_launchers.py (the shims, a checkout path cmd.exe would split) --------------------------

# ---- L7: the supervisor's own pid is never overwritten, and stop ends that process -----------------------------

LAUNCHER_PID, SUPERVISOR_PID = 4_000_001, 4_000_002


def test_start_never_overwrites_the_pid_the_supervisor_records(colab, monkeypatch):  # L7
    session("dev", "m-s-1")
    p = profile()
    supervisors = []

    def spawn_detached(argv, **kwargs):
        # The supervisor starts at once and records itself while `start` is still finishing its record.
        thread = threading.Thread(target=keepalive.record_self, args=(p, "dev", SUPERVISOR_PID, "s-start"))
        thread.start()
        supervisors.append(thread)
        thread.join(1.0)
        return {"pid": LAUNCHER_PID, "path": "wmi"}

    monkeypatch.setattr(spawn, "spawn_detached", spawn_detached)
    monkeypatch.setattr(keepalive, "process_started", lambda pid: f"t{pid}")
    keepalive.start(p, "dev", interval_minutes=20, mode="exec", max_hours=1)
    supervisors[0].join(30)
    state = json.loads(keepalive._state_path(p, "dev").read_text(encoding="utf-8"))
    assert (state["pid"], state["pidStarted"], state["pidFrom"]) == (SUPERVISOR_PID, "s-start", "supervisor")
    assert (state["launcherPid"], state["spawn"], state["mode"]) == (LAUNCHER_PID, "wmi", "exec")


def test_a_start_that_could_not_spawn_leaves_the_record_as_it_was(colab, monkeypatch):  # L7
    session("dev", "m-s-1")
    p = profile()
    path = keepalive._state_path(p, "dev")
    write_json(path, {"state": "stopped", "stopReason": "max_hours", "pings": 7})
    before = path.read_bytes()

    def refused(argv, **kwargs):
        raise OSError("no process")

    monkeypatch.setattr(spawn, "spawn_detached", refused)
    with pytest.raises(OSError):
        keepalive.start(p, "dev", interval_minutes=20, mode="exec", max_hours=1)
    assert path.read_bytes() == before
    path.unlink()
    with pytest.raises(OSError):
        keepalive.start(p, "dev", interval_minutes=20, mode="exec", max_hours=1)
    assert not path.exists()


def test_stop_ends_the_supervisor_itself_not_only_its_launcher(colab, monkeypatch):  # L7
    p = profile()
    path = keepalive._state_path(p, "dev")
    write_json(path, {"state": "running", "pid": LAUNCHER_PID, "pidStarted": "tL", "launcherPid": LAUNCHER_PID,
                      "launcherStarted": "tL", "mode": "exec"})
    running = {LAUNCHER_PID, SUPERVISOR_PID}  # the supervisor is stuck: it never reads the stop file
    terminated = []
    clock = {"now": 0.0, "recorded": False}

    def sleep(seconds):
        clock["now"] += seconds
        if not clock["recorded"]:
            # Round 12: one that starts only now, after the stop file, finds it and never runs a cycle.
            clock["recorded"] = True
            assert keepalive.record_self(p, "dev", 4000003, "tX") is None

    # It started behind its launcher and recorded itself; the launcher (a WMI bootstrap) waits for it.
    monkeypatch.setattr(keepalive, "same_process", lambda pid, started: pid in running)
    assert keepalive.record_self(p, "dev", SUPERVISOR_PID, "tS")["pid"] == SUPERVISOR_PID

    def terminate(pid, started, **_):
        terminated.append(pid)
        running.discard(pid)
        if pid == SUPERVISOR_PID:
            running.discard(LAUNCHER_PID)  # the launcher (a WMI bootstrap) waits for it, then exits
        return True

    monkeypatch.setattr(keepalive.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(keepalive.time, "sleep", sleep)
    monkeypatch.setattr(keepalive, "same_process", lambda pid, started: pid in running)
    monkeypatch.setattr(keepalive, "_terminate", terminate)
    result = keepalive.stop(p, "dev", reason="requested")
    assert SUPERVISOR_PID in terminated and SUPERVISOR_PID not in running
    assert result["exited"] is True and result["terminated"] is True


def test_stop_never_ends_a_launcher_pid_recorded_without_its_start_time(colab, monkeypatch):  # L7
    p = profile()  # a record from an earlier version: the supervisor's own pid, its launcher's pid alone
    write_json(keepalive._state_path(p, "dev"), {"state": "running", "pid": SUPERVISOR_PID, "pidStarted": "tS",
                                                 "launcherPid": LAUNCHER_PID})
    running, terminated = {SUPERVISOR_PID, LAUNCHER_PID}, []  # LAUNCHER_PID: some other process by now
    clock = {"now": 0.0}
    monkeypatch.setattr(keepalive.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(keepalive.time, "sleep", lambda s: clock.__setitem__("now", clock["now"] + s))
    monkeypatch.setattr(keepalive, "same_process", lambda pid, started: pid in running)
    monkeypatch.setattr(keepalive, "_terminate", lambda pid, started, **_: terminated.append(pid) or running.discard(pid) or True)
    assert keepalive.stop(p, "dev")["exited"] is True
    assert terminated == [SUPERVISOR_PID] and LAUNCHER_PID in running


def test_stop_does_not_call_a_supervisor_gone_while_it_still_runs(colab, monkeypatch):  # L7
    p = profile()
    write_json(keepalive._state_path(p, "dev"), {"state": "running", "pid": SUPERVISOR_PID, "pidStarted": "tS",
                                                 "pidFrom": "supervisor", "launcherPid": LAUNCHER_PID})
    clock = {"now": 0.0}
    monkeypatch.setattr(keepalive.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(keepalive.time, "sleep", lambda s: clock.__setitem__("now", clock["now"] + s))
    monkeypatch.setattr(keepalive, "same_process", lambda pid, started: pid == SUPERVISOR_PID)
    monkeypatch.setattr(keepalive, "_terminate", lambda pid, started, **_: False)  # it cannot be ended
    result = keepalive.stop(p, "dev", reason="requested")
    assert result["exited"] is False


# ---- L10: keepalive resume says what it did, and whether the packages are uv.lock's ---------------------------

def test_resume_logs_and_warns_when_packages_differ_from_the_lock(colab, monkeypatch, run_cli):  # L10
    monkeypatch.setattr(envcheck, "lock_mismatches", lambda lock=None: ["filelock: installed 1.0, uv.lock 2.0"])
    code, _, err, data = run_cli("-p", "alpha", "keepalive", "resume", json_out=True)
    assert code == 0 and data["environment"] == {"matchesLock": False,
                                                 "mismatches": ["filelock: installed 1.0, uv.lock 2.0"]}
    assert "differ from uv.lock" in err and "uv sync --frozen" in err
    log = (data_dir() / "resume.log").read_text(encoding="utf-8")
    assert "filelock: installed 1.0, uv.lock 2.0" in log and "done: 0 resumed" in log


def test_the_lock_check_compares_what_uv_sync_would(tmp_path):  # L10
    from importlib import metadata

    installed = metadata.version("filelock")
    lock = tmp_path / "uv.lock"
    lock.write_text(f'''version = 1
[[package]]
name = "gc-profile"
source = {{ editable = "." }}
dependencies = [
    {{ name = "filelock" }},
    {{ name = "gcp-test-not-installed" }},
    {{ name = "pytest", marker = "python_full_version < '3'" }},
]
[package.dev-dependencies]
dev = [{{ name = "requests" }}]
[[package]]
name = "filelock"
version = "0.0.1"
[[package]]
name = "gcp-test-not-installed"
version = "1.2.3"
[[package]]
name = "pytest"
version = "0.0.1"
[[package]]
name = "requests"
version = "0.0.1"
''', encoding="utf-8")
    assert envcheck.lock_mismatches(lock) == [f"filelock: installed {installed}, uv.lock 0.0.1",
                                              "gcp-test-not-installed: not installed (uv.lock 1.2.3)"]
    assert envcheck.lock_mismatches(ROOT / "uv.lock") == []  # this checkout, as the tests run it
    from gcprofile import doctor

    assert doctor._lock_check()["state"] == "ok"


@pytest.mark.skipif(not WINDOWS, reason="pythonw.exe is Windows'")
def test_a_windowless_resume_that_cannot_even_import_says_so_in_its_log(tmp_path):  # L10
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    planted = tmp_path / "planted"
    planted.mkdir()
    (planted / "filelock.py").write_text("raise ImportError('simulated: a dependency the pull added')\n")
    config = tmp_path / "c.json"
    env = _child_env(GC_PROFILES_CONFIG=str(config))
    env["PYTHONPATH"] = os.pathsep.join([str(planted), env["PYTHONPATH"]])
    # As Task Scheduler starts it: no standard handles at all (pythonw then has no sys.stdout or sys.stderr).
    nothing = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESTDHANDLES, hStdInput=0, hStdOutput=0, hStdError=0)
    argv = [str(pythonw), "-P", "-m", "gcprofile", "-q", "keepalive", "resume", "--all-profiles"]
    result = subprocess.run(argv, env=env, cwd=tmp_path, timeout=120, startupinfo=nothing)
    log = (tmp_path / "c.d" / "resume.log").read_text(encoding="utf-8")
    assert result.returncode == 2 and "could not start" in log and "simulated: a dependency" in log
    # and one that starts writes what it answered there too (no profiles here: nothing resumed, and why)
    env["PYTHONPATH"] = env["PYTHONPATH"].split(os.pathsep, 1)[1]
    result = subprocess.run(argv, env=env, cwd=tmp_path, timeout=120, startupinfo=nothing)
    after = (tmp_path / "c.d" / "resume.log").read_text(encoding="utf-8")[len(log):]
    assert result.returncode == 1 and "failed: GcError: No profile" in after  # resume's own line
    assert "gc_profile: No profile" in after and "hint:" in after, after  # and its stderr, which went nowhere


# ---- L11: every Python a test starts is offline -------------------------------------------------------------

PROBE = r'''
import socket, sys
out = []
for attempt in (lambda: socket.getaddrinfo("example.invalid", 443),
                lambda: socket.create_connection(("192.0.2.1", 9), timeout=1)):
    try:
        attempt()
        out.append("reached")
    except OSError as error:
        out.append("offline" if "tests are offline" in str(error) else "other:" + type(error).__name__)
open(sys.argv[1], "w").write(" ".join(out))
'''


def test_this_process_is_offline_but_loopback_works():  # L11
    for call in (lambda: socket.gethostbyname("example.invalid"), lambda: socket.gethostbyname_ex("example.invalid"),
                 lambda: socket.create_connection(("192.0.2.1", 9), timeout=1),
                 lambda: socket.socket().connect(("192.0.2.1", 9)),
                 lambda: socket.socket().connect_ex(("192.0.2.1", 9))):
        with pytest.raises(OSError, match="tests are offline"):
            call()
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        with socket.create_connection(server.getsockname(), timeout=5):
            pass


def test_a_child_python_and_the_colab_passthrough_are_offline(colab, monkeypatch, tmp_path):  # L11
    seen = tmp_path / "child.txt"
    subprocess.run([sys.executable, "-c", PROBE, str(seen)], timeout=120, check=True)
    assert seen.read_text() == "offline offline"
    through = tmp_path / "passthrough.txt"
    monkeypatch.setattr(upstream, "colab_command", lambda *args: [sys.executable, "-P", "-c", PROBE, str(through)])
    assert upstream.exec_passthrough(profile(), ["sessions"]) == 0
    assert through.read_text() == "offline offline"


# ---- L13, L14, L16 ------------------------------------------------------------------------------------------

def test_redact_keeps_tuples_and_the_answer_is_not_flagged(capsys):  # L13
    assert redact(("a", "b")) == ("a", "b") and isinstance(redact(("a", ["b"])), tuple)
    out = Output(json_mode=True)
    out.result({"pair": ("a", "b")})
    out.finish()
    assert "redacted" not in json.loads(capsys.readouterr().out)


def test_a_torn_archive_append_is_cut_back_and_never_doubled(isolated, tmp_path):  # L14
    pending, archive = tmp_path / "pending.jsonl", tmp_path / "archive.jsonl"
    lines = [json.dumps({"event": "e", "n": n}) + "\n" for n in range(4)]
    pending.write_text("".join(lines), encoding="utf-8")
    archive.write_text('{"event": "old"}\n' + lines[0] + lines[1][:9], encoding="utf-8")  # torn inside line 2
    ledger._commit_archive(pending, archive)
    assert archive.read_text(encoding="utf-8").splitlines() == ['{"event": "old"}'] + [line.strip() for line in lines]
    assert not pending.exists()
    pending.write_text("".join(lines), encoding="utf-8")
    archive.write_text(lines[0] + lines[1], encoding="utf-8")  # cut at a line's end: two of four were appended
    ledger._commit_archive(pending, archive)
    assert archive.read_text(encoding="utf-8") == "".join(lines)
    pending.write_text("".join(lines), encoding="utf-8")
    ledger._commit_archive(pending, archive)  # all of them were: nothing again
    assert archive.read_text(encoding="utf-8") == "".join(lines)


def test_the_tailnet_policy_example_lets_a_tagged_machine_ssh_in():  # L16
    text = (ROOT / "docs" / "internals.md").read_text(encoding="utf-8")
    snippet = text.split("A minimal policy (HuJSON, merge it into yours):", 1)[1].split("```jsonc", 1)[1]
    snippet = snippet.split("```", 1)[0]
    policy = json.loads(re.sub(r"//[^\n]*", "", snippet))
    tagged = [rule for rule in policy["ssh"] if any(src.startswith("tag:") for src in rule["src"])]
    assert tagged and all(rule["action"] == "accept" for rule in tagged)
    for rule in tagged:
        assert any(set(rule["src"]) <= set(grant["src"]) for grant in policy["grants"])  # and network access
        assert all(src in policy["tagOwners"] for src in rule["src"])


# ---- S1: output reaches the caller from a process without a console ------------------------------------------

DRIVER = r'''
import json, os, sys
from types import SimpleNamespace
from gcprofile import upstream
# The official CLI, standing in: it prints, and runs a child that prints (as it runs ssh).
STANDIN = ("import subprocess, sys; print('official-cli', flush=True); "
           "subprocess.call([sys.executable, '-c', 'print(\"ssh-output\", flush=True)'])")
upstream.colab_command = lambda *args: [sys.executable, "-c", STANDIN]
upstream.profile_env = lambda profile, base=None: dict(os.environ)
profile = SimpleNamespace(name="p", email="p@example.com")
first = upstream.exec_passthrough(profile, ["ssh"])
second, _ = upstream.run_teeing_stderr(profile, ["new"])
print("driver", first, second, flush=True)
'''


@pytest.mark.skipif(not WINDOWS, reason="consoles are Windows'")
def test_passthrough_output_reaches_the_callers_handles_without_a_console(tmp_path):  # S1
    base = getattr(sys, "_base_executable", sys.executable)  # no venv trampoline (which would bring a console)
    paths = [str(OFFLINE), str(ROOT / "src"), sysconfig.get_paths()["purelib"]]
    out, err = tmp_path / "out.txt", tmp_path / "err.txt"
    with open(out, "wb") as stdout, open(err, "wb") as stderr:
        driver = subprocess.Popen([base, "-c", DRIVER, str(tmp_path)], stdin=subprocess.DEVNULL, stdout=stdout,
                                  stderr=stderr, env=_child_env(PYTHONPATH=os.pathsep.join(paths),
                                                                GC_PROFILES_CONFIG=str(tmp_path / "gc_profiles.json")),
                                  creationflags=subprocess.DETACHED_PROCESS)  # no console at all
        assert driver.wait(timeout=120) == 0, err.read_text(errors="replace")
    text = out.read_text(errors="replace")
    assert text.count("official-cli") == 2 and text.count("ssh-output") == 2 and "driver 0 0" in text, text


# ---- T1: no test leaves a process behind ----------------------------------------------------------------------

def test_the_leftover_check_finds_and_ends_what_a_test_left(tmp_path):  # T1
    child = subprocess.Popen([sys.executable, "-c", "import sys, time; time.sleep(120)", str(tmp_path / "marker")],
                             stdin=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 30
        while not procutil.started_under(tmp_path) and time.monotonic() < deadline:
            time.sleep(0.1)
        left = procutil.leftovers(tmp_path, grace=0.5)
        assert child.pid in [pid for pid, _parent, _line in left]
        assert child.wait(timeout=30) is not None and procutil.started_under(tmp_path) == []
    finally:
        child.kill()
        child.wait()
