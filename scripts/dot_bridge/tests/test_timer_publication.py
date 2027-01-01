# SPDX-License-Identifier: 0BSD
"""The program reached through a Windows public launcher held across an update."""

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import history
import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_lifecycle import spec
from test_compute_routes import admitted_row
from test_pending_publication import pending  # noqa: F401

from dot_bridge import __main__ as entry
from dot_bridge import compute_admission as admission
from dot_bridge import compute_maintenance as timer
from dot_bridge import distribution, release_layout, runtime_env
from dot_bridge import upgrade_install as installer


@pytest.fixture
def windows(pending, monkeypatch):  # noqa: F811
    distribution.running_build.cache_clear()
    root, bins, _, stage, held, install = pending
    name = json.loads((stage / "plan.json").read_bytes())["new"]
    base = installer.generation(root, name) / "tools/dot-bridge"
    nt = SimpleNamespace(**(vars(os) | {"name": "nt"}))
    for module in (distribution, release_layout, timer):
        monkeypatch.setattr(module, "os", nt)
    monkeypatch.setattr(sys, "prefix", str(base))
    monkeypatch.setattr(distribution.sysconfig, "get_path", lambda key: str(Path(sys.prefix) / "Scripts"))
    yield SimpleNamespace(root=root, bins=bins, stage=stage, base=base, held=held, install=install)
    distribution.running_build.cache_clear()


def test_old_program_and_guard(windows, tmp_path, monkeypatch):
    import dot_bridge

    w = windows
    modules = {}
    names = ("compute_maintenance", "distribution", "release_layout", "upgrade_install")
    folder = history.unpack(
        tmp_path / "old", "dot-bridge-v0.2.4", "src/dot_bridge/guest_kit", *(f"src/dot_bridge/{n}.py" for n in names)
    )
    with monkeypatch.context() as patch:
        for name in names:
            path = folder / f"src/dot_bridge/{name}.py"
            module = modules[name] = type(sys)("dot_bridge." + name)
            module.__file__, module.__package__ = str(path), "dot_bridge"
            exec(compile(path.read_bytes(), str(path), "exec"), module.__dict__)
            module.os = distribution.os
            patch.setattr(dot_bridge, name, module)
            patch.setitem(sys.modules, module.__name__, module)
        old = modules["upgrade_install"]
        old.install_lock = installer.install_lock
        old.publish = installer.publish
        old.holders = installer.holders
        old.start_publication_retry = installer.start_publication_retry
        patch.setattr(sys, "argv", [str(w.bins / "dot_bridge.exe"), "_lease-timer", str(tmp_path)])
        patch.setattr(entry, "run", entry.run)
        patch.setattr(entry, "cg_profile", entry.cg_profile)
        old.publication_guard(w.root, w.bins)
        commands = []
        patch.setattr(subprocess, "call", commands.append)
        for _ in range(2):
            entry.run()
            assert commands[-1] == [w.base / "Scripts/dot_bridge.exe", *sys.argv[1:]]
            assert modules["compute_maintenance"].Program().replaced()
    assert not timer.Program().replaced()
    marker = w.stage / "publishing"
    marker.unlink()
    assert release_layout.newest_build(w.root) == installer.current(w.root)[1]
    marker.touch()
    (w.stage / "pending.json").unlink()
    assert release_layout.newest_build(w.root) == w.base
    with pytest.raises(installer.PublicationDeferred):
        installer.replace(w.root, w.bins, lambda p, b: w.install(p, b, "new"), lambda *a: None, finish=True)
    target = release_layout.newest_build(w.base)
    assert target != w.base
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda command, **kw: calls.append(command))
    timer.start_installed(tmp_path)
    assert Path(calls[0][0]) == target / "Scripts/dot_bridge.exe"
    monkeypatch.setattr(sys, "prefix", str(target))
    program = timer.Program()
    assert not any(program.replaced() for _ in range(5))
    w.held.clear()
    installer.resume_publication(w.root, w.bins, json.loads((w.stage / "plan.json").read_bytes())["new"])
    assert not program.replaced() and program.replaced()
    assert not timer.Program().replaced()


def test_same_successor_waits_for_a_change(windows, tmp_path, monkeypatch):
    # The guarded command reaches this copy despite a launcher that no longer matches its saved hard link.
    public = windows.bins / "dot_bridge.exe"
    public.unlink()
    public.write_bytes(b"another launcher")
    assert timer.Program().replaced()
    from dot_bridge.compute_record import noted

    lock = timer.timer_lock(tmp_path)
    Path(lock.lock_file).parent.mkdir(parents=True, exist_ok=True)
    with noted(lock.lock_file, "lease timer", build=distribution.running_build()), lock:
        successor = timer.Program(timer.holder(lock.lock_file))
    assert not any(successor.replaced() for _ in range(10))
    public.write_bytes(b"changed")
    assert not successor.replaced() and successor.replaced()


