"""Audit round 17 (S1 = round 17, finding 1; V18/V19: live measurements), offline.

systemd is stood in for as in test_round13.py, by scripts on PATH: here a `systemd-run` that keeps a state file
per unit (gone once its process ends, as --collect unloads it) and a `systemctl` that answers `show` and `stop`
from those files.
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from gcprofile import cli, kernel, keepalive, ledger, runtimes, spawn
from gcprofile.errors import GcError

from test_lifecycle import FakeApi, colab, created, events, listing, profile, session  # noqa: F401
from test_round12 import _official_add, official_cli, signed_in  # noqa: F401
from test_round13 import FAKE_LOGINCTL, _stand_in

UNIT = "gc-ka-alpha-dev-0123abcd"

FAKE_SYSTEMD_RUN = r'''
import json, os, subprocess, sys
args = sys.argv[1:]
units = os.environ["FAKE_SYSTEMD_UNITS"]
with open(os.path.join(units, "calls.jsonl"), "a", encoding="utf-8") as f:
    f.write(json.dumps(["systemd-run", *args]) + "\n")
options = args[:args.index("--")]
unit = next(o.split("=", 1)[1] for o in options if o.startswith("--unit="))
env = {name: os.environ[name] for name in (o.split("=", 1)[1] for o in options if o.startswith("--setenv="))
       if name in os.environ}
log = next(o.split("append:", 1)[1] for o in options if o.startswith("--property=StandardOutput=append:"))
cwd = next(o.split("=", 1)[1] for o in options if o.startswith("--working-directory="))
state = os.path.join(units, unit)
with open(state, "w") as f:
    f.write("active")
# The service: its command, and the unit unloaded (--collect) once that ends.
with open(log, "a") as out:
    subprocess.Popen([sys.executable, os.environ["FAKE_SERVICE"], state, *args[args.index("--") + 1:]], env=env,
                     cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=out)
'''

FAKE_SERVICE = r'''
import os, subprocess, sys
state = sys.argv[1]
child = subprocess.Popen(sys.argv[2:])
with open(state + ".pid", "w") as f:
    f.write(str(child.pid))
child.wait()
for path in (state, state + ".pid"):
    try:
        os.remove(path)
    except OSError:
        pass
'''

FAKE_SYSTEMCTL = r'''
import json, os, signal, sys, time
args = sys.argv[1:]
units = os.environ.get("FAKE_SYSTEMD_UNITS")
if not units:
    sys.exit(1)
with open(os.path.join(units, "calls.jsonl"), "a", encoding="utf-8") as f:
    f.write(json.dumps(["systemctl", *args]) + "\n")
assert args[0] == "--user", args
state = os.path.join(units, args[-1])
if args[1] == "show":
    if os.path.exists(state):
        print("ActiveState=" + open(state).read().strip() + "\nResult=success\nExecMainStatus=0\nLoadState=loaded")
    else:
        print("ActiveState=inactive\nResult=success\nExecMainStatus=0\nLoadState=not-found")
elif args[1] == "stop":
    try:
        os.kill(int(open(state + ".pid").read()), signal.SIGTERM)
    except (OSError, ValueError):
        pass
    deadline = time.time() + 20
    while os.path.exists(state + ".pid") and time.time() < deadline:
        time.sleep(0.1)
    try:
        os.remove(state)  # stopped, and unloaded
    except OSError:
        pass
'''


@pytest.fixture
def systemd(tmp_path, monkeypatch):
    """The stand-ins first on PATH, lingering on; `units` holds a state file per running unit, and calls.jsonl."""
    bin_dir, units = tmp_path / "bin", tmp_path / "units"
    bin_dir.mkdir()
    units.mkdir()
    _stand_in(bin_dir, "systemd-run", FAKE_SYSTEMD_RUN)
    _stand_in(bin_dir, "systemctl", FAKE_SYSTEMCTL)
    _stand_in(bin_dir, "loginctl", FAKE_LOGINCTL)
    (bin_dir / "fake_service.py").write_text(FAKE_SERVICE, encoding="utf-8")
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("FAKE_SYSTEMD_UNITS", str(units))
    monkeypatch.setenv("FAKE_SERVICE", str(bin_dir / "fake_service.py"))
    monkeypatch.setenv("FAKE_LINGER", "yes")
    return units


def _calls(units: Path) -> list[list[str]]:
    path = units / "calls.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _service(tmp_path, body: str, *, ready=lambda: False) -> dict:
    """spawn's POSIX path for a job running `body`, with the whole environment (the stand-ins read theirs)."""
    job = tmp_path / "job.py"
    job.write_text(body, encoding="utf-8")
    return spawn._spawn_posix([sys.executable, str(job)], tmp_path / "dev.log",
                              {"stdin": subprocess.DEVNULL, "close_fds": True, "env": dict(os.environ),
                               "cwd": str(tmp_path)}, unit=UNIT, ready=ready)


