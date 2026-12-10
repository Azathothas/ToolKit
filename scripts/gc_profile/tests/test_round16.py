"""Audit round 16 (R1 = round 16, finding 1), offline."""

import contextlib
import json
from pathlib import Path

import pytest

from gcprofile import fsutil, ledger, sessionstore
from gcprofile.config import ledger_path, sessions_path

from test_lifecycle import FakeApi, colab, listing, profile, session  # noqa: F401
from test_round12 import _entry, _gc, _official_store, _plain  # noqa: F401
from test_round14 import _endpoints, _state, _store


# ---- R1: a ledger that cannot be read never costs the plain file an entry ----------------------------------------

def _unreadable(records=None):
    raise PermissionError(13, "held open")


@pytest.fixture
def ledger_unreadable(monkeypatch):
    """Inside `with ledger_unreadable():` the ledger cannot be read (a sharing violation)."""
    monkeypatch.setattr(sessionstore, "_WARNED", [])

    @contextlib.contextmanager
    def context():
        with monkeypatch.context() as patched:  # never monkeypatch.undo(): it would drop the test's isolation too
            patched.setattr(ledger, "released_endpoints", _unreadable)
            yield

    return context


def _plain_endpoints(who="alpha") -> dict:
    return {name: entry["endpoint"] for name, entry in _plain(who).items()}


def test_the_import_during_an_unreadable_ledger_writes_no_copy_and_loses_nothing(colab, ledger_unreadable):  # R1
    """The audit's repro: a plain file with a and b (no copy yet), the ledger unreadable, one write."""
    path = sessions_path("alpha")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"a": _entry("a", "m-a"), "b": _entry("b", "m-b")}), encoding="utf-8")
    with ledger_unreadable():
        assert _endpoints() == {}  # not taken while the ledger cannot be read
        _store().transact()
        assert _plain_endpoints() == {"a": "m-a", "b": "m-b"} and not _gc().exists()
        session("w2", "m-w2")  # a write that changes something: the plain file alone, a and b carried
        assert _plain_endpoints() == {"a": "m-a", "b": "m-b", "w2": "m-w2"} and not _gc().exists()
    assert _endpoints() == {"a": "m-a", "b": "m-b", "w2": "m-w2"}  # readable again: every one taken
    _store().transact()
    assert set(json.loads(_gc().read_text(encoding="utf-8"))["sessions"]) == {"a", "b", "w2"}
    assert _plain_endpoints() == {"a": "m-a", "b": "m-b", "w2": "m-w2"}


def test_a_write_during_an_unreadable_ledger_keeps_what_the_official_cli_added(colab, ledger_unreadable):  # R1
    session("dev", "m-dev")
    _official_store().add(_state("new", "m-new"))
    _official_store().add(_state("dev", "m-other"))  # a name gc_profile uses for another runtime
    with ledger_unreadable():
        assert _endpoints() == {"dev": "m-dev"}
        session("w2", "m-w2")
        assert set(json.loads(_gc().read_text(encoding="utf-8"))["sessions"]) == {"dev", "w2"}
        # Carried through, unchanged; the clashing one under the name absorb would give it.
        assert _plain_endpoints() == {"dev": "m-dev", "w2": "m-w2", "new": "m-new", "a-mother": "m-other"}
        _store().remove_if("w2", "m-w2")
        assert _plain_endpoints() == {"dev": "m-dev", "new": "m-new", "a-mother": "m-other"}
    assert _endpoints() == {"dev": "m-dev", "new": "m-new", "a-mother": "m-other"}


def test_a_released_runtime_carried_through_still_never_comes_back(colab, ledger_unreadable):  # R1
    session("dev", "m-dev")
    _official_store().add(_state("old", "m-old"))  # a stale write-back of a runtime gc_profile released
    ledger.record("runtime.release", profile="alpha", name="old", endpoint="m-old", key="m-old")
    with ledger_unreadable():
        session("w2", "m-w2")
        assert "old" in _plain_endpoints()
    assert _endpoints() == {"dev": "m-dev", "w2": "m-w2"}


