# SPDX-License-Identifier: 0BSD
"""Use local guest processes and the real quiet controller operation; no network transport."""

import json
import os
import subprocess
import sys
import time
import pytest
from test_compute_extend import running, lease, HANDLE  # noqa: F401
from dot_bridge import (
    compute_network as net,
    compute_download as dl,
    compute_maintenance,
    compute_lifecycle as lifecycle,
    compute_fleet_look as look,
)


@pytest.mark.skipif(sys.platform != "linux", reason="lease-side processes")
def test_quiet_drains_head_and_body_then_blocks_a_late_controller(running, tmp_path, monkeypatch):  # noqa: F811
    import fcntl

    home = tmp_path / "guest"
    home.mkdir()
    curl = home / "curl"
    curl.write_text(
        f"#!{sys.executable}\nimport time,os\nfrom pathlib import Path\nwith (Path.home()/'heads').open('a') as f:f.write('H')\ntime.sleep(5)\nprint('200 200 5')\n"
    )
    curl.chmod(0o755)
    env = dict(os.environ, HOME=str(home), PATH=str(home) + os.pathsep + os.environ["PATH"])
    source = (
        net.PROBE.replace("range(count)", "range(min(count, 2))").replace("index * spacing", "index * 0.05")
        + dl.REMOTE
        + dl.TIMER
        + """
DOWNLOAD_PROGRAM = "from pathlib import Path; import time; (Path.home()/'body-start').touch(); time.sleep(8); (Path.home()/'body-end').touch()"
"""
        + net.TIMER_PROBE
        + "\nprint(json.dumps(previous_probes))"
    )

    def visit(late=False):
        advance = "import time\nactual=time.monotonic\ntime.monotonic=lambda:actual()+245\n" if late else ""
        return subprocess.run(
            [sys.executable, "-IB", "-c", advance + source, json.dumps(net.DEFAULT), dl.DEFAULT_URL, "1"],
            env=env,
            timeout=3,
            capture_output=True,
            check=True,
        )

    def execute(manager, row, argv, limit, **kw):
        out = subprocess.run([sys.executable, *argv[1:]], env=env, timeout=limit, capture_output=True, text=True)
        return {"exit_code": out.returncode, "stdout": out.stdout}

    monkeypatch.setattr(look, "on_machine", execute)
    monkeypatch.setattr(compute_maintenance, "ensure", lambda home: True)
    running.row["compute"]["admission"] = "admitted"
    running.m._store(HANDLE, running.row)
    visit()
    deadline = time.monotonic() + 3
    while not ((home / "body-start").exists() and (home / "heads").exists()) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert (home / "body-start").exists() and (home / "heads").exists()
    try:
        start = time.monotonic()
        report, code = lifecycle.quiet(running.m, HANDLE, lifecycle.utc(5000))
        assert code == 0 and report.get("probes_drained") is True, report
        assert time.monotonic() - start < 6
        count = (home / "heads").read_text()
        visit(late=True)
        with (home / ".cache/dot-bridge/network-probe").open() as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert (home / "heads").read_text() == count and not (home / "body-end").exists()
    finally:
        # Old implementations can leave a long batch running. Stop only our fixture's future curl invocations.
        curl.write_text("#!/bin/sh\nexit 0\n")
        with (home / ".cache/dot-bridge/network-probe").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)


@pytest.mark.skipif(sys.platform != "linux", reason="lease-side processes")
def test_lost_quiet_reply_keeps_local_pause_and_retries_the_same_mark(running, tmp_path, monkeypatch):  # noqa: F811
    home = tmp_path / "guest"
    home.mkdir()
    marks = []

    def dispatch(manager, row, argv, limit, **kwargs):
        marks.append(argv[-1])
        answer = subprocess.check_output(
            [sys.executable, *argv[1:]], env={**os.environ, "HOME": str(home)}, timeout=limit
        )
        if len(marks) == 1:
            raise TimeoutError
        return {"exit_code": 0, "stdout": answer.decode()}

    monkeypatch.setattr(look, "on_machine", dispatch)
    monkeypatch.setattr(compute_maintenance, "ensure", lambda home: True)
    running.row["compute"]["admission"] = "admitted"
    running.m._store(HANDLE, running.row)
    until = lifecycle.utc(5000)
    report, code = lifecycle.quiet(running.m, HANDLE, until)
    assert code == 1 and "did not confirm" in report["detail"]
    m = running.m.record(HANDLE)["compute"]
    assert m["quiet_until"] == 5000 and m["probe_quiet_pending"]
    report, code = lifecycle.quiet(running.m, HANDLE, until)
    assert code == 0 and report["probes_drained"] and marks[0] == marks[1]
    assert "probe_quiet_pending" not in running.m.record(HANDLE)["compute"]


