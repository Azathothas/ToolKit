# SPDX-License-Identifier: 0BSD
"""R2: tool set compute. An MCP-only client with no shell drives compute and env access against the fakes."""

import gzip
import hashlib
import json
import os
import shlex
import subprocess
import threading
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dot_bridge.errors import ValidationError
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_extend import running  # noqa: F401
from test_compute_lifecycle import collection, spec, zip_bytes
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


class FakeProc:
    """An OpenSSH process over real pipes: the guest reads stdin to its end, then writes stdout and stderr."""

    def __init__(self, handler, argv, stdin):
        ro, wo = os.pipe()
        re_, we = os.pipe()
        self.stdout, self.stderr = open(ro, "rb"), open(re_, "rb")  # noqa: SIM115 - pipe ends live as long as the process
        out, err = open(wo, "wb"), open(we, "wb")  # noqa: SIM115 - pipe ends live as long as the process
        source = None
        self.stdin = None
        if stdin == subprocess.PIPE:
            ri, wi = os.pipe()
            self.stdin, source = open(wi, "wb"), open(ri, "rb")  # noqa: SIM115 - pipe ends live as long as the process
        self.returncode, self.killed, self.done = None, False, threading.Event()

        def work():
            data = source.read() if source else b""
            if source:
                source.close()
            code, stdout, stderr = handler(argv, data)
            try:
                out.write(stdout)
                out.close()
                err.write(stderr)
                err.close()
            except OSError:
                pass
            if self.returncode is None:
                self.returncode = code
            self.done.set()

        threading.Thread(target=work, daemon=True).start()

    def wait(self, timeout=None):
        self.done.wait(timeout)
        return self.returncode

    def kill(self):
        self.killed = True


class Guest:
    """The lease's sshd: runs the remote command of each captured OpenSSH process over an in-memory disk."""

    def __init__(self):
        self.fs = {}
        self.calls = []
        self.stdin = []
        self.corrupt = None
        self.extra = None

    @contextmanager
    def spawn(self, argv, env, stdin):
        self.stdin.append(stdin)
        proc = FakeProc(self.handle, argv, stdin)
        yield proc, proc.kill

    def handle(self, argv, data):
        command = shlex.split(argv[-1])
        self.calls.append(command)
        if command[:2] == ["sh", "-c"] and command[2] == compute_calls.PUSH_PROGRAM:
            dest, want, _mode = command[4:7]
            data += b"!" if self.corrupt == "push" else b""
            got = hashlib.sha256(data).hexdigest()
            receipt = f"dot_bridge-sha256 {got}\n".encode()
            if got != want:
                return 86, receipt, b""
            self.fs[dest] = data
            return 0, receipt, b""
        if command[:2] == ["sh", "-c"] and command[2] == compute_calls.PULL_PROGRAM:
            src = command[4]
            if src not in self.fs:
                return 88, b"", b""
            data = self.fs[src]
            receipt = f"dot_bridge-sha256 {hashlib.sha256(data).hexdigest()} {len(data)}\n".encode()
            sent = data[:-1] + b"?" if self.corrupt == "pull" else data
            return 0, sent, receipt
        if self.extra:
            return self.extra(command, data)
        if command == ["uname", "-a"]:
            return 0, b"Linux 4v28g53d-draft-20261219000000000 x86_64\n", b""
        return 0, b"", b""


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
    for reader in ("identity", "read_identity"):  # before a login, and before the final copy
        monkeypatch.setattr(session, reader, lambda *a: {"boot_id": "boot-1"})
    guest = Guest()
    monkeypatch.setattr(compute_calls, "_spawn", guest.spawn, raising=False)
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


def scope(session, principal="client"):
    """An HTTP session scope as the transport builds it: [principal id, Mcp-Session-Id]."""
    return json.dumps([principal, session])


def call(dispatcher, tool_name, *, http=False, scope="", **arguments):
    packet = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool_name, "arguments": arguments}}
    if http:
        reply = dispatcher.handle_message(
            packet, profile_override=dispatcher.profile_ctx, http_client=("client", "1"), scope=scope
        )
    else:
        reply = dispatcher.handle_message(packet)
    assert "result" in reply, reply
    result = reply["result"]
    return result["structuredContent"], result["isError"]


def test_an_agent_that_uses_a_spare_machine_keeps_it(lease, monkeypatch):  # noqa: F811
    ready_lease(lease, monkeypatch)
    d = server(lease.m.home)

    def mark():
        row = lease.m.record(HANDLE)
        row["compute"]["fleet"] = "work-1"
        lease.m._store(HANDLE, row)

    try:
        mark()
        call(d, "compute_status", lease=HANDLE)
        assert lease.m.record(HANDLE)["compute"]["fleet"] == "work-1"  # A look is no use.
        out, failed = call(d, "compute_exec", lease=HANDLE, argv=["uname", "-a"])
        assert not failed, out
        assert "fleet" not in lease.m.record(HANDLE)["compute"]
        mark()
        call(d, "compute_extend", lease=HANDLE, keep="48h")
        assert "fleet" not in lease.m.record(HANDLE)["compute"]
    finally:
        d.close()


def test_mcp_only_client_runs_the_compute_flow(lease, monkeypatch):  # noqa: F811
    f = lease
    guest, allocated = ready_lease(f, monkeypatch)
    d = server(f.m.home)
    root = f.m.home / "files"
    try:
        init = d.handle_message({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})["result"]
        assert init["instructions"] == mcp_compute.INSTRUCTIONS
        listed = d.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        names = [t["name"] for t in listed]
        info = next(t for t in listed if t["name"] == "env_info")
        assert "compute_up" in info["description"] and "guest" in info["description"]
        assert set(mcp_compute.TOOLS) <= set(names) and set(mcp_compute.ENV_PARITY) <= set(names)
        assert not [n for n in names if not n.startswith(("compute_", "env_"))]

        up, failed = call(d, "compute_up", ttl="2h", plain=True)
        assert not failed and up["state"] == "ready" and up["handle"] == HANDLE, up
        assert allocated[0]["ttl_seconds"] == 7200
        assert "profile" not in up and not any(k.endswith("_argv") for k in up)
        # The CLI's next step is an interactive `compute ssh`; the MCP form names the input it still needs.
        assert up["next"] == {
            "tool": "compute_exec",
            "arguments": {"lease": HANDLE, "route": "auto"},
            "missing": ["argv"],
        }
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
        assert status["holder"] == dict(handle=HANDLE, kind="draft", profile="current")

        collection(f, zip_bytes())
        monkeypatch.setattr(f.m, "_wait", lambda *a, **kw: {"phase": "deleted"})
        down, failed = call(d, "compute_down", lease=HANDLE)
        # This machine gives every command the same answer, so nobody can tell what is on it.
        assert failed and (down["reason"], down["cause"]) == ("unsaved_unknown", "search_failed")
        down, failed = call(d, "compute_down", lease=HANDLE, yes=True)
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
    manager = SimpleNamespace(home=tmp_path, backend=Mock(), asb=Mock(), records=lambda **_: {}, record=lambda _: None)
    monkeypatch.setattr(mcp_compute, "environments", lambda dispatcher, ctx: manager)
    d = server(tmp_path)
    try:
        call(d, "compute_up", tailnet="persistent", ram_percent=80, outputs=["out"], via="warp", no_fallback=True)
        call(d, "compute_status", lease="dev.dbr")
        call(d, "compute_down", lease=HANDLE)
    finally:
        d.close()
    launch = seen[0][1][1]
    assert seen[0][0] == "launch" and launch.persistent_tailnet is True and launch.output == ["out"]
    assert launch.via == "warp" and launch.no_fallback is True
    assert launch.ttl == "2h" and launch.route == "auto" and launch.plain is False and launch.resume is None
    assert seen[1][0] == "command" and seen[1][1][1:] == ("status", "dev.dbr")
    assert seen[2][0] == "down" and seen[2][1][1] == HANDLE and callable(seen[2][1][2])


