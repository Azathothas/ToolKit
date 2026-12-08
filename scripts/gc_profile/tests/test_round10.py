"""Audit round 10 (K1 = round 10, finding 1), offline.

Helpers come from the lifecycle tests: a fake Colab behind every code path, a fake clock for the
keep-alive supervisor. The job-object test (K6) runs real processes: a launcher in a job object of its
own, which starts a stand-in (a sleeping pythonw, never a supervisor) through the real spawn path. That
launcher refuses WMI as the pytest process does (WMI_GUARD), so the case that needs WMI (a job without
breakaway) runs only with GC_PROFILE_TEST_WMI=1: a process WMI creates is outside every job of the tests.
"""

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from gcprofile import cli, compat, keepalive, kernel, ledger, oauth, runtimes, tailscale
from gcprofile.colab import Assignment
from gcprofile.config import ledger_path, sessions_path
from gcprofile.errors import GcError, redact
from gcprofile.output import Output

from test_guest_scripts import probe as guest_probe
from test_lifecycle import (FakeApi, FakePopen, colab, created, events, listing, profile, session,  # noqa: F401
                            supervise)

ROOT = Path(__file__).resolve().parents[1]


def _gc(who="alpha") -> Path:
    """gc_profile's own copy of the sessions (round 12; it replaced sessions.json.bak)."""
    return sessions_path(who).with_name("sessions.gc.json")


def _gc_sessions(who="alpha") -> dict:
    return json.loads(_gc(who).read_text(encoding="utf-8"))["sessions"]


# ---- K6: a supervisor outlives the job object of whatever started it ------------------------------------------

# What the launcher child runs first: conftest's WMI refusal, which only reaches the pytest process itself.
WMI_GUARD = r'''
import os
from gcprofile import spawn
if os.environ.get("GC_PROFILE_TEST_WMI") != "1":
    def refused(*args, **kwargs):
        raise OSError("tests do not create processes through WMI")
    spawn._wmi_spawn = refused
'''

LAUNCHER = WMI_GUARD + r'''
import json, subprocess, sys
from pathlib import Path
argv, log, mode = json.loads(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
if mode == "spawn":  # keepalive.start's own spawn path
    from gcprofile.spawn import spawn_detached
    result = spawn_detached(argv, log_path=log)
else:  # what keepalive.start fell back to before round 10: no breakaway, still in the job
    with open(log, "a") as out:
        child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                 creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
    result = {"pid": child.pid, "path": "old"}
print(json.dumps(result), flush=True)
'''

STANDIN = ("import ctypes, os, sys, time; "
           "open(sys.argv[1], 'w').write(f'{os.getpid()} {ctypes.windll.kernel32.GetConsoleWindow()}'); "
           "time.sleep(60)")


class Job:
    """A Windows job object with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE (and, if asked, BREAKAWAY_OK)."""

    BREAKAWAY_OK = 0x800
    KILL_ON_JOB_CLOSE = 0x2000

    def __init__(self, breakaway_ok: bool):
        import ctypes
        from ctypes import wintypes

        class Basic(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class Extended(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", ctypes.c_uint64 * 6),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        self.ctypes, self.wintypes = ctypes, wintypes
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.CreateJobObjectW.restype = wintypes.HANDLE
        self.kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        self.kernel.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                        wintypes.DWORD)
        self.kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        self.kernel.IsProcessInJob.argtypes = (wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL))
        self.kernel.OpenProcess.restype = wintypes.HANDLE
        self.kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        self.kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        self.handle = self.kernel.CreateJobObjectW(None, None)
        assert self.handle, ctypes.get_last_error()
        info = Extended()
        info.BasicLimitInformation.LimitFlags = self.KILL_ON_JOB_CLOSE | (self.BREAKAWAY_OK if breakaway_ok else 0)
        assert self.kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(info), ctypes.sizeof(info))

    def run_suspended_inside(self, argv: list[str], env: dict) -> subprocess.Popen:
        """Start argv suspended, put it in the job, resume it: everything it starts is in the job too
        (the venv's python.exe is a trampoline that starts the real interpreter as its child)."""
        process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                                   creationflags=0x4 | subprocess.CREATE_NO_WINDOW)  # CREATE_SUSPENDED
        try:
            assert self.kernel.AssignProcessToJobObject(self.handle, int(process._handle)), \
                self.ctypes.get_last_error()
        finally:
            ntdll = self.ctypes.WinDLL("ntdll")
            ntdll.NtResumeProcess.argtypes = (self.wintypes.HANDLE,)
            ntdll.NtResumeProcess(int(process._handle))
        return process

    def contains(self, pid: int) -> bool:
        handle = self.kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        assert handle
        try:
            inside = self.wintypes.BOOL()
            assert self.kernel.IsProcessInJob(handle, self.handle, self.ctypes.byref(inside))
            return bool(inside.value)
        finally:
            self.kernel.CloseHandle(handle)

    def close(self) -> None:
        if self.handle:
            self.kernel.CloseHandle(self.handle)  # the last handle: every process still in the job is killed
            self.handle = None


@pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows-only")
@pytest.mark.parametrize("breakaway_ok, mode", [(True, "spawn"), (False, "spawn"), (False, "old")],
                         ids=["breakaway-ok", "no-breakaway", "old-fallback-dies"])
def test_a_supervisor_outlives_the_job_of_its_launcher(tmp_path, breakaway_ok, mode):  # K6, L4
    wmi = os.environ.get("GC_PROFILE_TEST_WMI") == "1"
    if mode == "spawn" and not breakaway_ok and not wmi:
        pytest.skip("creates a real process through WMI: set GC_PROFILE_TEST_WMI=1 to run it")
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    assert pythonw.is_file()
    pid_file, log = tmp_path / "standin.txt", tmp_path / "standin.log"
    env = {k: v for k, v in os.environ.items() if not k.startswith("GC_PROFILE")}
    if wmi:
        env["GC_PROFILE_TEST_WMI"] = "1"
    job = Job(breakaway_ok)
    standin = None
    try:
        launcher = job.run_suspended_inside(
            [sys.executable, "-c", LAUNCHER, json.dumps([str(pythonw), "-c", STANDIN, str(pid_file)]), str(log), mode],
            env)
        out, err = launcher.communicate(timeout=90)
        assert launcher.returncode == 0, err.decode(errors="replace")
        spawned = json.loads(out.decode().strip().splitlines()[-1])
        if mode == "spawn" and spawned["path"] == "in_job" and "through WMI" in spawned.get("warning", ""):
            # An outer job of this machine's (a sandbox, a CI runner) refuses breakaway: only WMI would do.
            pytest.skip("an outer job refuses breakaway; leaving it needs WMI (GC_PROFILE_TEST_WMI=1)")
        deadline = time.monotonic() + 60
        while not (pid_file.exists() and pid_file.read_text().strip()) and time.monotonic() < deadline:
            time.sleep(0.2)
        pid, console = (int(word) for word in pid_file.read_text().split())
        standin = (pid, keepalive.process_started(pid))
        assert console == 0  # windowless, every way it was started
        if mode == "old":
            assert job.contains(pid)
        else:
            # Outside the job: the job allowed breakaway, or (refused, silently or not) WMI created it.
            assert not job.contains(pid) and spawned["path"] in ("breakaway", "wmi"), spawned
            if not breakaway_ok:
                assert spawned["path"] == "wmi"
        job.close()
        time.sleep(2)
        alive = keepalive.same_process(*standin)
        assert alive is (mode != "old"), (spawned, log.read_text(errors="replace") if log.exists() else "")
    finally:
        job.close()
        if standin and keepalive.same_process(*standin):
            keepalive._terminate(standin[0])


# ---- K1: an empty or truncated sessions.json reads as gc_profile's copy ---------------------------------------------

@pytest.mark.parametrize("damage", ["", "  \n", '{"dev": {"name": "dev", "tok', "{}"],
                         ids=["empty", "blank", "truncated", "emptied-object"])
def test_a_damaged_sessions_file_reads_as_its_backup_and_the_next_write_keeps_everything(colab, damage):  # K1
    session("dev", "m-s-1")
    session("w2", "m-s-2")
    sessions_path("alpha").write_text(damage, encoding="utf-8")  # a forced kill mid-write (truncate, then write)
    assert set(runtimes._local_sessions(profile())) == {"dev", "w2"}
    assert set(compat.read_sessions(runtimes._store(profile()))) == {"dev", "w2"}
    session("w3", "m-s-3")  # the next write starts from gc_profile's copy, so it loses nothing
    assert set(json.loads(sessions_path("alpha").read_text(encoding="utf-8"))) == {"dev", "w2", "w3"}
    assert set(_gc_sessions()) == {"dev", "w2", "w3"}


def test_removing_the_last_session_stays_removed(colab):  # K1: {} on both sides is really none
    session("dev", "m-s-1")
    runtimes._store(profile()).remove("dev")
    assert _gc_sessions() == {}
    assert runtimes._local_sessions(profile()) == {} and compat.read_sessions(runtimes._store(profile())) == {}


def test_a_new_store_with_no_file_or_backup_reads_as_empty(colab):  # K1: the first write still works
    path = sessions_path("alpha")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")  # upstream opens it a+ before the first write
    assert compat.read_sessions(runtimes._store(profile())) == {}
    session("dev", "m-s-1")
    assert set(runtimes._local_sessions(profile())) == {"dev"}


@pytest.mark.parametrize("damage", ["", "{}"], ids=["empty", "emptied-object"])
def test_a_supervisor_does_not_stop_over_an_emptied_sessions_file(colab, monkeypatch, damage):  # K1
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    sessions_path("alpha").write_text(damage, encoding="utf-8")
    state, calls = supervise(monkeypatch, mode="exec", max_hours=1)
    assert state["stopReason"] == "max_hours" and calls and all("direct" not in c for c in calls)