def test_repair_during_an_unreadable_ledger_makes_no_copy_without_the_plain_entries(colab, ledger_unreadable):  # R1
    path = sessions_path("alpha")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"a": _entry("a", "m-a")}), encoding="utf-8")
    _gc().write_text("{torn", encoding="utf-8")
    with ledger_unreadable():
        assert "set sessions.gc.json" in _store().repair()
        assert not _gc().exists() and _plain_endpoints() == {"a": "m-a"}
    assert _endpoints() == {"a": "m-a"}


# ---- R2: an append after a torn line never joins it ----------------------------------------------------------------

def test_an_append_after_a_torn_line_keeps_the_next_record(tmp_path):  # R2
    path = tmp_path / "l.jsonl"
    fsutil.append_jsonl(path, {"event": "runtime.create", "endpoint": "e1"})
    with open(path, "ab") as stream:
        stream.write(b'{"event":"runtime.cre')  # a crash mid-append
    fsutil.append_jsonl(path, {"event": "runtime.release", "endpoint": "e1"})
    assert fsutil.read_jsonl(path) == [{"event": "runtime.create", "endpoint": "e1"},
                                       {"event": "runtime.release", "endpoint": "e1"}]
    fsutil.append_jsonl(path, {"event": "x"})  # a whole last line: no blank line added
    assert path.read_bytes().endswith(b'"e1"}\n{"event":"x"}\n')


def test_every_jsonl_appender_starts_on_a_line_of_its_own(isolated, tmp_path):  # R2
    from gcprofile import measure
    from gcprofile.config import usage_path

    for path, append in ((ledger_path(), lambda: ledger.record("auth.login", profile="x")),
                         (usage_path(), lambda: ledger.usage_sample("x", {}, source="test")),
                         (tmp_path / "polls.jsonl", lambda: measure.append_jsonl(tmp_path / "polls.jsonl", {"n": 1}))):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'{"torn":')
        append()
        assert len(fsutil.read_jsonl(path)) == 1, path


# ---- R6: an older version's pending archive lines still match ------------------------------------------------------

def test_an_older_versions_non_ascii_pending_lines_are_archived_once(isolated, monkeypatch):  # R6
    old = "2020-01-01T00:00:00Z"
    ledger.record("runtime.create", endpoint="e1", key="e1", at=old, note="caf\u00e9")
    ledger.record("runtime.release", endpoint="e1", key="e1", at=old, note="\u4e2d\u6587")
    # An older version's compaction whose live replace failed: its pending lines (ensure_ascii=False) are
    # still in the live file.
    pending = ledger_path().with_name("ledger.archive.pending.jsonl")
    pending.write_text("".join(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n"
                               for item in ledger.entries()), encoding="utf-8")
    monkeypatch.setattr(ledger, "COMPACT_BYTES", 1)
    ledger.record("auth.login", profile="x")
    archive = fsutil.read_jsonl(ledger_path().with_name("ledger.archive.jsonl"))
    assert [(a["event"], a["note"]) for a in archive] == [("runtime.create", "caf\u00e9"), ("runtime.release", "\u4e2d\u6587")]
    assert not pending.exists() and [e["event"] for e in ledger.entries()] == ["auth.login"]


# ---- R8: ps --repair whose listing failed says so in its JSON -----------------------------------------------------

def test_ps_repair_with_a_failed_listing_says_listing_failed(colab, run_cli):  # R8
    from gcprofile.errors import GcError

    session("dev", "m-s-1")
    colab["alpha"] = GcError("colab_unavailable", "Colab did not answer.")
    code, _, err, data = run_cli("ps", "--repair", json_out=True)
    assert code == 0 and data["ok"] is True and data["runtimes"] == []
    assert data["listingFailed"] is True and len(data["warnings"]) == 1
    assert "alpha: could not list its runtimes" in data["warnings"][0] and "warn: alpha: could not list" in err
    colab["alpha"] = FakeApi()
    code, _, _, data = run_cli("ps", "--repair", json_out=True)
    assert code == 0 and data["listingFailed"] is False and "warnings" not in data