def test_compute_extend_runs_compute_extend_for_sufficient_and_short_grants(running, monkeypatch):  # noqa: F811
    """C12b: compute_extend is `compute extend`. A sufficient grant succeeds; a short grant is an MCP error with the
    effective deadline and a compute_checkpoint next step."""
    m, row = running.m, running.row
    monkeypatch.setattr(mcp_compute, "environments", lambda dispatcher, ctx: m)
    d = server(m.home)
    try:
        m.asb.unary.side_effect = None
        m.asb.unary.return_value = spec(row, 2000)
        out, failed = call(d, "compute_extend", lease="dev", ttl="1m")
        assert not failed and out["reason"] == "lease_extended" and out["expires_at"] == compute_lifecycle.utc(2000)
        m.asb.unary.return_value = None
        m.asb.unary.side_effect = [spec(row, 1600), {}, spec(row, 1700)]
        out, failed = call(d, "compute_extend", lease=HANDLE, ttl="30m")
        assert failed and out["code"] == out["error_code"] == "short_grant" and out["exit_code"] == 1
        assert out["expires_at"] == compute_lifecycle.utc(1700) and compute_lifecycle.utc(1700) in out["error"]
        assert out["requested_expires_at"] == compute_lifecycle.utc(2900)
        assert out["next"] == {"tool": "compute_checkpoint", "arguments": {"lease": HANDLE}}
        assert "compute_checkpoint" in out["error"]
    finally:
        d.close()


def test_checkpoint_and_reap_call_the_cli_code_paths(monkeypatch, tmp_path):
    seen = []

    def command(manager, action, handle, *, dry_run=False, visible=None):
        seen.append((action, handle, dry_run))
        return {"schema": "compute/1", "state": "observed", "handle": handle, "reason": "would_recheck"}, 0

    monkeypatch.setattr(compute_lifecycle, "command", command)
    manager = SimpleNamespace(home=tmp_path, backend=Mock(), asb=Mock(), records=lambda **_: {}, record=lambda _: None)
    monkeypatch.setattr(mcp_compute, "environments", lambda dispatcher, ctx: manager)
    d = server(tmp_path)
    try:
        assert not call(d, "compute_checkpoint", lease=HANDLE)[1]
        assert not call(d, "compute_reap", lease=HANDLE, dry_run=True)[1]
        assert not call(d, "compute_reap")[1]
        out, failed = call(d, "compute_reap", http=True, scope=scope("s1"))
        assert failed and out["code"] == "validation_error"
    finally:
        d.close()
    assert seen == [("checkpoint", HANDLE, False), ("reap", HANDLE, True), ("reap", None, False)]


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
            ("compute_job", {"lease": HANDLE, "action": "start", "argv": ["true"]}),
            ("compute_push", {"lease": HANDLE, "local": "a", "remote": "b"}),
            ("compute_pull", {"lease": HANDLE, "remote": "b", "local": "a"}),
            ("compute_extend", {"lease": HANDLE, "ttl": "1h"}),
            ("compute_down", {"lease": HANDLE}),
            ("env_push", {"worker": HANDLE, "local": "a", "remote": "b"}),
            ("env_pull", {"worker": HANDLE, "remote": "b", "local": "a"}),
        ):
            out, failed = call(d, name, http=True, scope=scope("s1"), **args)
            assert failed and out["code"] == "destructive_tool_disabled", name
            assert "dot_bridge" not in out["error"] and "operator" in out["error"]
            assert "compute" in out["error"] and "--enable-destructive-tools" in out["error"]
        assert not guest.calls and f.m.record(HANDLE)
        # Reads stay available.
        out, failed = call(d, "compute_list", http=True, scope=scope("s1"), offline=True)
        assert not failed and out["resources"] == [] and out["hidden_count"] >= 1
    finally:
        d.close()


def test_http_sessions_reach_only_their_own_leases(lease, monkeypatch):  # noqa: F811
    f = lease
    guest, _ = ready_lease(f, monkeypatch)
    d = server(f.m.home)
    try:
        out, failed = call(d, "compute_exec", http=True, scope=scope("s1"), lease=HANDLE, argv=["true"])
        assert failed and out["code"] == "unknown_id" and not guest.calls
        up, failed = call(d, "compute_up", http=True, scope=scope("s1"), plain=True)
        assert not failed and up["handle"] == HANDLE
        out, failed = call(d, "compute_exec", http=True, scope=scope("s1"), lease=HANDLE, argv=["uname", "-a"])
        assert not failed and out["exit_code"] == 0
        out, failed = call(d, "compute_exec", http=True, scope=scope("s2"), lease=HANDLE, argv=["true"])
        assert failed and out["code"] == "unknown_id"
        for args in (dict(action="start", argv=["true"]), dict(action="log"), dict(action="list")):
            out, failed = call(d, "compute_job", http=True, scope=scope("s2"), lease=HANDLE, **args)
            assert failed and out["code"] == "unknown_id"
        listing, _ = call(d, "compute_list", http=True, scope=scope("s1"), offline=True)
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
        for verb in ("push", "pull"):
            params = dict(local="input.txt", remote="/workspace/in.txt")
            out, failed = call(d, "compute_" + verb, lease=handle, **params)
            assert failed and out["next"] == {"tool": "env_" + verb, "arguments": {"worker": handle, **params}}
            out, failed = call(d, "env_" + verb, worker=handle, **{**params, "local": "../escape"})
            assert failed and str(root) in out["error"] and "--allowed-file-root" in out["error"]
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
        released, failed = call(d, "env_status", worker=handle)
        assert not failed and released["status"] == "released" and released["released_at"] > 0
        out, failed = call(d, "env_exec", worker="review", argv=["true"])
        assert failed and out["code"] == "validation_error" and "tool set compute" in out["error"]
    finally:
        d.close()
    assert upstream.discards == ["owned"]


def test_tool_list_budgets():
    expected = json.loads(doc_audit.CONTRACT.read_text(encoding="utf8"))["tool_list_bytes"]
    sizes = doc_audit.tool_list_sizes()
    # The default agents list must not grow.
    assert sizes["stdio/workers"] <= expected["stdio/workers"] <= 8022
    assert sizes["http/workers"] <= expected["http/workers"] <= 8040
    assert sizes["stdio/compute"] <= expected["stdio/compute"]
    assert sizes["http/compute"] <= expected["http/compute"]
    doc_audit.tool_list_budgets({"tool_list_bytes": expected})
    with pytest.raises(ValueError, match="over its budget"):
        doc_audit.tool_list_budgets({"tool_list_bytes": {**expected, "stdio/compute": sizes["stdio/compute"] - 1}})