def test_pending_admission_and_renewal(windows, lease, monkeypatch):  # noqa: F811
    import time

    now = int(time.time())
    grant = [now + 9000]
    row = admitted_row(lease, clock=now, admission="certifying", timer={}, checkpoint_required=True, ttl_seconds=30000)
    admission.issue(row["compute"], "certify")
    lease.m._store(HANDLE, row)
    monkeypatch.setattr(admission, "live_proof", lambda *a: ({"boot_id": "boot-1"}, grant[0]))

    def service(method, *a, **kw):
        if method.endswith("/ResumeManagedEnvironment"):
            grant[0] += 9000
        return spec(row, grant[0])

    lease.m.asb.unary.side_effect = service
    monkeypatch.setattr("dot_bridge.compute_checkpoint.copy_outputs", lambda *a: {"verified_at": time.time()})
    program = timer.Program()
    visits = timer.Visits(lambda: lease.m)
    for offset in (1, 8500):
        monkeypatch.setattr(time, "time", lambda: now + offset)
        runtime_env.note_clock_offset(0, "date_header")  # Time passed at the service too: no jump of the PC clock.
        assert not program.replaced()
        assert visits.look()
        visits.threads[HANDLE].join(10)
        assert not visits.active()
        current = lease.m.record(HANDLE)
        member = current["compute"]
        assert member["timer"].get("last_tick") == now + offset, member["timer"]
        if offset == 1:
            assert admission.commit(lease.m, HANDLE, current)["compute"]["admission"] == "admitted"
        else:
            assert member["grant"] == now + 18000


@pytest.mark.parametrize("fresh", [True, False])
def test_pending_words_do_not_blame_another_program(windows, lease, monkeypatch, fresh):  # noqa: F811
    import time
    import psutil
    from dot_bridge import compute_machine, compute_top

    w = windows
    path = w.stage / "pending.json"
    data = json.loads(path.read_bytes())
    data["blocked"] = {"dot_bridge.exe": [21, 22]}
    path.write_text(json.dumps(data))
    monkeypatch.setattr(installer, "owner_counts", lambda pids: {"editor.exe": len(pids)})
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(exe=lambda: str(w.bins / "dot_bridge.exe")))
    monkeypatch.setattr(timer, "alive", lambda home: fresh)
    now = time.time()
    row = admitted_row(lease, clock=now - 1800, timer={"last_tick": now} if fresh else {})
    report = admission.derive(lease.m, HANDLE, row)
    check = report["checks"]["R8"]
    assert check["ok"] is fresh
    listed = compute_machine.table({"resources": [{"kind": "lease", "name": HANDLE, "compute": report}], "errors": {}})
    for message in [check["detail"], listed]:
        assert "editor.exe (2)" in message and "Close" in message and "update" in message
        assert "up --resume" not in message and timer.HELD not in message
        assert ("renewal continues" if fresh else "unconfirmed") in message
    top = compute_top.machine(lease.m.home, "default", HANDLE, row, now)
    if fresh:
        assert not any(f["reason"] == "timer_silent" for f in top["warnings"])
    else:
        assert "editor.exe (2)" in top["warnings"][0]["text"] and "up --resume" not in str(report["causes"])


def test_held_original_024_can_serve_a_new_purchase(windows, tmp_path, monkeypatch):
    import psutil
    from dot_bridge.upstream import request_deadline
    from dot_bridge.errors import BridgeError

    (tmp_path / ".dot_bridge/env").mkdir(parents=True)
    owner = dict(pid=42, schema=2, version="0.2.4", action="lease timer", build="old")
    monkeypatch.setattr(timer, "holder", lambda path: owner)
    monkeypatch.setattr(timer, "alive", lambda home: True)
    python = windows.root / "Scripts/python.exe"
    monkeypatch.setattr(
        psutil,
        "Process",
        lambda pid: SimpleNamespace(
            cmdline=lambda: [str(python), "-I", "-m", "dot_bridge.compute_maintenance", str(tmp_path.resolve())]
        ),
    )
    with timer.timer_lock(tmp_path), request_deadline(0):
        timer.before_purchase(tmp_path, pytest.fail)
        owner["version"] = "0.2.2"
        with pytest.raises(BridgeError):
            timer.before_purchase(tmp_path, pytest.fail)
        owner["version"] = "0.2.4"
        python = tmp_path / "other/Scripts/python.exe"
        with pytest.raises(BridgeError):
            timer.before_purchase(tmp_path, pytest.fail)


@pytest.mark.parametrize("code, comes", [(0, True), (0, False), (1, True)])
def test_a_purchase_waits_for_the_successor_of_the_timer_it_started(tmp_path, monkeypatch, code, comes):
    """The timer that the command starts can be replaced at once by a release switch. It hands over and ends."""
    from dot_bridge import __version__
    from dot_bridge.compute_draft import SCHEMA
    from dot_bridge.errors import BridgeError

    clock = [1000.0]
    monkeypatch.setattr(timer.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(timer.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    (tmp_path / ".dot_bridge/env").mkdir(parents=True)
    lock = timer.timer_lock(tmp_path)
    timer.compute_record.note_path(lock.lock_file).write_text("{}")
    started = []
    child = SimpleNamespace(returncode=None)

    def poll():
        if clock[0] > started[0] + 1:
            child.returncode = code
        return child.returncode

    child.poll = poll
    monkeypatch.setattr(timer, "spawn", lambda home: started.append(clock[0]) or child)
    successor = dict(action="lease timer", pid=7, schema=SCHEMA, version=__version__, build=distribution.running_build())
    there = lambda: bool(started) and comes and clock[0] > started[0] + 4  # noqa: E731
    monkeypatch.setattr(timer, "holder", lambda path: successor if there() else None)
    monkeypatch.setattr(timer, "alive", lambda home: there())
    if code == 0 and comes:
        timer.before_purchase(tmp_path, lambda text: None)
    else:
        with pytest.raises(BridgeError, match="did not start"):
            timer.before_purchase(tmp_path, lambda text: None)
    waited = clock[0] - started[0]
    assert len(started) == 1 and waited < (timer.SUCCESSOR_S + 3 if code == 0 else 3)