# ---- V17: an up that assigned and then failed names the runtime it assigned ----------------------------------------

def test_up_whose_keepalive_start_failed_still_names_the_runtime(colab, run_cli, monkeypatch):  # V17
    from gcprofile import runtimes
    from gcprofile.errors import GcError

    def failed(*a, **k):
        raise GcError("keepalive_start_failed", "The keep-alive supervisor for 'w1' did not start: it exited.",
                      details={"name": "w1", "spawn": "detached"})

    monkeypatch.setattr(runtimes, "_keepalive_start", failed)
    code, _, _, data = run_cli("up", "w1", "--keepalive", "20", json_out=True)
    assert code == 1 and data["ok"] is False and data["endpoint"] == "m-s-new0" and data["changed"] is True
    assert data["error"]["reason"] == "keepalive_start_failed"
    assert data["error"]["details"] == {"name": "w1", "spawn": "detached", "profile": "alpha",
                                        "endpoint": "m-s-new0", "assigned": True}


# ---- R5: a cold start is slow, not failed ------------------------------------------------------------------------

SLOW_STAND_IN = r'''
import json, os, sys, time
argv = sys.argv[1:]
token = argv[argv.index("--spawn-token") + 1]
time.sleep(float(os.environ["GC_PROFILE_TEST_SLOW"]))  # a cold start: compiling under a virus scan
path = os.environ["GC_PROFILE_TEST_RECORD"]
with open(path, encoding="utf-8") as handle:
    record = json.load(handle)
if record.get("spawnToken") == token and record.get("state") in ("starting", "running"):  # as record_self
    record.update(state="running", pid=os.getpid(), pidStarted=None, pidFrom="supervisor")
    with open(path + ".tmp", "w", encoding="utf-8") as handle:
        json.dump(record, handle)
    os.replace(path + ".tmp", path)
time.sleep(1.0)
'''


def test_a_supervisor_slower_than_the_wait_is_still_starting_not_failed(colab, monkeypatch, tmp_path, run_cli):  # R5
    import sys
    import time

    from gcprofile import keepalive, spawn

    stand_in = tmp_path / "stand-in" / "gcprofile"
    stand_in.mkdir(parents=True)
    (stand_in / "__init__.py").write_text("", encoding="utf-8")
    (stand_in / "__main__.py").write_text(SLOW_STAND_IN, encoding="utf-8")
    session("dev", "m-s-1")
    monkeypatch.setattr(spawn, "READY_SECONDS", 1.0)
    monkeypatch.setattr(keepalive, "background_python", lambda: sys.executable)
    monkeypatch.setenv("PYTHONPATH", str(stand_in.parent))
    monkeypatch.setenv("GC_PROFILE_TEST_RECORD", str(keepalive._state_path(profile(), "dev")))
    monkeypatch.setenv("GC_PROFILE_TEST_SLOW", "4")
    code, _, err, data = run_cli("keepalive", "start", "dev", json_out=True)
    assert code == 0 and data["ok"] is True, data
    assert "still starting" in err and "still starting" in data["spawnWarning"]
    record = json.loads(keepalive._state_path(profile(), "dev").read_text(encoding="utf-8"))
    assert record["state"] == "starting" and record.get("stopReason") is None
    assert keepalive.status(profile(), "dev")["state"] == "starting"  # live: its process runs
    assert not [e for e in ledger.entries() if e["event"] == "keepalive.stop"]
    deadline = time.monotonic() + 30
    while keepalive.status(profile(), "dev")["state"] != "running" and time.monotonic() < deadline:
        time.sleep(0.1)
    state = keepalive.status(profile(), "dev")
    assert state["state"] == "running" and state["pidFrom"] == "supervisor"  # it recorded itself after all
    while keepalive.process_started(state["pid"]) and time.monotonic() < deadline:
        time.sleep(0.1)  # the stand-in ends by itself
    assert not keepalive.process_started(state["pid"])