def test_next_call_mapping():
    pre = ["dot_bridge", "--codex-home", "/home/user/.codex", "compute"]
    assert mcp_compute.next_call(pre + ["list"]) == {"tool": "compute_list", "arguments": {}}
    assert mcp_compute.next_call(pre + ["up", "--resume", HANDLE]) == {
        "tool": "compute_up",
        "arguments": {"resume": HANDLE},
    }
    assert mcp_compute.next_call(pre + ["checkpoint", HANDLE]) == {
        "tool": "compute_checkpoint",
        "arguments": {"lease": HANDLE},
    }
    assert mcp_compute.next_call(pre + ["reap", HANDLE]) == {"tool": "compute_reap", "arguments": {"lease": HANDLE}}
    assert mcp_compute.next_call(pre + ["guest", "ident", HANDLE]) == {
        "command": f"dot_bridge compute guest ident {HANDLE}"
    }
    assert mcp_compute.next_call(pre[:3] + ["configuration", "update"]) == {
        "command": "dot_bridge configuration update"
    }


# --- Review fixes (rev-r2r4.md, R2 findings) -------------------------------------------------------------------


def test_http_action_receives_the_authorized_handle(lease, monkeypatch):  # noqa: F811
    """Blocker: the name is resolved once; the action gets that checked handle, never the name to resolve again."""
    f = lease
    other = "env-" + "c" * 32
    d = server(f.m.home)
    monkeypatch.setattr(mcp_compute, "environments", lambda dispatcher, ctx: f.m)
    names = iter([HANDLE, other, other, other, other, other])
    monkeypatch.setattr(session, "resolve_handle", lambda manager, name: next(names))
    seen = []

    def record(manager, lease, *rest, **kw):
        seen.append(lease)
        return {"schema": "compute/1", "state": "observed", "handle": lease}, 0

    monkeypatch.setattr(compute_calls, "status", record)
    try:
        d._compute_owners = {HANDLE: scope("s1"), other: scope("s2")}
        out, failed = call(d, "compute_status", http=True, scope=scope("s1"), lease="dev")
        assert not failed and seen == [HANDLE] and out["handle"] == HANDLE
        assert d._compute_owners == {HANDLE: scope("s1"), other: scope("s2")}
    finally:
        d.close()


@pytest.fixture
def gateway(lease, monkeypatch):  # noqa: F811
    """Tool set compute on a real loopback HTTP gateway, with mutations enabled."""
    import httpx
    from provider_harness import TOKEN

    from dot_bridge.http_server import HttpGatewayConfig, create_http_server, parse_token_specs

    guest, allocated = ready_lease(lease, monkeypatch)
    dispatcher = server(lease.m.home)
    config = HttpGatewayConfig(
        port=0, principals=parse_token_specs([TOKEN]), log_file=lease.m.home / "access.jsonl", max_body_bytes=65536
    )
    http = create_http_server(dispatcher, config)
    thread = threading.Thread(target=http.serve_forever, args=(0.02,), daemon=True)
    thread.start()

    def client():
        return httpx.Client(
            base_url=f"http://127.0.0.1:{http.server_port}",
            timeout=30,
            trust_env=False,
            headers={"Authorization": "Bearer " + TOKEN},
        )

    try:
        yield SimpleNamespace(client=client, dispatcher=dispatcher, guest=guest, allocated=allocated, http=http)
    finally:
        http.shutdown()
        http.server_close()
        thread.join()
        dispatcher.close()


def post(client, name, **arguments):
    reply = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
    )
    assert reply.status_code == 200, reply.text
    result = reply.json()["result"]
    return result["structuredContent"], result["isError"]


def open_session(client):
    reply = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"clientInfo": {"name": "t", "version": "1"}},
        },
    )
    assert reply.json()["result"]["instructions"] == mcp_compute.INSTRUCTIONS
    client.headers["Mcp-Session-Id"] = reply.headers["Mcp-Session-Id"]


def test_real_transport_refuses_sessionless_compute_and_isolates_sessions(gateway):
    """Blocker: headerless, uninitialized requests share one empty session; compute tools refuse them."""
    with gateway.client() as first, gateway.client() as second:
        for client in (first, second):
            for name, args in (("compute_list", {"offline": True}), ("compute_up", {"plain": True})):
                out, failed = post(client, name, **args)
                assert failed and out["code"] == "session_not_found", (name, out)
            out, failed = post(client, "env_history")
            assert failed and out["code"] == "session_not_found"
        assert not gateway.allocated and not gateway.guest.calls
        open_session(first)
        up, failed = post(first, "compute_up", plain=True)
        assert not failed and up["handle"] == HANDLE
        ran, failed = post(first, "compute_exec", lease=HANDLE, argv=["uname", "-a"])
        assert not failed and ran["exit_code"] == 0
        open_session(second)
        out, failed = post(second, "compute_exec", lease=HANDLE, argv=["true"])
        assert failed and out["code"] == "unknown_id"
        listing, failed = post(second, "compute_list", offline=True)
        assert not failed and listing["resources"] == [] and listing["hidden_count"] >= 1
        del second.headers["Mcp-Session-Id"]
        second.headers["Connection"] = "close"
        out, failed = post(second, "compute_exec", lease=HANDLE, argv=["true"])
        assert failed and out["code"] in ("session_not_found", "unknown_id")


def test_http_history_and_inventory_show_only_the_session(lease, monkeypatch, tmp_path):  # noqa: F811
    """Major: no other session's audit rows, hidden handles in error maps, argv or profile paths over HTTP."""
    from dot_bridge import env_access

    f = lease
    mine, theirs = "env-" + "d" * 32, "env-" + "e" * 32
    audit = env_access.AuditLog(f.m.home)
    for worker in (mine, theirs):
        audit.record(
            dict(verb="exec", target_kind="worker", target=worker, worker_hash=env_access._sha(worker), ok=True)
        )
    d = server(f.m.home)
    try:
        d._standalone[mine] = mcp_stdio._EnvironmentLease(mine, Mock(home=f.m.home), scope("s1"))
        d._standalone[theirs] = mcp_stdio._EnvironmentLease(theirs, Mock(home=f.m.home), scope("s2"))
        history, failed = call(d, "env_history", http=True, scope=scope("s1"))
        assert (
            not failed and history["count"] == 1 and set(history["entries"][0]) <= set(mcp_compute.HTTP_HISTORY_FIELDS)
        )
        assert theirs not in json.dumps(history) and mine not in json.dumps(history)
        assert call(d, "env_history")[0]["count"] == 2  # stdio keeps the full local log
        d._standalone.clear()

        nested = {
            "schema": "compute/1",
            "state": "ready",
            "profile": str(f.m.home),
            "handle": HANDLE,
            "next_argv": ["dot_bridge", "--codex-home", str(f.m.home), "compute", "list"],
            "checkpoint": {"path": str(f.m.home / "x.zip"), "sha256": "0" * 64},
            "worker": {"pid": 1},
            "advice": ["attach: Attach needs tmux"],
            "guest_end": {"at": "2026-12-25T01:02:03Z", "cause": "the guest rebooted", "path": str(f.m.home)},
        }
        report = {
            "status": "partial",
            "resources": [
                {"kind": "lease", "name": HANDLE, "state": "running", "action": "cmd", "compute": nested},
                {"kind": "lease", "name": theirs, "state": "running", "compute": dict(nested, handle=theirs)},
            ],
            "errors": {f"configuration ownership {theirs}": "unreadable"},
            "error_classes": {f"configuration ownership {theirs}": "unknown"},
        }
        monkeypatch.setattr(compute_calls, "inventory", lambda manager, offline=False: (report, 1))
        monkeypatch.setattr(mcp_compute, "environments", lambda dispatcher, ctx: f.m)
        d._compute_owners = {HANDLE: scope("s1")}
        listing, failed = call(d, "compute_list", http=True, scope=scope("s1"), verbose=True)
        text = json.dumps(listing)
        assert not failed and [r["name"] for r in listing["resources"]] == [HANDLE] and listing["error_count"] == 1
        for leak in (theirs, str(f.m.home), "_argv", '"profile"', '"path"', '"worker"', '"action"'):
            assert leak not in text, leak
        local, _ = call(d, "compute_list", verbose=True)
        assert theirs not in json.dumps(local)  # An unverified lease stays private on stdio too.

        monkeypatch.setattr(compute_calls, "status", lambda manager, lease: (nested, 0))
        status, _ = call(d, "compute_status", http=True, scope=scope("s1"), lease=HANDLE, verbose=True)
        assert set(status) - {"next", "exit_code"} <= set(mcp_compute.HTTP_FIELDS)
        assert str(f.m.home) not in json.dumps(status) and status["checkpoint"] == {"sha256": "0" * 64}
        assert status["advice"] == nested["advice"]
        assert status["guest_end"] == {"at": "2026-12-25T01:02:03Z", "cause": "the guest rebooted"}
    finally:
        d.close()


