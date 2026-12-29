# SPDX-License-Identifier: 0BSD
"""Start the CLI on records written by the 0.1.20 tag, by the 0.2.0 pack base and by the 0.2.1 tag."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

import home_021
import pytest
from conftest import write_auth_json

FIXTURES = Path(__file__).parent / "fixtures" / "upgrade"


def restore_home(home, release):
    # The lease identity includes the absolute profile directory. No snapshot
    # includes credentials, machine keys, process locks or bundled skill text.
    profile = json.dumps(home.as_posix(), ensure_ascii=False)[1:-1].encode("utf-8")
    with ZipFile(FIXTURES / f"{release}.zip") as archive:
        recorded = json.loads(archive.read(".dot_bridge/env/leases.json"))
        for name in archive.namelist():
            target = home / name
            assert target.resolve().is_relative_to(home.resolve())
            target.parent.mkdir(parents=True, exist_ok=True)
            data = archive.read(name)
            target.write_bytes(data if target.suffix == ".zip" else data.replace(b"@HOME@", profile))
    write_auth_json(home, account_id="account", user_id="principal")
    return recorded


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
    recorded = restore_home(tmp_path, release)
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


@pytest.mark.parametrize("release", ["0.1.20", "0.2.0-base", "0.2.0-guest", "0.2.0-fleet", "0.2.1"])
def test_combined_stdio_starts_on_previous_homes(tmp_path, tmp_path_factory, release):
    homes = {name: tmp_path / name for name in ("left", "right")}
    if release == "0.2.1":
        _, made = home_021.make(tmp_path_factory.mktemp("h"))
        for home in homes.values():
            home_021.place(made, home)
        records = {n: json.loads((h / ".dot_bridge/env/leases.json").read_bytes()) for n, h in homes.items()}
    else:
        records = {name: restore_home(home, release) for name, home in homes.items()}
    registries = [home / ".dot_bridge" / "env" / "leases.json" for home in homes.values()]
    original = [path.read_bytes() for path in registries]
    config = tmp_path / "profiles.json"
    config.write_text(json.dumps({"profiles": {name: {"codexHomeDir": str(home)} for name, home in homes.items()}}))

    def inventory(**selection):
        request = {
            "id": 1,
            "method": "tools/call",
            "params": {"name": "compute_list", "arguments": {"offline": True, **selection}},
        }
        run = subprocess.run(
            [
                sys.executable,
                "-m",
                "dot_bridge",
                "--config",
                str(config),
                "--codex-home",
                str(tmp_path),
                "mcp",
                "--profiles",
                "left,right",
                "--tool-set",
                "compute",
            ],
            input=json.dumps(request) + "\n",
            text=True,
            capture_output=True,
            encoding="utf-8",
            env={**os.environ, "CODEX_HOME": str(tmp_path)},
            cwd=tmp_path,
            check=True,
            timeout=30,
        )
        result = json.loads(run.stdout)["result"]
        return result

    result = inventory()
    report = result["structuredContent"]
    busy = report["profile_errors"]
    assert all(code == "busy" for code in busy.values()), report
    profiles = report.get("profiles", {})
    assert set(profiles).isdisjoint(busy) and set(profiles) | set(busy) == homes.keys(), report
    assert not result["isError"] or set(busy) == homes.keys(), report
    resources = list(report["resources"])
    for name in busy:
        # Aggregate inventory has a latency budget. Read each omitted home directly.
        selected = inventory(profile=name)
        part = selected["structuredContent"]
        assert not selected["isError"] and part["profile"] == name, part
        profiles[name] = part
        resources.extend(part["resources"])
    for name in homes:
        assert not profiles[name].get("errors")
        visible = {
            handle
            for handle, row in records[name].items()
            if not row.get("owner") and ("compute" not in row or row["compute"].get("session_bound") is False)
        }
        actual = {r["name"] for r in resources if r["kind"] == "lease" and r["profile"] == name}
        assert actual == visible
    assert [path.read_bytes() for path in registries] == original


def test_resume_on_older_standalone_draft_points_to_inventory(tmp_path, monkeypatch):
    from test_mcp_compute import call, server

    from dot_bridge import mcp_compute
    from dot_bridge.env_access import Environments

    old = restore_home(tmp_path, "0.1.20")
    handle = next(iter(old))
    assert "compute" not in old[handle]
    manager = Environments(tmp_path, None, None)
    monkeypatch.setattr(mcp_compute, "environments", lambda *args: manager)
    before = manager.path.read_bytes()
    dispatcher = server(tmp_path)
    try:
        out, failed = call(dispatcher, "compute_up", resume=handle)
        assert failed and out["next"]["tool"] == "compute_list"
        assert manager.path.read_bytes() == before
    finally:
        dispatcher.close()


@pytest.mark.parametrize("words", [["guest", "status"], ["repair"], ["unsaved"]])
def test_named_noncompute_lease_gives_a_management_step(tmp_path, capsys, monkeypatch, words):
    from dot_bridge import cli, compute_maintenance

    monkeypatch.setattr(compute_maintenance, "ensure_for_leases", lambda _: None)
    handle = next(iter(restore_home(tmp_path, "0.1.20")))
    code = cli.main(["--codex-home", str(tmp_path), "--json", "compute", *words, handle])
    report = json.loads(capsys.readouterr().out)
    assert code == 1 and "compute list" in json.dumps(report)