# ---- K13: `colab -- ...` heals the file before the official CLI and merges its changes after --------------

def test_the_colab_passthrough_restores_a_damaged_file_and_refreshes_the_backup(colab, monkeypatch, capsys):  # K13
    from gcprofile import upstream

    monkeypatch.setattr("gcprofile.oauth.load_credentials", lambda p: None)
    session("dev", "m-s-1")
    sessions_path("alpha").write_text("", encoding="utf-8")
    seen = []

    def official_cli(p, argv, on_start=None):
        # The official CLI's plain store: what it reads is what it writes back, plus its own change.
        text = sessions_path("alpha").read_text(encoding="utf-8")
        seen.append(text)
        data = json.loads(text) if text.strip() else {}
        data["gpu"] = {**data["dev"], "name": "gpu", "endpoint": "m-g-1"}
        sessions_path("alpha").write_text(json.dumps(data), encoding="utf-8")
        return 0

    monkeypatch.setattr(upstream, "_call", official_cli)
    assert cli.main(["colab", "--", "exec", "-s", "gpu", "print(1)"]) == 0
    assert "dev" in json.loads(seen[0])  # healed before it ran
    assert set(_gc_sessions()) == {"dev", "gpu"}  # its addition merged after
    assert "wrote gc_profile's copy" in capsys.readouterr().err


def test_the_colab_passthrough_never_copies_a_damaged_file_to_the_backup(colab, monkeypatch):  # K13
    from gcprofile import upstream

    monkeypatch.setattr("gcprofile.oauth.load_credentials", lambda p: None)
    session("dev", "m-s-1")
    good = _gc_sessions()
    monkeypatch.setattr(upstream, "_call", lambda p, argv, on_start=None:
                        sessions_path("alpha").write_text('{"dev": {"na', encoding="utf-8") or 1)
    cli.main(["colab", "--", "sessions"])
    assert _gc_sessions() == good  # a torn file is no change from the official CLI
    assert json.loads(sessions_path("alpha").read_text(encoding="utf-8")) == good  # and is written back


# ---- K17: `colab new` checks the runtime cap as `up` does --------------------------------------------------------

