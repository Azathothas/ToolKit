# SPDX-License-Identifier: 0BSD
"""An update replaces the program while the lease timer runs. Two builds, one after the other, in one home."""

import json
import os
import shutil
import site
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from conftest import write_auth_json
from filelock import FileLock
from test_saved_ssh_config import UV_CACHE, Installation, builds  # noqa: F401

from dot_bridge import compute_admission as admission
from dot_bridge import compute_maintenance as maintenance
from dot_bridge import compute_record, distribution, docs, updater
from dot_bridge.errors import BridgeError
from dot_bridge.release_layout import VERSIONS

WORKER = "env-" + "a" * 32
# In place of the leases and of the service. A visit holds the real work lock and goes from step to step.
STAND_IN = """

BUILD = "one"
PASS_S = 0.5


def _leases(self):
    if (Path(sys.argv[1]) / "end").exists():
        return {}
    return {WORKER: {"state": "running", "compute": {"admission": "admitted"}}}


def _visit(self, worker, row, renewal):
    from .compute_draft import operation
    from .compute_record import step

    home = Path(sys.argv[1])
    with open(home / "log", "a") as log:
        try:
            with operation(self.manager(), worker, 5, "lease check by the timer"):
                for _ in range(STEPS):
                    step("a part of the work")
                    log.write(f"{BUILD} {os.getpid()} works {time.time()}\\n")
                    log.flush()
                    time.sleep(0.2)
        except HandedOver:
            log.write(f"{BUILD} {os.getpid()} ended between two steps\\n")


Visits.leases, Visits.visit = _leases, _visit
"""
# The public command is a program on Windows. Elsewhere it is a script, and `installed` has a real one.
NO_COMMAND = """

if os.name == "nt":

    def start_installed(home):
        if not (home / "broken").exists():
            spawn(home)
"""


@pytest.fixture
def installed(tmp_path):
    """An installation of its own, so that a new build can replace its files under a running timer."""
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(tmp_path / "tool")], check=True, timeout=120)
    python = tmp_path / "tool" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    found = [sys.executable, "-c", "import site; print(site.getsitepackages()[-1])"]
    packages = Path(
        subprocess.run([str(python), *found[1:]], capture_output=True, text=True, check=True).stdout.strip()
    )
    here = Path(distribution.__file__).parent
    shutil.copytree(here, packages / "dot_bridge", ignore=shutil.ignore_patterns("__pycache__"))
    (packages / "others.pth").write_text("\n".join(p for p in site.getsitepackages() if "site-packages" in p))
    info = packages / "dot_bridge-9.9.9.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: dot-bridge\nVersion: 9.9.9\n")
    command = python.with_name("dot_bridge")
    if os.name != "nt":
        command.write_text(f"#!{python} -I\nfrom dot_bridge.__main__ import run\nrun()\n")
        command.chmod(0o700)
    program = packages / "dot_bridge/compute_maintenance.py"
    text = program.read_text(encoding="utf8")
    at = text.index('if __name__ == "__main__":')
    home = tmp_path / "home"
    write_auth_json(home, refresh_token="rt_0")
    (home / ".dot_bridge/env").mkdir(parents=True)
    this = SimpleNamespace(home=home, program=program, python=python, command=command)

    def build(name, steps=10_000):
        stand_in = STAND_IN.replace("WORKER", repr(WORKER)).replace("STEPS", str(steps)).replace('"one"', f'"{name}"')
        part = program.with_suffix(".new")
        part.write_text(text[:at] + stand_in + NO_COMMAND + "\n\n" + text[at:], encoding="utf8")
        os.replace(part, program)

    def start(target=home):
        # Its successor starts as in real use. The guard of the tests, which comes through PYTHONPATH, forbids that.
        env = {name: value for name, value in os.environ.items() if name != "PYTHONPATH"}
        argv = [str(python), "-m", "dot_bridge.compute_maintenance", str(target)]
        with open(tmp_path / "first.txt", "w") as out:
            return subprocess.Popen(argv, stdout=out, stderr=out, env=env, cwd=tmp_path)

    this.build, this.start = build, start
    this.said = lambda: (tmp_path / "first.txt").read_text()[-1500:]
    this.log = lambda: (home / "log").read_text().splitlines() if (home / "log").exists() else []
    build("one")
    yield this
    end_timers(home, this.log())