def test_noninteractive_ssh_never_reads_the_callers_stdin(lease, monkeypatch):  # noqa: F811
    """Major: exec, pull and every captured probe get no stdin; uploads get only their payload."""
    seen = []
    with monkeypatch.context() as m:
        m.setattr(session, "ssh_invocation", lambda *a, **kw: (["ssh"], None))
        done = SimpleNamespace(returncode=0, stdout=b"")
        m.setattr(session.ssh_family, "run", lambda argv, **kw: seen.append(kw) or done)
        session.ssh(None, HANDLE, {}, "portal", ["true"], capture_output=True, timeout=5)
        session.ssh(None, HANDLE, {}, "portal", ["true"], capture_output=True, input=None)
        session.ssh(None, HANDLE, {}, "portal", ["cat"], capture_output=True, input=b"payload")
        session.ssh(None, HANDLE, {}, "portal", ["sh"], tty=False)
    assert seen[0]["stdin"] is subprocess.DEVNULL and seen[1]["stdin"] is subprocess.DEVNULL and "input" not in seen[1]
    assert "stdin" not in seen[2] and seen[2]["input"] == b"payload"
    assert "stdin" not in seen[3]  # interactive CLI ssh keeps the terminal

    f = lease
    guest, _ = ready_lease(f, monkeypatch)
    root = f.m.home / "files"
    d = server(f.m.home)
    try:
        call(d, "compute_exec", lease=HANDLE, argv=["uname", "-a"])
        (root / "in.txt").write_bytes(b"x")
        call(d, "compute_push", lease=HANDLE, local="in.txt", remote="w/in.txt")
        call(d, "compute_pull", lease=HANDLE, remote="w/in.txt", local="out.txt")
        assert guest.stdin == [subprocess.DEVNULL, subprocess.PIPE, subprocess.DEVNULL]
    finally:
        d.close()


def test_transfers_and_output_stay_bounded(lease, monkeypatch):  # noqa: F811
    """Major: limits hold before reading (push), while streaming (pull) and while capturing (exec)."""
    import io

    f = lease
    guest, _ = ready_lease(f, monkeypatch)
    root = f.m.home / "files"
    d = server(f.m.home)
    monkeypatch.setattr(compute_calls, "MAX_TRANSFER_BYTES", 1024)
    try:
        (root / "big.bin").write_bytes(b"b" * 2048)
        with monkeypatch.context() as m:
            m.setattr(Path, "read_bytes", Mock(side_effect=AssertionError("read whole file")))
            out, failed = call(d, "compute_push", lease=HANDLE, local="big.bin", remote="w/big.bin")
        assert failed and out["code"] == "payload_too_large" and not guest.calls
        # The fake guest ignores the cap and streams more than the bridge limit.
        guest.fs["w/big.bin"] = b"c" * 4096
        out, failed = call(d, "compute_pull", lease=HANDLE, remote="w/big.bin", local="big-out.bin")
        assert failed and out["code"] == "payload_too_large"
        assert sorted(p.name for p in root.iterdir()) == ["big.bin"]  # nothing published, no staged sibling left
        guest.extra = lambda command, data: (0, b"o" * (1 << 20), b"e" * (1 << 20))
        ran, failed = call(d, "compute_exec", lease=HANDLE, argv=["yes"], output_bytes_cap=100)
        assert not failed and len(ran["stdout"]) == 100 and ran["stdout_truncated"] and ran["stderr_truncated"]
    finally:
        d.close()
    drain = compute_calls._Drain(io.BytesIO(b"z" * (1 << 20)), 100)
    drain.run()
    assert len(drain.data) == 100 and drain.total == 1 << 20


def test_transport_diagnostics_are_redacted_at_the_boundary(lease, monkeypatch):  # noqa: F811
    """Major: OpenSSH's exit-255 stderr and CLI refusal details never carry private addresses to MCP."""
    f = lease
    guest, _ = ready_lease(f, monkeypatch)
    d = server(f.m.home)
    try:
        stderr = b"debug1: retrying\nssh: connect to host 10.20.30.40 port 22: Connection refused\n"
        guest.extra = lambda command, data: (255, b"", stderr)
        ran, failed = call(d, "compute_exec", lease=HANDLE, argv=["hostname"])
        assert ran["transport_failure"] and "10.20.30.40" not in json.dumps(ran) and "[redacted]" in ran["stderr"]
        guest.extra = lambda command, data: (0, b"keep 10.9.9.9 in my own output\n", b"")
        ran, _ = call(d, "compute_exec", lease=HANDLE, argv=["hostname"])
        assert "10.9.9.9" in ran["stdout"]  # the caller's intended output is kept
    finally:
        d.close()
    refused = mcp_compute.compact(
        {
            "schema": "compute/1",
            "state": "refused",
            "reason": "unverified_lease",
            "detail": "via fd00::1 and 192.168.7.8",
        },
        1,
    )
    assert "192.168.7.8" not in json.dumps(refused) and "fd00::1" not in json.dumps(refused)
    assert compute_calls.scrub("public 8.8.8.8 private 172.16.0.9") == "public 8.8.8.8 private [redacted]"


def test_incomplete_operations_are_mcp_errors(monkeypatch, tmp_path):
    """Major: a short grant (exit 1) through compute_extend is an error with the deadline and the next step."""
    manager = SimpleNamespace(home=tmp_path, backend=Mock(), asb=Mock(), records=lambda **_: {}, record=lambda _: None)
    monkeypatch.setattr(mcp_compute, "environments", lambda dispatcher, ctx: manager)
    pre = ["dot_bridge", "--codex-home", str(tmp_path), "compute"]
    short = {
        "schema": "compute/1",
        "state": "degraded",
        "reason": "short_grant",
        "handle": HANDLE,
        "short_grant": True,
        "expires_at": "2026-12-19T13:00:00Z",
        "next_argv": pre + ["checkpoint", HANDLE],
    }
    monkeypatch.setattr(compute_lifecycle, "compute_extend", Mock(return_value=(short, 1)), raising=False)
    d = server(tmp_path)
    try:
        out, failed = call(d, "compute_extend", lease=HANDLE, ttl="6h")
        assert failed and out["code"] == "short_grant" and out["exit_code"] == 1
        assert "2026-12-19T13:00:00Z" in out["error"] and "compute_checkpoint" in out["error"]
        # A read stays an observation: a degraded status or a partial inventory is not an error.
        monkeypatch.setattr(compute_calls, "status", lambda m, lease: (short, 1))
        out, failed = call(d, "compute_status", lease=HANDLE)
        assert not failed and out["exit_code"] == 1 and out["state"] == "degraded"
        partial = {"status": "partial", "resources": [], "errors": {"leases": "unreadable"}}
        monkeypatch.setattr(compute_calls, "inventory", lambda m, offline=False: (partial, 1))
        out, failed = call(d, "compute_list")
        assert not failed and out["exit_code"] == 1 and out["status"] == "partial"
    finally:
        d.close()