def test_colab_new_is_refused_at_the_runtime_cap(colab, monkeypatch, capsys):  # K17
    from gcprofile import upstream

    monkeypatch.setattr("gcprofile.oauth.load_credentials", lambda p: None)
    colab["alpha"].live = [listing("m-s-1"), listing("m-s-2"), listing("m-s-3")]
    monkeypatch.setattr(upstream, "run_teeing_stderr", lambda *a, **k: pytest.fail("must not assign"))
    assert cli.main(["--json", "colab", "--", "new"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["reason"] == "too_many_assignments"


# ---- K3: nothing is assigned while the session could not be saved -----------------------------------------------

def _unreadable(who="alpha"):
    session("old", "m-s-0", who=who)
    for path in (sessions_path(who), _gc(who)):
        path.write_text("{", encoding="utf-8")


@pytest.mark.parametrize("argv", [["up", "w1"], ["up", "w1", "--profiles", "alpha,beta"], ["adopt", "--all-unnamed"]])
def test_up_and_adopt_refuse_before_assigning_while_sessions_are_unreadable(colab, run_cli, argv):  # K3
    _unreadable("beta" if "--profiles" in argv else "alpha")
    colab["alpha"].live = [listing("m-s-9")]
    code, _, _, data = run_cli(*argv, json_out=True)
    assert code == 1 and data["error"]["reason"] == "sessions_unreadable"
    assert colab["alpha"].assigned == colab["beta"].assigned == [] and not events("runtime.assigning")


@pytest.mark.parametrize("argv", [["measure", "run", "--only", "probe"],
                                  ["measure", "lifetime", "--keepalive", "none"]])
def test_measurements_refuse_before_assigning_while_sessions_are_unreadable(colab, run_cli, argv, tmp_path):  # K3
    _unreadable()
    code, _, _, data = run_cli(*argv, "--out", str(tmp_path), json_out=True)
    assert data["error"]["reason"] == "sessions_unreadable" and colab["alpha"].assigned == []
    assert not events("measure.start")


# ---- K4: a token endpoint that cannot answer now is not a revoked grant ------------------------------------------

def _signed_in(monkeypatch, failure):
    from google.auth.exceptions import RefreshError
    from google.oauth2.credentials import Credentials

    from gcprofile.config import ensure_profile_layout
    from gcprofile.secrets import SecretStore

    SecretStore(ensure_profile_layout("alpha")).put("token", json.dumps(
        {"refresh_token": "r", "client_id": "c", "client_secret": "s"}).encode())

    def refresh(self, request):
        raise RefreshError(*failure[0], retryable=failure[1])

    monkeypatch.setattr(Credentials, "refresh", refresh)


@pytest.mark.parametrize("failure, reason", [
    ((("Internal Server Error", {"error": "internal_failure"}), True), "auth_unavailable"),
    ((("Too Many Requests", {}), True), "auth_unavailable"),
    ((("invalid_grant: Token has been expired or revoked.", {}), False), "token_revoked"),
], ids=["5xx", "429", "revoked"])
def test_a_retryable_refresh_failure_is_transient(two_profiles, monkeypatch, failure, reason):  # K4
    _signed_in(monkeypatch, failure)
    with pytest.raises(GcError) as caught:
        oauth.load_credentials(profile())
    assert caught.value.reason == reason
    assert ("login" in (caught.value.hint or "")) is (reason == "token_revoked")  # never "sign in again"


def test_up_profiles_fails_over_past_an_unavailable_token_endpoint(colab, run_cli):  # K4
    colab["alpha"] = GcError("auth_unavailable", "Google's token endpoint answered 503")
    code, _, err, data = run_cli("up", "w1", "--profiles", "alpha,beta", json_out=True)
    assert code == 0 and data["profile"] == "beta"
    assert data["skippedProfiles"] == [{"profile": "alpha", "reason": "auth_unavailable"}]


# ---- K5: resume leaves a dead measurement's supervisor alone ---------------------------------------------------

def _dead(name, **fields):
    state = {"state": "running", "pid": 2 ** 30, "intervalMinutes": 20, "mode": "exec", "maxHours": 8, **fields}
    keepalive._state_path(profile(), name).write_text(json.dumps(state))


def test_resume_skips_the_supervisor_of_a_measurement_that_is_gone(colab, run_cli, monkeypatch):  # K5
    session("life1", "m-s-1")
    session("life2", "m-s-2")
    _dead("life1", endpoint="m-s-1", experiment="run-gone")
    _dead("life2", endpoint="m-s-2", experiment="run-alive")
    ledger.record("measure.start", profile="alpha", run="run-gone", key="run-gone", pid=2 ** 30, pidStarted="1")
    ledger.record("measure.start", profile="alpha", run="run-alive", key="run-alive")  # this live process
    started = []
    monkeypatch.setattr(keepalive, "start", lambda p, name, **k: started.append(name) or
                        {"name": name, "state": "running", "pid": 1, "changed": True})
    code, out, _, _ = run_cli("keepalive", "resume")
    assert started == ["life2"] and "gc_profile -p alpha down life1" in out
    code, _, _, data = run_cli("keepalive", "resume", json_out=True)
    rows = {r["name"]: r for r in data["resumed"]}
    assert code == 0 and rows["life1"]["resumed"] is False and rows["life1"]["skipped"] == "measurement_gone"
    assert "down life1" in rows["life1"]["hint"] and rows["life1"]["run"] == "run-gone"
    ledger.record("measure.finish", profile="alpha", run="run-alive", key="run-alive")  # finished: gone too
    assert {r["name"]: r for r in keepalive.resume(profile())}["life2"]["skipped"] == "measurement_gone"


# ---- K7: labels are identifiers, kept as given ------------------------------------------------------------------

def test_a_label_named_like_a_secret_is_kept_and_selects(colab, run_cli):  # K7
    code, _, _, data = run_cli("up", "w1", "--label", "token=fleet7", json_out=True)
    assert code == 0 and data["labels"] == {"token": "fleet7"}
    assert events("runtime.create")[-1]["labels"] == {"token": "fleet7"}
    assert "fleet7" in ledger_path().read_text(encoding="utf-8")
    code, _, _, data = run_cli("down", "--all", "--label", "token=fleet7", json_out=True)
    assert code == 0 and colab["alpha"].unassigned == ["m-s-new0"]


def test_a_label_value_that_looks_like_a_credential_is_refused(colab, run_cli):  # K7
    code, _, _, data = run_cli("up", "w1", "--label", "k=tskey-auth-kAbC123-xyzxyz", json_out=True)
    assert code == 2 and data["error"]["reason"] == "usage" and "credential" in data["error"]["message"]
    assert colab["alpha"].assigned == [] and "kAbC123" not in json.dumps(data)


def test_secret_named_fields_are_still_scrubbed_outside_labels():  # K7
    scrubbed = redact({"token": "abc", "labels": {"token": "fleet7"}, "rows": [{"password": "p"}]})
    assert scrubbed == {"token": "<redacted>", "labels": {"token": "fleet7"}, "rows": [{"password": "<redacted>"}]}


# ---- K8: down --all of a runtime without a local session stops its supervisor and leaves the tailnet ---------

def test_down_all_without_a_session_stops_the_supervisor_and_leaves_through_the_listing(colab, run_cli,
                                                                                        monkeypatch):  # K8
    colab["alpha"].live = [listing("m-s-1")]
    created("m-s-1", name="dev")
    ledger.record("tailscale.join", profile="alpha", name="dev", endpoint="m-s-1", key="ts/m-s-1", hostname="h",
                  keySource="minted", socket="/run/ts.sock")
    keepalive._state_path(profile(), "dev").write_text(json.dumps(
        {"state": "running", "pid": os.getpid(), "endpoint": "m-s-1", "intervalMinutes": 20, "mode": "exec"}))
    stopped, direct = [], []
    monkeypatch.setattr(keepalive, "stop", lambda p, name, reason=None: stopped.append((name, reason)) or
                        {"name": name, "exited": True})
    monkeypatch.setattr(runtimes, "_exec_capture", lambda *a, **k: pytest.fail("there is no session to use"))

    def execute_direct(url, token, code, **k):
        direct.append((url, token, code))
        return kernel.ExecResult(0, 'GCP_RESULT {"ok": true, "socket": "/run/ts.sock"}\n')

    monkeypatch.setattr(kernel, "execute_direct", execute_direct)
    code, _, _, data = run_cli("down", "--all", json_out=True)
    row = data["runtimes"][0]
    assert code == 0 and colab["alpha"].unassigned == ["m-s-1"] and row["name"] == "dev"
    assert stopped == [("dev", keepalive.RUNTIME_RELEASED)]
    assert direct[0][:2] == ("https://m-s-1.colab.dev", "T") and "sock = '/run/ts.sock'" in direct[0][2]
    assert row["tailscale"]["left"] is True and row["tailscale"]["via"] == "listing"
    assert events("tailscale.leave")[-1]["ok"] is True


def test_down_all_leaves_a_later_runtimes_supervisor_alone(colab, run_cli, monkeypatch):  # K8
    colab["alpha"].live = [listing("m-s-old"), listing("m-s-new")]
    created("m-s-old", name="dev")
    created("m-s-new", name="dev")
    session("dev", "m-s-new")  # NAME now names the new one; the old one has no session
    keepalive._state_path(profile(), "dev").write_text(json.dumps(
        {"state": "running", "pid": os.getpid(), "endpoint": "m-s-new", "intervalMinutes": 20, "mode": "exec"}))
    stopped = []
    monkeypatch.setattr(keepalive, "stop", lambda p, name, reason=None: stopped.append(name) or
                        {"name": name, "exited": True})
    run_cli("down", "m-s-old", json_out=True)
    assert stopped == [] and colab["alpha"].unassigned == ["m-s-old"]


# ---- K9: the no-op still runs while both session copies are unreadable ----------------------------------------

def test_the_supervisor_keeps_the_runtime_alive_while_sessions_are_unreadable(colab, monkeypatch):  # K9
    colab["alpha"] = FakeApi("m-s-1")
    session("dev", "m-s-1")
    for path in (sessions_path("alpha"), _gc()):
        path.write_text("{", encoding="utf-8")
    state, calls = supervise(monkeypatch, mode="exec", max_hours=2, interval=20, endpoint="m-s-1")
    assert state["stopReason"] == "max_hours" and len(calls) == 6  # every 20 min, as with a session
    assert all(c["direct"] == "https://m-s-1.colab.dev" for c in calls)
    assert state["failures"] == 0 and "lastExecOkAt" in state and "sessionsUnreadableAt" in state
    assert kernel.last_activity(profile(), "m-s-1") is not None


def test_without_a_listing_the_unreadable_cycle_is_unknown_not_failed(colab, monkeypatch):  # K9
    colab["alpha"] = FakeApi()  # the listing does not have it (or cannot be read): nothing to send through
    session("dev", "m-s-1")
    for path in (sessions_path("alpha"), _gc()):
        path.write_text("{", encoding="utf-8")
    state, calls = supervise(monkeypatch, mode="exec", max_hours=1, endpoint="m-s-1")
    assert state["stopReason"] == "max_hours" and calls == [] and state["failures"] == 0


def test_execute_direct_runs_on_the_runtimes_own_kernel(monkeypatch):  # K9, K8
    made = []

    class Runtime:
        store_history = True

        def __init__(self, url, token, **kwargs):
            made.append((url, token, kwargs))

        def execute_code(self, code, output_hook=None, timeout=None):
            output_hook({"output_type": "stream", "name": "stdout", "text": "out\n"})
            return []

        def stop(self):
            made.append("stopped")

    monkeypatch.setattr(kernel, "_runtime_class", lambda: Runtime)
    monkeypatch.setattr(kernel, "_first_kernel", lambda url, token: (kernel.KERNEL_FOUND, "k-1"))
    result = kernel.execute_direct("https://u", "T", "pass")
    assert result.exit_code == 0 and result.stdout == "out\n"
    assert made[0][:2] == ("https://u", "T") and made[0][2]["kernel_id"] == "k-1" and made[-1] == "stopped"


# ---- K10: a compaction cut short never archives a line twice ------------------------------------------------

def test_a_compaction_whose_replace_failed_is_completed_without_duplicates(isolated, monkeypatch):  # K10
    old = "2020-01-01T00:00:00Z"
    for n in range(3):
        ledger.record("runtime.create", endpoint=f"e{n}", key=f"e{n}", at=old)
        ledger.record("runtime.release", endpoint=f"e{n}", key=f"e{n}", at=old)
    real = ledger.atomic_write
    calls = []

    def flaky(path, data, **kwargs):
        calls.append(path.name)
        if path.name == "ledger.jsonl" and calls.count("ledger.jsonl") <= 2:
            raise PermissionError("the file is being used by another process")
        return real(path, data, **kwargs)

    monkeypatch.setattr(ledger, "atomic_write", flaky)
    monkeypatch.setattr(ledger, "COMPACT_BYTES", 1)
    ledger.record("auth.login", profile="x")  # the replace fails
    ledger.record("auth.login", profile="y")  # and again
    ledger.record("auth.login", profile="z")  # now it goes through
    archive = ledger_path().with_name("ledger.archive.jsonl")
    archived = [json.loads(line) for line in archive.read_text(encoding="utf-8").splitlines()]
    assert len(archived) == 6 and len({json.dumps(a, sort_keys=True) for a in archived}) == 6
    assert not ledger_path().with_name("ledger.archive.pending.jsonl").exists()
    assert [e["event"] for e in ledger.entries()] == ["auth.login"] * 3


def test_a_compaction_stopped_before_removing_its_pending_file_is_not_appended_again(isolated, monkeypatch):  # K10
    old = "2020-01-01T00:00:00Z"
    ledger.record("runtime.create", endpoint="e1", key="e1", at=old)
    ledger.record("runtime.release", endpoint="e1", key="e1", at=old)
    pending = ledger_path().with_name("ledger.archive.pending.jsonl")
    real_unlink = Path.unlink
    crashed = []

    def crash_once(self, *a, **k):
        if self == pending and not crashed:
            crashed.append(True)
            raise PermissionError("killed here")
        return real_unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", crash_once)
    monkeypatch.setattr(ledger, "COMPACT_BYTES", 1)
    ledger.record("auth.login", profile="x")  # appended, but the pending file stayed
    assert pending.exists()
    ledger.record("auth.login", profile="y")
    archive = ledger_path().with_name("ledger.archive.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(archive) == 2 and not pending.exists()


# ---- K12: tailscale up --tun, with an honest fallback ------------------------------------------------------------

def _run_start_daemon(tun: bool, *, mknod_error=None, daemon_exits=False, interface=True, backend="NeedsLogin"):
    """GUEST_START_DAEMON's start_tailscaled() against fake os/subprocess: what it ran, what it answered.

    `interface`: /sys/class/net/tailscale0 appears with a TUN daemon; `backend`: what its status says."""
    import io

    popens, made = [], []
    paths = set()

    class Daemon:
        def __init__(self, argv, **kwargs):
            popens.append(argv)
            self.returncode = None
            if "--tun=tailscale0" in argv and daemon_exits:
                self.returncode = 1
            else:
                paths.add(argv[argv.index("--socket") + 1])
                if "--tun=tailscale0" in argv and interface:
                    paths.add("/sys/class/net/tailscale0")

        def poll(self):
            return self.returncode

        def kill(self):
            self.returncode = -9

        def wait(self):
            return self.returncode

    def mknod(path, mode, device):
        if mknod_error:
            raise OSError(1, mknod_error)
        made.append(path)

    fake_os = SimpleNamespace(
        path=SimpleNamespace(exists=lambda p: p in paths, dirname=os.path.dirname, getsize=lambda p: 0),
        makedirs=lambda *a, **k: None, mknod=mknod, makedev=lambda a, b: (a, b), unlink=lambda p: paths.discard(p))
    def run(argv, **kwargs):
        assert argv[-2:] == ["status", "--json"]
        return SimpleNamespace(returncode=0, stdout=json.dumps({"BackendState": backend} if backend else {}))

    scope = {"os": fake_os, "subprocess": SimpleNamespace(Popen=Daemon, STDOUT=-2, run=run),
             "time": SimpleNamespace(sleep=lambda s: None),
             "open": lambda *a, **k: io.BytesIO(b"wgengine: tstun.New: operation not permitted\n")}
    exec(tailscale.GUEST_START_DAEMON, scope)
    return scope["start_tailscaled"]("/var/run/tailscale/tailscaled.sock", ["--state=mem:"], tun), popens, made


def test_tun_mode_falls_back_to_userspace_and_says_why():  # K12
    (mode, why), popens, made = _run_start_daemon(False)
    assert mode == "userspace" and why is None and len(popens) == 1 and "--tun=userspace-networking" in popens[0]
    (mode, why), popens, made = _run_start_daemon(True)
    assert mode == "tun" and why is None and made == ["/dev/net/tun"] and "--tun=tailscale0" in popens[0]
    (mode, why), popens, _ = _run_start_daemon(True, daemon_exits=True)  # no CAP_NET_ADMIN: tailscaled exits
    assert mode == "userspace" and "did not start (exit 1)" in why and "operation not permitted" in why
    assert "--tun=userspace-networking" in popens[-1]
    (mode, why), popens, _ = _run_start_daemon(True, mknod_error="Operation not permitted")
    assert mode == "userspace" and why.startswith("mknod /dev/net/tun failed") and len(popens) == 1
    # L12: a daemon still running with its socket is not enough: no interface, or a backend in NoState
    (mode, why), popens, _ = _run_start_daemon(True, interface=False)
    assert mode == "userspace" and "no tailscale0 interface, stopped" in why
    assert "--tun=userspace-networking" in popens[-1] and len(popens) == 2
    (mode, why), popens, _ = _run_start_daemon(True, backend="NoState")
    assert mode == "userspace" and "backend state NoState, stopped" in why
    code = tailscale.guest_up_code("/k", "h", True, tun=True)
    compile(code, "guest", "exec")
    assert "start_tailscaled(sock, ['--state=mem:'], True)" in code and "'tunFallback': fallback" in code


def test_tailscale_up_tun_records_and_reports_the_fallback(two_profiles, monkeypatch, tmp_path, run_cli):  # K12
    monkeypatch.delenv("TS_API_KEY_FILE", raising=False)
    monkeypatch.delenv("TS_AUTH_KEY_FILE", raising=False)
    session("dev", "m-s-1")
    key = tmp_path / "key"
    key.write_text("tskey-auth-abc")
    monkeypatch.setattr(runtimes, "_contents", lambda p, n: SimpleNamespace(_request=lambda *a, **k: None))
    codes = []

    def execute(profile_, name, code_, *a, **k):
        codes.append(code_)
        if len(codes) == 1:
            return kernel.ExecResult(0, 'GCP_RESULT {"ok": true, "version": "1"}\n')
        return kernel.ExecResult(0, 'GCP_RESULT {"ok": true, "ips": ["100.64.0.1"], "socket": "/s", "proxy": null, '
                                    '"networking": "userspace", "tunFallback": "tailscaled --tun=tailscale0 did not '
                                    'start (exit 1): operation not permitted"}\n')

    monkeypatch.setattr(runtimes, "_exec_capture", execute)
    code, _, err, data = run_cli("tailscale", "up", "dev", "--authkey-file", str(key), "--tun", json_out=True)
    assert code == 0 and data["joined"] is True and data["networking"] == "userspace"
    assert "TUN mode did not work" in err and "True)" in codes[1]
    join = events("tailscale.join")[-1]
    assert join["networking"] == "userspace" and join["tunRequested"] is True and "exit 1" in join["tunFallback"]
    code, _, _, data = run_cli("tailscale", "status", "dev", "--tun", json_out=True)
    assert code == 2 and data["error"]["reason"] == "usage"


# ---- K14: a token without a known expiry is still tried --------------------------------------------------------

def test_a_session_without_an_expiry_uses_its_token_when_the_refresh_fails(colab):  # K14
    session("dev", "m-s-1")
    store = runtimes._store(profile())
    kernel._update(store, "dev", token_expires_at=None)  # as the public backend's sessions are
    colab["alpha"].listing_error = GcError("network", "down")
    _store, state = kernel._fresh_state(profile(), "dev")
    assert state.token == "T"


def test_a_refresh_without_an_expiry_does_not_keep_a_past_one(colab):  # K14
    session("dev", "m-s-1")
    store = runtimes._store(profile())
    kernel._update(store, "dev", token_expires_at=datetime.now(timezone.utc) - timedelta(minutes=5))
    item = listing("m-s-1")
    colab["alpha"].live = [Assignment(**{**item.__dict__, "token": "T2", "token_expires_in": None})]
    _store, state = kernel._fresh_state(profile(), "dev")
    assert state.token == "T2" and state.token_expires_at is None
    assert runtimes._local_sessions(profile())["dev"].token_expires_at is None


# ---- K15: a refused unshare is not an overlay failure -----------------------------------------------------------

def test_a_refused_unshare_is_recorded_apart_and_the_overlay_tried_without_it(monkeypatch, tmp_path):  # K15
    calls = []

    def run(argv, timeout=None):
        calls.append(argv)
        if argv[:2] == ["unshare", "-m"]:
            return {"rc": 1, "stderr": "unshare: unshare failed: Operation not permitted"}
        return {"rc": 0}

    monkeypatch.setattr(guest_probe, "run", run)
    monkeypatch.setattr(guest_probe.shutil, "which", lambda name: "/usr/bin/" + name)
    result = guest_probe._fleet_overlay_tests(str(tmp_path))
    assert result["overlayUnshare"]["ok"] is False and "Operation not permitted" in result["overlayUnshare"]["error"]
    assert result["overlayPrivateNamespace"] is False
    assert result["overlayMount"] == {"ok": True} and result["overlayMountTmpfs"] == {"ok": True}
    assert [argv[0] for argv in calls] == ["unshare", "mount", "sh", "umount", "umount", "umount"]
    scratch = tmp_path / "mounts"
    scratch.mkdir()
    mounts = guest_probe._fleet_mount_tests(str(scratch))
    assert mounts["unshare"]["ok"] is False and "refused" in mounts["error"] and "proc" not in mounts


# ---- K16: JSON says when redaction changed the answer ----------------------------------------------------------

def test_the_json_answer_says_when_it_was_redacted(capsys):  # K16
    out = Output(json_mode=True)
    out.result({"stdout": "token=ya29.abcdefghijklmnop\n"})
    out.finish()
    assert json.loads(capsys.readouterr().out)["redacted"] is True
    out = Output(json_mode=True)
    out.result({"stdout": "nothing secret\n"})
    out.finish()
    assert "redacted" not in json.loads(capsys.readouterr().out)
    with pytest.raises(ValueError):
        Output(json_mode=True).result({"redacted": False})  # the envelope's own key


# ---- K6: the spawn path's decisions, without real processes ------------------------------------------------------

class FakeChild:
    def __init__(self, argv, **kwargs):
        self.argv, self.kwargs, self.pid, self.killed = argv, kwargs, 4242, False
        self._handle = 0

    def kill(self):
        self.killed = True

    def wait(self):
        return 1


@pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows-only")
@pytest.mark.parametrize("breakaway, left_every_job, expected", [
    ("refused", None, "wmi"), ("silent", False, "wmi"), ("works", True, "breakaway")])
def test_spawn_leaves_the_job_or_uses_wmi(monkeypatch, tmp_path, breakaway, left_every_job, expected):  # K6
    from gcprofile import spawn

    children, wmi = [], []

    def popen(argv, **kwargs):
        if breakaway == "refused" and kwargs["creationflags"] & subprocess.CREATE_BREAKAWAY_FROM_JOB:
            raise PermissionError(5, "Access is denied")
        children.append(FakeChild(argv, **kwargs))
        return children[-1]

    monkeypatch.setattr(spawn, "in_job", lambda: True)
    monkeypatch.setattr(spawn.subprocess, "Popen", popen)
    monkeypatch.setattr(spawn, "_in_any_job", lambda p: not left_every_job)
    monkeypatch.setattr(spawn, "_resume", lambda p: None)
    monkeypatch.setattr(spawn, "_wmi_spawn", lambda argv, **k: wmi.append(argv) or 777)
    result = spawn.spawn_detached(["x"], log_path=tmp_path / "log")
    assert result["path"] == expected
    if expected == "wmi":
        assert result["pid"] == 777 and wmi == [["x"]] and all(c.killed for c in children)
    else:
        assert children[0].kwargs["creationflags"] & 0x4 and not children[0].killed  # created suspended
    for child in children:
        assert child.kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW


@pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows-only")
def test_spawn_stays_in_the_job_only_when_wmi_fails_too_and_says_so(monkeypatch, tmp_path):  # K6
    from gcprofile import spawn

    def popen(argv, **kwargs):
        if kwargs["creationflags"] & subprocess.CREATE_BREAKAWAY_FROM_JOB:
            raise PermissionError(5, "Access is denied")
        return FakeChild(argv, **kwargs)

    monkeypatch.setattr(spawn, "in_job", lambda: True)
    monkeypatch.setattr(spawn.subprocess, "Popen", popen)
    result = spawn.spawn_detached(["x"], log_path=tmp_path / "log")  # conftest: WMI refused in tests
    assert result["path"] == "in_job" and "WMI failed" in result["warning"]


def test_keepalive_start_records_how_it_spawned(colab, monkeypatch):  # K6
    monkeypatch.setattr(keepalive.subprocess, "Popen", FakePopen)
    session("dev", "m-s-1")
    status = keepalive.start(profile(), "dev", interval_minutes=20, mode="exec", max_hours=1)
    assert status["spawn"] == "detached" and events("keepalive.start")[-1]["spawn"] == "detached"


def test_the_spawn_bootstrap_starts_the_handed_off_command(tmp_path):  # K6, L3
    from gcprofile import spawn

    log, marker = tmp_path / "x.log", tmp_path / "marker"
    code = "import os, sys; open(sys.argv[1], 'w').write(os.environ['GC_PROFILE_HANDED'])"
    handoff = spawn.write_handoff(tmp_path / "spawn", {
        "argv": [sys.executable, "-c", code, str(marker)],
        "env": spawn.allowed_env({**os.environ, "GC_PROFILE_HANDED": "yes"}), "log": str(log), "cwd": None})
    assert spawn._bootstrap(str(handoff), str(log)) == 0
    assert marker.read_text() == "yes" and not handoff.exists()  # the environment came along; the file is gone