def _ended(units: Path) -> None:
    """Wait for the stand-in service (and its job) to end: its unit's files go with it."""
    deadline = time.monotonic() + 60
    while list(units.glob(f"{UNIT}*")) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not list(units.glob(f"{UNIT}*"))
    time.sleep(0.3)  # the service's own exit, after its last write


# ---- S1: a systemd service's early exit is seen; a slow one stays live; stop stops its unit ------------------------

def test_a_service_that_exits_before_it_records_itself_is_a_failed_start(tmp_path, systemd, monkeypatch):  # S1
    monkeypatch.setattr(spawn, "READY_SECONDS", 20.0)
    result = _service(tmp_path, "raise SystemExit(3)\n")
    _ended(systemd)
    assert result["path"] == spawn.SYSTEMD_SERVICE and result["unit"] == UNIT
    assert "starting" not in result and "unit inactive" in result["failed"]  # not "still starting" any more
    assert [c[:2] for c in _calls(systemd)][0] == ["systemd-run", "--user"]
    assert ["systemctl", "--user", "show"] in [c[:3] for c in _calls(systemd)]


def test_a_silent_service_that_still_runs_is_still_starting(tmp_path, systemd, monkeypatch):  # S1
    monkeypatch.setattr(spawn, "READY_SECONDS", 1.5)
    result = _service(tmp_path, "import time\ntime.sleep(4)\n")
    try:
        assert "failed" not in result and "still starting" in result["starting"]
    finally:
        _ended(systemd)
    readied = []
    result = _service(tmp_path, "pass\n", ready=lambda: readied.append(1) or True)
    _ended(systemd)
    assert "failed" not in result and "starting" not in result and readied


def _slow_service_start(run_cli, systemd, monkeypatch) -> dict:
    """keepalive start on the systemd path, the supervisor still silent after the wait; then the start's own
    process is gone (as once `start` has returned). Returns the spawn calls."""
    spawned = {}

    def slow(argv, **kwargs):
        spawned["unit"] = kwargs["unit"]
        (systemd / kwargs["unit"]).write_text("activating", encoding="ascii")
        return {"pid": None, "path": spawn.SYSTEMD_SERVICE, "unit": kwargs["unit"],
                "starting": "it did not say it started within 30s: still starting"}

    monkeypatch.setattr(spawn, "spawn_detached", slow)
    code, _, err, data = run_cli("keepalive", "start", "dev", json_out=True)
    assert code == 0 and "still starting" in err, data
    record = json.loads(keepalive._state_path(profile(), "dev").read_text(encoding="utf-8"))
    assert record["state"] == keepalive.STARTING and record["unit"] == spawned["unit"]
    keepalive._merge(profile(), "dev", startingPid=2 ** 30, startingPidStarted=None)  # `start` has exited
    return spawned


def test_a_slow_service_start_is_live_while_its_unit_runs(colab, run_cli, systemd, monkeypatch):  # S1
    colab["alpha"].live = [listing("m-s-1")]
    session("dev", "m-s-1")
    spawned = _slow_service_start(run_cli, systemd, monkeypatch)
    assert keepalive.status(profile(), "dev")["state"] == keepalive.STARTING  # was `dead`: a pid of None
    # A parallel start (or resume) leaves it as it is: never a second supervisor.
    monkeypatch.setattr(spawn, "spawn_detached", lambda *a, **k: pytest.fail("a second supervisor"))
    code, _, _, data = run_cli("keepalive", "start", "dev", json_out=True)
    assert code == 0 and data["changed"] is False
    assert run_cli("keepalive", "resume", json_out=True)[3]["ok"] is True
    _, _, _, data = run_cli("doctor", "--offline", json_out=True)
    assert not any(c["check"] == "keepalive alpha/dev" for c in data["checks"])  # no "supervisor died"
    _, _, _, data = run_cli("ps", json_out=True)
    assert data["runtimes"][0]["keepaliveDead"] is False
    # Its unit ended without the supervisor ever recording itself: dead, and a stop closes its start in the
    # ledger (the start has returned: nothing else will).
    (systemd / spawned["unit"]).unlink()
    assert keepalive.status(profile(), "dev")["state"] == "dead"
    code, _, _, data = run_cli("keepalive", "stop", "dev", json_out=True)
    assert code == 0 and data.get("method") != keepalive.WHILE_STARTING and data["exited"] is True
    assert not [i for i in ledger.open_items() if i["event"] == "keepalive.start"]