def test_session_eviction_keeps_compute_owners_and_ending_forgets_them(lease, monkeypatch):  # noqa: F811
    """Major: capacity eviction never drops a session that owns a compute lease; ending releases only ownership."""
    from provider_harness import TOKEN

    from dot_bridge.http_server import HttpGatewayConfig, create_http_server, parse_token_specs

    f = lease
    d = server(f.m.home, tool_set="compute")
    http = create_http_server(
        d, HttpGatewayConfig(port=0, principals=parse_token_specs([TOKEN]), log_file=f.m.home / "a.jsonl")
    )
    try:
        owner = scope("s1")
        d._compute_owners = {HANDLE: owner}
        assert http.state._detach_idle_team(owner, ending=False) is None
        assert d._compute_owners == {HANDLE: owner}
        assert http.state._detach_idle_team(owner, ending=True) == []
        assert d._compute_owners == {} and f.m.record(HANDLE)  # the lease itself stays for the CLI and its timer
    finally:
        http.server_close()
        d.close()


def test_budget_check_requires_every_measured_mode():
    expected = json.loads(doc_audit.CONTRACT.read_text(encoding="utf8"))
    sizes = {mode: 1 for mode in doc_audit.TOOL_LIST_MODES}
    doc_audit.tool_list_budgets(expected, sizes)
    del sizes["http/compute"]
    with pytest.raises(ValueError, match="not measured"):
        doc_audit.tool_list_budgets(expected, sizes)


def test_next_call_names_missing_input():
    pre = ["dot_bridge", "--codex-home", "/home/user/.codex", "compute"]
    assert mcp_compute.next_call(pre + ["ssh", HANDLE, "--", "id", "-un"]) == {
        "tool": "compute_exec",
        "arguments": {"lease": HANDLE, "argv": ["id", "-un"]},
    }
    assert mcp_compute.next_call(pre + ["attach", HANDLE, "--route", "tailnet"]) == {
        "tool": "compute_exec",
        "arguments": {"lease": HANDLE, "route": "tailnet"},
        "missing": ["argv"],
    }
    assert mcp_compute.next_call(pre + ["extend", HANDLE]) == {
        "tool": "compute_extend",
        "arguments": {"lease": HANDLE},
        "missing": ["ttl"],
    }
    assert "command" in mcp_compute.next_call(pre + ["ssh", HANDLE, "--ssh-target", "container", "--route", "portal"])


# --- C12b: the older env_* tools over HTTP, and install-mcp --tool-set compute -----------------------------------


@pytest.fixture
def env_gateway(tmp_path):
    """Tool set compute on a real loopback gateway over the env fakes (draft leases, no model turn)."""
    import httpx
    from provider_harness import TOKEN

    from dot_bridge.http_server import HttpGatewayConfig, create_http_server, parse_token_specs

    upstream = Compute()
    dispatcher = server(tmp_path, bundle=make_bundle(upstream))
    config = HttpGatewayConfig(
        port=0, principals=parse_token_specs([TOKEN]), log_file=tmp_path / "access.jsonl", max_body_bytes=65536
    )
    http = create_http_server(dispatcher, config)
    thread = threading.Thread(target=http.serve_forever, args=(0.02,), daemon=True)
    thread.start()

    def client():
        return httpx.Client(
            base_url=f"http://127.0.0.1:{http.server_port}",
            timeout=30,
            trust_env=False,
            headers={"Authorization": "Bearer " + TOKEN},
        )

    try:
        yield SimpleNamespace(client=client, dispatcher=dispatcher, upstream=upstream, home=tmp_path)
    finally:
        http.shutdown()
        http.server_close()
        thread.join()
        dispatcher.close()


def test_real_transport_refuses_sessionless_env_tools(env_gateway):
    """0.2.0 behaviour change: env_start, env_exec, env_read, env_write, env_status and env_stop need a session."""
    from dot_bridge import env_access

    handle = "env-" + "f" * 32
    calls = (
        ("env_start", {"draft": True}),
        ("env_exec", {"worker": handle, "argv": ["true"]}),
        ("env_read", {"worker": handle, "path": "/workspace/a"}),
        ("env_write", {"worker": handle, "path": "/workspace/a", "text": "x"}),
        ("env_status", {"worker": handle}),
        ("env_stop", {"worker": handle}),
    )
    with env_gateway.client() as first, env_gateway.client() as second:
        for client in (first, second):
            for name, args in calls:
                out, failed = post(client, name, **args)
                assert failed and out["code"] == "session_not_found", (name, out)
        records = env_access.Environments(env_gateway.home, None, env_gateway.upstream)
        assert not records.records() and not env_gateway.upstream.discards
        open_session(first)
        started, failed = post(first, "env_start", draft=True)
        assert not failed and started["worker"].startswith("env-")
        status, failed = post(first, "env_status", worker=started["worker"])
        assert not failed and status["phase"] == "running"
        open_session(second)
        out, failed = post(second, "env_status", worker=started["worker"])
        assert failed and out["code"] == "unknown_id"
        stopped, failed = post(first, "env_stop", worker=started["worker"])
        assert not failed and stopped["phase"] == "deleted"
    assert env_gateway.upstream.discards == ["owned"]


def test_install_mcp_accepts_the_compute_tool_set(tmp_path):
    from dot_bridge import cli, install_mcp

    entry = install_mcp.build_mcp_server_entry(tmp_path, command="dot_bridge", tool_set="compute")
    at = entry["args"].index("--tool-set")
    assert entry["args"][at + 1] == "compute"
    assert install_mcp._configured_tool_set(["--tool-set=compute"], "workers") == "compute"
    assert cli._build_parser().parse_args(["install-mcp", "--tool-set", "compute", "--dry-run"]).tool_set == "compute"
    with pytest.raises(ValidationError, match="workers, full or compute"):
        install_mcp._configured_tool_set(["--tool-set", "legacy"], "workers")


