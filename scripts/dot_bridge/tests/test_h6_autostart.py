# SPDX-License-Identifier: 0BSD
import json
import os
import re
import sys
from pathlib import Path

import pytest

from dot_bridge import autostart, documentation, user_scheduler


@pytest.fixture
def profile(tmp_path, monkeypatch):
    home, launcher = tmp_path / "sandbox profile", tmp_path / "dot_bridge.exe"
    home.mkdir()
    launcher.touch()
    monkeypatch.setattr(user_scheduler, "state_dir", lambda name: tmp_path / "registration" / name)
    monkeypatch.setattr(autostart, "installed_command", lambda: launcher)
    monkeypatch.setattr(autostart, "_saved_settings", lambda _: {"port": 19328})
    monkeypatch.setattr(autostart, "_wired", lambda *_: True)
    return home, launcher


def test_registration_drift_ownership_and_cleanup(profile, monkeypatch, capsys):
    home, launcher = profile
    entries = {}
    monkeypatch.setattr(user_scheduler, "inspect", lambda spec: (spec["name"] in entries, False))
    monkeypatch.setattr(user_scheduler, "enable", lambda spec, existing: entries.update({spec["name"]: spec}))

    monkeypatch.setattr(
        user_scheduler, "windows_registration", lambda spec: (spec["name"] in entries, False, spec["python"])
    )

    def remove(spec):
        entries.pop(spec["name"])
        root = user_scheduler.state_dir(spec["name"])
        for name in ("receipt.json", "check.py", "failures.json"):
            (root / name).unlink()
        (root / "last-log.json").unlink(missing_ok=True)
        root.rmdir()

    monkeypatch.setattr(user_scheduler, "disable", remove)
    plan = autostart.registration(home, "enable", dry_run=True)
    assert not Path(plan["helper"]).exists() and not entries
    assert autostart.registration(home, "enable")["registered"]
    assert not autostart.registration(home, "status")["drift"]
    Path(plan["helper"]).write_text("changed")
    assert autostart.registration(home, "status")["drift"]
    assert not autostart.registration(home, "enable")["drift"]
    monkeypatch.setattr(autostart, "gateway_info", lambda *_: dict(running=True, owned=False))
    monkeypatch.setattr(autostart, "manage", lambda *_a, **_k: pytest.fail("foreign gateway touched"))
    assert autostart.registration(home, "check")["refused"]
    launcher.unlink()
    capsys.readouterr()
    assert user_scheduler.check(home, launcher) == 1
    # The registered copy stays in place across upgrades. A version in its hint would install an old release.
    hint = capsys.readouterr().err
    assert "@TAG#subdirectory=scripts/dot_bridge" in hint and "/releases?q=dot-bridge" in hint
    assert not re.search(r"dot-bridge-v\d", hint)
    assert autostart.registration(home, "status")["registered"]
    clock = user_scheduler.time.time()
    assert user_scheduler.check(home, launcher) == 1
    monkeypatch.setattr(user_scheduler.time, "time", lambda: clock + 1801)
    assert user_scheduler.check(home, launcher) == 1
    assert not autostart.registration(home, "status")["registered"]
    assert not Path(plan["helper"]).parent.exists()