def test_stop_stops_the_unit_of_a_service_that_does_not_exit(colab, run_cli, systemd, monkeypatch):  # S1
    session("dev", "m-s-1")
    spawned = _slow_service_start(run_cli, systemd, monkeypatch)
    monkeypatch.setattr(keepalive, "STOP_WAIT", 1.0)
    code, _, _, data = run_cli("keepalive", "stop", "dev", json_out=True)
    assert code == 0 and data["terminated"] is True and data["exited"] is True
    assert ["systemctl", "--user", "stop", "--no-block", "--", spawned["unit"]] in _calls(systemd)
    state = keepalive.status(profile(), "dev")
    assert state["state"] == "stopped" and state["stopMethod"] == keepalive.TERMINATED
    assert not [i for i in ledger.open_items() if i["event"] == "keepalive.start"]


# ---- S2: a supervisor that failed to start is flagged, resumed, and failed while start waits -------------------------

def test_a_supervisor_stopped_by_start_failed_is_flagged_and_resumed(colab, run_cli, monkeypatch):  # S2
    colab["alpha"].live = [listing("m-s-1")]
    session("dev", "m-s-1")
    keepalive._state_path(profile(), "dev").write_text(json.dumps(
        {"state": "stopped", "stopReason": keepalive.START_FAILED, "endpoint": "m-s-1", "intervalMinutes": 15,
         "mode": "exec", "maxHours": 5}))
    _, _, err, data = run_cli("ps", json_out=True)
    row = data["runtimes"][0]
    assert row["keepaliveStopped"] is True and row["keepaliveStopReason"] == keepalive.START_FAILED
    _, _, _, data = run_cli("doctor", "--offline", json_out=True)
    assert any(c["check"] == "keepalive alpha/dev" and c["state"] == "warn" for c in data["checks"])
    started = []
    monkeypatch.setattr(keepalive, "start", lambda p, name, **k: started.append(name) or {"name": name})
    run_cli("keepalive", "resume", json_out=True)
    assert started == ["dev"]


def _supervisor(monkeypatch, *, loads):
    """spawn_detached standing in for the supervisor it starts: records itself (as keepalive.run does), then
    `loads`: "fails" (run() itself, with code it cannot import), "late" (not within the wait) or "ok"."""
    def spawned(argv, *, ready, **kwargs):
        token = argv[argv.index("--spawn-token") + 1]
        me = (os.getpid(), keepalive.process_started(os.getpid()))
        if loads == "fails":
            def broken():
                raise ImportError("No module named 'newdep'")

            with monkeypatch.context() as m, contextlib.redirect_stdout(io.StringIO()):  # its log
                m.setattr(keepalive, "load_cycle_code", broken)
                m.setattr(keepalive.signal, "signal", lambda *a: None)
                assert keepalive.run(profile(), "dev", interval_minutes=20, mode="exec", max_hours=1,
                                     spawn_token=token) == 2
        else:
            assert keepalive.record_self(profile(), "dev", *me, token=token, loading=True)
            if loads == "ok":
                keepalive._merge(profile(), "dev", codeLoaded=True)
        return spawn._started({"pid": me[0], "path": spawn.DETACHED}, ready, lambda: None)

    monkeypatch.setattr(spawn, "spawn_detached", spawned)
    monkeypatch.setattr(spawn, "READY_SECONDS", 0.5)


