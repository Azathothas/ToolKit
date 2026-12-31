# SPDX-License-Identifier: 0BSD
import os
import shutil

import pytest
from dot_bridge import compute_clone_files as files


@pytest.mark.skipif(os.name != "posix" or not shutil.which("tar"), reason="guest publication uses GNU tar")
def test_activate_verifies_live_files_and_preserves_the_destination_login(tmp_path):
    from dot_bridge.compute_clone_activate import install

    stage, root = tmp_path / "stage", tmp_path / "live"
    for place in (stage, root):
        (place / "workspace").mkdir(parents=True)
        (place / "etc").mkdir()
    (root / "etc/machine-id").write_text("destination")
    (stage / "workspace/work").write_text("copied")
    current = files.manifest(stage, ["/workspace/work"])
    install(root, stage, current, {}, [])
    assert files.manifest(root, current) == current
    assert (root / "etc/machine-id").read_text() == "destination"
    install(root, stage, current, {}, [])
    (stage / "etc/machine-id").write_text("source")
    with pytest.raises(files.Conflict):
        install(root, stage, files.manifest(stage, ["/etc/machine-id"]), {}, [])


def test_source_and_destination_identity_exclusions_both_apply(tmp_path):
    from dot_bridge.compute_clone_activate import install

    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "work").write_text("ordinary here")
    identity = [{"path": "/work", "reason": "machine identity excluded"}]
    with pytest.raises(files.Conflict):
        install(tmp_path, stage, files.manifest(stage, ["/work"]), {"files": identity}, [])


def test_enable_units_preserves_scope_and_runtime(monkeypatch):
    from dot_bridge.compute_clone_activate import enable

    calls = []
    enable(
        [["user", "enabled-runtime", "work.timer"], ["system", "enabled", "work.service"]],
        run=lambda argv: calls.append(argv),
    )
    assert ["systemctl", "--user", "enable", "--runtime", "--", "work.timer"] in calls
    assert ["systemctl", "enable", "--", "work.service"] in calls


def test_final_check_detects_a_file_changed_by_a_restarted_service(tmp_path):
    from dot_bridge.compute_clone_activate import digest, live_proof

    (tmp_path / "work").write_text("installed")
    before = files.manifest(tmp_path, ["/work"])
    assert live_proof(tmp_path, before, digest(before))
    (tmp_path / "work").write_text("replaced")
    assert not live_proof(tmp_path, before, digest(before))


def test_removed_source_file_cannot_survive_a_resumed_activation(tmp_path):
    from dot_bridge.compute_clone_activate import remove_previous

    (tmp_path / "old").write_text("staged earlier")
    before = files.manifest(tmp_path, ["/old"])
    remove_previous(tmp_path, before, {}, {})
    assert not (tmp_path / "old").exists()
    (tmp_path / "old").write_text("destination changed")
    with pytest.raises(files.Conflict):
        remove_previous(tmp_path, before, {}, {})


@pytest.mark.parametrize("changed", [False, True])
def test_network_restart_requires_a_new_router_on_the_same_guest(monkeypatch, changed):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from dot_bridge import compute_clone_services as services, compute_guest

    before = dict(pid=20, birth="2", port=2022, life="same", origin="portal")
    after = dict(before, pid=21 if changed else 20, birth="3" if changed else "2")
    row = dict(compute=dict(guest_options={}, ssh=dict(before)))
    events = []
    m = SimpleNamespace(_operation=lambda _: nullcontext(), _store=lambda *a: events.append("saved"))
    monkeypatch.setattr(services.work, "recorded_disk", lambda *a: (row, {"machine_id": "disk"}))
    monkeypatch.setattr(services.compute_fleet_look, "on_machine", lambda *a: {"exit_code": 0})

    def seen(manager, worker, endpoint, action="ident"):
        assert worker == "new" and endpoint is row
        events.append(action)
        return after if action == "router" else before

    monkeypatch.setattr(compute_guest, "seen", seen)
    monkeypatch.setattr(services.compute_session, "start_portal", lambda *a: events.append("rebound"))
    assert services.restart(m, {}, "new", "network") == changed
    assert events == ["ident", "router", *(["saved", "rebound"] if changed else [])]
    assert row["compute"]["ssh"]["pid"] == after["pid"]


def test_router_restart_never_boots_a_missing_guest(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from dot_bridge.guest_kit import guest_up

    def missing(*args):
        raise FileNotFoundError

    monkeypatch.setattr(guest_up, "call", missing)
    assert "router" in guest_up.ACTIONS
    with pytest.raises(FileNotFoundError):
        guest_up.lifecycle(tmp_path, SimpleNamespace(action="router"))


@pytest.mark.skipif(not os.path.exists("/proc/self/stat"), reason="Linux process identity")
def test_plain_network_restart_rejects_a_portal_in_another_directory(tmp_path, monkeypatch):
    import json
    import signal
    import subprocess
    import sys
    from pathlib import Path
    from dot_bridge.compute_clone_services import STOP

    root = tmp_path / ".local/state/dot-bridge-cloud-worker/leases/test"
    root.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    program = tmp_path / "podportal"
    shutil.copy(sys.executable, program)
    child = subprocess.Popen([str(program), "-c", "import time; time.sleep(60)"], cwd=tmp_path)
    try:
        born = Path(f"/proc/{child.pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
        (root / "guest-portal.json").write_text(json.dumps(dict(pid=child.pid, birth=born)))
        monkeypatch.setattr(sys, "argv", ["stop", "test", "network", "0", ""])
        monkeypatch.setattr(signal, "pidfd_send_signal", lambda *_: pytest.fail("selected portal of another lease"))
        with pytest.raises(SystemExit) as refused:
            exec(STOP, {})
        assert refused.value.code == 1
    finally:
        child.kill()
        child.wait()
