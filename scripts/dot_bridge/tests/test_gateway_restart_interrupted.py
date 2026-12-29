# SPDX-License-Identifier: 0BSD
import os
import subprocess
import sys
import time

from test_gateway_restart import served as served, worker_startup
import pytest


@pytest.fixture
def slow_successor(tmp_path, monkeypatch):
    # Each line is a candidate whose configuration has already been loaded.
    worker_startup(
        tmp_path,
        monkeypatch,
        "    from dot_bridge import gateway_restart as restart\n"
        "    from pathlib import Path\n"
        "    original_ready = restart.ready\n"
        "    def ready(server):\n"
        "        if restart._listener is not None:\n"
        f"            with Path({str(tmp_path / 'candidates')!r}).open('a') as log: print('ready', file=log)\n"
        "            time.sleep(3)\n"
        "        original_ready(server)\n"
        "    restart.ready = ready\n",
    )


def test_restart_after_requester_dies_loads_its_own_successor(slow_successor, served, tmp_path):
    port, restart = served
    cli = [
        sys.executable,
        "-m",
        "dot_bridge",
        "--codex-home",
        str(tmp_path),
        "gateway",
        "restart",
        "--graceful",
        "--port",
        str(port),
    ]
    candidates = tmp_path / "candidates"
    proc = subprocess.Popen(cli, env=os.environ.copy())
    try:
        end = time.monotonic() + 20
        while not candidates.exists():
            assert proc.poll() is None and time.monotonic() < end
            time.sleep(0.03)
    finally:
        proc.kill()
        proc.wait(10)
    assert restart()["restarted"]
    assert candidates.read_text().splitlines() == ["ready", "ready"]


def test_new_supervisor_on_same_port_cannot_confirm_a_handoff(tmp_path, monkeypatch):
    import json
    import psutil
    from dot_bridge import gateway_restart
    from dot_bridge.errors import BridgeError

    root = tmp_path / ".dot_bridge"
    root.mkdir()
    marker = root / "restart-12345.json"
    record = dict(pid=os.getpid(), started=psutil.Process().create_time(), generation="original")
    marker.write_text(json.dumps(record))

    def replace_supervisor(*args, **kwargs):
        marker.write_text(json.dumps(dict(record, started=record["started"] + 10, generation="independent")))

    monkeypatch.setattr(gateway_restart, "atomic_write_text", replace_supervisor)
    with pytest.raises(BridgeError, match="supervisor changed"):
        gateway_restart.request_restart(tmp_path, 12345)