def test_quiet_window_uses_the_service_clock_on_a_fast_computer(monkeypatch):
    from dot_bridge import compute_draft, compute_machine, compute_probe_quiet

    sent = []

    def execute(manager, row, argv, limit, **kwargs):
        sent.append(argv)
        return {"exit_code": 0, "stdout": json.dumps({"state": "drained", "id": "token", "wait_s": 0})}

    monkeypatch.setattr(look, "on_machine", execute)
    monkeypatch.setattr(compute_draft, "server_clock_offset", lambda: -10800)
    end = time.time() - 10800 + 600
    assert compute_probe_quiet.drain(None, {}, "box", end, [], "token", "later") == 0
    assert 590 < float(sent[0][4]) <= 600
    monkeypatch.setattr(compute_maintenance, "_in_timer", True)
    assert compute_machine.look(None, {"compute": {"quiet_until": end}}) == {"probe_quiet": True}


@pytest.mark.parametrize("offset", [-10800, 10800, None])
def test_quiet_probe_tracks_elapsed_service_time(monkeypatch, offset):
    from types import SimpleNamespace
    from dot_bridge import runtime_env, compute_draft, compute_probe_quiet

    wall, elapsed = 1800000000, 0
    clock = SimpleNamespace(time=lambda: wall, monotonic=lambda: elapsed)
    monkeypatch.setattr(runtime_env, "time", clock)
    monkeypatch.setattr(compute_draft, "time", clock)
    monkeypatch.setattr(runtime_env, "_SKEW", {})
    if offset is not None:
        runtime_env.note_clock_offset(offset, "date_header")
    end = wall + (offset or 0) + 600

    def execute(manager, row, argv, limit, **kwargs):
        nonlocal wall, elapsed
        assert float(argv[4]) == 600
        elapsed += 30
        wall += 30 + (offset or 0)
        assert compute_draft.service_time() == end - 570
        return {"exit_code": 0, "stdout": json.dumps({"state": "drained", "id": "token", "wait_s": 0})}

    monkeypatch.setattr(look, "on_machine", execute)
    assert compute_probe_quiet.drain(None, {}, "box", end, [], "token", "later") == 0


@pytest.mark.skipif(sys.platform != "linux", reason="lease-side clock and marker")
def test_first_service_sample_corrects_the_guest_window_before_acknowledgement(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from dot_bridge import runtime_env, compute_draft, compute_probe_quiet

    wall = 1800000000 - 10800
    clock = SimpleNamespace(time=lambda: wall, monotonic=time.monotonic)
    monkeypatch.setattr(runtime_env, "time", clock)
    monkeypatch.setattr(compute_draft, "time", clock)
    monkeypatch.setattr(runtime_env, "_SKEW", {})
    durations = []

    def execute(manager, row, argv, limit, **kwargs):
        durations.append(float(argv[4]))
        result = subprocess.check_output(
            [sys.executable, *argv[1:]], env={**os.environ, "HOME": str(tmp_path)}, timeout=limit
        )
        if len(durations) == 1:
            runtime_env.note_clock_offset(10800, "date_header")
        return {"exit_code": 0, "stdout": result}

    monkeypatch.setattr(look, "on_machine", execute)
    end = wall + 10800 + 600
    compute_probe_quiet.drain(None, {}, "box", end, [], "token", "later")
    remaining = (
        json.loads((tmp_path / ".cache/dot-bridge/network-quiet").read_text())["monotonic_end"] - time.monotonic()
    )
    assert 595 < remaining <= 600
    assert len(durations) == 2
