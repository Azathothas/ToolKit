# SPDX-License-Identifier: 0BSD
"""A profile home as the released 0.2.1 leaves it, made by that release itself with its own stand-in of the service.

It is made for each run and not kept as a file: conversations of a pool expire after a day."""

import json
import os
import subprocess
import sys

import history
from conftest import write_auth_json

TAG = "dot-bridge-v0.2.1"
SOURCE = ("src/dot_bridge", "cloud_worker")
MAKER = """
import json
import time
from pathlib import Path
from unittest.mock import Mock

from dot_bridge import cli, compute_autostart, compute_group, compute_job, compute_lifecycle, compute_machine
from dot_bridge import compute_maintenance, compute_top, events, gateway
from dot_bridge.affinity import Affinity, Intent
from dot_bridge.analytics import AnalyticsLedger
from test_compute_fleet import cloud as cloud


def test_make(cloud, monkeypatch):
    home, manager = cloud.home, cloud.manager
    monkeypatch.setattr(compute_maintenance, "ensure", lambda *a, **kw: None)
    # No service holds a reservation here. What is written is the work of the release.
    for module in (compute_lifecycle, compute_group):
        monkeypatch.setattr(module, "local", lambda manager, worker, row: row["compute"])
    monkeypatch.setattr(compute_group, "leases", lambda _: ([(home, w, r) for w, r in manager.records().items()], True))
    report, code = cloud.up("work", "--count", "3")
    assert code == 0
    handles = {row["compute"]["alias"]: handle for handle, row in manager.records().items()}
    first, second, third = sorted(report["given_out"])
    for handle, row in manager.records().items():
        # The stand-in leaves these out. A lease has them.
        manager._store(handle, dict(row, create_at=row["created"], environment_id=handle.replace("env-", "e")))
    kept = cli._build_parser().parse_args(["compute", "keep", first, "--for", "48h"])
    out, code = compute_lifecycle.keep(manager, first, duration=kept.keep_for)
    assert code == 0, out
    for name in (first, second):
        compute_group.enter(manager, handles[name], "crew")
    compute_top.assign(home, third, "reader")
    seen = dict(cpus=4, memory_bytes=2**34, disk_bytes=2**36, disk_free_bytes=2**35, disk_used_bytes=2**35)
    seen.update(processes=9, process_limit=1024, kernel="linux", portal=True, jobs={"f" * 8: ["build", 0]})
    transport = Mock()
    transport.service.execute.return_value = {"exit_code": 0, "stdout": json.dumps(seen)}
    row = manager.record(handles[first])
    row["compute"]["machine"] = compute_machine.look(transport, row)
    manager._store(handles[first], row)
    compute_job.note_seen(home, "f" * 8, 12)
    events.publish(home, "machine.new_disk", second)
    events._flush(5)
    ledger = AnalyticsLedger(home)
    for n in range(30):
        tokens = dict(input_tokens=1000 + n, output_tokens=50, total_tokens=1050 + n)
        ledger.record_turn(
            profile="default", plane="worker", status="completed", model="gpt-6.3-astra", usage=tokens, turn_id=f"t{n}"
        )
    gateway._save_settings(home / ".dot_bridge", gateway.GatewaySettings("subagent", 18123))
    gateway.claim_release(home)
    compute_autostart.disable(home)
    store = Affinity(home / ".dot_bridge" / "pools" / "fixture")
    store.root.mkdir(parents=True, exist_ok=True)
    options = dict(scope="s", deadline=None, revision="rev", previous="", prefixes=[], outputs=[])
    for n in range(3):
        with store.lock(fingerprint=f"{n:064x}", explicit=f"conv-{n}", fallback=f"conv-{n}", **options) as conv:
            intent = Intent("acct-a", f"b{n}", f"{n:064x}", f"{n:064x}", True, False) if n == 2 else None
            route = type(conv.route)("rev", account="acct-a", binding=f"b{n}", intent=intent, replayable=True)
            conv.save(route, received=time.time(), response=f"resp-{n}")
            conv.keep_window(272000)
    store.note("acct-a", success=True)
    store.note("acct-b", code="dot_worker_limit")
    Path(home, "made.json").write_text(json.dumps(dict(home=str(home), handles=handles, names=[first, second, third])))
"""


def package():
    """An environment for the released program: its source goes before the installed one."""
    return {key: value for key, value in os.environ.items() if key not in ("CODEX_HOME", "DOT_BRIDGE_BASE_URL")}


def make(folder):
    """(the source folder of 0.2.1, the home that it made)."""
    release = history.unpack(folder / "release", TAG, *SOURCE, "tests")
    (release / "tests/test_make_home.py").write_text(MAKER, encoding="utf-8")
    env = package() | {"PYTHONPATH": str(release / "src")}
    argv = [sys.executable, "-B", "-m", "pytest", "-o", "addopts=", "-q", "-p", "no:cacheprovider"]
    argv += ["--rootdir", str(release), "--basetemp", str(folder / "made"), "tests/test_make_home.py"]
    done = subprocess.run(argv, cwd=release, env=env, capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-1000:]
    # pytest puts a link to the newest folder beside it.
    (made,) = {path.resolve() for path in (folder / "made").glob("test_make*/made.json")}
    return release / "src", made.parent


def place(made, home):
    """A copy in another folder. The records name the folder of their profile, so that name changes with it."""
    info = json.loads((made / "made.json").read_text(encoding="utf-8"))
    old, new = (json.dumps(str(path), ensure_ascii=False)[1:-1].encode() for path in (info["home"], home))
    for path in sorted(made.rglob("*")):
        if path.is_file() and not path.name.endswith((".lock", "-journal")) and path != made / "made.json":
            target = home / path.relative_to(made)
            target.parent.mkdir(parents=True, exist_ok=True)
            data = path.read_bytes()
            target.write_bytes(data if data.startswith(b"SQLite format") else data.replace(old, new))
    write_auth_json(home, account_id="account", user_id="principal")
    return info


def run_older(source, code, *argv, timeout=60):
    """A piece of code in the released 0.2.1."""
    head = (
        "import sys\nsys.path.insert(0, sys.argv.pop(1))\nimport dot_bridge\nassert dot_bridge.__version__ == '0.2.1'\n"
    )
    argv = [sys.executable, "-IB", "-X", "utf8", "-c", head + code, str(source), *map(str, argv)]
    done = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", timeout=timeout, env=package())
    assert done.returncode == 0, done.stdout[-1500:] + done.stderr[-3000:]
    return done.stdout