def stock_guest_lease(f, monkeypatch, *, damaged=None):
    """A stock guest admitted by R1's certification and commit, with no agent CLIs unless `damaged` says otherwise."""
    from dot_bridge import compute_guest as guest_mod
    from dot_bridge import compute_guest_bake as bake
    from dot_bridge import compute_guest_tailnet as node

    row = admitted_row(
        f,
        guest_options={"persistent": True},
        guest_node={"device_ref": "owned", "node_sha": node.tw.sha("owned"), "tag": "tag:test"},
        guest_engine="smp",
        guest_net="podnet",
        session_bound=False,
    )
    declared = json.loads(bake.inputs()["guest-tools.json"])
    actual = {n: dict(item, ran=True) for n, item in declared.items()}
    actual.pop("node")
    if damaged:
        actual[damaged]["sha256"] = "0" * 64

    def remote(manager, worker, row, route, argv, **kwargs):
        if argv[:2] == ["/usr/bin/python3", "-IB"]:
            return json.dumps(actual)
        if argv[:2] == ["sh", "-s"]:
            return "\n".join("compute-tls-ok " + client for client in ("certificate", *admission.BASE_TLS_CLIENTS))
        return "nonce"

    monkeypatch.setattr(guest_mod, "execute", lambda *a: json.dumps(declared))
    monkeypatch.setattr(admission.secrets, "token_hex", lambda _: "nonce")
    monkeypatch.setattr(admission, "clock_check", lambda sample: None)
    monkeypatch.setattr(session, "ssh", lambda *a, **kw: SimpleNamespace(returncode=0, stdout=b"detached", stderr=b""))
    monkeypatch.setattr(admission, "remote", remote)
    monkeypatch.setattr(admission, "proof", Mock())
    monkeypatch.setattr(admission, "certify", Mock())
    monkeypatch.setattr(node, "enroll", Mock())
    monkeypatch.setattr(admission.subprocess, "run", Mock())
    admission.certification(f.m, HANDLE, row)
    row["compute"]["timer"]["last_tick"] = admission.time.time()
    monkeypatch.setattr(admission, "live_proof", Mock(return_value=({"boot_id": "boot-1"}, row["compute"]["grant"])))
    row["compute"]["admission"] = "certifying"
    f.m._store(HANDLE, row)
    committed = admission.commit(f.m, HANDLE, f.m.record(HANDLE))
    monkeypatch.setattr(compute_lifecycle, "grant_deadline", lambda *a: row["compute"]["grant"])
    # The MCP exec channel: the same pins and process fakes as ready_lease.
    monkeypatch.setattr(session.compute_keys, "binary", lambda name: name)
    monkeypatch.setattr(session.compute_keys, "read_pins", lambda directory: {HANDLE: None})
    monkeypatch.setattr(session.compute_keys, "directory", lambda *a, **k: nullcontext(SimpleNamespace(path=f.m.home)))
    monkeypatch.setattr(session, "identity", lambda *a: {"boot_id": "boot-1"})
    guest = Guest()
    monkeypatch.setattr(compute_calls, "_spawn", guest.spawn, raising=False)
    monkeypatch.setattr(mcp_compute, "environments", lambda dispatcher, ctx: f.m)
    return committed, guest


def test_stock_guest_core_and_tool_checks_reach_mcp_like_the_cli(lease, monkeypatch):  # noqa: F811
    """R1 through R2: compute_status and the admission report carry core_checks and tool_checks on stdio and HTTP."""
    f = lease
    committed, guest = stock_guest_lease(f, monkeypatch)
    cli, cli_code = compute_lifecycle.command(f.m, "status", HANDLE)
    assert cli_code == 0 and cli["state"] == "ready", cli.get("detail")
    core = {k: v["ok"] for k, v in cli["core_checks"].items()}
    tools = {k: v["ok"] for k, v in cli["tool_checks"].items()}
    assert core and all(core.values())
    assert {"git", "tmux", "nc"} <= {k for k, ok in tools.items() if ok}
    assert not any(tools[n] for n in (*admission.R5_TOOLS, "node_tls", "uv_tls"))
    # The stored admission evidence is what status derives.
    assert {k: v["ok"] for k, v in committed["compute"]["tool_checks"].items()} == tools

    d = server(f.m.home)
    try:
        status, failed = call(d, "compute_status", lease=HANDLE)
        assert not failed and status["state"] == "ready" and status["exit_code"] == 0
        assert status["core_checks"] == core and status["tool_checks"] == tools
        assert all(isinstance(v, bool) for v in status["checks"].values() if not isinstance(v, dict))
        full, _ = call(d, "compute_status", lease=HANDLE, verbose=True)
        assert full["tool_checks"]["codex"] == cli["tool_checks"]["codex"]
        assert full["core_checks"].keys() == cli["core_checks"].keys()

        ran, failed = call(d, "compute_exec", lease=HANDLE, argv=["hostname"])
        assert not failed and ran["exit_code"] == 0 and guest.calls[-1] == ["hostname"]
        # The check of the admission does not stop a program: the user may have installed it since.
        call(d, "compute_exec", lease=HANDLE, argv=["codex"])
        assert guest.calls[-1] == ["codex"]
    finally:
        d.close()

    # HTTP replies keep their explicit field list and carry the same verdicts (compute_up returns this report too).
    over_http = mcp_compute.compact(cli, cli_code, http=True)
    assert over_http["core_checks"] == core and over_http["tool_checks"] == tools
    assert over_http["checks"]["tool_tls"] == {"node_tls": False, "uv_tls": False}
    up = mcp_compute.compact(admission.derive(f.m, HANDLE, committed), 0, http=True, operation=True)
    assert up["core_checks"] == core and up["tool_checks"] == tools and "error" not in up


def test_a_changed_guest_program_is_reported_and_does_not_refuse_through_mcp(lease, monkeypatch):  # noqa: F811
    f = lease
    stock_guest_lease(f, monkeypatch, damaged="git")
    d = server(f.m.home)
    try:
        status, failed = call(d, "compute_status", lease=HANDLE, verbose=True)
        assert not failed and status["state"] == "ready" and status["exit_code"] == 0
        assert status["tool_checks"]["git"]["ok"] is True and status["tool_checks"]["git"]["attested"] is False
        ran, failed = call(d, "compute_exec", lease=HANDLE, argv=["hostname"])
        assert not failed and ran["exit_code"] == 0
    finally:
        d.close()


def test_session_close_leaves_a_local_release_receipt(tmp_path):
    from dot_bridge.env_access import Environments

    upstream = Compute()
    d = server(tmp_path, bundle=make_bundle(upstream))
    try:
        handle, failed = call(d, "env_start", draft=True)
        assert not failed
    finally:
        d.close()
    manager = Environments(tmp_path, None, None)
    worker = handle["worker"]
    report = manager.released_status(worker)
    assert report["released_at"] > 0 and report["by"] == "mcp-session-close"
    assert manager.record(worker) is None and manager.released_status(worker, owner="other") is None
    assert manager.stop(worker, recover=True) == report
    assert upstream.discards == ["owned"]


def test_missing_handle_has_one_reason(tmp_path):
    from dot_bridge.env_access import Environments

    manager = Environments(tmp_path, None, None)
    manager.path.parent.mkdir(parents=True, exist_ok=True)
    source = tmp_path / "input"
    source.write_bytes(b"x")
    for report, _ in (
        compute_calls.status(manager, HANDLE),
        compute_calls.extend(manager, HANDLE, "2h"),
        compute_calls.run(manager, HANDLE, ["true"]),
        compute_calls.push(manager, HANDLE, source, "/out"),
        compute_calls.pull(manager, HANDLE, "/out", tmp_path / "output"),
        compute_calls.down(manager, HANDLE, print),
    ):
        assert report["reason"] == "no_active_record", report


@pytest.mark.parametrize("verbose", [False, True])
def test_stdio_reap_visibility(lease, monkeypatch, verbose):  # noqa: F811
    f = lease
    other = "env-" + "b" * 32
    own = dict(f.row, state="cleanup_pending", compute=dict(f.row["compute"], session_bound=False))
    foreign = dict(own, compute=dict(own["compute"], generation=other, session_bound=True))
    f.m._save({HANDLE: own, other: foreign})
    monkeypatch.setattr(mcp_compute, "environments", lambda dispatcher, ctx: f.m)
    d = server(f.m.home)
    try:
        out, _ = call(d, "compute_reap", dry_run=True, verbose=verbose)
        assert [r["handle"] for r in out["results"]] == [HANDLE]
        assert other not in str(out)
        refused, failed = call(d, "compute_reap", lease=other, dry_run=True)
        assert failed and refused["code"] == "unknown_id"
        cli, _ = compute_calls.reap(f.m, dry_run=True)
        assert {r["handle"] for r in cli["results"]} == {HANDLE, other}
    finally:
        d.close()


