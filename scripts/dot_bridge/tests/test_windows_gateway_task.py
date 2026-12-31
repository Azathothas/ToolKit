# SPDX-License-Identifier: 0BSD
import json
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

import pytest

from dot_bridge import user_scheduler as scheduler


@pytest.fixture
def windows(tmp_path, monkeypatch):
    monkeypatch.setattr(
        scheduler, "os", SimpleNamespace(name="nt", path=scheduler.os.path, fsencode=scheduler.os.fsencode)
    )
    monkeypatch.setattr(scheduler, "sys", SimpleNamespace(platform="win32", base_prefix=str(tmp_path)))
    monkeypatch.setattr(scheduler, "state_dir", lambda name: tmp_path / "tasks" / name)
    return tmp_path, tmp_path / "dot_bridge.exe"


@pytest.mark.parametrize("kind", [scheduler.GATEWAY, scheduler.LEASES])
def test_windowless_interpreter(windows, kind):
    assert Path(scheduler.settings(*windows, kind)["python"]).name == "pythonw.exe"


@pytest.fixture
def task(windows, monkeypatch):
    home, launcher = windows
    launcher = home / "bin" / launcher.name
    spec = scheduler.settings(home, launcher)
    old = dict(spec, python=str(Path(spec["python"]).with_name("python.exe")))
    helper = Path(spec["helper"])
    helper.parent.mkdir(parents=True)
    helper.write_bytes(b"# local check\n")
    receipt = helper.with_name("receipt.json")
    receipt.write_text(json.dumps(old))
    state = {"enabled": True, "xml": None, "calls": []}

    def run(argv, **kwargs):
        if argv[0] == "whoami":
            return SimpleNamespace(stdout='"user","SID"')
        assert argv[:5] == ["schtasks.exe", "/Create", "/TN", spec["name"], "/XML"] and argv[-1] == "/F"
        state["calls"].append(argv)
        state["xml"] = ET.fromstring(Path(argv[5]).read_text(encoding="utf-16"))

    monkeypatch.setattr(scheduler, "run", run)
    monkeypatch.setattr(
        scheduler, "read_task", lambda _: (state["xml"], state["enabled"]) if state["xml"] is not None else None
    )
    state["xml"] = ET.fromstring(scheduler.win_xml(old))
    return (home, launcher), spec, old, helper, receipt, state


@pytest.mark.parametrize("task_new,receipt_new", [(False, False), (True, False), (False, True), (True, True)])
def test_update_repairs_only_the_owned_scheduled_action(task, task_new, receipt_new):
    args, spec, old, helper, receipt, state = task
    if task_new:
        state["xml"] = ET.fromstring(scheduler.win_xml(spec))
    if receipt_new:
        receipt.write_text(json.dumps(spec))
    before = receipt.read_bytes()
    needed = not (task_new and receipt_new)
    assert scheduler.upgrade_gateway_task(*args, preview=True) == needed
    assert not state["calls"] and receipt.read_bytes() == before
    assert scheduler.upgrade_gateway_task(*args) == needed
    assert len(state["calls"]) == int(not task_new)
    assert scheduler.inspect(spec) == (True, False)
    assert json.loads(receipt.read_bytes()) == spec
    assert helper.read_bytes() == b"# local check\n"
    assert not scheduler.upgrade_gateway_task(*args)


def test_migration_preserves_a_command_longer_than_the_tr_limit(task, monkeypatch):
    (home, _), _, _, _, receipt, state = task
    # Only the scheduler sees these two paths. The helper and receipt use the short temporary directory.
    prefix = Path(home.anchor).joinpath(*(["scheduled programs"] * 6))
    monkeypatch.setattr(scheduler.sys, "base_prefix", str(prefix))
    launcher = prefix / "bin" / "dot_bridge.exe"
    spec = scheduler.settings(home, launcher)
    old = dict(spec, python=str(prefix / "python.exe"))
    receipt.write_text(json.dumps(old))
    state["xml"] = ET.fromstring(scheduler.win_xml(old))
    argv = scheduler.arguments(spec)
    assert all(len(arg) < 260 for arg in argv)
    assert len(scheduler.subprocess.list2cmdline(argv)) > 261
    assert scheduler.upgrade_gateway_task(home, launcher)
    assert len(state["calls"]) == 1
    assert scheduler.fields(state["xml"])[1:3] == [argv[0], scheduler.subprocess.list2cmdline(argv[1:])]