RECORDS_FIRST = r'''
import sys
from gcprofile import cli, keepalive

seen = []

def record_self(*a, **k):
    seen.extend(m for m in ("gcprofile.colab", "gcprofile.compat", "colab_cli", "requests", "jupyter_kernel_client")
                if m in sys.modules)
    return None  # not this supervisor's: it exits

keepalive.record_self = record_self
code = cli.main(["-p", "alpha", "-q", "keepalive", "run", "dev", "--interval", "20", "--mode", "exec",
                 "--max-hours", "1", "--spawn-token", "t"])
print("loaded before record_self:", seen, "exit", code)
'''


def test_a_supervisor_records_itself_before_it_loads_the_heavy_modules(colab, tmp_path):  # R5
    import os
    import subprocess
    import sys

    from conftest import OFFLINE

    script = tmp_path / "records_first.py"
    script.write_text(RECORDS_FIRST, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(OFFLINE), str(Path(__file__).parents[1] / "src")])}
    result = subprocess.run([sys.executable, "-P", str(script)], capture_output=True, text=True, timeout=120,
                            env=env, cwd=tmp_path)
    assert "loaded before record_self: [] exit 0" in result.stdout, result.stdout + result.stderr


def test_a_supervisor_that_cannot_load_its_code_says_so_and_stops(colab, monkeypatch):  # R5
    import os

    from gcprofile import keepalive

    session("dev", "m-s-1")
    keepalive._merge(profile(), "dev", state="starting", spawnToken="t", startingPid=os.getpid(),
                     startingPidStarted=keepalive.process_started(os.getpid()))

    def broken():
        raise ImportError("No module named 'newdep'")

    monkeypatch.setattr(keepalive, "load_cycle_code", broken)
    monkeypatch.setattr(keepalive.signal, "signal", lambda *a: None)
    assert keepalive.run(profile(), "dev", interval_minutes=20, mode="exec", max_hours=1, spawn_token="t") == 2
    state = keepalive.status(profile(), "dev")
    assert state["state"] == "stopped" and state["stopReason"] == keepalive.START_FAILED
    assert [e["reason"] for e in ledger.entries() if e["event"] == "keepalive.stop"] == [keepalive.START_FAILED]


# ---- R7: a running supervisor keeps the code it started with ------------------------------------------------------

NOT_IN_A_CYCLE = {
    "colab_cli.cli", "typer",              # the official CLI's own parser: pass-throughs
    "google_auth_oauthlib.flow",           # login
    "packaging.markers", "packaging.specifiers", "packaging.version",  # doctor, keepalive resume's lock check
    "colab_cli.common", "colab_cli.commands.session",  # doctor's contract check of the history log (compat.history_problems)
}


def test_every_import_a_cycle_may_make_is_loaded_at_start():  # R7
    """Every third-party import gc_profile makes inside a function is in keepalive.CYCLE_IMPORTS (loaded when a
    supervisor starts, with every gc_profile module), or named here as never reached by a cycle."""
    import ast
    import sys

    from gcprofile import keepalive

    lazy = set()
    for path in (Path(__file__).parents[1] / "src" / "gcprofile").glob("*.py"):
        for function in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for node in ast.walk(function):
                    if isinstance(node, ast.Import):
                        lazy |= {alias.name for alias in node.names}
                    elif isinstance(node, ast.ImportFrom) and node.level == 0:
                        lazy.add(node.module)
    third_party = {name for name in lazy if name.split(".")[0] not in sys.stdlib_module_names}
    assert third_party - NOT_IN_A_CYCLE == set(keepalive.CYCLE_IMPORTS)


LOADS_EVERYTHING = r'''
import importlib, pkgutil, sys
import gcprofile
from gcprofile import keepalive

keepalive.load_cycle_code()
ours = {f"gcprofile.{m.name}" for m in pkgutil.iter_modules(gcprofile.__path__) if m.name != "__main__"}
missing = sorted((ours | set(keepalive.CYCLE_IMPORTS)) - set(sys.modules))
print("missing:", missing)
'''