def end_timers(home, lines):
    (home / "end").touch()
    for pid in {int(line.split()[1]) for line in lines}:
        try:
            import psutil

            process = psutil.Process(pid)
            if str(home) in process.cmdline():  # Only a timer of this test.
                process.kill()
        except psutil.Error:
            pass


def until(condition, seconds, what):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, what()
        time.sleep(0.1)


def test_a_new_build_takes_the_leases_within_seconds(installed):
    first = installed.start()
    until(lambda: len(installed.log()) > 3, 60, lambda: (first.poll(), installed.said()))
    note = json.loads((installed.home / f".dot_bridge/env/{WORKER}.work").read_text())
    assert note["pid"] == int(installed.log()[0].split()[1]) and note["build"] and note["timer"] is True
    installed.build("two")
    replaced = time.monotonic()
    until(lambda: installed.log()[-1].startswith("two"), 40, installed.log)
    assert time.monotonic() - replaced < 30
    lines = installed.log()
    (end,) = [line for line in lines if "ended between" in line]
    assert end.startswith("one") and not [
        line for line in lines[lines.index(end) :] if line.startswith("one ") and "works" in line
    ]
    assert first.wait(10) == 0
    # The new one goes on, and the lock names it as the program of the present installation.
    later = json.loads((installed.home / f".dot_bridge/env/{WORKER}.work").read_text())
    assert later["build"] != note["build"] and later["pid"] != note["pid"]


# The real choice of the leases and the real visit. Only what a visit asks the service is a stand-in.
VISITS = """

def _check(self, worker, row, **options):
    note(self, worker, last_tick=time.time(), visitor=os.getpid())


Environments._check_lease = _check
"""


def test_the_timer_of_another_installation_serves_the_machines_of_this_one(installed):
    """Two installations in one home. The timer of the other one runs, and this one starts a machine."""
    home, now = installed.home, time.time()
    member = {"schema": 2, "admission": "admitted", "admitted_at": now, "grant": now + 20_000, "ttl_seconds": 7200}
    row = {"mode": "draft", "state": "running", "created": now - 600, "create_at": now - 600, "compute": member}
    leases = home / ".dot_bridge/env/leases.json"
    leases.write_text(json.dumps({WORKER: row}))
    text = installed.program.read_text(encoding="utf8").split("\n\nBUILD = ")[0]
    tail = '\n\nif __name__ == "__main__":\n    from dot_bridge import compute_maintenance\n\n'
    installed.program.write_text(text + VISITS + tail + "    compute_maintenance.run(Path(sys.argv[1]))\n", "utf8")
    first = installed.start()
    try:
        stored = lambda: json.loads(leases.read_text())[WORKER]  # noqa: E731
        until(lambda: stored()["compute"].get("timer"), 60, lambda: (first.poll(), installed.said()))
        note = compute_record.holder(maintenance.timer_lock(home).lock_file)
        assert note["schema"] == 2 and note["pid"] == stored()["compute"]["timer"]["visitor"] != os.getpid()
        assert maintenance.alive(home) and maintenance.spawn(home) is None  # `compute up` starts no second one.
        assert admission.timer_check(stored()["compute"], stored())["ok"]
        assert maintenance.held(home, stored(), "box") is None and first.poll() is None
    finally:
        leases.write_text("{}")
    assert first.wait(40) == 0 and not compute_record.note_path(home / ".dot_bridge/env/compute-timer.lock").exists()


