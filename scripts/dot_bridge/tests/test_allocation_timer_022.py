# SPDX-License-Identifier: 0BSD
"""A paid dispatch must wait for a compatible timer or leave the service untouched."""

import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from conftest import write_auth_json
from test_update_from_022 import FIXTURES, TAG, pc as pc, pytestmark as pytestmark

WORKER = "env-" + "a" * 32
UP = ["compute", "up", "--ephemeral-tailnet", "--no-autostart", "--json"]


def wait_for(path):
    end = time.monotonic() + 40
    while not path.exists():
        assert time.monotonic() < end, path.name
        time.sleep(0.05)


@contextmanager
def released_timer(pc, *, renewing, python=None):
    home = Path(pc.env["CODEX_HOME"])
    write_auth_json(home)
    registry = home / ".dot_bridge/env/leases.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    now = int(time.time())
    grant = now + 300
    member = dict(schema=2, generation=WORKER, admission="admitted", grant=grant, ttl_seconds=8 * 3600)
    records = {WORKER: dict(mode="draft", state="running", create_at=now, compute=member)}
    registry.write_text(json.dumps(records))
    with subprocess.Popen(
        [python or pc.root / pc.python, "-m", "dot_bridge.compute_maintenance", home],
        env=pc.env | {"UPGRADE_TEST_RENEWAL": "1" if renewing else ""},
        cwd=pc.tmp,
    ) as timer:
        try:
            wait_for(home / ("renewing" if renewing else "timer-visits"))
            # A Windows venv launcher can have a different PID from the interpreter that owns the lock.
            owner = json.loads((registry.parent / "compute-timer.work").read_bytes())["pid"]
            yield home, timer, owner
            if renewing:
                assert json.loads(registry.read_bytes())[WORKER]["compute"]["grant"] == grant + 21600
                assert (home / "renewed").read_text().splitlines() == [str(owner)]
        finally:
            (home / "finish-renewal").touch()
            pc.run(pc.launcher, "compute", "autostart", "stop", expected=None)
            if timer.poll() is None:
                timer.terminate()
                timer.wait(10)


def test_idle_released_timer_hands_over_after_selection(pc):
    with released_timer(pc, renewing=False) as (home, timer, owner):
        with ThreadPoolExecutor(1) as pool:
            update = pool.submit(pc.run, pc.launcher, "update", "--to", TAG, "--json")
            assert timer.wait(60) == 0
            ended = time.time()
            update.result()
        selected = (pc.root / ".bridge-versions/current").stat().st_mtime
        deadline = time.monotonic() + 30
        while True:
            lines = (home / "timer-visits").read_text().splitlines()
            if new := next((line.split() for line in lines if line.startswith("0.2.4 ")), None):
                break
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert new[-1] == "1" and int(new[1]) != owner
        timing = dict(old_exit_s=ended - selected, new_visit_s=float(new[2]) - selected)
        (pc.tmp / "timer-timing.json").write_text(json.dumps(timing))


def test_purchase_waits_for_released_timer_to_finish_renewal(pc):
    with released_timer(pc, renewing=True) as (home, timer, _):
        pc.run(pc.launcher, "update", "--to", TAG, "--json")
        log = pc.tmp / "purchase-stderr"
        pc.env["UPGRADE_TEST_PURCHASE"] = "guest"
        with (
            log.open("w") as err,
            subprocess.Popen([pc.launcher, *UP], cwd=pc.tmp, env=pc.env, stderr=err, stdout=subprocess.PIPE) as command,
        ):
            try:
                end = time.monotonic() + 30
                while "handover" not in log.read_text():
                    assert not (home / "purchases").exists() and command.poll() is None
                    assert time.monotonic() < end
                    time.sleep(0.05)
                assert not (home / "purchases").exists()
            finally:
                (home / "finish-renewal").touch()
            stdout, _ = command.communicate(timeout=45)
            reply = json.loads(stdout)
            assert command.returncode == 0 and reply["state"] == "ready", (reply.get("reason"), reply.get("detail"))
        guest = json.loads((home / ".dot_bridge/env/leases.json").read_bytes())[reply["handle"]]["compute"]
        assert guest["admission"] == "admitted" and guest["timer"]["visitor"] == "0.2.4"
        assert log.read_text().count("handover") == 1
        assert (home / "purchases").read_text().splitlines() == ["0.2.4"]
        assert timer.wait(15) == 0


def test_foreign_timer_refuses_purchase_and_keeps_renewing(pc):
    # Updating the selected installation cannot change this installation's files or launcher.
    tools, bins = pc.tmp / "other-tools", pc.tmp / "other-bin"
    pc.run(
        "uv",
        "tool",
        "install",
        "--python",
        "3.13",
        pc.env["UPGRADE_TEST_PREVIOUS"],
        extra={"UV_TOOL_DIR": str(tools), "UV_TOOL_BIN_DIR": str(bins)},
    )
    old = tools / "dot-bridge" / pc.python
    pc.run(
        old,
        "-c",
        "import sys; from pathlib import Path; from installed_guard import protect; protect(Path(sys.prefix))",
    )
    with released_timer(pc, renewing=True, python=old) as (home, timer, owner):
        pc.run(pc.launcher, "update", "--to", TAG, "--json")
        pc.env["UPGRADE_TEST_PURCHASE"] = "count"
        python = pc.root / ".bridge-versions" / TAG / "tools/dot-bridge" / pc.python
        reports = {}
        for action in ("up", "replace", "clone", "resume-candidate"):
            argv = [pc.launcher, *UP] if action == "up" else [python, "-IB", FIXTURES / "timer_purchase.py", action]
            reports[action] = json.loads(pc.run(*argv, expected=1).stdout)
        assert {action: row["reason"] for action, row in reports.items()} == dict.fromkeys(reports, "lease_busy")
        for report in reports.values():
            assert report["cause"] == "lease_timer_incompatible" and report["next_argv"][-2:] == ["autostart", "stop"]
            assert str(owner) in report["detail"] and "autostart stop" in report["detail"]
        assert not (home / "purchases").exists() and timer.poll() is None
        (home / "finish-renewal").touch()
        wait_for(home / "renewed")