def test_load_cycle_code_loads_every_module_a_cycle_may_import(tmp_path):  # R7
    import os
    import subprocess
    import sys

    from conftest import OFFLINE

    script = tmp_path / "loads.py"
    script.write_text(LOADS_EVERYTHING, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(OFFLINE), str(Path(__file__).parents[1] / "src")])}
    result = subprocess.run([sys.executable, "-P", str(script)], capture_output=True, text=True, timeout=120,
                            env=env, cwd=tmp_path)
    assert "missing: []" in result.stdout, result.stdout + result.stderr


# ---- R3: no program from the current directory, outside the cmd launcher too -------------------------------------

NO_CWD = "NoDefaultCurrentDirectoryInExePath"


def _plant(folder: Path, name: str, marker: Path) -> Path:
    """A harmless NAME.exe in `folder` that only appends to `marker` (distlib's launcher, from pip)."""
    import io
    import sys
    import zipfile

    from test_launchers import _distlib_launcher

    if sys.platform != "win32" or _distlib_launcher() is None:
        pytest.skip("needs Windows and distlib's t64.exe (from pip)")
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        archive.writestr("__main__.py", f"open({str(marker)!r}, 'a').write({name!r} + ' ran' + chr(10))\n")
    python = getattr(sys, "_base_executable", sys.executable)
    exe = folder / f"{name}.exe"
    exe.write_bytes(_distlib_launcher().read_bytes() + f'#!"{python}"\r\n'.encode() + payload.getvalue())
    return exe


@pytest.fixture
def planted(tmp_path, monkeypatch):
    """The current directory holds planted programs, and nothing has set NO_CWD yet (as in a user's shell)."""
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.delenv(NO_CWD, raising=False)
    return work, tmp_path / "planted-ran.txt"


def test_find_tool_never_takes_a_program_from_the_current_directory(planted, tmp_path, monkeypatch):  # R3
    import shutil

    from gcprofile.fsutil import find_tool

    work, marker = planted
    _plant(work, "zzqtool", marker)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    assert shutil.which("zzqtool") is not None  # what Windows does without the setting: the planted one
    assert find_tool("zzqtool") is None
    on_path = _plant(bin_dir, "zzqtool", marker)
    assert Path(find_tool("zzqtool")) == on_path


def test_gc_profile_sets_the_setting_for_itself_and_the_official_cli(planted, colab, run_cli):  # R3
    import os
    import shutil
    import subprocess

    from gcprofile.upstream import profile_env

    work, marker = planted
    _plant(work, "zzqtool", marker)
    assert profile_env(profile())[NO_CWD] == "1"  # the official CLI's ssh and ssh-keygen inherit it
    assert run_cli("version")[0] == 0
    assert os.environ[NO_CWD] == "1"
    assert shutil.which("zzqtool") is None
    with pytest.raises(FileNotFoundError):
        subprocess.run(["zzqtool"], timeout=60)  # a bare name, as the official CLI runs ssh
    assert not marker.exists()


def test_cygpath_and_doctor_never_run_a_planted_program(planted, tmp_path, monkeypatch):  # R3
    from gcprofile import cli, doctor

    work, marker = planted
    for name in ("cygpath", "ssh", "ssh-keygen", "tailscale", "uv"):
        _plant(work, name, marker)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("XDG_BIN_HOME", raising=False)
    assert cli.msys_path("/tmp/x") == "/tmp/x"  # no cygpath on PATH: unchanged
    checks = {check["check"]: check for check in doctor._host_checks()}
    assert not marker.exists(), marker.read_text()
    assert checks["ssh"]["state"] != "ok" and doctor.find_uv() == (None, None)


@pytest.mark.skipif(__import__("sys").platform != "win32", reason="batch shims are Windows'")
def test_doctor_says_a_uv_shim_alone_is_not_what_the_cmd_launcher_runs(tmp_path, monkeypatch):  # R4
    from gcprofile import doctor

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "uv.cmd").write_bytes(b"@exit /b 0\r\n")
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("XDG_BIN_HOME", raising=False)
    found, where = doctor.find_uv()
    assert found.lower() == str(bin_dir / "uv.cmd").lower() and where == "shim"
    check = next(c for c in doctor._host_checks() if c["check"] == "uv")
    assert check["state"] == "warn" and "batch shim" in check["detail"] and "uv.exe" in check["fix"]
