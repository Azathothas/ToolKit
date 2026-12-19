# SPDX-License-Identifier: 0BSD
"""R2: tool set compute. An MCP-only client with no shell drives compute and env access against the fakes."""

import gzip
import hashlib
import json
import shlex
import subprocess
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_lifecycle import collection, zip_bytes
from test_compute_routes import admitted_row
from test_qa_blind_fixes import make_bundle
from test_w3_c import Compute

from dot_bridge import cloud_worker_env as cloud
from dot_bridge import compute_admission as admission
from dot_bridge import compute_calls, compute_lifecycle, compute_maintenance, doc_audit, mcp_compute, mcp_stdio
from dot_bridge import compute_draft as compute
from dot_bridge import compute_session as session
from dot_bridge.profiles import resolve_profile

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def options(monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")


class Guest:
    """The lease's sshd: runs the remote command of each captured OpenSSH process over an in-memory disk."""

    def __init__(self):
        self.fs = {}
        self.calls = []
        self.corrupt = None

    def run(self, argv, **kw):
        assert kw.get("capture_output") and kw.get("timeout") and "tty" not in kw
        command = shlex.split(argv[-1])
        self.calls.append(command)
        if command[:2] == ["sh", "-c"] and command[2] == compute_calls.PUSH_PROGRAM:
            dest, want, _mode = command[4:7]
            data = kw["input"] + (b"!" if self.corrupt == "push" else b"")
            got = hashlib.sha256(data).hexdigest()
            receipt = f"dot_bridge-sha256 {got}\n".encode()
            if got != want:
                return subprocess.CompletedProcess(argv, 86, receipt, b"")
            self.fs[dest] = data
            return subprocess.CompletedProcess(argv, 0, receipt, b"")
        if command[:2] == ["sh", "-c"] and command[2] == compute_calls.PULL_PROGRAM:
            src = command[4]
            if src not in self.fs:
                return subprocess.CompletedProcess(argv, 88, b"", b"")
            data = self.fs[src]
            receipt = f"dot_bridge-sha256 {hashlib.sha256(data).hexdigest()} {len(data)}\n".encode()
            sent = data[:-1] + b"?" if self.corrupt == "pull" else data
            return subprocess.CompletedProcess(argv, 0, sent, receipt)
        if command == ["uname", "-a"]:
            return subprocess.CompletedProcess(argv, 0, b"Linux 4v28g53d-draft-20261219000000000 x86_64\n", b"")
        return subprocess.CompletedProcess(argv, 0, b"", b"")


def ready_lease(f, monkeypatch):
    """The saved lease and its synthetic service, as in test_existing_plain_publication_selects_bound_relay."""
    script = gzip.decompress((FIXTURES / "compute-plain-9cdc862.sh.gz").read_bytes()).decode()
    f.cfg["install_script"] = script
    f.cfg["name"] = cloud.COMPUTE_CONFIG_NAME
    f.row["compute"]["publication"]["recipe"] = hashlib.sha256(script.encode()).hexdigest()
    f.row["compute"]["publication"]["name"] = cloud.COMPUTE_CONFIG_NAME
    f.m._store(HANDLE, f.row)
    compute.access(f.m, HANDLE, f.row)
    row = admitted_row(f)
    monkeypatch.setattr(compute_maintenance, "spawn", lambda _: None)
    f.m.asb.unary.return_value = {
        "spec": {"installScript": script, "leaseExpiresAt": {"seconds": int(row["compute"]["grant"])}}
    }
    monkeypatch.setattr(session, "setup", lambda manager, handle, record: compute.access(manager, handle, record))
    monkeypatch.setattr(admission, "certification", lambda *args: True)
    monkeypatch.setattr(admission, "live_proof", lambda *args: ({"boot_id": "boot-1"}, row["compute"]["grant"]))
    monkeypatch.setattr(session.compute_keys, "binary", lambda name: name)
    monkeypatch.setattr(session.compute_keys, "read_pins", lambda directory: {HANDLE: None})
    monkeypatch.setattr(session.compute_keys, "directory", lambda *a, **k: nullcontext(SimpleNamespace(path=f.m.home)))
    # The guest's identity probe through the exec channel (the fixture's service answers every command alike).
    monkeypatch.setattr(session, "identity", lambda *a: {"boot_id": "boot-1"})
    guest = Guest()
    monkeypatch.setattr(session.subprocess, "run", guest.run)
    # The allocation itself: the service fake already holds the draft this call creates.
    allocated = []

    def start(**kwargs):
        assert kwargs["draft"] is True and kwargs["compute_config"] == cloud.COMPUTE_CONFIG_NAME
        allocated.append(kwargs["compute_request"])
        return {"worker": HANDLE}

    monkeypatch.setattr(f.m, "start", start)
    monkeypatch.setattr(mcp_compute, "environments", lambda dispatcher, ctx: f.m)
    return guest, allocated


def server(home, *, tool_set="compute", root=None, destructive=True, bundle=None):
    root = root or home / "files"
    root.mkdir(exist_ok=True)
    return mcp_stdio.McpDispatcher(
        resolve_profile(codex_home=home),
        tool_set=tool_set,
        allowed_file_root=root,
        enable_destructive_tools=destructive,
        client_factory=(lambda _: bundle) if bundle else None,
    )


def call(dispatcher, name, *, http=False, scope="", **arguments):
    packet = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    if http:
        reply = dispatcher.handle_message(
            packet, profile_override=dispatcher.profile_ctx, http_client=("client", "1"), scope=scope
        )
    else:
        reply = dispatcher.handle_message(packet)
    assert "result" in reply, reply
    result = reply["result"]
    return result["structuredContent"], result["isError"]


def test_mcp_only_client_runs_the_compute_flow(lease, monkeypatch):  # noqa: F811
    f = lease
    guest, allocated = ready_lease(f, monkeypatch)
    d = server(f.m.home)
    root = f.m.home / "files"
    try:
        init = d.handle_message({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})["result"]
        assert init["instructions"] == mcp_compute.INSTRUCTIONS
        names = [
            t["name"] for t in d.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        ]
        assert set(mcp_compute.TOOLS) <= set(names) and set(mcp_compute.ENV_PARITY) <= set(names)
        assert not [n for n in names if not n.startswith(("compute_", "env_"))]

        up, failed = call(d, "compute_up", ttl="2h", plain=True)
        assert not failed and up["state"] == "ready" and up["handle"] == HANDLE, up
        assert allocated[0]["ttl_seconds"] == 7200
        assert "profile" not in up and not any(k.endswith("_argv") for k in up)
        assert up["next"] == {"tool": "compute_exec", "arguments": {"lease": HANDLE}}
        assert all(isinstance(v, bool) for v in up["checks"].values())

        ran, failed = call(d, "compute_exec", lease=HANDLE, argv=["uname", "-a"])
        assert not failed and ran["exit_code"] == 0 and ran["stdout"].startswith("Linux ")
        assert ran["handle"] == HANDLE

        payload = bytes(range(256)) * 300
        (root / "input.bin").write_bytes(payload)
        pushed, failed = call(d, "compute_push", lease=HANDLE, local="input.bin", remote="work/in.bin")
        digest = hashlib.sha256(payload).hexdigest()
        assert not failed and pushed["verified"] and pushed["local_sha256"] == pushed["remote_sha256"] == digest
        assert guest.fs["work/in.bin"] == payload

        guest.fs["work/out.bin"] = payload[::-1]
        pulled, failed = call(d, "compute_pull", lease=HANDLE, remote="work/out.bin", local="output.bin")
        assert not failed and pulled["verified"] and pulled["local_sha256"] == pulled["remote_sha256"]
        assert (root / "output.bin").read_bytes() == payload[::-1]
        assert pulled["sha256"] == hashlib.sha256(payload[::-1]).hexdigest()

        status, failed = call(d, "compute_status", lease=HANDLE)
        assert not failed and status["handle"] == HANDLE and status["exit_code"] == 0

        collection(f, zip_bytes())
        monkeypatch.setattr(f.m, "_wait", lambda *a, **kw: {"phase": "deleted"})
        down, failed = call(d, "compute_down", lease=HANDLE)
        assert not failed and down["state"] == "released" and down["retirement"]["lease_absent"], down
        assert f.m.record(HANDLE) is None

        listing, failed = call(d, "compute_list", offline=True)
        assert not failed and not [r for r in listing["resources"] if r.get("name") == HANDLE]
        again, failed = call(d, "compute_status", lease=HANDLE)
        assert again["state"] == "observed" and again["reason"] == "no_active_record"
    finally:
        d.close()


def test_compute_tools_call_the_cli_code_paths(monkeypatch, tmp_path):
    seen = []

    def record(name, result=({"schema": "compute/1", "state": "ready", "handle": HANDLE}, 0)):
        def fn(*args, **kwargs):
            seen.append((name, args, kwargs))
            return result

        return fn

    monkeypatch.setattr(admission, "launch", record("launch"))
    monkeypatch.setattr(compute_lifecycle, "command", record("command"))
    monkeypatch.setattr(compute_lifecycle, "down", record("down"))
    manager = SimpleNamespace(home=tmp_path, backend=Mock(), asb=Mock())
    monkeypatch.setattr(mcp_compute, "environments", lambda dispatcher, ctx: manager)
    d = server(tmp_path)
    try:
        call(d, "compute_up", tailnet="persistent", ram_percent=80, outputs=["out"])
        call(d, "compute_status", lease="dev.dbr")
        call(d, "compute_down", lease=HANDLE)
    finally:
        d.close()
    launch = seen[0][1][1]
    assert seen[0][0] == "launch" and launch.persistent_tailnet is True and launch.output == ["out"]
    assert launch.ttl == "2h" and launch.route == "auto" and launch.plain is False and launch.resume is None
    assert seen[1][0] == "command" and seen[1][1][1:] == ("status", "dev.dbr")
    assert seen[2][0] == "down" and seen[2][1][1] == HANDLE and callable(seen[2][1][2])


def test_compute_extend_reports_not_built_until_r4(monkeypatch, tmp_path):
    manager = SimpleNamespace(home=tmp_path)
    monkeypatch.setattr(mcp_compute, "environments", lambda dispatcher, ctx: manager)
    monkeypatch.delattr(compute_lifecycle, "compute_extend", raising=False)
    d = server(tmp_path)
    try:
        out, failed = call(d, "compute_extend", lease=HANDLE, ttl="90m")
        assert failed and out["reason"] == out["code"] == "compute_not_built"
        assert out["state"] == "refused" and out["error_class"] == "definitive_refusal"
        hook = Mock(return_value=({"schema": "compute/1", "state": "ready", "handle": HANDLE}, 0))
        monkeypatch.setattr(compute_lifecycle, "compute_extend", hook, raising=False)
        out, failed = call(d, "compute_extend", lease=HANDLE, ttl="90m")
        assert not failed and out["state"] == "ready"
        hook.assert_called_once_with(manager, HANDLE, "90m")
    finally:
        d.close()


def test_refusals(lease, monkeypatch):  # noqa: F811
    f = lease
    guest, _ = ready_lease(f, monkeypatch)
    root = f.m.home / "files"
    d = server(f.m.home)
    try:
        # Admission refused: the CLI's refusal report, with its reason as the error code, and no SSH process.
        row = f.m.record(HANDLE)
        row["compute"]["admission"] = "incomplete"
        f.m._store(HANDLE, row)
        out, failed = call(d, "compute_exec", lease=HANDLE, argv=["true"])
        assert failed and out["state"] == "refused" and out["code"] == out["reason"]
        assert out["next"] == {"tool": "compute_up", "arguments": {"resume": HANDLE}} and not guest.calls
        row["compute"]["admission"] = "admitted"
        f.m._store(HANDLE, row)

        # An unknown lease.
        unknown = "env-" + "b" * 32
        out, failed = call(d, "compute_exec", lease=unknown, argv=["true"])
        assert failed and out["state"] == "refused" and out["handle"] == unknown
        out, failed = call(d, "compute_exec", lease="nosuch.dbr", argv=["true"])
        assert failed and out["state"] == "refused"

        # sha256 mismatch both ways: nothing is kept on either side.
        (root / "in.txt").write_bytes(b"data")
        guest.corrupt = "push"
        out, failed = call(d, "compute_push", lease=HANDLE, local="in.txt", remote="work/in.txt")
        assert failed and out["code"] == "env_integrity" and "work/in.txt" not in guest.fs
        guest.corrupt = "pull"
        guest.fs["work/out.txt"] = b"result"
        out, failed = call(d, "compute_pull", lease=HANDLE, remote="work/out.txt", local="out.txt")
        assert failed and out["code"] == "env_integrity" and not (root / "out.txt").exists()
        guest.corrupt = None

        # Local paths stay under the file root; the container's platform state is never written.
        out, failed = call(d, "compute_push", lease=HANDLE, local="../escape", remote="x")
        assert failed and out["code"] == "validation_error"
        out, failed = call(d, "compute_push", lease=HANDLE, local="in.txt", remote="~/.codex/auth.json")
        assert failed and "platform state" in out["error"]
        (root / "exists.txt").write_bytes(b"keep")
        out, failed = call(d, "compute_pull", lease=HANDLE, remote="work/out.txt", local="exists.txt")
        assert failed and out["code"] == "validation_error" and (root / "exists.txt").read_bytes() == b"keep"
        out, failed = call(d, "compute_pull", lease=HANDLE, remote="missing", local="new.txt")
        assert failed and out["code"] == "file_not_found"
    finally:
        d.close()


def test_destructive_tools_over_http_need_the_opt_in(lease, monkeypatch):  # noqa: F811
    f = lease
    guest, _ = ready_lease(f, monkeypatch)
    d = server(f.m.home, destructive=False)
    try:
        for name, args in (
            ("compute_up", {}),
            ("compute_exec", {"lease": HANDLE, "argv": ["true"]}),
            ("compute_push", {"lease": HANDLE, "local": "a", "remote": "b"}),
            ("compute_pull", {"lease": HANDLE, "remote": "b", "local": "a"}),
            ("compute_extend", {"lease": HANDLE, "ttl": "1h"}),
            ("compute_down", {"lease": HANDLE}),
            ("env_push", {"worker": HANDLE, "local": "a", "remote": "b"}),
            ("env_pull", {"worker": HANDLE, "remote": "b", "local": "a"}),
        ):
            out, failed = call(d, name, http=True, scope="s1", **args)
            assert failed and out["code"] == "destructive_tool_disabled", name
            assert "--mcp-tool-set compute` with --enable-destructive-tools" in out["error"]
        assert not guest.calls and f.m.record(HANDLE)
        # Reads stay available.
        out, failed = call(d, "compute_list", http=True, scope="s1", offline=True)
        assert not failed and out["resources"] == [] and out["hidden_count"] >= 1
    finally:
        d.close()


def test_http_sessions_reach_only_their_own_leases(lease, monkeypatch):  # noqa: F811
    f = lease
    guest, _ = ready_lease(f, monkeypatch)
    d = server(f.m.home)
    try:
        out, failed = call(d, "compute_exec", http=True, scope="s1", lease=HANDLE, argv=["true"])
        assert failed and out["code"] == "unknown_id" and not guest.calls
        up, failed = call(d, "compute_up", http=True, scope="s1", plain=True)
        assert not failed and up["handle"] == HANDLE
        out, failed = call(d, "compute_exec", http=True, scope="s1", lease=HANDLE, argv=["uname", "-a"])
        assert not failed and out["exit_code"] == 0
        out, failed = call(d, "compute_exec", http=True, scope="s2", lease=HANDLE, argv=["true"])
        assert failed and out["code"] == "unknown_id"
        listing, _ = call(d, "compute_list", http=True, scope="s1", offline=True)
        assert [r["name"] for r in listing["resources"]] == [HANDLE]
        assert "action_argv" not in json.dumps(listing) and str(f.m.home) not in json.dumps(listing)
    finally:
        d.close()


def test_env_parity_flow_on_a_draft_lease(tmp_path):
    upstream = Compute()
    bundle = make_bundle(upstream)
    d = server(tmp_path, bundle=bundle)
    root = tmp_path / "files"
    try:
        handle, failed = call(d, "env_start", draft=True)
        handle = handle["worker"]
        assert not failed and handle.startswith("env-")
        ran, failed = call(d, "env_exec", worker=handle, argv=["uname", "-a"])
        assert not failed
        (root / "input.txt").write_bytes(b"payload\n")
        pushed, failed = call(d, "env_push", worker=handle, local="input.txt", remote="/workspace/in.txt")
        assert not failed and pushed["sha256"] == hashlib.sha256(b"payload\n").hexdigest()
        listed, failed = call(d, "env_ls", worker=handle, path="/workspace")
        assert not failed and listed["count"] >= 1
        pulled, failed = call(d, "env_pull", worker=handle, remote="/workspace/in.txt", local="output.txt")
        assert not failed and pulled["sha256"] == pushed["sha256"]
        assert (root / "output.txt").read_bytes() == b"payload\n"
        info, failed = call(d, "env_info", worker=handle)
        assert not failed and info["target"]
        history, failed = call(d, "env_history", limit=5)
        assert not failed and [e["verb"] for e in history["entries"]][-1] in ("info", "pull")
        stopped, failed = call(d, "env_stop", worker=handle)
        assert not failed and stopped["phase"] == "deleted"
        out, failed = call(d, "env_exec", worker="review", argv=["true"])
        assert failed and out["code"] == "validation_error" and "tool set compute" in out["error"]
    finally:
        d.close()
    assert upstream.discards == ["owned"]


def test_tool_list_budgets():
    expected = json.loads(doc_audit.CONTRACT.read_text(encoding="utf8"))["tool_list_bytes"]
    sizes = doc_audit.tool_list_sizes()
    # The default agents list must not grow.
    assert sizes["stdio/agents"] <= expected["stdio/agents"] <= 8022
    assert sizes["http/agents"] <= expected["http/agents"] <= 8040
    assert sizes["stdio/compute"] <= expected["stdio/compute"]
    assert sizes["http/compute"] <= expected["http/compute"]
    doc_audit.tool_list_budgets({"tool_list_bytes": expected})
    with pytest.raises(ValueError, match="over its budget"):
        doc_audit.tool_list_budgets({"tool_list_bytes": {**expected, "stdio/compute": sizes["stdio/compute"] - 1}})


def test_next_call_mapping():
    pre = ["dot_bridge", "--codex-home", "/home/u/.codex", "compute"]
    assert mcp_compute.next_call(pre + ["ls"]) == {"tool": "compute_list", "arguments": {}}
    assert mcp_compute.next_call(pre + ["up", "--resume", HANDLE]) == {
        "tool": "compute_up",
        "arguments": {"resume": HANDLE},
    }
    assert mcp_compute.next_call(pre + ["checkpoint", HANDLE]) == {"command": f"dot_bridge compute checkpoint {HANDLE}"}
    assert mcp_compute.next_call(pre[:3] + ["cloudenv", "update"]) == {"command": "dot_bridge cloudenv update"}