def test_a_supervisor_that_cannot_load_its_code_fails_the_start_that_waits(colab, run_cli, monkeypatch):  # S2
    session("dev", "m-s-1")
    _supervisor(monkeypatch, loads="fails")
    code, _, _, data = run_cli("keepalive", "start", "dev", json_out=True)
    assert code == 1 and data["error"]["reason"] == "keepalive_start_failed"
    assert "could not load its code" in data["error"]["message"] and "dev.log" in data["error"]["hint"]
    state = keepalive.status(profile(), "dev")
    assert state["state"] == "stopped" and state["stopReason"] == keepalive.START_FAILED
    assert not [i for i in ledger.open_items() if i["event"] == "keepalive.start"]


@pytest.mark.parametrize("loads, warned", [("late", True), ("ok", False)])
def test_start_waits_for_the_supervisor_to_load_its_code(colab, run_cli, monkeypatch, loads, warned):  # S2
    session("dev", "m-s-1")
    _supervisor(monkeypatch, loads=loads)
    code, _, err, data = run_cli("keepalive", "start", "dev", json_out=True)
    assert code == 0 and data["state"] == "running" and data["pidFrom"] == "supervisor"
    assert ("still starting" in err) is warned and ("still starting" in data.get("spawnWarning", "")) is warned
    assert data["codeLoaded"] is (loads == "ok")


# ---- S4: a pass-through's runtime is recorded once the ledger can be written again -------------------------------

@pytest.mark.parametrize("then", ["passthrough", "ps"])
def test_a_passthrough_runtime_lost_to_an_unwritable_ledger_is_recorded_later(colab, signed_in, monkeypatch,
                                                                              run_cli, then):  # S4
    colab["alpha"] = FakeApi("m-s-1", "m-f1")
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    real = ledger.record

    def unwritable(event, **fields):
        if event == "runtime.create":
            raise OSError("the ledger is locked")
        return real(event, **fields)

    with monkeypatch.context() as m:
        m.setattr(ledger, "record", unwritable)
        official_cli(m, lambda argv: _official_add("y", "m-f1"))
        assert cli.main(["colab", "--", "sessions"]) == 0
    assert "m-f1" not in {e["endpoint"] for e in events("runtime.create")}
    if then == "passthrough":
        official_cli(monkeypatch, lambda argv: None)
        assert cli.main(["colab", "--", "sessions"]) == 0
    else:
        run_cli("ps", json_out=True)
    [entry] = [e for e in events("runtime.create") if e["endpoint"] == "m-f1"]
    assert entry["purpose"] == "reconciled" and entry["name"] == "y"
    assert "m-f1" in {i["endpoint"] for i in ledger.open_items() if i["event"] == "runtime.create"}
    # Once, not at every later look.
    run_cli("ps", json_out=True)
    assert len([e for e in events("runtime.create") if e["endpoint"] == "m-f1"]) == 1


# ---- S6: find_tool takes a program, never a batch file -----------------------------------------------------------

@pytest.mark.skipif(sys.platform != "win32", reason="PATHEXT is Windows'")
def test_find_tool_never_takes_a_batch_file(tmp_path, monkeypatch):  # S6
    from gcprofile import doctor
    from gcprofile.fsutil import find_tool

    bin_dir, home = tmp_path / "bin", tmp_path / "home"
    bin_dir.mkdir()
    home.mkdir()
    for name in ("ssh.cmd", "ssh-keygen.bat", "cygpath.cmd", "uv.cmd"):
        (bin_dir / name).write_bytes(b"@exit /b 0\r\n")
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    for env in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(env, str(home))
    monkeypatch.delenv("XDG_BIN_HOME", raising=False)
    assert [find_tool(n) for n in ("ssh", "ssh-keygen", "cygpath")] == [None, None, None]
    (bin_dir / "ssh.exe").write_bytes(b"MZ")
    assert Path(find_tool("ssh")) == bin_dir / "ssh.exe" and Path(find_tool("ssh.exe")) == bin_dir / "ssh.exe"
    # doctor still names a uv shim alone on PATH (which gc_profile.cmd refuses) for what it is.
    assert doctor.find_uv() == (str(bin_dir / "uv.cmd"), "shim")


# ---- V18: Colab's own SSH counts as activity ---------------------------------------------------------------------

