"""The lease timer comes back after a sign-in and after a crash. No test here reaches the scheduler of this PC."""

import ast
import json
import os
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dot_bridge import autostart, cli, compute_autostart, compute_machine, compute_record, env_access, user_scheduler
from dot_bridge import compute_admission as admission
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_maintenance as maintenance

HANDLE = "env-" + "a" * 32
LEASE = {"mode": "draft", "state": "running", "compute": {"schema": 2, "admission": "admitted"}}


@pytest.fixture
def desk(tmp_path, monkeypatch):
    """A profile and a stand-in for the scheduler of the PC, as in test_h6_autostart."""
    home, launcher = tmp_path / "sandbox profile", tmp_path / "bin/dot_bridge.exe"
    home.mkdir()
    launcher.parent.mkdir()
    launcher.touch()
    entries, said = {}, []

    def remove(spec):
        entries.pop(spec["name"], None)
        root = user_scheduler.state_dir(spec["name"])
        for name in ("receipt.json", "check.py", "failures.json"):
            (root / name).unlink(missing_ok=True)
        if root.exists():
            root.rmdir()

    def refuse(argv, **options):
        if argv[:2] == ["systemctl", "--user"] and argv[2:] == ["show-environment"]:
            return SimpleNamespace(returncode=0)
        pytest.fail(f"reached the scheduler: {argv}")

    for module, name, value in (
        (user_scheduler, "state_dir", lambda name: tmp_path / "registration" / name),
        (user_scheduler, "run", refuse),
        (user_scheduler, "inspect", lambda spec: (spec["name"] in entries, False)),
        (user_scheduler, "enable", lambda spec, existing: entries.update({spec["name"]: spec})),
        (user_scheduler, "disable", remove),
        (autostart, "installed_command", lambda: launcher),
        (maintenance, "spawn", Mock(return_value=None)),
    ):
        monkeypatch.setattr(module, name, value)

    def store(rows):
        path = home / ".dot_bridge/env/leases.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rows))

    store({HANDLE: LEASE})
    return SimpleNamespace(
        home=home, launcher=launcher, entries=entries, said=said, say=said.append, store=store, main=run_cli(home)
    )


def run_cli(home):
    return lambda *argv: cli.main(["--codex-home", str(home), "compute", "autostart", *argv, "--json"])


def test_the_entry_is_shown_before_it_is_made_and_made_once(desk, monkeypatch):
    order = []
    enable = user_scheduler.enable
    monkeypatch.setattr(user_scheduler, "enable", lambda *a: order.append("made") or enable(*a))
    say = lambda text: order.append(text)  # noqa: E731
    assert compute_autostart.register(desk.home, say) == "registered"
    assert len(order) == 2 and order[1] == "made"
    (name,) = desk.entries
    for words in (name, "every 5 minutes", "no window", "no administrator", "last lease", "compute autostart disable"):
        assert words in order[0], order[0]
    assert compute_autostart.register(desk.home, say) == "registered" and len(order) == 2


