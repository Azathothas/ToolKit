# SPDX-License-Identifier: 0BSD
import json
import time
from unittest.mock import Mock

import pytest
from filelock import FileLock
from test_operator_helpers import worker_result

from dot_bridge import acceptance, gateway, install_mcp, mcp_probe
from dot_bridge.cli import main
from dot_bridge.doctor import source_discovery
from dot_bridge.worker_plane import SOURCE_TTL_S, WorkerPool, WorkerSource


def test_install_preview_groups_only_moving_homes(tmp_path, capsys):
    dest = tmp_path / "bin"
    old = tmp_path / "old checkout"
    current = install_mcp.project_root()
    args = ["install", "--json", "--dest", str(dest), "--dry-run"]
    plan = {}
    for name, root in [("a", old), ("b", old), ("c", current)]:
        home = tmp_path / name
        home.mkdir()
        command = json.dumps(install_mcp.launcher_command(root=root))
        (home / "config.toml").write_text(f"[mcp_servers.dot_bridge]\ncommand = {command}\n")
        plan[str(home)] = False
    args.extend(["--setup-plan", json.dumps(plan)])
    assert main(args) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["checkout_moves"] == [{"source": str(old), "destination": str(current), "count": 2}]
    assert not dest.exists()


def test_doctor_requires_managed_lease_without_gateway(tmp_path, capsys, monkeypatch):
    root = tmp_path / ".dot_bridge"
    root.mkdir()
    registry = tmp_path / "profiles.json"
    entry = {"codexHomeDir": str(tmp_path), "gateway": None}
    registry.write_text(json.dumps({"profiles": {"sample": entry}}))
    monkeypatch.setenv("CG_PROFILES_CONFIG", str(registry))
    (root / "managed.json").write_text(json.dumps(dict(port=24862, mode="worker", instance="a" * 32)))
    monkeypatch.setattr(gateway, "_probe", Mock(side_effect=AssertionError("Unexpected probe")))

    def issues():
        main(["doctor", "--profile", "sample", "--json"])
        return " ".join(json.loads(capsys.readouterr().out)["issues"])

    assert "gateway stop" not in issues()
    with FileLock(root / "gateway.owner"):
        assert main(["--codex-home", str(tmp_path), "gateway", "status", "--owner-only", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == {"running": True, "port": 24862}
        message = issues()
        assert "24862" in message and "gateway stop" in message
        entry["gateway"] = {"port": 24862}
        registry.write_text(json.dumps({"profiles": {"sample": entry}}))
        assert "gateway stop" not in issues()


def test_doctor_recognizes_a_cache_from_another_source_selection(tmp_path, monkeypatch):
    now = time.time()
    writer = WorkerPool(tmp_path, None, None, source_originators=("orbit_cca",), diagnostics_only=True)
    writer._save_source_cache([WorkerSource("source", "orbit_cca", 1, None)], now)
    reader = WorkerPool(tmp_path, None, None, diagnostics_only=True)
    assert reader._load_source_cache(now, allow_stale=True) is None
    status = source_discovery(tmp_path, None)
    assert (status["state"], status["severity"]) == ("different_originators", "info")

    monkeypatch.setattr("dot_bridge.wire.value", lambda _: ["orbit_cca"])
    assert source_discovery(tmp_path, None)["state"] == "fresh"

    path = writer._source_cache_path()
    data = json.loads(path.read_bytes())
    data["sources"] = [{"turn_count": "broken"}]
    path.write_text(json.dumps(data))
    assert source_discovery(tmp_path, None)["state"] == "invalid"


def test_profile_source_cache_and_scan_severity(tmp_path, capsys):
    assert source_discovery(tmp_path, None)["state"] == "missing"
    pool = WorkerPool(tmp_path, None, None, diagnostics_only=True)
    sources = [WorkerSource("private-source", "orbit_cca", 1, None)]
    pool._save_source_cache(sources, time.time())
    assert source_discovery(tmp_path, None)["severity"] == "ok"
    pool._save_source_cache(sources, time.time() - SOURCE_TTL_S - 1)
    main(["doctor", "--codex-home", str(tmp_path), "--json"])
    report = json.loads(capsys.readouterr().out)
    status = report["worker_source_discovery"]
    assert status["state"] == "stale" and status["severity"] == "warning" and status["count"] == 1
    assert "private-source" not in json.dumps(status)
    assert any("source cache is stale" in line for line in report["advisories"])
    scan = {"degraded": True, "stale_reason": "scan_empty", "sources_stale": True}
    live = {"scan": scan, "source_count": 1}
    assert source_discovery(tmp_path, live)["reasons"] == ["scan_empty"]
    assert source_discovery(tmp_path, live)["severity"] == "warning"
    scan["degraded"] = False  # Expected parentless seed.
    assert source_discovery(tmp_path, live)["severity"] == "ok"


@pytest.mark.parametrize(
    ("override", "actual", "source", "ok"),
    [
        (None, "xhigh", "server default", True),
        (None, "high", "server default", False),
        (None, "xhigh", "requested", False),
        ("low", "low", "requested", True),
    ],
)
def test_acceptance_checks_server_effort(tmp_path, monkeypatch, override, actual, source, ok):
    (tmp_path / "config.toml").write_text(
        'model = "alpha"\nmodel_reasoning_effort = "high"\n'
        '[mcp_servers.dot_bridge]\nargs = ["mcp", "--default-effort", "xhigh"]\n'
    )
    spawns = []

    def request(method, params, **kwargs):
        if method == "initialize":
            return {"protocolVersion": "2025-06-18"}
        if method == "tools/list":
            return {"tools": [{"name": name} for name in mcp_probe._AGENT_TOOLS]}
        args = params["arguments"]
        if params["name"] == "worker_spawn":
            spawns.append(args)
            row = dict(name=args["name"], turn=1, status="running", model="alpha", effort=actual, effort_source=source)
            return {"structuredContent": row}
        if params["name"] == "worker_wait":
            return {"structuredContent": {"ready": [dict(name=args["names"][0], turn=1, status="completed")]}}
        if params["name"] == "worker_result":
            marker = args["name"].removeprefix("acceptance-")
            marker = f"=== FILE: probe.txt ===\n{marker}\n=== END FILE ==="
            row = worker_result(args["name"], "alpha", actual, marker=marker)
            return {"content": [{"text": marker}], "structuredContent": row}
        assert params["name"] == "worker_close"
        return {}

    rpc = Mock(return_value=Mock(request=request))
    monkeypatch.setattr(acceptance, "StdioRpc", rpc)
    monkeypatch.setattr(acceptance, "ACCEPTANCE_ROOT", tmp_path / "work")
    result = acceptance.run_acceptance(tmp_path, clients="mcp", live=True, effort=override)
    assert rpc.call_args.args[0][-2:] == ["--default-effort", "xhigh"]
    assert spawns[0].get("effort") == override
    if not override:
        assert "effort" not in spawns[0]
    assert result["ok"] is ok
    if ok:
        assert result["effort"] == result["mcp_effort"] == actual
        assert result["mcp_effort_source"] == source
    else:
        assert result["mcp_effort"] is None