@pytest.mark.parametrize("command", ["ssh", "proxy"])
def test_ssh_and_proxy_note_activity_at_their_start_and_end(colab, signed_in, monkeypatch, run_cli, command):  # V18
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    created("m-s-1", name="dev")
    long_ago = "2026-01-01T00:00:00Z"
    seen = []

    def connected(argv):
        seen.append(kernel.last_activity(profile(), "m-s-1"))  # noted as it connects
        kernel._activity_path(profile(), "m-s-1").write_text(long_ago, encoding="ascii")  # a long session

    official_cli(monkeypatch, connected)
    assert cli.main([command, "dev"]) == 0
    assert seen[0] is not None
    after = kernel.last_activity(profile(), "m-s-1")
    assert after is not None and after > long_ago  # and again as it ends
    _, _, _, data = run_cli("ps", json_out=True)
    row = data["runtimes"][0]
    assert row["lastKernelActivityAt"] == after and row["expectedReclaimAt"] > after


def test_an_ssh_session_leaves_no_activity_for_a_runtime_released_meanwhile(colab, signed_in, monkeypatch):  # V18
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    official_cli(monkeypatch, lambda argv: kernel.forget_activity(profile(), "m-s-1"))  # a parallel `down`
    assert cli.main(["ssh", "dev"]) == 0
    assert kernel.last_activity(profile(), "m-s-1") is None


# ---- V19: after a release, Colab's proxy keeps answering -------------------------------------------------------------

def test_ps_prunes_a_session_the_ledger_records_released_without_asking_the_proxy(colab, run_cli, monkeypatch):  # V19
    colab["alpha"] = FakeApi(meter=1)  # even a meter that disagrees: the ledger decides
    asked = []
    colab["alpha"].proxy_alive = lambda *a, **k: asked.append(a) or True  # it answers, as observed
    session("dev", "m-s-1")
    session("w", "m-s-9")
    created("m-s-9", name="w")
    ledger.record("runtime.release", profile="alpha", name="w", endpoint="m-s-9", key="m-s-9", verifiedGone=True)
    kernel.note_activity(profile(), "m-s-9")
    stopped = []
    # w's supervisor runs (an owner, which the ledger still overrules); dev has none.
    monkeypatch.setattr(keepalive, "status", lambda p, name: {"name": name, "state": "running" if name == "w"
                                                                else "none", "endpoint": {"w": "m-s-9"}.get(name)})
    monkeypatch.setattr(keepalive, "stop", lambda p, name, reason=None: stopped.append((name, reason)) or {})
    code, _, err, _ = run_cli("ps", json_out=True)
    assert code == 0 and "w" not in runtimes._local_sessions(profile())
    assert "recorded in the ledger as released" in err and "still answers" in err  # dev: asked, and kept
    assert stopped == [("w", keepalive.RUNTIME_RELEASED)]
    assert kernel.last_activity(profile(), "m-s-9") is None
    assert len(asked) == 1  # dev's only
    assert not events("runtime.gone")  # the release closed it already
    # A later runtime.create of that endpoint (an adopt) is not overruled by the older release.
    session("w", "m-s-9")
    created("m-s-9", name="w")
    run_cli("ps", json_out=True)
    assert "w" in runtimes._local_sessions(profile())


@pytest.mark.parametrize("meter, others, gone", [
    (0, 0, True),        # answering, but neither listed nor counted: lingering after an unassign
    (1, 1, True),        # the meter counts only the other, listed runtime
    (1, 0, False),       # the meter counts one the listing lacks: a listing lagging behind an assign
    ("down", 0, False),  # no second signal against the proxy's answer
])
def test_an_answering_proxy_is_gone_when_neither_listing_nor_meter_has_it(meter, others, gone):  # V19
    api = FakeApi(*[f"m-s-other{i}" for i in range(others)], meter=meter, proxy=True)
    assert api.confirm_gone(endpoint="m-s-1", url="https://m-s-1.colab.dev", token="T") is gone
    api.proxy = False
    assert api.confirm_gone(endpoint="m-s-1") is True  # 404/410: gone, whatever the meter says


@pytest.mark.parametrize("meter, verified", [(0, True), (1, None)])
def test_a_release_is_verified_by_the_meter_while_the_proxy_still_answers(meter, verified):  # V19
    """The unassign's own answer unknown (an error, a 404): not listed and not counted is gone, the proxy's
    lingering 200 notwithstanding; counted (a listing lag) stays unverified."""
    api = FakeApi(meter=meter, proxy=True)
    assert runtimes.verify_gone(api, endpoint="m-s-1", released=None, url="https://m-s-1.colab.dev", token="T",
                                wait=0) is verified