@pytest.mark.parametrize("kind", ["leases", "gateway"])
def test_the_copied_check_runs_alone_as_the_scheduler_starts_it(tmp_path, kind):
    """After a restart of the PC only this copy brings the timer and the gateway back. It has no package around it."""
    home, launcher = tmp_path / "profile", tmp_path / ("dot_bridge.cmd" if os.name == "nt" else "dot_bridge")
    home.mkdir()
    launcher.write_text('@echo {"version": "1"}\n' if os.name == "nt" else '#!/bin/sh\necho \'{"version": "1"}\'\n')
    launcher.chmod(0o755)
    env = {**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    folder = tmp_path / ".local/state/dot_bridge/autostart" / user_scheduler.user_id(home, kind)
    folder.mkdir(parents=True)
    copy = tmp_path / "check.py"  # The guard of the tests refuses a command that names a lease entry.
    copy.write_bytes(Path(user_scheduler.__file__).read_bytes())
    receipt = {"kind": kind, "name": folder.name, "home": str(home), "launcher": str(launcher)}
    (folder / "receipt.json").write_text(json.dumps(receipt))
    done = subprocess.run(
        [sys.executable, "-IB", copy, home, launcher, kind], capture_output=True, text=True, env=env, timeout=60
    )
    assert done.returncode == 0 and '"version"' in done.stdout, done.stderr


def test_the_copied_check_loads_nothing_from_the_package():
    source = ast.parse(Path(user_scheduler.__file__).read_text(encoding="utf-8"))
    assert not [node.lineno for node in source.body if isinstance(node, ast.ImportFrom) and node.level]


def test_it_has_its_own_entry_beside_the_gateway(desk):
    gateway = user_scheduler.settings(desk.home, desk.launcher)
    leases = user_scheduler.settings(desk.home, desk.launcher, user_scheduler.LEASES)
    assert gateway["name"] != leases["name"] and gateway["helper"] != leases["helper"]
    assert "kind" not in gateway and user_scheduler.arguments(gateway)[-1] == str(desk.launcher)
    assert user_scheduler.arguments(leases)[-1] == "leases"


@pytest.mark.skipif(os.name != "nt", reason="Windows Task Scheduler")
def test_the_windows_task_opens_no_window_and_comes_back(desk, monkeypatch):
    monkeypatch.setattr(user_scheduler, "run", lambda *a, **k: SimpleNamespace(stdout='"pc\\user","S-1-5-21"\n'))
    spec = user_scheduler.settings(desk.home, desk.launcher, user_scheduler.LEASES)
    fields = user_scheduler.fields(ET.fromstring(user_scheduler.win_xml(spec)))
    assert fields[1].endswith("pythonw.exe") and Path(fields[1]).is_file() and fields[2].endswith(" leases")
    assert (fields[3], fields[4], fields[5]) == ("pc\\user", "PT5M", "LeastPrivilege")
    assert user_scheduler.QUIET == {"creationflags": subprocess.CREATE_NO_WINDOW}


def test_the_systemd_check_does_not_end_the_timer_that_it_started(desk, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    spec = user_scheduler.settings(desk.home, desk.launcher, user_scheduler.LEASES)
    service = next(data for path, data in user_scheduler.units(spec).items() if path.suffix == ".service")
    assert b"KillMode=process" in service and b"lease timer" in service


def test_no_autostart_holds_for_good(desk, capsys):
    compute_autostart.register(desk.home, desk.say)
    assert compute_autostart.register(desk.home, desk.say, off=True) == "off" and not desk.entries
    assert "whole profile" in desk.said[-1] and "its 1 machine until" in desk.said[-1]
    said = len(desk.said)
    for _ in range(2):
        assert compute_autostart.register(desk.home, desk.say) == "off"
    assert not desk.entries and len(desk.said) == said + 2
    assert all("autostart is off" in line and "compute autostart enable" in line for line in desk.said[-3:])
    desk.store({})
    compute_autostart.settle(desk.home)
    desk.store({HANDLE: LEASE})
    assert compute_autostart.register(desk.home, desk.say) == "off"  # also for the leases of tomorrow
    assert desk.main("enable") == 0 and desk.entries
    assert json.loads(capsys.readouterr().out)["autostart"] == "registered"


def test_one_command_removes_it_and_one_shows_it(desk, capsys):
    def report(*argv):
        assert desk.main(*argv) == 0
        return json.loads(capsys.readouterr().out)

    compute_autostart.register(desk.home, desk.say)
    out = report("status")
    assert out["registered"] and out["autostart"] == "registered" and out["leases"] == 1 and "disable" in out["next"]
    assert report("disable", "--dry-run")["registered"] and desk.entries
    out = report("disable")
    assert not out["registered"] and out["autostart"] == "off" and not desk.entries and "enable" in out["next"]
    out = report("enable", "--dry-run")
    assert "every 5 minutes" in out["detail"] and out["autostart"] == "off" and not desk.entries
    desk.store({})
    out = report("enable")
    assert out["autostart"] == "not_registered" and "next compute up" in out["detail"] and not desk.entries


def test_a_moved_installation_is_told_and_repaired(desk, monkeypatch, capsys):
    compute_autostart.register(desk.home, desk.say)
    moved = desk.launcher.with_name("moved.exe")
    moved.touch()
    monkeypatch.setattr(autostart, "installed_command", lambda: moved)
    assert compute_autostart.state(desk.home) == "outdated"
    assert desk.main("status") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["autostart"] == "outdated" and "compute up repairs it" in out["detail"] and out["next"]
    assert compute_autostart.register(desk.home, desk.say) == "registered" == compute_autostart.state(desk.home)


def test_the_check_of_the_scheduler_starts_a_missing_timer(desk, monkeypatch, capsys):
    compute_autostart.register(desk.home, desk.say)
    monkeypatch.setattr(maintenance, "spawn", Mock(return_value=object()))
    assert desk.main("check") == 0
    assert json.loads(capsys.readouterr().out) == {"leases": 1, "timer": "started", "autostart": "registered"}
    maintenance.spawn.assert_called_once_with(desk.home)


def test_the_check_removes_the_entry_when_no_lease_is_left(desk, capsys):
    compute_autostart.register(desk.home, desk.say)
    desk.store({HANDLE: {**LEASE, "compute": {"schema": 1, "admission": "admitted"}}})  # of another build
    assert desk.main("check") == 0 and not desk.entries and not maintenance.spawn.called
    assert json.loads(capsys.readouterr().out)["autostart"] == "not_registered"


def test_an_unreadable_lease_map_removes_nothing(desk, monkeypatch):
    compute_autostart.register(desk.home, desk.say)
    (desk.home / ".dot_bridge/env/leases.json").write_text("{")
    monkeypatch.setattr(env_access, "REGISTRY_READ_WAIT_S", 0)
    assert desk.main("check") != 0 and desk.entries


def test_a_check_after_an_update_of_python_still_serves_the_leases(desk, monkeypatch, capsys):
    compute_autostart.register(desk.home, desk.say)
    monkeypatch.setattr(sys, "base_prefix", str(desk.home / "newer python"))
    assert desk.main("check") == 0 and json.loads(capsys.readouterr().out)["leases"] == 1


@pytest.mark.parametrize("why", ["no receipt", "another installation"])
def test_a_check_without_its_registration_still_looks_after_the_leases(desk, monkeypatch, capsys, why):
    """Seen live: the check found no receipt, ended with 0 and no word, and no timer ran."""
    log = desk.home / ".dot_bridge/logs/bridge.log"
    if why == "another installation":
        compute_autostart.register(desk.home, desk.say)
        monkeypatch.setattr(autostart, "installed_command", lambda: desk.home / "another/dot_bridge")
    monkeypatch.setattr(maintenance, "spawn", Mock(return_value=object()))
    assert desk.main("check") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["leases"] == 1 and out["timer"] == "started" and "compute autostart enable" in out["detail"]
    said = log.read_text(encoding="utf8")
    assert "started the lease timer all the same" in said
    monkeypatch.setattr(maintenance, "spawn", Mock(return_value=None))  # It runs, so there is nothing to say.
    assert desk.main("check") == 0 and json.loads(capsys.readouterr().out)["timer"] == "running"
    assert log.read_text(encoding="utf8") == said
    monkeypatch.setattr(maintenance, "spawn", Mock(side_effect=OSError("no more processes")))
    assert desk.main("check") != 0 and "no more processes" in log.read_text(encoding="utf8")
    desk.store({})
    capsys.readouterr()
    assert desk.main("check") == 0 and json.loads(capsys.readouterr().out)["timer"] == "not_needed"


@pytest.mark.parametrize("runs", [True, False])
def test_doctor_names_a_missing_timer_only_if_a_lease_needs_one(desk, monkeypatch, capsys, runs):
    monkeypatch.setattr(maintenance, "alive", lambda home: runs)

    def report():
        cli.main(["--codex-home", str(desk.home), "doctor", "--local-only", "--json"])
        out = json.loads(capsys.readouterr().out)
        return out["lease_timer"], [issue for issue in out["issues"] if "lease timer" in issue]

    timer, named = report()
    assert timer == {"leases": 1, "running": runs, "autostart": "not_registered"}
    assert bool(named) is not runs and (runs or "compute autostart check" in named[0])
    desk.store({})
    assert not report()[1]


@pytest.fixture
def timer(desk):
    """Somebody else holds the lock of the lease timer, with this note or without one."""
    stop, threads = threading.Event(), []

    def hold(**facts):
        ready = threading.Event()

        def run():
            lock = maintenance.timer_lock(desk.home)
            with lock, compute_record.noted(lock.lock_file, "lease timer", **facts) if facts else nullcontext():
                ready.set()
                stop.wait(30)

        threads.append(threading.Thread(target=run))
        threads[0].start()
        assert ready.wait(10)

    yield hold
    stop.set()
    for thread in threads:
        thread.join(10)


def unvisited(**changes):
    member = {**LEASE["compute"], "alias": "box", **changes}
    return {**LEASE, "create_at": time.time() - 600, "compute": member}


@pytest.mark.parametrize("facts", [{}, {"schema": 3}], ids=["test build", "newer format"])
def test_a_timer_that_does_not_know_the_machine_is_named(desk, timer, capsys, facts):
    timer(**facts)
    text = maintenance.held(desk.home, unvisited(), "box")
    assert text.startswith(maintenance.HELD) and text.endswith("then run dot_bridge compute up --resume box.")
    assert (f"It is process {os.getpid()}, since 20" in text) is bool(facts)
    assert ("process number is unknown" in text and "dot_bridge" in text.split("shows it: ")[1]) is not facts or facts
    desk.store({HANDLE: unvisited()})
    cli.main(["--codex-home", str(desk.home), "doctor", "--local-only", "--json"])
    assert text in json.loads(capsys.readouterr().out)["issues"]
    lease = lifecycle.projection(desk.home, HANDLE, unvisited(timer={"last_tick": time.time() - 5000}))
    listed = compute_machine.table({"resources": [{"kind": "lease", "name": HANDLE, "compute": lease}], "errors": {}})
    assert maintenance.HELD in listed and "starts the timer" not in listed  # No command can, while it is held.


@pytest.mark.parametrize(
    "facts, changes",
    [
        ({"schema": 2}, lambda now: {}),  # Our own, for example in a long repair or right after the sleep of the PC.
        ({}, lambda now: {"timer": {"last_tick": now}}),
        ({}, lambda now: {"timer": {"last_tick": 1.0, "noted_at": now}}),
        ({}, lambda now: {"checks_completed_at": now}),
        (None, lambda now: {}),
    ],
    ids=["ours", "visited", "it said why", "just checked", "none runs"],
)
def test_nobody_is_told_to_end_a_timer_that_does_its_work(desk, timer, facts, changes):
    if facts is not None:
        timer(**facts)
    assert maintenance.held(desk.home, unvisited(**changes(time.time())), "box") is None


def test_a_note_of_the_next_timer_stays_when_the_last_one_ends(tmp_path):
    path = tmp_path / "compute-timer.lock"
    note = compute_record.note_path(path)
    with compute_record.noted(path, "lease timer", schema=2):
        assert json.loads(note.read_text())["schema"] == 2
        note.write_text(json.dumps({"pid": os.getpid() + 1}))
    assert note.exists()


def test_the_timer_removes_the_entry_as_it_ends_with_the_last_lease(desk, monkeypatch):
    compute_autostart.register(desk.home, desk.say)
    for name in ("backend.DotsBackendClient", "asb.AsbClient"):
        monkeypatch.setattr("dot_bridge." + name, lambda auth: nullcontext())
    monkeypatch.setattr(maintenance, "AuthManager", lambda home: None)
    monkeypatch.setattr(maintenance, "PASS_S", 0.05)
    monkeypatch.setattr(env_access.Environments, "_check_lease", lambda *a, **k: False)
    monkeypatch.setattr(lifecycle, "renew", lambda *a: False)
    timer = threading.Thread(target=maintenance.run, args=(desk.home,), daemon=True)
    timer.start()
    time.sleep(0.5)
    assert timer.is_alive() and desk.entries
    desk.store({})
    timer.join(20)
    assert not timer.is_alive() and not desk.entries


@pytest.mark.parametrize("comes", [True, False])
def test_a_lease_that_is_stored_while_the_last_timer_ends_gets_a_new_one(desk, monkeypatch, comes):
    """The start found the lock of the old timer taken, so it started none itself."""
    for name in ("AsbClient", "DotsBackendClient"):
        module = {"AsbClient": "dot_bridge.asb", "DotsBackendClient": "dot_bridge.backend"}[name]
        monkeypatch.setattr(f"{module}.{name}", lambda auth: nullcontext())
    monkeypatch.setattr(maintenance, "AuthManager", lambda home: None)
    monkeypatch.setattr(maintenance, "PASS_S", 0.05)
    free = []
    monkeypatch.setattr(maintenance, "spawn", lambda home: free.append(not maintenance.alive(home)))

    def last(home):
        if comes:
            desk.store({HANDLE: LEASE})

    monkeypatch.setattr(compute_autostart, "settle_quietly", last)
    desk.store({})
    maintenance.run(desk.home)
    assert free == ([True] if comes else [])  # After the lock is free, and only if somebody came.


def test_a_lease_that_comes_as_the_last_one_ends_keeps_the_entry(desk, monkeypatch):
    """The end of the last lease and a new start cross: the map is read under the lock."""
    compute_autostart.register(desk.home, desk.say)
    real = compute_autostart.lock

    def late(home):
        desk.store({"env-" + "b" * 32: LEASE})  # stored after the timer saw none, before it got the lock
        return real(home)

    desk.store({})
    monkeypatch.setattr(compute_autostart, "lock", late)
    compute_autostart.settle(desk.home)
    assert desk.entries


@pytest.mark.parametrize("problem", ["no systemd", "no launcher", "scheduler"])
def test_a_pc_that_cannot_do_it_still_gets_its_lease(desk, monkeypatch, problem):
    if problem == "no systemd":
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(user_scheduler, "run", Mock(side_effect=FileNotFoundError("systemctl")))
    elif problem == "no launcher":
        desk.launcher.unlink()
    else:
        monkeypatch.setattr(user_scheduler, "enable", Mock(side_effect=OSError("Access is denied.")))
    assert compute_autostart.register(desk.home, desk.say) == "not_registered" and not desk.entries
    assert "does not come back by itself" in desk.said[-1] and "starts it again" in desk.said[-1]


def test_compute_up_registers_once_the_lease_exists(desk, monkeypatch, capsys):
    from conftest import write_auth_json

    write_auth_json(desk.home)
    seen = []

    def launch(manager, args):
        assert seen or not desk.entries
        args.on_lease()
        seen.append((list(desk.entries), args.no_autostart))
        return {**lifecycle.result(manager.home, HANDLE, state="degraded"), "handle": HANDLE}, 1

    monkeypatch.setattr(admission, "launch", launch)
    up = ["--codex-home", str(desk.home), "compute", "up", "dev", "--plain"]
    cli.main(up)
    err = capsys.readouterr().err
    assert len(seen[0][0]) == 1 and "dot_bridge compute up: The lease timer renews your leases" in err
    cli.main([*up, "--no-autostart"])
    cli.main(up)
    assert seen[1:] == [([], True), ([], False)] and "scheduled" not in capsys.readouterr().err


def test_launch_calls_the_hook_only_for_a_stored_lease(tmp_path, monkeypatch):
    calls = []
    failing = SimpleNamespace(home=tmp_path, start=Mock(side_effect=RuntimeError("no machine")), records=dict)
    monkeypatch.setattr(admission, "allocation_recovery", lambda *a: ["x"])
    args = cli._build_parser().parse_args(["compute", "up", "--plain", "--compute-configuration", "dot-bridge compute"])
    args.on_lease = lambda: calls.append("lease")
    assert admission.launch(failing, args)[1] == 1 and not calls
    stored = SimpleNamespace(home=tmp_path, start=lambda **k: {"worker": HANDLE}, record=lambda worker: {"compute": {}})
    monkeypatch.setattr(maintenance, "spawn", Mock(side_effect=RuntimeError("stop here")))
    admission.launch(stored, args)
    assert calls == ["lease"]


def test_reports_say_whether_the_timer_comes_back(desk):
    row = {**LEASE, "create_at": time.time()}
    assert lifecycle.projection(desk.home, HANDLE, row)["autostart"] == "not_registered"
    compute_autostart.register(desk.home, desk.say)
    assert lifecycle.projection(desk.home, HANDLE, row)["autostart"] == "registered"
    compute_autostart.disable(desk.home)
    assert lifecycle.projection(desk.home, HANDLE, row)["autostart"] == "off"


# --- the check that the scheduler runs ----------------------------------------------------------------------


def test_the_installed_check_asks_for_the_leases_and_works_without_output_streams(desk, monkeypatch):
    compute_autostart.register(desk.home, desk.say)
    calls = []

    def run(argv, **options):
        calls.append([str(word) for word in argv])
        return subprocess.CompletedProcess(argv, 0, '{"version": "1"}', "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    assert user_scheduler.check(desk.home, desk.launcher, Path("leases")) == 0
    assert calls[-1][1:] == ["--codex-home", str(desk.home), "compute", "autostart", "check", "--json"]


def test_the_installed_check_goes_on_without_its_receipt(desk, monkeypatch):
    calls = []

    def run(argv, **options):
        calls.append([str(word) for word in argv])
        return subprocess.CompletedProcess(argv, 0, '{"version": "1"}', "")

    monkeypatch.setattr(subprocess, "run", run)
    assert user_scheduler.check(desk.home, desk.launcher) == 0 and not calls  # The gateway has nothing to look after.
    assert user_scheduler.check(desk.home, desk.launcher, Path("leases")) == 0
    assert calls[-1][1:] == ["--codex-home", str(desk.home), "compute", "autostart", "check", "--json"]


@pytest.mark.parametrize("registered", [True, False])
def test_an_installed_check_without_its_program_says_so_in_the_log(desk, monkeypatch, registered):
    if registered:
        compute_autostart.register(desk.home, desk.say)
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=FileNotFoundError("no dot_bridge.exe")))
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    assert user_scheduler.check(desk.home, desk.launcher, Path("leases")) == 1
    (line,) = (desk.home / ".dot_bridge/logs/bridge.log").read_text(encoding="utf8").splitlines()
    assert line.split(maxsplit=3)[2] == "ERROR" and "Lease timer version probe failed: no dot_bridge.exe" in line


def test_the_entry_of_a_deleted_profile_removes_itself(desk, monkeypatch):
    compute_autostart.register(desk.home, desk.say)
    answer = subprocess.CompletedProcess([], 0, '{"version": "1"}', "")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: answer)
    desk.home.rename(desk.home.with_name("away"))
    clock = [time.time()]
    monkeypatch.setattr(user_scheduler.time, "time", lambda: clock[0])
    for _ in range(3):
        assert desk.entries and user_scheduler.check(desk.home, desk.launcher, Path("leases")) == 1
        clock[0] += 1000
    assert not desk.entries


