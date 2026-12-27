# SPDX-License-Identifier: 0BSD
"""Start the CLI on records written by the 0.1.20 tag and by the 0.2.0 pack base."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

import pytest
from conftest import write_auth_json

FIXTURES = Path(__file__).parent / "fixtures" / "upgrade"


@pytest.mark.parametrize(
    ("release", "lease_count", "has_workers"),
    [
        ("0.1.20", 1, True),
        ("0.2.0-base", 4, True),
        ("0.2.0-guest", 1, False),
        ("0.2.0-fleet", 56, False),
    ],
)
def test_start_on_previous_home(tmp_path, release, lease_count, has_workers):
    # The lease identity includes the absolute profile directory. No snapshot
    # includes credentials, machine keys, process locks or bundled skill text.
    profile = json.dumps(tmp_path.as_posix(), ensure_ascii=False)[1:-1].encode("utf-8")
    with ZipFile(FIXTURES / f"{release}.zip") as archive:
        recorded = json.loads(archive.read(".dot_bridge/env/leases.json"))
        for name in archive.namelist():
            target = tmp_path / name
            assert target.resolve().is_relative_to(tmp_path.resolve())
            target.parent.mkdir(parents=True, exist_ok=True)
            data = archive.read(name)
            target.write_bytes(data if target.suffix == ".zip" else data.replace(b"@HOME@", profile))
    write_auth_json(tmp_path, account_id="account", user_id="principal")
    env = {**os.environ, "CODEX_HOME": str(tmp_path)}
    run = subprocess.run(
        [sys.executable, "-m", "dot_bridge", "--codex-home", str(tmp_path), "compute", "list", "--offline", "--json"],
        cwd=tmp_path,
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=30,
        check=True,
    )
    report = json.loads(run.stdout)
    assert not report["errors"], report["errors"]
    resources = report["resources"]
    workers = {row["name"]: row["state"] for row in resources if row["kind"] == "agent"}
    expected_workers = {
        "adopted": "completed",
        "finished": "completed",
        "open": "running",
        "pending": "cleanup_pending",
        "reserved": "queued",
        "stuck": "cleanup_pending",
    }
    assert workers == (expected_workers if has_workers else {})
    leases = {row["name"]: row for row in resources if row["kind"] == "lease"}
    assert len(leases) == lease_count
    assert leases.keys() == recorded.keys()
    assert all(lease["state"] == "running" for lease in leases.values())
    if release == "0.2.0-guest":
        assert next(iter(leases.values()))["compute"]["ssh_target"] == "guest"
    for handle, row in recorded.items():
        if saved := row.get("compute", {}).get("checkpoint"):
            checkpoint = leases[handle]["compute"]["checkpoint"]
            assert checkpoint["sha256"] == saved["sha256"]
            assert hashlib.sha256(Path(checkpoint["path"]).read_bytes()).hexdigest() == saved["sha256"]