def test_without_a_new_timer_the_old_one_goes_on(installed):
    (installed.home / "broken").touch()
    installed.command.unlink(missing_ok=True)
    text = installed.program.read_text(encoding="utf8").replace("SUCCESSOR_S = 60", "SUCCESSOR_S = 2")
    installed.program.write_text(text, encoding="utf8")
    first = installed.start()
    until(lambda: len(installed.log()) > 3, 60, lambda: (first.poll(), installed.said()))
    installed.build("two")
    until(lambda: [line for line in installed.log() if "ended between" in line], 30, installed.log)
    seen = len(installed.log())
    until(lambda: len(installed.log()) > seen + 3, 30, installed.log)
    assert {line.split()[0] for line in installed.log()} == {"one"} and first.poll() is None


# --- the ways to update, with two real installations ---------------------------------------------------------------


@pytest.fixture
def pc(builds, tmp_path, monkeypatch):  # noqa: F811
    """A computer with the first build and its lease timer. Only the leases and the visits are stand-ins."""
    for version, source in builds.sources.items():
        program = source / "src/dot_bridge/compute_maintenance.py"
        text = program.read_text(encoding="utf8")
        if "Visits.leases, Visits.visit = _leases, _visit" not in text:
            stand_in = STAND_IN.replace("WORKER", repr(WORKER)).replace("STEPS", "10_000")
            at = text.index('if __name__ == "__main__":')
            text = text[:at] + stand_in.replace('"one"', f'"{version}"') + "\n\n" + text[at:]
            program.write_text(text, encoding="utf8")
    this = Installation(builds, tmp_path / "pc")
    write_auth_json(this.home, refresh_token="rt_0")
    (this.home / ".dot_bridge/env").mkdir()
    this.install("7.0.1")
    this.root, this.bins = this.folder / "tools/dot-bridge", this.folder / "bin"
    this.command = this.bins / ("dot_bridge.exe" if os.name == "nt" else "dot_bridge")
    for name in ("PYTHONPATH", "VIRTUAL_ENV", "PYTHONHOME"):  # So the timer starts its successor as in real use.
        monkeypatch.delenv(name, raising=False)
    if os.name == "posix" and "UV_CACHE_DIR" not in os.environ:
        monkeypatch.setenv("UV_CACHE_DIR", str(UV_CACHE))
    monkeypatch.setenv("UV_OFFLINE", "1")

    def start():
        argv = [str(updater.python_for(this.root)), "-m", "dot_bridge.compute_maintenance", str(this.home)]
        return subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=this.folder)

    this.start = start
    this.log = lambda: (this.home / "log").read_text().splitlines() if (this.home / "log").exists() else []
    yield this
    end_timers(this.home, this.log())


def handed_over(pc, first):
    """The new timer visits the lease, the old one is gone, and nobody missed a visit in between."""
    until(lambda: pc.log()[-1].startswith("7.0.2"), 90, lambda: pc.log()[-3:])
    until(lambda: len([line for line in pc.log() if line.startswith("7.0.2")]) > 3, 30, pc.log)
    assert first.wait(20) == 0
    visits = [line.split() for line in pc.log() if "works" in line]
    builds_ = [line[0] for line in visits]
    assert builds_ == sorted(builds_)  # Never both, and never back.
    times = [float(line[3]) for line in visits]
    longest = max(b - a for a, b in zip(times, times[1:], strict=False))
    assert longest < 30, longest  # The timer visits a lease every 30 s.


def test_dot_bridge_update_works_beside_the_timer_of_the_release_before(pc):
    first = pc.start()
    until(lambda: len(pc.log()) > 3, 90, lambda: (first.poll(), pc.log()))
    folder = pc.versions / "dot-bridge-v7.0.2"
    pc.versions.mkdir()
    updater.check_windows_locks(pc.root)  # Refuses while a program holds a file in a way that forbids a rename.
    source = str(pc.builds.sources["7.0.2"])
    updater.install_version(folder, [updater.find_uv() or "uv", "tool", "install", "--python", sys.executable, source])
    updater.verify(folder / "bin" / pc.command.name, folder.name)
    updater.point(pc.versions, folder.name)
    handed_over(pc, first)
    assert json.loads(pc.builds.run(str(pc.command), "version", "--json").out)["version"].startswith("7.0.2")