def test_check_accepts_the_registration_of_another_installation(profile, monkeypatch):
    """The installation that registered the task can run on another Python than the selected release."""
    home, launcher = profile
    spec = user_scheduler.settings(home, launcher)
    receipt = Path(spec["helper"]).with_name("receipt.json")
    monkeypatch.setattr(autostart, "gateway_info", lambda *_: dict(running=False))
    monkeypatch.setattr(autostart, "manage", lambda _, action, **_k: {"started": action})
    assert autostart.registration(home, "check")["refused"]
    user_scheduler.atomic(receipt, json.dumps(dict(spec, python="/another/python3")).encode())
    assert autostart.registration(home, "check") == {"started": "start"}
    user_scheduler.atomic(receipt, json.dumps(dict(spec, launcher="/another/dot_bridge")).encode())
    assert autostart.registration(home, "check")["refused"]


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_user_scheduler_definitions(profile, monkeypatch, platform):
    home, launcher = profile
    monkeypatch.setattr(sys, "platform", platform)
    spec = user_scheduler.settings(home, launcher)
    files = user_scheduler.units(spec)
    if platform == "linux":
        assert {p.suffix for p in files} == {".service", ".timer"}
        assert any(b"OnUnitActiveSec=5min" in data for data in files.values())
    else:
        import plistlib

        job = plistlib.loads(next(iter(files.values())))
        assert job["RunAtLoad"] and job["StartInterval"] == 300
        assert job["ProgramArguments"][-2:] == [str(home), str(launcher)]


@pytest.mark.skipif(os.name != "nt", reason="Windows Task Scheduler")
def test_unique_windows_task_round_trip(profile):
    home, _ = profile
    spec = user_scheduler.settings(home, autostart.installed_command())
    assert user_scheduler.task_xml(spec["name"]) is None
    try:
        assert autostart.registration(home, "enable")["registered"]
        assert not autostart.registration(home, "status")["drift"]
        user_scheduler.run(["schtasks.exe", "/Change", "/TN", spec["name"], "/Disable"])
        assert autostart.registration(home, "status")["drift"]
        assert not autostart.registration(home, "enable")["drift"]
        assert user_scheduler.read_task(spec["name"])[1]
        assert not autostart.registration(home, "disable")["registered"]
        assert not autostart.registration(home, "status")["registered"]
    finally:
        user_scheduler.disable(spec)
        assert user_scheduler.task_xml(spec["name"]) is None
    assert not autostart.registration(home, "status")["registered"]


def test_shared_warning_names_target_and_refresh_command(tmp_path):
    home = tmp_path / "profile with spaces"
    target = tmp_path / "original"
    target.mkdir()
    (home / "skills").mkdir(parents=True)
    link = home / "skills/dot-bridge"
    if os.name == "nt":
        import subprocess

        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True)
    else:
        link.symlink_to(target, target_is_directory=True)
    (target / "SKILL.md").write_text("local edit")
    row = documentation.refresh(home, preview=True)["skills/dot-bridge/SKILL.md"]
    assert str(target) in row["problem"] and str(home) in row["problem"]
    assert "install-skill" in row["problem"] and "--force" in row["problem"]


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_native_adapter_round_trip_with_fake_scheduler(tmp_path, monkeypatch, platform):
    from types import SimpleNamespace

    home = tmp_path / "user"
    home.mkdir()
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)
    spec = user_scheduler.settings(home, tmp_path / "bin/dot_bridge")
    spec["unit_config"] = str(tmp_path / "config")
    running = set()

    def fake_run(argv, **_kwargs):
        calls.append(argv)
        if set(argv) & {"enable", "bootstrap"}:
            running.add(spec["name"])
        if set(argv) & {"disable", "bootout"}:
            running.discard(spec["name"])
        return SimpleNamespace(returncode=0 if running else 1)

    calls = []
    monkeypatch.setattr(user_scheduler, "run", fake_run)
    user_scheduler.enable(spec, False)
    assert user_scheduler.inspect(spec) == (True, False)
    assert all(path.is_file() for path in user_scheduler.units(spec))
    user_scheduler.disable(spec)
    assert not user_scheduler.inspect(spec)[0]
    assert all(not path.exists() for path in user_scheduler.units(spec))
    assert all("sudo" not in argv and "--system" not in argv for argv in calls)