def test_refused_extension_can_be_replayed_without_reentering_ttl(running, monkeypatch):  # noqa: F811
    from dot_bridge.errors import AsbRpcError

    m, row = running.m, running.row
    monkeypatch.setattr(mcp_compute, "environments", lambda dispatcher, ctx: m)
    d = server(m.home)
    try:

        def refuse(method, *args, **kwargs):
            if "Resume" in method:
                raise AsbRpcError(
                    "environment registry rejected the acquisition request",
                    method=method,
                    rpc_code="FAILED_PRECONDITION",
                    status_code=400,
                )
            return spec(row, 1600)

        m.asb.unary.side_effect = refuse
        out, failed = call(d, "compute_extend", lease=HANDLE, ttl="30m")
        assert failed and out["reason"] == "renewal_refused", out
        monkeypatch.setattr(compute_lifecycle.time, "time", lambda: 1100 + out["retry_after_s"])
        m.asb.unary.side_effect = [spec(row, 1600), {}, spec(row, 9000)]
        step = out["next"]
        result, failed = call(d, step["tool"], **step["arguments"])
        assert not failed and result["requested_expires_at"] == compute_lifecycle.utc(3020), result
    finally:
        d.close()


@pytest.mark.parametrize("action", ["list", "log", "wait", "stop"])
def test_draft_job_refusal_offers_a_callable_inspection(tmp_path, action):
    d = server(tmp_path, bundle=make_bundle(Compute()))
    try:
        draft, failed = call(d, "env_start", draft=True)
        assert not failed
        worker = draft["worker"]
        result, failed = call(d, "compute_job", lease=worker, action=action, name="check")
        assert failed and result["reason"] == "env_draft"
        step = result["next"]
        status, failed = call(d, step["tool"], **step["arguments"])
        assert not failed, status
        assert step == {"tool": "env_status", "arguments": {"worker": worker}}
    finally:
        d.close()


def test_stopped_guest_over_http_needs_local_operator(lease, monkeypatch):  # noqa: F811
    ready_lease(lease, monkeypatch)
    row = lease.m.record(HANDLE)
    row["compute"].update(admission="incomplete", guest_stopped=True, guest_options={"net": "passt"})
    lease.m._store(HANDLE, row)
    report, code = compute_calls.run(lease.m, HANDLE, ["true"])
    assert code and report["next_argv"][-3:] == ["guest", "up", HANDLE]
    local = mcp_compute.compact(report, code)
    assert local["next"]["command"].endswith("guest up " + HANDLE)
    remote = mcp_compute.compact(report, code, http=True)
    assert "command" not in remote.get("next", {})
    assert "operator" in remote["error"] and "guest up" not in str(remote)
    assert remote["reason"] == report["reason"]


def test_http_unconfirmed_job_only_offers_the_session_tool(lease, monkeypatch):  # noqa: F811
    ready_lease(lease, monkeypatch)
    d = server(lease.m.home)
    try:
        d._compute_owners = {HANDLE: scope("first")}
        replies = iter([({"reason": "timeout"}, 1), ({"exit_code": 0, "stdout": '{"jobs":[]}'}, 0)])
        monkeypatch.setattr(compute_calls, "run", lambda *a, **kw: next(replies))
        transport = dict(http=True, scope=scope("first"))
        result, _ = call(d, "compute_job", **transport, lease=HANDLE, action="start", argv=["true"])
        assert result["reason"] == "start_unconfirmed"
        assert "next_argv" not in result and str(lease.m.home) not in str(result)
        step = result["next"]
        listing, failed = call(d, step["tool"], **transport, **step["arguments"])
        assert not failed and listing["jobs"] == []
    finally:
        d.close()


@pytest.mark.parametrize("tool", ["compute_push", "compute_pull", "env_push", "env_pull"])
def test_transfer_path_guidance_stays_relative_over_http(lease, monkeypatch, tool):  # noqa: F811
    ready_lease(lease, monkeypatch)
    d = server(lease.m.home)
    try:
        d._compute_owners = {HANDLE: scope("first")}
        for http in (False, True):
            result, failed = call(
                d,
                tool,
                http=http,
                scope=scope("first") if http else "",
                local="../outside",
                remote="a",
                **({"lease": HANDLE} if tool.startswith("compute") else {"worker": HANDLE}),
            )
            assert failed and "relative path" in result["error"]
            assert (str(lease.m.home) in result["error"]) is not http
    finally:
        d.close()


@pytest.mark.parametrize("http", [False, True])
@pytest.mark.parametrize("action", ["keep", "extend", "resume", "checkpoint", "grow"])
def test_lease_warning_names_the_tool_and_arguments(http, action):
    from dot_bridge import compute_machine

    row = {"compute": {"admission": "admitted"}}
    if action == "extend":
        row["compute"]["keep"] = {"until": 5000}
    if action == "resume":
        row["compute"]["admission"] = "incomplete"
    if action == "grow":
        warning = compute_machine.more_disk(dict(disk_bytes=40 * 10**9, disk_can_grow_to_bytes=80 * 10**9), "dev")
    elif action == "checkpoint":
        seen = dict(observed_seconds_ago=0, missed_looks=5, disk_used_percent=0, process_percent=0, cpus=1)
        warning = compute_machine.warnings(seen, "dev")[0]
    else:
        warning = compute_lifecycle.expiry_warning(row, 1600, 1100, HANDLE)
    expected = {
        "keep": f'compute_extend(lease="{HANDLE}", keep="1h")',
        "extend": f'compute_extend(lease="{HANDLE}", ttl="1h")',
        "resume": f'compute_up(resume="{HANDLE}")',
        "grow": 'compute_extend(lease="dev", disk="60")',
        "checkpoint": 'compute_checkpoint(lease="dev")',
    }[action]
    report = dict(handle=HANDLE, name="dev", warning=warning)
    shown = mcp_compute.compact(report, 0, http=http)["warning"]
    assert expected in shown and "dot_bridge" not in shown
    assert report["warning"] == warning
    if http:
        assert mcp_compute._http_project(report)["warning"] == shown


def test_http_connections_warning_refers_to_operator():
    from dot_bridge.compute_switch import TEXT

    report = dict(warning=TEXT)
    message = mcp_compute.compact(report, 0, http=True)["warning"]
    assert "operator" in message and "dot_bridge" not in message
    assert TEXT in mcp_compute.compact(report, 0)["warning"]


def test_mcp_setup_timeout_uses_the_file_root_and_reports_the_job(lease, monkeypatch):  # noqa: F811
    ready_lease(lease, monkeypatch)
    dispatcher = server(lease.m.home)
    calls = []

    def setup(manager, handle, name, data, *, timeout):
        calls.append((handle, name, data, timeout))
        return {"state": "ended", "exit_code": 124, "timeout_s": 1}

    monkeypatch.setattr(mcp_compute.compute_job, "setup", setup)
    (lease.m.home / "files" / "init.sh").write_bytes(b"sleep 9\n")
    try:
        result, failed = call(dispatcher, "compute_up", plain=True, setup="init.sh", setup_timeout="1s")
        assert failed and result["handle"] == HANDLE
        assert calls == [(HANDLE, "init.sh", b"sleep 9\n", "1s")]
        assert result["setup"]["exit_code"] == 124 and result["setup"]["timeout_s"] == 1
        assert result["next"] == {
            "tool": "compute_job",
            "arguments": {"action": "log", "lease": HANDLE, "name": "setup"},
        }
    finally:
        dispatcher.close()