@pytest.mark.skipif(os.name == "nt", reason="Windows replaces no folder with a program that runs.")
def test_an_installation_in_place_works_beside_the_timer(pc):
    """install.sh does it like this."""
    first = pc.start()
    until(lambda: len(pc.log()) > 3, 90, lambda: (first.poll(), pc.log()))
    pc.install("7.0.2")
    handed_over(pc, first)


@pytest.mark.skipif(os.name != "nt", reason="install.ps1")
def test_the_windows_installer_works_beside_the_timer(pc, tmp_path, monkeypatch, windows_installer):
    user = tmp_path / "user"
    (user / "local").mkdir(parents=True)
    places = dict(USERPROFILE=user, HOME=user, LOCALAPPDATA=user / "local", APPDATA=user / "roaming")
    places.update(CODEX_HOME=pc.home, CLAUDE_CONFIG_DIR=user / "desktop", CG_PROFILES_CONFIG=user / "profiles.json")
    places.update(UV_TOOL_DIR=pc.folder / "tools", UV_TOOL_BIN_DIR=pc.bins)
    for name, word in (("UV_CACHE_DIR", "cache"), ("UV_PYTHON_INSTALL_DIR", "python")):
        places[name] = subprocess.run(["uv", word, "dir"], capture_output=True, text=True, check=True).stdout.strip()
    places["PATH"] = str(pc.bins) + os.pathsep + os.environ["PATH"]
    for name, value in places.items():
        monkeypatch.setenv(name, str(value))
    first = pc.start()
    until(lambda: len(pc.log()) > 3, 90, lambda: (first.poll(), pc.log()))
    installer, _ = windows_installer
    argv = ["pwsh.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(installer), "-Yes"]
    done = subprocess.run(
        [*argv, "-Source", str(pc.builds.sources["7.0.2"])], capture_output=True, text=True, timeout=300
    )
    assert done.returncode in (0, 10), (done.returncode, done.stdout[-1500:], done.stderr[-1500:])
    handed_over(pc, first)
    assert "Close and reopen" not in done.stdout  # It names no program that takes care of itself.


@pytest.mark.skipif(os.name != "nt", reason="Windows cannot replace files in use")
def test_a_direct_installation_on_windows_needs_the_timer_to_be_ended_first(pc):
    """What the guide says: end the timer, install, start it again."""
    first = pc.start()
    until(lambda: len(pc.log()) > 3, 90, lambda: (first.poll(), pc.log()))
    ended = pc.builds.run(str(pc.command), "--codex-home", str(pc.home), "compute", "autostart", "stop")
    until(lambda: first.poll() is not None, 20, lambda: (ended.out, ended.err, pc.log()[-5:]))
    pc.install("7.0.2")
    done = pc.builds.run(str(pc.command), "--codex-home", str(pc.home), "compute", "autostart", "check", "--json")
    assert json.loads(done.out)["timer"] == "started", (done.out, done.err)
    until(lambda: pc.log()[-1].startswith("7.0.2"), 60, lambda: pc.log()[-3:])


@pytest.mark.skipif(os.name != "nt", reason="Windows cannot replace files in use")
def test_an_installation_that_a_timer_broke_is_repaired_without_its_own_command(pc):
    """Somebody installed beside the timer. The program is damaged, so only PowerShell can end the timer."""
    first = pc.start()
    until(lambda: len(pc.log()) > 3, 90, lambda: (first.poll(), pc.log()))
    with pytest.raises(AssertionError):
        pc.install("7.0.2")
    # Identify this fixture's timer in the inventory, then preview stopping only its PID.
    pid = int(pc.log()[0].split()[1])
    shell = ["pwsh.exe", "-NoProfile", "-Command"]
    found = subprocess.run([*shell, docs.LIST_TIMERS], capture_output=True, text=True, check=True).stdout
    assert str(pid) in found
    preview = f"$timerProcessId = {pid}; {docs.END_TIMER} -WhatIf"
    found = subprocess.run([*shell, preview], capture_output=True, text=True, check=True).stdout
    assert f"({pid})" in found
    end_timers(pc.home, pc.log())
    first.wait(20)
    (pc.home / "end").unlink()
    pc.install("7.0.2")
    done = pc.builds.run(str(pc.command), "--codex-home", str(pc.home), "compute", "autostart", "check", "--json")
    assert json.loads(done.out)["timer"] == "started", (done.out, done.err)
    until(lambda: pc.log()[-1].startswith("7.0.2"), 60, lambda: pc.log()[-3:])


# --- the parts ----------------------------------------------------------------------------------------------------


@pytest.fixture
def layout(tmp_path, monkeypatch):
    """An installation as uv makes it: the public command is a copy (Windows) or a link of the private one."""
    root, scripts = tmp_path / "tools/dot-bridge", tmp_path / "tools/dot-bridge/bin"
    scripts.mkdir(parents=True)
    public = tmp_path / "public/dot_bridge.exe"
    public.parent.mkdir()
    for path in (public, scripts / public.name):
        path.write_bytes(b"first installation")
    monkeypatch.setattr(distribution, "installed_command", lambda: public)
    monkeypatch.setattr(distribution.sysconfig, "get_path", lambda name: str(scripts))
    monkeypatch.setattr(distribution.sys, "prefix", str(root))
    return SimpleNamespace(root=root, public=public)


def test_an_update_that_leaves_the_old_files_in_place_is_noticed(layout, monkeypatch):
    assert distribution.is_selected()
    before = distribution.program_files()
    layout.public.write_bytes(b"second installation, with another Python")
    assert not distribution.is_selected() and distribution.program_files() != before


def test_a_selected_release_replaces_the_first_installation_and_back(layout, monkeypatch):
    before = distribution.program_files()
    versions = layout.root / VERSIONS
    versions.mkdir()
    (versions / "current").write_text("dot-bridge-v0.2.1")
    assert not distribution.is_selected() and distribution.program_files() != before
    monkeypatch.setattr(distribution.sys, "prefix", str(versions / "dot-bridge-v0.2.1/tools/dot-bridge"))
    assert distribution.is_selected()
    (versions / "current").write_text("dot-bridge-v0.2.2")
    assert not distribution.is_selected()
    (versions / "current").unlink()
    assert not distribution.is_selected()


def test_files_that_still_change_are_no_new_program_yet(monkeypatch):
    looks = [["a"], ["a"], ["b"], ["c"], OSError(), ["c"], ["c"]]
    monkeypatch.setattr(distribution, "program_files", Mock(side_effect=looks))
    monkeypatch.setattr(distribution, "is_selected", lambda: True)
    distribution.running_build.cache_clear()
    monkeypatch.setattr(distribution, "running_build", lambda: "x")
    program = maintenance.Program()
    assert [program.replaced() for _ in range(6)] == [False, False, False, False, False, True]


OURS = {"mode": "draft", "state": "running", "compute": {"schema": 2, "admission": "admitted"}}
THEIRS = {**OURS, "compute": {"schema": 3, "admission": "admitted"}}


@pytest.fixture
def selected(tmp_path, monkeypatch):
    """This program is the one on the PATH. `ask` is what the timer of another program runs to hand over."""
    from dot_bridge import __main__ as entry
    from dot_bridge import release_layout

    started, leases = [], tmp_path / ".dot_bridge/env/leases.json"
    leases.parent.mkdir(parents=True)
    monkeypatch.setattr(release_layout, "forward", lambda name: None)
    monkeypatch.setattr(maintenance, "spawn", started.append)

    def ask(home=tmp_path):
        monkeypatch.setattr(sys, "argv", ["dot_bridge", "_lease-timer", str(home)])
        with pytest.raises(SystemExit) as end:
            entry.run()
        assert end.value.code == 0

    return SimpleNamespace(home=tmp_path, leases=leases, started=started, ask=ask)


@pytest.mark.parametrize(
    "stored, starts",
    [
        ({"a": OURS}, True),
        ({"a": OURS, "b": THEIRS}, True),
        ("no JSON", True),  # Nobody can tell, so it looks for itself.
        (None, True),  # The system refuses to open it.
        ({"a": THEIRS, "b": THEIRS}, False),
        ({}, False),
    ],
    ids=["ours", "both", "unreadable", "refused", "another format", "none"],
)
def test_the_entry_point_starts_a_timer_only_for_machines_that_it_can_read(selected, stored, starts):
    if isinstance(stored, dict):
        stored = json.dumps({"env-" + key * 32: row for key, row in stored.items()})
    selected.leases.write_text(stored) if stored else selected.leases.mkdir()
    selected.ask()
    assert selected.started == ([selected.home] if starts else [])


@pytest.mark.parametrize("known", [False, True])
def test_a_timer_keeps_the_machines_that_the_selected_program_cannot_read(selected, monkeypatch, known):
    """Two installations, and the older one is on the PATH. It would take the lock, find nothing to do and end."""
    selected.leases.write_text(json.dumps({WORKER: OURS if known else THEIRS}))
    monkeypatch.setattr(maintenance, "start_installed", selected.ask)
    monkeypatch.setattr(maintenance, "SUCCESSOR_S", 0.5)
    taken = FileLock(maintenance.timer_lock(selected.home).lock_file, timeout=0)
    monkeypatch.setattr(maintenance, "spawn", lambda home: taken.acquire())  # As a new timer does.
    lock = maintenance.timer_lock(selected.home)
    lock.acquire()
    try:
        assert maintenance.hand_over(selected.home, lock, maintenance.Visits(None)) is known
        assert lock.is_locked is not known and taken.is_locked is known and maintenance.alive(selected.home)
        assert not compute_record.leaving.is_set()  # So its visits go on.
    finally:
        lock.release()
        taken.release()


@pytest.mark.parametrize("timer", [True, False])
@pytest.mark.parametrize("other", ["another", "without a name", None])
def test_up_waits_a_bounded_time_for_the_timer_of_another_build(monkeypatch, tmp_path, other, timer):
    clock = [0.0]
    monkeypatch.setattr(admission.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(admission.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + 10))
    work = dict(action="lease check by the timer", pid=4120, since=1.0, repairing=True)
    if other != "without a name":  # A timer from before this rule writes none.
        work["build"] = "0" * 12 if other else distribution.running_build()
    if timer:
        work["timer"] = True
    row = {"state": "running", "compute": {"schema": "x", "admission": "allocating", "publication": {}}}
    manager = SimpleNamespace(home=tmp_path, record=lambda w: row, work_holder=lambda w: work)
    monkeypatch.setattr("dot_bridge.cloud_worker_env.compute_config_name", lambda name: True)
    monkeypatch.setattr("dot_bridge.compute_draft.other_build", lambda row: False)
    said = []
    with pytest.raises(BridgeError) as refused:
        admission.resume(manager, WORKER, SimpleNamespace(), None, said.append)
    assert refused.value.code == "lease_busy"
    if other:
        assert clock[0] <= admission.OTHER_BUILD_S + 20
        # A command in a terminal or an app is never named as a process to end.
        assert ("End process 4120" in str(refused.value)) is timer
        assert ("not the lease timer" in str(refused.value)) is not timer
        assert "process 4120, another build of dot_bridge" in said[0]
    else:
        assert clock[0] >= admission.JOIN_S and "another build" not in said[0]


def test_a_step_of_another_program_is_never_interrupted():
    assert not compute_record.leaving.is_set()
    compute_record.step("goes on")


def test_stop_timer_targets_one_home(installed):
    from dot_bridge import cli

    first = installed.start()
    until(lambda: len(installed.log()) > 1, 40, installed.said)
    other = installed.home.parent / "other"
    (other / ".dot_bridge/env").mkdir(parents=True)
    second = installed.start(other)
    try:
        until(lambda: (other / "log").exists(), 40, second.poll)
        stop = ["--codex-home", str(installed.home), "compute", "autostart", "stop"]
        assert cli.main([*stop, "--dry-run"]) == 0 and first.poll() is None
        assert cli.main(stop) == 0
        first.wait(10)
        assert second.poll() is None and maintenance.alive(other)
    finally:
        second.terminate()
        second.wait(10)


def test_repair_commands_list_timers_and_preview_only_the_selected_pid():
    # Supply process records on every platform. PowerShell performs the real filtering and stop preview.
    command = f"""
function Get-CimInstance($ClassName) {{
    [pscustomobject]@{{
        ProcessId=$PID; CommandLine='python -m dot_bridge.compute_maintenance home-one'
    }}
    [pscustomobject]@{{
        ProcessId=12; CommandLine='python -m dot_bridge.compute_maintenance home-two'
    }}
    [pscustomobject]@{{
        ProcessId=13; CommandLine='python unrelated-command'
    }}
}}
{docs.LIST_TIMERS}
$timerProcessId = $PID
{docs.END_TIMER} -WhatIf
Write-Output "selected=$PID"
"""
    output = subprocess.run(
        ["pwsh", "-NoProfile", "-Command", command], capture_output=True, text=True, check=True, timeout=30
    ).stdout
    pid = output.strip().split("selected=")[-1]
    assert "home-one" in output and "home-two" in output and "unrelated-command" not in output
    assert pid.isdecimal() and f"({pid})" in output and "(12)" not in output


def test_check_replaces_only_its_silent_timer(installed):
    """No work between ticks, so a stuck visit cannot cooperate with shutdown."""
    home = installed.home
    now = time.time()
    member = dict(schema=2, admission="admitted", alias="box", timer=dict(last_tick=now - 1500))
    row = dict(mode="draft", state="running", create_at=now - 3600, compute=member)
    (home / ".dot_bridge/env/leases.json").write_text(json.dumps({WORKER: row}))
    source = installed.program.read_text(encoding="utf8")
    source = source.replace("VISIT_BUDGET_S = 300", "VISIT_BUDGET_S = 0")
    source = source.replace("Visits.leases, Visits.visit = _leases, _visit", "Visits.visit = _visit")
    source = source.replace('step("a part of the work")', "time.sleep(60)")
    source = source.replace(
        "with operation(self.manager()",
        'log.write(f"{BUILD} {os.getpid()} stuck\\n")\n            log.flush()\n            with operation(self.manager()',
    )
    installed.program.write_text(source, encoding="utf8")
    first = installed.start()
    try:
        until(lambda: installed.log(), 30, installed.said)
        note = compute_record.note_path(maintenance.timer_lock(home).lock_file)
        owner = json.loads(note.read_bytes())
        note.write_text(json.dumps({**owner, "since": now - 3600}))
        assert maintenance.ensure(home) == "running"  # Another installation.
        command = [
            str(installed.python),
            "-I",
            "-c",
            "from pathlib import Path; from dot_bridge.compute_maintenance import ensure; import sys; print(ensure(Path(sys.argv[1])))",
            str(home),
        ]
        answer = subprocess.check_output(command, text=True, timeout=20)
        assert answer.strip() == "restart_requested"
        until(lambda: len(installed.log()) >= 2, 20, installed.said)
        assert first.wait(10) == 0
        successor = json.loads(note.read_bytes())
        assert successor["pid"] != first.pid
        note.write_text(json.dumps({**successor, "since": now - 3600}))
        assert subprocess.check_output(command, text=True, timeout=20).strip() == "running"
    finally:
        if first.poll() is None:
            first.terminate()
            first.wait(10)


@pytest.mark.parametrize("blocked", ["records", "assess"])
def test_check_ends_a_blocked_timer_loop(installed, blocked):
    from dot_bridge.diagnostic_state import log_path

    home = installed.home
    now = time.time()
    member = dict(schema=2, admission="admitted", alias="box", timer=dict(last_tick=now - 1500))
    row = dict(mode="draft", state="running", create_at=now - 3600, compute=member)
    (home / ".dot_bridge/env/leases.json").write_text(json.dumps({WORKER: row}))
    source = installed.program.read_text(encoding="utf8")
    target = "Environments.records" if blocked == "records" else "compute_fitness.assess"
    source = source.replace(
        "Visits.leases, Visits.visit = _leases, _visit",
        f"""
from . import compute_fitness
def block(*args, **kwargs):
    with open(Path(sys.argv[1]) / "log", "a") as log:
        log.write(f"blocked {{os.getpid()}} {blocked}\\n")
    threading.Event().wait()
if sys.argv[0] != "-c":
    {target} = block
""",
    )
    installed.program.write_text(source, encoding="utf8")
    first = installed.start()

    def check():
        script = """
import sys
from pathlib import Path
from dot_bridge.compute_autostart import Leases
print(Leases.check(Path(sys.argv[1]), None)["timer"])
"""
        return subprocess.check_output([installed.python, "-I", "-c", script, home], text=True, timeout=30).strip()

    try:
        until(lambda: installed.log(), 30, installed.said)
        note = compute_record.note_path(maintenance.timer_lock(home).lock_file)
        owner = json.loads(note.read_bytes())
        note.write_text(json.dumps({**owner, "since": now - 3600}))
        assert check() == check() == "restart_requested"
        path = maintenance.restart_path(home)
        os.utime(path, (now - 3600, now - 3600))
        assert check() == "restarted"
        first.wait(30)
        until(lambda: len(installed.log()) >= 2, 30, installed.said)
        successor = json.loads(note.read_bytes())
        assert successor["pid"] != owner["pid"]
        note.write_text(json.dumps({**successor, "since": now - 3600}))
        assert check() == "running"
        assert len(installed.log()) == 2
        assert log_path(home).read_text().count("unresponsive lease timer") == 1
    finally:
        if first.poll() is None:
            first.terminate()
            first.wait(30)


@pytest.mark.skipif(os.name != "posix", reason="POSIX first installation publication")
def test_purchase_sees_the_published_timer_from_the_forwarded_command(tmp_path, monkeypatch):
    from dot_bridge import __version__
    from dot_bridge.compute_draft import SCHEMA
    from dot_bridge.upstream import request_deadline

    anchor = tmp_path / "tools/dot-bridge"
    tag = f"dot-bridge-v{__version__}"
    forwarded = anchor / VERSIONS / tag / "tools/dot-bridge"
    forwarded.mkdir(parents=True)
    (anchor / VERSIONS / "current").write_text(tag)
    published = anchor / ".bridge-first/release-new/tools/dot-bridge"
    public = tmp_path / "bin/dot_bridge"
    public.parent.mkdir()
    for prefix in (anchor, published):
        (prefix / "bin").mkdir(parents=True)
        (prefix / "bin/dot_bridge").touch()
        (prefix / "pyvenv.cfg").touch()
        (prefix / "uv-receipt.toml").write_text(f"[[tool.entrypoints]]\ninstall-path = {json.dumps(str(public))}\n")
    # The command entered the selected release before the first installation was published.
    monkeypatch.setattr(sys, "prefix", str(forwarded))
    monkeypatch.setattr(distribution, "running_build", lambda: "forwarded")
    pivot = anchor / ".bridge-first/commands"
    pivot.symlink_to(published / "bin", target_is_directory=True)
    public.symlink_to(pivot / "dot_bridge")
    monkeypatch.setattr(maintenance, "timer_python", lambda owner, home: published / "bin/python")

    (tmp_path / ".dot_bridge/env").mkdir(parents=True)
    lock = maintenance.timer_lock(tmp_path)
    with (
        lock,
        compute_record.noted(lock.lock_file, "lease timer", schema=SCHEMA, version=__version__, build="published"),
    ):
        # The successor got the lock before the command next polled. That poll must authorize the purchase.
        with request_deadline(0):
            maintenance.before_purchase(tmp_path, pytest.fail)
        # If another pin supersedes that timer, the same version and schema no longer suffice.
        versions = published / VERSIONS
        versions.mkdir()
        (versions / "current").write_text(tag)
        with request_deadline(0), pytest.raises(BridgeError, match="has not handed"):
            maintenance.before_purchase(tmp_path, pytest.fail)