@pytest.mark.parametrize("case", ["disabled", "removed", "edited", "foreign", "extra", "wrong receipt"])
def test_update_leaves_task_alone(task, case):
    args, spec, old, helper, receipt, state = task
    ns = {"": scheduler.TASK_NS}
    if case == "disabled":
        state["enabled"] = False
    elif case == "removed":
        state["xml"] = None
    elif case == "edited":
        state["xml"].find("Settings/StartWhenAvailable", ns).text = "false"
    elif case == "foreign":
        state["xml"].find("Actions/Exec/Command", ns).text = "different.exe"
    elif case == "extra":
        ET.SubElement(
            state["xml"].find("Actions/Exec", ns), "{%s}WorkingDirectory" % scheduler.TASK_NS
        ).text = "elsewhere"
    else:
        receipt.write_text(json.dumps(dict(old, launcher="different.exe")))
    before = receipt.read_bytes()
    assert not scheduler.upgrade_gateway_task(*args)
    assert not state["calls"] and receipt.read_bytes() == before


def test_update_refreshes_the_shipped_check(task):
    import subprocess

    args, spec, old, helper, receipt, state = task
    previous = subprocess.check_output(["git", "show", "3dd89c019:scripts/dot_bridge/src/dot_bridge/user_scheduler.py"])
    helper.write_bytes(previous.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    assert scheduler.upgrade_gateway_task(*args)
    assert helper.read_bytes() == Path(scheduler.__file__).read_bytes()


def test_bootstrap_reports_task_failure_and_retries(task, monkeypatch):
    from dot_bridge import install_mcp

    (home, launcher), spec, _, _, receipt, state = task
    monkeypatch.setattr(install_mcp, "sys", SimpleNamespace(platform="win32"))

    def update(**options):
        return install_mcp.update_codex_config(
            home, command=str(launcher), preserve_settings=True, bootstrap=True, **options
        )

    before = receipt.read_bytes()
    assert "would" in update(dry_run=True)["gateway_task"].lower()
    assert not state["calls"] and before == receipt.read_bytes()
    run = scheduler.run

    def fail(argv, **kw):
        if "/Create" in argv:
            raise OSError("private diagnostic")
        return run(argv, **kw)

    monkeypatch.setattr(scheduler, "run", fail)
    result = update()
    note = result["gateway_task"]
    assert "retry" in note.lower() and "private" not in note
    log = home / ".dot_bridge/logs/bridge.log"
    assert note in log.read_text() and len(log.read_text().splitlines()) == 1
    assert before == receipt.read_bytes() and not state["calls"]
    monkeypatch.setattr(scheduler, "run", run)
    assert "updated" in update()["gateway_task"].lower()
    assert json.loads(receipt.read_bytes()) == spec
    assert "gateway_task" not in install_mcp.update_codex_config(home / "unused", bootstrap=True, uninstall=True)


@pytest.mark.parametrize("kind,logger", [("gateway", "gateway"), ("leases", "compute")])
def test_failed_checks_log_once_per_streak_and_hour(windows, monkeypatch, kind, logger):
    home, launcher = windows
    spec = scheduler.settings(home, launcher, kind)
    scheduler.atomic(Path(spec["helper"]).with_name("receipt.json"), json.dumps(spec).encode())
    clock = [10000]
    monkeypatch.setattr(scheduler.time, "time", lambda: clock[0])
    outcome = [17, "first failure"]

    def run(argv, **kw):
        if "version" in argv:
            return SimpleNamespace(returncode=0, stdout='{"version":"1"}')
        return SimpleNamespace(
            returncode=outcome[0],
            stdout=json.dumps({"error": outcome[1], "password": "must-stay-private"}),
            stderr="Authorization: must-stay-private",
        )

    monkeypatch.setattr(scheduler.subprocess, "run", run)
    monkeypatch.setattr(scheduler.sys, "stderr", None, raising=False)
    monkeypatch.setattr(scheduler.sys, "stdout", None, raising=False)
    for delta, code, reason in [
        (0, 17, "first failure"),
        (3599, 17, "first failure"),
        (1, 17, "first failure"),
        (0, 7, "second failure"),
        (0, 0, ""),
        (0, 7, "second failure"),
    ]:
        clock[0] += delta
        outcome[:] = [code, reason]
        assert scheduler.check(home, launcher, kind) == code
    lines = (home / ".dot_bridge/logs/bridge.log").read_text().splitlines()
    assert len(lines) == 4
    assert all(f"ERROR dot_bridge.{logger} " in line and "must-stay-private" not in line for line in lines)
    assert ["first failure" in line for line in lines] == [True, True, False, False]


@pytest.mark.parametrize("action", ["status", "enable", "disable", "uninstall"])
@pytest.mark.parametrize("task_new,receipt_new", [(False, True), (True, False), (False, False), (True, True)])
def test_gateway_operations_recognize_both_forms(task, monkeypatch, action, task_new, receipt_new):
    from dot_bridge import autostart, upgrade_install

    (home, launcher), spec, old, helper, receipt, state = task
    launcher.parent.mkdir(parents=True)
    launcher.touch()
    monkeypatch.setattr(autostart, "installed_command", lambda: launcher)
    monkeypatch.setattr(autostart.Gateway, "require_ready", lambda *_: None)
    helper.write_bytes(Path(scheduler.__file__).read_bytes())
    if receipt_new:
        receipt.write_text(json.dumps(spec))
    if task_new:
        state["xml"] = ET.fromstring(scheduler.win_xml(spec))
    run = scheduler.run

    def delete(argv, **kw):
        if "/Delete" in argv:
            state["xml"] = None
            return
        return run(argv, **kw)

    monkeypatch.setattr(scheduler, "run", delete)
    if action == "uninstall":
        upgrade_install.uninstall_schedules(launcher, preview=False)
    else:
        result = autostart.registration(home, action)
        if action == "status":
            assert not result["drift"]
            assert ("update" in result.get("detail", "").lower()) == (not task_new)
            assert receipt.exists() and not state["calls"]
            return
        if action == "enable":
            assert json.loads(receipt.read_bytes()) == spec
            assert scheduler.fields(state["xml"])[1] == spec["python"]
            return
    assert state["xml"] is None and not receipt.exists()


@pytest.mark.skipif(scheduler.os.name != "nt", reason="requires Windows Task Scheduler")
@pytest.mark.parametrize("exit_code", [0, 29])
def test_real_task_upgrade_run_result_and_cleanup(tmp_path, monkeypatch, exit_code):
    import time
    import uuid

    home = tmp_path / uuid.uuid4().hex
    home.mkdir()
    launcher = home / "dot_bridge.exe"
    monkeypatch.setattr(scheduler, "state_dir", lambda name: tmp_path / "tasks" / name)
    spec = scheduler.settings(home, launcher)
    name = spec["name"]
    assert scheduler.read_task(name) is None
    old = dict(spec, python=str(Path(spec["python"]).with_name("python.exe")))
    helper = Path(spec["helper"])
    marker = home / "ran"
    scheduler.atomic(
        helper,
        (
            "from pathlib import Path\nimport sys\n"
            "assert sys.stdout is None and sys.stderr is None\n"
            "Path(sys.argv[1], 'ran').write_text(Path(sys.executable).name)\n"
            f"raise SystemExit({exit_code})\n"
        ).encode(),
    )
    scheduler.atomic(helper.with_name("receipt.json"), json.dumps(old).encode())
    try:
        scheduler.enable(old, False)
        assert scheduler.upgrade_gateway_task(home, launcher)
        scheduler.run(["schtasks.exe", "/Run", "/TN", name])
        query = (
            f"$t = Get-ScheduledTask -TaskPath '\\' -TaskName '{name}' -ErrorAction Stop; "
            "if ($t.State -eq 'Ready') { ($t | Get-ScheduledTaskInfo).LastTaskResult }"
        )
        end = time.monotonic() + 60
        while time.monotonic() < end:
            if marker.is_file() and scheduler.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", query]
            ).stdout.strip() == str(exit_code):
                break
            time.sleep(0.25)
        else:
            pytest.fail(f"The scheduled check did not finish with {exit_code} within 60 seconds")
        assert marker.read_text().lower() == "pythonw.exe"
    finally:
        scheduler.disable(spec)
        assert scheduler.read_task(name) is None


def test_update_from_another_base_python(task):
    args, spec, old, helper, receipt, state = task
    previous = dict(old, python=str(Path(old["python"]).parent / "previous" / "python.exe"))
    receipt.write_text(json.dumps(previous))
    state["xml"] = ET.fromstring(scheduler.win_xml(previous))
    assert scheduler.upgrade_gateway_task(*args)
    assert json.loads(receipt.read_bytes()) == spec
    assert scheduler.fields(state["xml"])[1] == spec["python"]


def test_release_notes_describe_the_scheduled_check_upgrade():
    notes = (Path(__file__).resolve().parents[1] / "NOTES-new.md").read_text(encoding="utf-8")
    assert "the update changes the scheduled gateway check" in notes.lower()
    assert "background programs open no console window" not in notes