def test_known_setup_refusal_agrees_with_the_cli_json(lease, monkeypatch):  # noqa: F811
    from dot_bridge import cli, compute_up
    from dot_bridge.errors import BridgeError

    dispatcher = server(lease.m.home)
    script = lease.m.home / "files" / "init.sh"
    script.write_bytes(b"true")
    monkeypatch.setattr(mcp_compute, "environments", lambda *args: lease.m)
    monkeypatch.setattr(
        admission, "launch", lambda *a: ({"schema": "compute/1", "state": "ready", "handle": HANDLE}, 0)
    )

    def refused(*args, **kwargs):
        raise BridgeError("The script did not start.", code="not_started")

    monkeypatch.setattr(mcp_compute.compute_job, "setup", refused)
    args = cli._build_parser().parse_args(
        ["compute", "up", "--resume", HANDLE, "--setup", str(script), "--setup-timeout", "1s", "--json"]
    )
    try:
        command, code = compute_up.command(lease.m, args)
        tool, failed = call(dispatcher, "compute_up", plain=True, setup="init.sh", setup_timeout="1s")
        assert code and failed
        assert command["setup"]["state"] == tool["setup"]["state"] == "not_started"
        assert command["setup"]["reason"] == tool["reason"] == "not_started"
        assert "did not start" in tool["detail"]
    finally:
        dispatcher.close()


def test_down_skip_copy_reaches_guard_and_retirement(monkeypatch, tmp_path):
    from dot_bridge import compute_unsaved

    seen = []
    manager = SimpleNamespace(home=tmp_path, record=lambda _: None)
    monkeypatch.setattr(mcp_compute, "environments", lambda *args: manager)
    monkeypatch.setattr(compute_unsaved, "guard", lambda *a, **kw: seen.append(("guard", kw["skip_copy"], kw["yes"])))
    monkeypatch.setattr(
        compute_lifecycle, "down", lambda *a, **kw: seen.append(("down", kw["skip_copy"])) or ({"state": "released"}, 0)
    )
    d = server(tmp_path)
    try:
        result, failed = call(d, "compute_down", lease=HANDLE, skip_copy=True)
        assert not failed
        assert seen == [("guard", True, False), ("down", True)]
        assert "without a final copy" in result["warning"]
        assert mcp_compute.next_call(["dot_bridge", "compute", "down", HANDLE, "--skip-copy"])["arguments"]["skip_copy"]
    finally:
        d.close()


def test_skip_copy_cannot_bypass_inspection_with_yes(monkeypatch, tmp_path):
    from dot_bridge import compute_unsaved

    manager = SimpleNamespace(home=tmp_path, record=lambda _: None)
    monkeypatch.setattr(mcp_compute, "environments", lambda *args: manager)

    def guard(*args, **kwargs):
        if not kwargs["yes"]:
            return {"schema": "compute/1", "state": "refused", "reason": "unsaved_work"}, 1

    monkeypatch.setattr(compute_unsaved, "guard", guard)
    monkeypatch.setattr(compute_lifecycle, "down", lambda *a, **kw: pytest.fail("inspection bypassed"))
    d = server(tmp_path)
    try:
        result, failed = call(d, "compute_down", lease=HANDLE, yes=True, skip_copy=True)
        assert failed and result["reason"] == "unsaved_work"
        step = mcp_compute.next_call(["dot_bridge", "compute", "down", HANDLE, "--skip-copy", "--yes"])
        assert "yes" not in step["arguments"]
    finally:
        d.close()


def test_skip_copy_protects_the_only_replacement(monkeypatch, tmp_path):
    from dot_bridge import compute_replace, compute_unsaved

    manager = SimpleNamespace(home=tmp_path, record=lambda _: None)
    monkeypatch.setattr(mcp_compute, "environments", lambda *args: manager)
    monkeypatch.setattr(compute_unsaved, "guard", lambda *a, **kw: None)
    monkeypatch.setattr(compute_replace, "only_copy", lambda *a: "Only copy. Check the workspace.")
    monkeypatch.setattr(compute_lifecycle, "down", lambda *a, **kw: pytest.fail("discarded only copy"))
    d = server(tmp_path)
    try:
        result, failed = call(d, "compute_down", lease=HANDLE, skip_copy=True)
        assert failed and result["reason"] == "unsaved_work"
    finally:
        d.close()


def test_job_wait_counts_http_lease_authorization(lease, monkeypatch):  # noqa: F811
    from dot_bridge.upstream import current_deadline

    ready_lease(lease, monkeypatch)
    dispatcher = server(lease.m.home)
    now = [10.0]
    authorize = mcp_compute._authorize

    def checked(*args):
        handle = authorize(*args)
        now[0] = min(now[0] + 15, current_deadline() or float("inf"))
        return handle

    monkeypatch.setattr(mcp_compute, "_authorize", checked)
    monkeypatch.setattr(mcp_compute.compute_job, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(compute_calls, "_connect", lambda *args: pytest.fail("deadline restarted after authorization"))
    try:
        dispatcher._compute_owners = {HANDLE: scope("first")}
        report, failed = call(
            dispatcher,
            "compute_job",
            http=True,
            scope=scope("first"),
            lease=HANDLE,
            action="wait",
            name="run",
            timeout_s=1,
        )
        assert not failed and (report["reason"], now[0]) == ("wait_timeout", 11.0)
    finally:
        dispatcher.close()


def test_compute_up_says_what_a_compute_configuration_is_named_by():
    from dot_bridge.doc_spec import listings

    found = [tool for _, tools in listings() for tool in tools if tool["name"] == "compute_up"]
    said = [tool["inputSchema"]["properties"]["compute_configuration"].get("description") for tool in found]
    assert found and said == ["Name."] * len(found)


def test_an_earlier_setup_run_is_no_new_one(lease, monkeypatch):  # noqa: F811
    ready_lease(lease, monkeypatch)
    dispatcher = server(lease.m.home)
    told = "This script already ran on this machine and was not run again. It ended with exit code 0."
    done = dict(state="ended", exit_code=0, detail=told)
    monkeypatch.setattr(mcp_compute.compute_job, "setup", lambda *args, **kwargs: done)
    (lease.m.home / "files" / "init.sh").write_bytes(b"true")
    try:
        result, failed = call(dispatcher, "compute_up", plain=True, setup="init.sh")
        assert not failed and result["setup"]["exit_code"] == 0 and told in result["detail"]
    finally:
        dispatcher.close()


def test_superseded_setup_identifies_current_script(lease, monkeypatch):  # noqa: F811
    ready_lease(lease, monkeypatch)
    dispatcher = server(lease.m.home)
    digest = "b" * 64

    def superseded(*args, **kwargs):
        return dict(state="not_started", reason="setup_superseded", current_digest=digest)

    monkeypatch.setattr(mcp_compute.compute_job, "setup", superseded)
    (lease.m.home / "files" / "init.sh").write_bytes(b"true")
    try:
        result, failed = call(dispatcher, "compute_up", plain=True, setup="init.sh")
        assert failed and result["reason"] == "setup_superseded"
        assert digest in result["detail"]
        assert result["next"]["arguments"] == {"action": "list", "lease": HANDLE}
    finally:
        dispatcher.close()