def test_no_test_can_register_the_timer_of_this_pc():
    with pytest.raises(RuntimeError, match="register no lease timer"):
        subprocess.run(["schtasks.exe", "/Create", "/TN", user_scheduler.user_id("x", user_scheduler.LEASES)])


def test_disable_before_registration_takes_the_lock(desk, monkeypatch):
    lock = compute_autostart.lock

    def disable_first(home):
        monkeypatch.setattr(compute_autostart, "lock", lock)
        compute_autostart.disable(home)
        return lock(home)

    monkeypatch.setattr(compute_autostart, "lock", disable_first)
    assert compute_autostart.register(desk.home, desk.say) == compute_autostart.OFF
    assert not desk.entries


def test_doctor_reports_last_task_result(desk, monkeypatch, capsys):
    desk.main("enable")
    capsys.readouterr()
    monkeypatch.setattr(user_scheduler, "last_task_result", lambda name: 17, raising=False)
    cli.main(["--codex-home", str(desk.home), "doctor", "--local-only", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert report["lease_timer"]["last_task_result"] == 17
    assert any("17" in note and "autostart check" in note for note in report["advisories"])


def test_login_timer_state_needs_no_gateway_management(tmp_path):
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from pathlib import Path
from dot_bridge import compute_autostart
assert compute_autostart.state(Path(sys.argv[1])) == compute_autostart.NONE
assert 'dot_bridge.updater' not in sys.modules
assert 'xml.sax.saxutils' not in sys.modules
""",
            str(tmp_path),
        ],
        check=True,
    )


def test_reading_timer_state_loads_no_platform_registration_formats(tmp_path):
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from pathlib import Path
from dot_bridge import compute_autostart
assert compute_autostart.state(Path(sys.argv[1])) == compute_autostart.NONE
assert "plistlib" not in sys.modules
assert "xml.etree.ElementTree" not in sys.modules
""",
            str(tmp_path),
        ],
        check=True,
    )


def test_doctor_one_tls_advisory_for_two_readable_leases(desk, capsys):
    row = {**LEASE, "compute": {**LEASE["compute"], "tls": {"state": "readable", "at": 1}}}
    desk.store({HANDLE: row, "env-" + "b" * 32: row})
    cli.main(["--codex-home", str(desk.home), "doctor", "--local-only", "--json"])
    notes = json.loads(capsys.readouterr().out)["advisories"]
    assert len([line for line in notes if "2 leased" in line and "--via warp" in line]) == 1


def test_unreadable_ended_directory_keeps_the_last_registration(desk, monkeypatch):
    import errno
    from dot_bridge import compute_revive
    from dot_bridge.errors import BridgeError

    assert compute_autostart.register(desk.home, desk.say) == compute_autostart.ON
    desk.store({})
    pending = compute_revive.folder(desk.home)
    pending.mkdir()
    (pending / HANDLE).write_text("{}")
    scan = Path.iterdir

    def unreadable(path):
        if path == pending:
            raise OSError(errno.EIO, "unreadable directory")
        return scan(path)

    monkeypatch.setattr(Path, "iterdir", unreadable)
    with pytest.raises(BridgeError):
        compute_autostart.settle(desk.home)
    assert desk.entries