def test_busy_health_probe_cannot_stop_a_gateway(tmp_path, monkeypatch):
    from dot_bridge import gateway

    launcher = autostart.installed_command()
    monkeypatch.setattr(gateway, "_saved_settings", lambda _: {"port": 28345})
    monkeypatch.setattr(gateway, "_wired", lambda *_: True)
    monkeypatch.setattr(gateway, "_active", lambda _: True)
    monkeypatch.setattr(
        gateway, "_read_record", lambda _: dict(install_launcher=str(launcher), port=28345, instance="i")
    )
    monkeypatch.setattr(gateway, "_probe", lambda *_: None)
    monkeypatch.setattr(gateway, "_stop_managed", lambda *_: pytest.fail("busy gateway stopped"))
    assert gateway.manage(tmp_path, "stop", maintenance="health", expected_instance="i")["refused"]


@pytest.mark.parametrize("retained", ["enabled", "denied", "disabled"])
def test_enable_uses_registered_task_state(profile, monkeypatch, retained):
    from types import SimpleNamespace

    home, launcher = profile
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(autostart.Gateway, "require_ready", lambda *_: None)
    state = {"enabled": False}
    calls = []

    def run(argv, **_):
        if argv[0] == "whoami":
            return SimpleNamespace(stdout='"user","SID"')
        if argv[0] == "powershell.exe":
            return SimpleNamespace(stdout=xml, returncode=4 if ".Enabled" in argv[-1] and not state["enabled"] else 0)
        calls.append(argv)
        if "/Change" in argv:
            if retained == "denied":
                raise OSError("scheduler denied the change")
            state["enabled"] = retained == "enabled"
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(user_scheduler, "run", run)
    spec = user_scheduler.settings(home, launcher)
    xml = user_scheduler.win_xml(spec)
    helper = Path(spec["helper"])
    user_scheduler.atomic(helper, Path(user_scheduler.__file__).read_bytes())
    user_scheduler.atomic(helper.with_name("receipt.json"), json.dumps(spec).encode())
    assert autostart.registration(home, "status")["drift"]
    if retained == "enabled":
        assert not autostart.registration(home, "enable")["drift"] and state["enabled"]
    else:
        from dot_bridge.errors import ValidationError

        with pytest.raises(ValidationError, match="still disabled"):
            autostart.registration(home, "enable")
    assert ["schtasks.exe", "/Change", "/TN", spec["name"], "/ENABLE"] in calls


@pytest.mark.parametrize("kind", [user_scheduler.GATEWAY, user_scheduler.LEASES])
@pytest.mark.parametrize("refresh", ["enable", "update"])
def test_linux_recognizes_and_refreshes_the_released_check(profile, monkeypatch, kind, refresh):
    import subprocess
    from dot_bridge import install_mcp
    from dot_bridge.compute_autostart import Leases

    home, launcher = profile
    service = autostart.Gateway if kind == user_scheduler.GATEWAY else Leases
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(service, "require_ready", lambda *_: None)
    monkeypatch.setattr(user_scheduler, "inspect", lambda _: (True, False))
    monkeypatch.setattr(user_scheduler, "enable", lambda *_: pytest.fail("unchanged registration was replaced"))
    spec = user_scheduler.settings(home, launcher, kind)
    helper = Path(spec["helper"])
    old = subprocess.check_output(["git", "show", "3dd89c019:scripts/dot_bridge/src/dot_bridge/user_scheduler.py"])
    helper.parent.mkdir(parents=True)
    helper.with_name("receipt.json").write_text(json.dumps(spec))

    def status():
        return autostart.registration(home, "status", service=service)

    def update(preview):
        return install_mcp.update_codex_config(
            home, command=str(launcher), bootstrap=True, preserve_settings=True, dry_run=preview
        )

    edited = old + b"\n# local edit\n"
    helper.write_bytes(edited)
    assert status()["drift"]
    update(False)
    assert helper.read_bytes() == edited
    helper.write_bytes(old)
    result = status()
    assert result["registered"] and not result["drift"] and "detail" not in result
    if refresh == "enable":
        autostart.registration(home, "enable", service=service)
    else:
        update(True)
        assert helper.read_bytes() == old
        update(False)
    assert helper.read_bytes() == Path(user_scheduler.__file__).read_bytes()
    assert not status()["drift"]
