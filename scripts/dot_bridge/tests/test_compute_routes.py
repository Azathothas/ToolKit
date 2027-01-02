import copy
import json
import subprocess
import sys
import time
import types
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401

from dot_bridge import cli
from dot_bridge import compute_admission as admission
from dot_bridge import compute_keys as keys
from dot_bridge import compute_session as session
from dot_bridge import compute_transport as transport
from dot_bridge.errors import BridgeError
from dot_bridge.install_mcp import launcher_command

ORIGIN = "https://lease.chatgpt.site"
REAL_CLOCK_SAMPLE = admission.clock_sample
HOST_KEY = None


def parse(argv):
    """A next_argv must be a command this CLI accepts (after the program name)."""
    assert argv[0] == launcher_command()
    return cli._build_parser().parse_args(argv[1:])


def admitted_row(lease, *, clock=None, **compute):  # noqa: F811
    row = lease.row
    clock = time.time() if clock is None else clock
    row.update(create_at=clock)
    row["compute"].update(
        admission="admitted",
        grant=clock + 9000,
        ttl_seconds=7200,
        route_requested="auto",
        ssh={"origin": ORIGIN, "host_key": None, "port": 20480, "boot_id": "boot-1"},
        routes={"portal": {"ok": True}, "tailnet": {"ok": False}, "tunnel": {"ok": False}},
        checks={f"R{i}": {"ok": True} for i in range(1, 8)},
        checks_completed_at=clock - 5,
        timer={"last_tick": clock - 1},
    )
    row["compute"].update(compute)
    lease.m._store(HANDLE, row)
    return row


def args_for(action="ssh", command=("true",), route="auto", as_json=False):
    return SimpleNamespace(
        handle=HANDLE, route=route, as_json=as_json, compute_action=action, remote_command=list(command)
    )


def test_parser():
    parser = cli._build_parser()
    args = parser.parse_args(
        ["--config", "profiles.toml", "compute", "up", "--compute-configuration", "dot-bridge compute"]
    )
    assert args.cg_config == "profiles.toml" and args.config_name == "dot-bridge compute"
    args = parser.parse_args(["compute", "ssh", HANDLE, "--route", "portal", "--", "echo", "", "--json", "a '$b'"])
    assert args.remote_command == ["echo", "", "--json", "a '$b'"]
    assert args.route == "portal" and not args.as_json
    with pytest.raises(SystemExit):
        parser.parse_args(["compute", "ssh", HANDLE, "--route", "tunnel"])
    assert parser.parse_args(["compute", "proxy", HANDLE + ".dbr"]).handle == HANDLE + ".dbr"
    assert parser.parse_args(["compute", "known-host", HANDLE + ".dbr"]).compute_action == "known-host"
    assert parser.parse_args(["compute", "ssh-config"]).compute_action == "ssh-config"


@pytest.mark.parametrize("port", [22, 0, 1023, 65536, "2022", True])
def test_exec_target_rejects_untrusted_port(port):
    with pytest.raises(BridgeError):
        transport.port_number({"compute": {"ssh": {"port": port}}})


def test_local_keys_removed_only_for_original_lease(tmp_path):
    other = HANDLE[:-1] + "b"
    client, host = keys.identity(tmp_path, HANDLE), keys.identity(tmp_path, other)
    assert client != host and client == keys.identity(tmp_path, HANDLE)
    assert (tmp_path / ".dot_bridge/compute-ssh" / (HANDLE + ".dbr") / "client").is_file()
    keys.pin(tmp_path, HANDLE, HANDLE, host)
    with pytest.raises(BridgeError):
        keys.pin(tmp_path, HANDLE, HANDLE, client)
    keys.erase(tmp_path, HANDLE)
    keys.erase(tmp_path, HANDLE)
    assert keys.identity(tmp_path, other) == host
    # Minor 13 (rev-c8): the emptied directory is removed too.
    assert not (tmp_path / ".dot_bridge/compute-ssh" / (HANDLE + ".dbr")).exists()


@pytest.mark.parametrize(
    "scope,port,count", [("PORTAL_SCOPE_OWNER", 8080, 2), ("public", 8080, 1), ("PORTAL_SCOPE_OWNER", 22, 1)]
)
def test_owner_origin_requires_exact_unique_port(scope, port, count):
    manager = Mock()
    manager.asb.unary.return_value = {
        "portals": {
            "values": [
                {
                    "protocol": "PORTAL_PROTOCOL_HTTP",
                    "containerPort": port,
                    "url": ORIGIN,
                    "access": {"scope": scope},
                }
            ]
            * count
        }
    }
    with pytest.raises(BridgeError):
        session.origin(manager, {"environment_id": "original"})


def test_wrong_key_accepted_withholds_route_before_transfer(monkeypatch):
    monkeypatch.setattr(session, "identity", lambda *args: {})
    monkeypatch.setattr(admission, "remote", lambda *args, **kw: args[-1][-1])
    monkeypatch.setattr(
        session,
        "ssh",
        lambda *args, **kw: subprocess.CompletedProcess(
            [], 0, b"agent" if args[4][0] == "id" else args[4][-1].encode(), b""
        ),
    )
    probe = Mock()
    monkeypatch.setattr(session, "transfer_probe", probe)
    result = admission.observe(lambda: admission.certify(None, HANDLE, {}, "portal", "wrong", lambda: None))
    assert result["ok"] is False and result["reason"] == "wrong_client_key_accepted"
    probe.assert_not_called()


# --- Blocker 1: no session before one admission pass had every check pass ---------------------------------


@pytest.mark.parametrize("admission_state", ["allocating", "certifying", "incomplete"])
def test_no_ssh_argv_before_first_admission(lease, admission_state):  # noqa: F811
    row = admitted_row(lease, admission=admission_state)
    out = admission.derive(lease.m, HANDLE, row)
    assert out["ssh_argv"] is None and out["attach_argv"] is None and out["state"] != "ready"
    assert parse(out["next_argv"]).resume == HANDLE


def test_failed_check_never_admits_and_passing_pass_does(lease, monkeypatch):  # noqa: F811
    row = admitted_row(lease, admission="certifying")
    row["compute"]["checks"]["R7"] = {"ok": False}
    lease.m._store(HANDLE, row)
    live = Mock(return_value=({"boot_id": "boot-1"}, time.time() + 9000))
    monkeypatch.setattr(admission, "live_proof", live)
    before = lease.m.record(HANDLE)
    committed = admission.commit(lease.m, HANDLE, before)
    assert committed["compute"]["admission"] == "incomplete" and "proof" not in committed["compute"]
    live.assert_not_called()
    row = lease.m.record(HANDLE)
    row["compute"]["checks"]["R7"] = {"ok": True}
    row["compute"]["timer"] = {"last_tick": time.time()}
    lease.m._store(HANDLE, row)
    committed = admission.commit(lease.m, HANDLE, lease.m.record(HANDLE))
    assert committed["compute"]["admission"] == "admitted" and committed["compute"]["proof"]["generation"] == HANDLE


def test_connect_refuses_an_unadmitted_lease_without_ssh(lease, monkeypatch):  # noqa: F811
    admitted_row(lease, admission="certifying")
    run = Mock()
    monkeypatch.setattr(session, "ssh", run)
    out, code = admission.connect(lease.m, args_for())
    assert code == 1 and out["ssh_argv"] is None and out["attach_argv"] is None
    assert parse(out["next_argv"]).resume == HANDLE
    run.assert_not_called()


def test_timer_wait_is_fenced_when_the_lease_disappears(lease):  # noqa: F811
    admitted_row(lease, admission="certifying", timer={"last_tick": 0})
    lease.m._store(HANDLE, None)
    assert admission.wait_for_timer(lease.m, HANDLE, None) is None
    out = admission.fenced(lease.m, HANDLE)
    assert out["state"] == "refused" and out["reason"] == "lease_fenced" and out["ssh_argv"] is None
    assert out["next_argv"][-1] == "list"


# --- Blocker 2: the cached proof only stands in for an unavailable authority -------------------------------


def test_reachable_authority_is_never_skipped(lease, monkeypatch):  # noqa: F811
    row = admitted_row(lease)
    admission.stamp(row["compute"], HANDLE, {"boot_id": "boot-1"})
    lease.m._store(HANDLE, row)
    monkeypatch.setattr(
        admission, "live_proof", Mock(side_effect=BridgeError("revoked", code="environment_unverified"))
    )
    run = Mock()
    monkeypatch.setattr(session, "ssh", run)
    out, code = admission.connect(lease.m, args_for())
    assert code == 1 and out["ssh_argv"] is None
    run.assert_not_called()
    assert "proof" not in lease.m.record(HANDLE)["compute"]  # a definitive rejection invalidates it


def test_unavailable_authority_reuses_only_a_bound_recent_proof(lease, monkeypatch):  # noqa: F811
    row = admitted_row(lease)
    admission.stamp(row["compute"], HANDLE, {"boot_id": "boot-1"})
    lease.m._store(HANDLE, row)
    monkeypatch.setattr(admission, "live_proof", Mock(side_effect=httpx.ConnectError("down")))
    run = Mock(return_value=subprocess.CompletedProcess([], 0, b"", b""))
    monkeypatch.setattr(session, "ssh", run)
    assert admission.connect(lease.m, args_for()) == (None, 0)
    row = lease.m.record(HANDLE)
    row["compute"]["proof"]["origin"] = "https://other.chatgpt.site"  # bound to another portal
    lease.m._store(HANDLE, row)
    assert admission.connect(lease.m, args_for())[1] == 1
    assert run.call_count == 1


def test_expired_proof_is_renewed_by_a_successful_live_check(lease, monkeypatch):  # noqa: F811
    row = admitted_row(lease)
    row["compute"]["proof"] = {"wall": 1, "mono": 1, "generation": HANDLE}
    lease.m._store(HANDLE, row)
    monkeypatch.setattr(admission, "live_proof", Mock(return_value=({"boot_id": "boot-1"}, time.time() + 9000)))
    monkeypatch.setattr(session, "ssh", Mock(return_value=subprocess.CompletedProcess([], 0, b"", b"")))
    assert admission.connect(lease.m, args_for()) == (None, 0)
    assert admission.recent(lease.m.record(HANDLE)["compute"], HANDLE, time.time(), time.monotonic())


# --- Blocker 3: the lease daemon's PID owns the loopback listening socket ---------------------------------


def guest(tmp_path, monkeypatch, capsys, *, rows, owned=("4242",), tables=("tcp", "tcp6")):
    import sys
    from pathlib import Path

    state = tmp_path / ".local/state/dot-bridge-cloud-worker/leases" / HANDLE
    state.mkdir(parents=True)
    (state / "listener.json").write_text(f'{{"lease":"{HANDLE}","port":20480,"pid":7,"birth":"99"}}')
    (state / "host.pub").write_text("ssh-ed25519 " + "A" * 68 + "\n")
    proc = tmp_path / "proc"
    (proc / "7/fd").mkdir(parents=True)
    (proc / "net").mkdir()
    (proc / "sys/kernel/random").mkdir(parents=True)
    (proc / "sys/kernel/random/boot_id").write_text("boot-1\n")
    title = b"sshd: /usr/sbin/sshd -f " + str(state / "sshd_config").encode() + b" [listener] 0 of 10"
    (proc / "7/cmdline").write_bytes(title + b"\0")
    (proc / "7/exe").write_text("/usr/sbin/sshd")
    (proc / "7/comm").write_text("sshd\n")
    (proc / "7/stat").write_text("7 (sshd) S " + " ".join(["0"] * 18) + " 99 0\n")
    for i, inode in enumerate(owned):
        (proc / "7/fd" / str(i + 3)).write_text(f"socket:[{inode}]")
    header = "  sl  local_address rem_address st tx rx tr tm retr uid timeout inode\n"
    for table in tables:
        lines = [r for t, r in rows if t == table]
        (proc / "net" / table).write_text(header + "\n".join(lines))
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(sys, "argv", ["x", HANDLE, str(proc)])
    exec(session.GUEST_IDENTITY, {})
    return json.loads(capsys.readouterr().out)


def row_(addr, inode, port="5000"):
    return f"   0: {addr}:{port} 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000 0 {inode}"


@pytest.mark.parametrize(
    "rows,owned,tables,expect",
    [
        (
            [("tcp", row_("0100007F", "4242")), ("tcp", row_("00000000", "9", "0016"))],
            ("4242",),
            ("tcp", "tcp6"),
            dict(
                lease_socket_owned=True, lease_loopback_only=True, complete_tables=True, platform_port22_wildcard=True
            ),
        ),
        ([("tcp", row_("0100007F", "4243"))], ("4242",), ("tcp", "tcp6"), dict(lease_socket_owned=False)),
        ([("tcp", row_("00000000", "4242"))], ("4242",), ("tcp", "tcp6"), dict(lease_loopback_only=False)),
        ([("tcp", row_("0100007F", "4242"))], ("4242",), ("tcp",), dict(complete_tables=False)),
        ([], ("4242",), ("tcp", "tcp6"), dict(lease_listening=False)),
    ],
)
def test_guest_identity_requires_socket_ownership(tmp_path, monkeypatch, capsys, rows, owned, tables, expect):
    seen = guest(tmp_path, monkeypatch, capsys, rows=rows, owned=owned, tables=tables)
    assert seen["daemon"] is True and seen["port"] == 20480 and seen["boot_id"] == "boot-1"
    for key, value in expect.items():
        assert seen[key] is value, key


@pytest.mark.parametrize(
    "change",
    [
        {"port": 22},
        {"lease_socket_owned": False},
        {"complete_tables": False},
        {"lease_loopback_only": False},
        {"daemon": False},
        {"penalty_exempt": ["none"]},
    ],
)
def test_identity_refuses_unowned_or_incomplete_listeners(monkeypatch, change):
    good = dict(
        port=20480,
        daemon=True,
        complete_tables=True,
        lease_listening=True,
        lease_loopback_only=True,
        lease_socket_owned=True,
        penalty_exempt=["127.0.0.1/32,::1/128"],
    )
    row = {"compute": {"generation": HANDLE, "ssh": {"port": change.get("port", 20480)}}}
    monkeypatch.setattr(session, "shell", lambda *a: json.dumps({**good, **change}))
    with pytest.raises(BridgeError):
        session.identity(None, row)
    monkeypatch.setattr(session, "shell", lambda *a: json.dumps(good))
    row["compute"]["ssh"]["port"] = 20480
    assert session.identity(None, row)["lease_socket_owned"] is True


# --- Major 4: nothing mutable is sourced before a remote command -------------------------------------------


def pinned(tmp_path):
    host = keys.identity(tmp_path, HANDLE[:-1] + "c")
    keys.identity(tmp_path, HANDLE)
    keys.pin(tmp_path, HANDLE, HANDLE, host)
    return host


def test_remote_command_is_passed_verbatim_with_pinned_options(tmp_path, monkeypatch):
    host = pinned(tmp_path)
    run = Mock(return_value=subprocess.CompletedProcess([], 0, b"", b""))
    monkeypatch.setattr(session.ssh_family, "run", run)
    session.ssh(
        SimpleNamespace(home=tmp_path), HANDLE, {"compute": {"ssh": {"host_key": host}}}, "portal", ["id", "-un"]
    )
    argv = run.call_args.args[0]
    assert argv[-2:] == ["agent@" + HANDLE + ".dbr", "id -un"]  # no '. proxy.sh' prefix
    options = [argv[i + 1] for i, a in enumerate(argv) if a == "-o"]
    proxied = "compute proxy --route portal " + HANDLE + ".dbr"
    assert any(o.startswith("ProxyCommand=") and o.endswith(proxied) for o in options)
    # The host key comes from the pin file of this lease alone.
    pins = (tmp_path / ".dot_bridge/compute-ssh" / (HANDLE + ".dbr") / "known_hosts").as_posix()
    assert f'UserKnownHostsFile="{pins}"' in options and "HostKeyAlias=" + HANDLE in options
    assert "GlobalKnownHostsFile=none" in options and "StrictHostKeyChecking=yes" in options
    assert "PreferredAuthentications=publickey" in options and "BatchMode=yes" in options
    session.ssh(SimpleNamespace(home=tmp_path), HANDLE, {"compute": {"ssh": {"host_key": host}}}, "portal", [])
    assert run.call_args.args[0][-1] == "agent@" + HANDLE + ".dbr"  # a plain login shell, nothing sourced


# --- FOSS 5: KnownHostsCommand stanza with the per-lease pin as the source of truth -----------------------


def with_pin(lease, **compute):  # noqa: F811
    host = keys.identity(lease.m.home, HANDLE[:-1] + "c")
    keys.identity(lease.m.home, HANDLE)
    keys.pin(lease.m.home, HANDLE, HANDLE, host)
    row = admitted_row(lease, **compute)
    row["compute"]["ssh"]["host_key"] = host
    lease.m._store(HANDLE, row)
    return row, host


def test_known_host_prints_the_pin_only_for_a_live_proven_admitted_lease(lease, monkeypatch):  # noqa: F811
    row, host = with_pin(lease)
    admission.stamp(row["compute"], HANDLE, {"boot_id": "boot-1"})
    row["compute"]["proof"]["live"] = True
    lease.m._store(HANDLE, row)
    live = Mock(side_effect=AssertionError("known-host must reuse its connection's fresh live proof"))
    monkeypatch.setattr(admission, "live_proof", live)
    assert session.known_host(lease.m, HANDLE + ".dbr") == f"{HANDLE}.dbr {host}"
    row = lease.m.record(HANDLE)
    row["compute"]["replaced"] = {"changed": ["boot_id"]}
    lease.m._store(HANDLE, row)
    with pytest.raises(BridgeError) as caught:
        session.known_host(lease.m, HANDLE + ".dbr")
    assert caught.value.code == "environment_replaced"
    with pytest.raises(BridgeError):
        session.known_host(lease.m, "env-unknown.dbr")


def test_ssh_config_stanza(tmp_path):
    text = session.ssh_config(tmp_path)
    assert text.startswith("Host *.dbr\n")
    for line in (
        "UserKnownHostsFile none",
        "GlobalKnownHostsFile none",
        "StrictHostKeyChecking yes",
        "IdentityAgent none",
    ):
        assert "    " + line in text
    assert "compute known-host %n" in text and "/compute-ssh/%n/client" in text
    assert "compute proxy %n" in text


# --- Major 5: each verdict matches its measurement --------------------------------------------------------


def test_r8_is_never_inherited_from_saved_checks(lease):  # noqa: F811
    row = admitted_row(lease, timer={})
    row["compute"]["checks"]["R8"] = {"ok": True}
    out = admission.derive(lease.m, HANDLE, row)
    assert out["checks"]["R8"]["ok"] is False and out["state"] != "ready"
    row["compute"]["timer"] = {"last_tick": row["compute"]["checks_completed_at"] - 1}
    assert admission.derive(lease.m, HANDLE, row)["checks"]["R8"]["reason"] == "timer_stale"
    row["compute"]["timer"] = {"last_tick": time.time()}
    assert admission.derive(lease.m, HANDLE, row)["state"] == "ready"


@pytest.fixture(autouse=True)
def synced_clock(monkeypatch):
    """Guest checks sample a guest clock in step with this PC unless a test says otherwise."""
    monkeypatch.setattr(admission, "clock_sample", lambda *a, **k: (time.time(), time.time() + 0.05, time.time() + 0.1))


def guest_remote(replies, nonce):
    def remote(manager, worker, row, route, argv, **kw):
        if argv[:2] == ["/usr/bin/python3", "-IB"]:
            return replies["inventory"]
        if argv[0] == "date":
            return str(time.time())
        if argv[0] == "sh" and "curl" in argv[2]:
            return replies.get("curl", "200 200")
        if argv[0] == "sh" and "command -v tmux" in argv[2]:
            return "/usr/bin/tmux"
        if argv[:2] == ["tmux", "new-window"]:
            nonce["value"] = argv[-1].split()[2]
        if argv[:2] == ["tmux", "capture-pane"]:
            return nonce.get("value", "") + "\n"
        return ""

    return remote


def test_tool_verdicts_ask_only_whether_a_tool_runs(monkeypatch):
    tools = {n: {"attested": True, "ran": True, "version": True} for n in admission.R4_TOOLS + admission.R5_TOOLS}
    tools["rsync"]["attested"] = False  # resolves to a different binary than the snapshot recorded
    tools["codex"]["version"] = False  # runs, but not the release manifest's version
    monkeypatch.setattr(
        admission, "remote", guest_remote({"inventory": json.dumps({"manifest": True, "tools": tools})}, {})
    )
    monkeypatch.setattr(session, "ssh", lambda *a, **k: subprocess.CompletedProcess([], 0, b"[detached]", b""))
    from dot_bridge import compute_guest

    monkeypatch.setattr(compute_guest, "tool_inventory", lambda *a: {"manifest": True, "tools": tools})
    row = {"compute": {"publication": {"manifest": "1" * 64}, "ssh": {"port": 20480}}}
    checks = admission.guest_checks(None, HANDLE, row, "portal")
    # The tools of a direct host and of a guest belong to the user: replaced ones pass while they run.
    assert all(checks[key]["ok"] for key in ("R3", "R4", "R5", "R6", "R7"))
    guest = {"compute": {**row["compute"], "guest_options": {}}}
    checks = admission.guest_checks(None, HANDLE, guest, "portal")
    assert checks["R4"]["ok"] and checks["R5"]["ok"]
    tools["rsync"]["ran"] = tools["codex"]["ran"] = False
    checks = admission.guest_checks(None, HANDLE, guest, "portal")
    assert not checks["R4"]["ok"] and "rsync" in checks["R4"]["detail"]
    assert not checks["R5"]["ok"] and "codex" in checks["R5"]["detail"]


def test_r3_needs_the_workload_pane_to_survive_attach(monkeypatch):
    tools = {n: {"attested": True, "ran": True, "version": True} for n in admission.R4_TOOLS + admission.R5_TOOLS}
    nonce = {}
    remote = guest_remote({"inventory": json.dumps({"manifest": True, "tools": tools})}, nonce)
    calls = {"attach": 0}

    def ssh(*a, **k):
        calls["attach"] += 1
        nonce["value"] = "lost"  # the workload pane was replaced during attach
        return subprocess.CompletedProcess([], 0, b"[detached]", b"")

    monkeypatch.setattr(admission, "remote", remote)
    monkeypatch.setattr(session, "ssh", ssh)
    row = {"compute": {"publication": {"manifest": "1" * 64}, "ssh": {"port": 20480}}}
    checks = admission.guest_checks(None, HANDLE, row, "portal")
    assert not checks["R3"]["ok"] and "workload" in checks["R3"]["detail"] and calls["attach"] == 1


def run_tools(monkeypatch, tmp_path, capsys, nc_rc):
    """Execute the guest R4/R5 program with fake binaries: nc -h always exits 1, nc -z exits nc_rc."""
    import hashlib
    import os
    import shutil
    import sys
    from pathlib import Path

    names = admission.R4_TOOLS + admission.R5_TOOLS
    manifest = {"files": {n: ["/bin/" + n] for n in names}, "versions": {n: n + " 1.0" for n in names}}
    marker = tmp_path / ".local/share/dot-bridge-cloud-worker/compute-manifest.json"
    marker.parent.mkdir(parents=True)
    marker.write_bytes(json.dumps(manifest).encode())

    def run(argv, **kw):
        # Every tool runs through isolate.sh with a base in this lease's own directory.
        assert argv[0] == "/bin/sh" and argv[1].replace("\\", "/").endswith(
            "/.local/share/dot-bridge-cloud-worker/isolate.sh"
        )
        assert argv[2].replace("\\", "/").endswith(f"/.local/state/dot-bridge-cloud-worker/leases/{HANDLE}/xdg")
        argv = argv[3:]
        name = argv[0].rsplit("/", 1)[-1]
        if name == "nc" and argv[1] == "-z":
            return subprocess.CompletedProcess(argv, nc_rc, b"", b"")
        return subprocess.CompletedProcess(argv, 1 if name == "nc" else 0, name + " 1.0\n", "")

    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(shutil, "which", lambda n: "/bin/" + n)
    monkeypatch.setattr(os.path, "realpath", lambda p: p)
    monkeypatch.setattr(subprocess, "run", run)
    digest = hashlib.sha256(marker.read_bytes()).hexdigest()
    monkeypatch.setattr(sys, "argv", ["x", digest, ",".join(names), "20480", HANDLE])
    exec(admission.TOOLS, {})
    return json.loads(capsys.readouterr().out)["tools"]


def test_nc_counts_only_when_it_connects(monkeypatch, tmp_path, capsys):
    assert run_tools(monkeypatch, tmp_path, capsys, nc_rc=1)["nc"]["ran"] is False


def test_nc_connection_success_is_usable(monkeypatch, tmp_path, capsys):
    assert run_tools(monkeypatch, tmp_path, capsys, nc_rc=0)["nc"]["ran"] is True


def test_proxy_traversal_must_be_measured(monkeypatch):
    def remote(manager, worker, row, route, argv, **kw):
        if argv[0] == "date":
            return str(time.time())
        if argv[0] == "sh" and "curl" in argv[2]:
            return "000 200"  # no CONNECT through the proxy
        return json.dumps({"manifest": False}) if argv[0] == "/usr/bin/python3" else ""

    monkeypatch.setattr(admission, "remote", remote)
    monkeypatch.setattr(session, "ssh", lambda *a, **k: subprocess.CompletedProcess([], 1, b"", b""))
    checks = admission.guest_checks(None, HANDLE, {"compute": {"publication": {"manifest": "1" * 64}}}, "portal")
    assert not checks["R6"]["ok"] and not checks["R3"]["ok"] and not checks["R4"]["ok"]


# --- FOSS 8: a changed boot id or host key is a replaced state --------------------------------------------


def test_replaced_machine_is_held_not_reconnected(lease, monkeypatch):  # noqa: F811
    admitted_row(lease)
    monkeypatch.setattr(session, "access", lambda *a: None)
    monkeypatch.setattr(session, "identity", lambda *a, **k: {"boot_id": "boot-2"})
    run = Mock()
    monkeypatch.setattr(session, "ssh", run)
    out, code = admission.connect(lease.m, args_for())
    assert code == 1 and out["reason"] == "environment_replaced" and out["ssh_argv"] is None
    assert parse(out["next_argv"]).compute_action == "down"
    run.assert_not_called()
    stored = lease.m.record(HANDLE)["compute"]
    assert stored["replaced"]["changed"] == ["boot_id"] and "proof" not in stored
    assert admission.derive(lease.m, HANDLE, lease.m.record(HANDLE))["state"] == "replaced"


# --- Major 8: recovery JSON names an action valid for the state it describes ------------------------------


def test_connect_refusal_clears_session_argv_and_offers_resume(lease, monkeypatch):  # noqa: F811
    admitted_row(lease)
    monkeypatch.setattr(admission, "live_proof", Mock(side_effect=BridgeError("x", code="environment_unverified")))
    out, code = admission.connect(lease.m, args_for())
    assert code == 1 and out["ssh_argv"] is None and out["attach_argv"] is None
    parsed = parse(out["next_argv"])
    assert parsed.compute_action == "up" and parsed.resume == HANDLE
    lease.m._store(HANDLE, None)
    out, _ = admission.connect(lease.m, args_for())
    assert parse(out["next_argv"]).compute_action == "list"


def test_refused_allocation_offers_the_exact_configuration_action(tmp_path, monkeypatch):
    from dot_bridge import cloud_worker_env as cwe

    manager = SimpleNamespace(home=tmp_path, asb=Mock(), start=Mock(side_effect=cwe.CloudEnvConfigError("stale")))
    monkeypatch.setattr(cwe, "cloudenv_command", Mock(side_effect=cwe.CloudEnvConfigError("not found")))
    args = SimpleNamespace(resume=None, ttl="2h", route="auto", output=None, config_name=None)
    out, code = admission.launch(manager, args)
    assert code == 1 and out["next_argv"][-4:] == [
        "create",
        "--compute-configuration",
        cwe.COMPUTE_CONFIG_NAME,
        "--json",
    ]
    parse(out["next_argv"])
    offered = [
        launcher_command(),
        "--codex-home",
        str(tmp_path),
        "configuration",
        "update",
        "--compute-configuration",
        "dot-bridge compute",
        "--if-release",
        "a" * 64,
    ]
    monkeypatch.setattr(cwe, "cloudenv_command", Mock(return_value=({"next_argv": offered}, 1)))
    out, _ = admission.launch(manager, args)
    assert out["next_argv"] == [*offered, "--json"]
    parse(out["next_argv"])


def test_ready_line_names_handle_route_command_and_expiry():
    out = {
        "handle": HANDLE,
        "lease_class": "draft",
        "route_chosen": "portal",
        "expires_at": "2026-12-18T10:00:00Z",
        "ssh_argv": [launcher_command(), "--codex-home", "C:/p", "compute", "ssh", HANDLE, "--route", "portal"],
    }
    line = admission.ready_line(out)
    assert line.startswith(f"READY {HANDLE} draft portal | ")
    assert "compute ssh " + HANDLE in line and line.endswith("| expires 2026-12-18T10:00:00Z")


@pytest.mark.parametrize("name", ["START", "HOST", "RELAY"])
def test_guest_scripts_parse_as_posix_shell(name):
    import shutil

    shell = shutil.which("sh") or shutil.which("bash")
    if not shell:
        pytest.skip("No POSIX shell for a syntax check")
    script = getattr(session, name)
    assert subprocess.run([shell, "-n", "-c", script], capture_output=True).returncode == 0
    if name == "RELAY":
        compile(script.split("-c '", 1)[1].rsplit("'", 1)[0], "relay-wait", "exec")
        assert '-port "$3"' in script


def stub_portal(monkeypatch):
    monkeypatch.setattr(session, "portal_token", lambda directory: "a" * 64)
    monkeypatch.setattr(session.compute_keys, "directory", lambda *a, **k: nullcontext())
    opened = Mock()
    monkeypatch.setattr(session.compute_transport, "portal_socket", opened)
    monkeypatch.setattr(session.compute_transport, "pump", Mock())
    monkeypatch.setattr(session.compute_transport, "stdio", lambda: (None, None))
    return opened


def test_certification_traffic_needs_the_admission_ticket(lease, monkeypatch):  # noqa: F811
    row = admitted_row(lease, admission="certifying")
    opened = stub_portal(monkeypatch)
    monkeypatch.delenv(session.TICKET_ENV, raising=False)
    for state in ("allocating", "certifying", "incomplete"):
        row["compute"]["admission"] = state
        lease.m._store(HANDLE, row)
        with pytest.raises(BridgeError):
            session.proxy(lease.m, HANDLE + ".dbr")  # stock ssh: no ticket, no lease before admission
    row["compute"]["admission"] = "certifying"
    token = admission.issue(row["compute"], "certify")
    lease.m._store(HANDLE, row)
    monkeypatch.setenv(session.TICKET_ENV, token)
    session.proxy(lease.m, HANDLE + ".dbr")
    assert opened.call_args.args[1:] == (ORIGIN, "a" * 64)
    monkeypatch.setenv(session.TICKET_ENV, "f" * 64)  # a guessed ticket
    with pytest.raises(BridgeError):
        session.proxy(lease.m, HANDLE + ".dbr")


def test_stock_proxy_proves_live_and_refuses_after_invalidation(lease, monkeypatch):  # noqa: F811
    row = admitted_row(lease)
    admission.stamp(row["compute"], HANDLE, {"boot_id": "boot-1"})
    lease.m._store(HANDLE, row)
    stub_portal(monkeypatch)
    monkeypatch.delenv(session.TICKET_ENV, raising=False)
    live = Mock(return_value=({"boot_id": "boot-1"}, time.time() + 9000))
    monkeypatch.setattr(admission, "live_proof", live)
    session.proxy(lease.m, HANDLE + ".dbr")
    row = lease.m.record(HANDLE)
    assert live.call_count == 1 and row["compute"]["proof"]["live"]
    for clock in ("wall", "mono"):  # Older than the proof that stands for a new one.
        row["compute"]["proof"][clock] -= admission.STANDING_PROOF_S + 1
    lease.m._store(HANDLE, row)
    live.side_effect = BridgeError("released", code="environment_unverified")
    with pytest.raises(BridgeError):
        session.proxy(lease.m, HANDLE + ".dbr")
    assert "proof" not in lease.m.record(HANDLE)["compute"]
    with pytest.raises(BridgeError):
        session.known_host(lease.m, HANDLE + ".dbr")  # no fresh live proof and a refusing authority


def test_session_ticket_dies_with_its_proof(lease, monkeypatch):  # noqa: F811
    row, host = with_pin(lease)
    admission.stamp(row["compute"], HANDLE, {"boot_id": "boot-1"})
    token = admission.issue(row["compute"], "session")
    lease.m._store(HANDLE, row)
    monkeypatch.setattr(admission, "live_proof", Mock(side_effect=AssertionError("ticket stands for the proof")))
    monkeypatch.setenv(session.TICKET_ENV, token)
    assert session.known_host(lease.m, HANDLE + ".dbr").endswith(host)
    row = lease.m.record(HANDLE)
    admission.stamp(row["compute"], HANDLE, {"boot_id": "boot-1"})  # a newer proof replaces the bound one
    lease.m._store(HANDLE, row)
    monkeypatch.setattr(admission, "live_proof", Mock(side_effect=BridgeError("gone", code="environment_unverified")))
    with pytest.raises(BridgeError):
        session.known_host(lease.m, HANDLE + ".dbr")


def test_stock_path_uses_a_cached_proof_only_during_an_outage(lease, monkeypatch):  # noqa: F811
    row, host = with_pin(lease)
    admission.stamp(row["compute"], HANDLE, {"boot_id": "boot-1"})
    lease.m._store(HANDLE, row)
    monkeypatch.delenv(session.TICKET_ENV, raising=False)
    monkeypatch.setattr(admission, "live_proof", Mock(side_effect=httpx.ConnectError("down")))
    assert session.known_host(lease.m, HANDLE + ".dbr").endswith(host)
    row = lease.m.record(HANDLE)
    row["compute"]["proof"]["boot_id"] = "boot-0"  # bound to another boot
    lease.m._store(HANDLE, row)
    with pytest.raises(httpx.ConnectError):
        session.known_host(lease.m, HANDLE + ".dbr")


def test_connect_hands_its_ticket_only_to_its_own_ssh(lease, monkeypatch):  # noqa: F811
    admitted_row(lease)
    monkeypatch.setattr(admission, "live_proof", Mock(return_value=({"boot_id": "boot-1"}, time.time() + 9000)))
    seen = {}

    def run(argv, **kw):
        seen["env"] = kw.get("env") or {}
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(session.ssh_family, "run", run)
    monkeypatch.setattr(session.compute_keys, "read_pins", lambda directory: {HANDLE: None})
    monkeypatch.setattr(
        session.compute_keys, "directory", lambda *a, **k: nullcontext(SimpleNamespace(path=lease.m.home))
    )
    assert admission.connect(lease.m, args_for()) == (None, 0)
    token = seen["env"][session.TICKET_ENV]
    assert admission.valid_ticket(lease.m.record(HANDLE)["compute"], token)["kind"] == "session"
    assert session.TICKET_ENV not in __import__("os").environ


def test_reserved_routes_refused_before_any_process(monkeypatch):
    run = Mock()
    monkeypatch.setattr(session.ssh_family, "run", run)
    for route in ("tailnet", "tunnel"):
        with pytest.raises(BridgeError) as caught:
            session.ssh(None, HANDLE, {"compute": {"ssh": {}}}, route, ["true"])
        assert caught.value.code == "route_not_enabled"
    run.assert_not_called()


def test_a_grant_shorter_than_the_request_is_named_and_only_its_end_degrades(lease):  # noqa: F811
    """The service gives at most 6 hours at a time, and the timer renews. Until 2026-12-26 such a lease had no login."""
    row = admitted_row(lease)
    start = time.time() - 80
    row["create_at"] = start
    row["compute"]["grant"] = start + 5400
    out = admission.derive(lease.m, HANDLE, row)
    assert out["short_grant"] and out["reason"] != "insufficient_lifetime" and out["ssh_argv"], out
    row["compute"]["grant"] = time.time() + 30
    out = admission.derive(lease.m, HANDLE, row)
    assert out["state"] == "degraded" and out["reason"] == "insufficient_lifetime" and out["ssh_argv"] is None
    assert parse(out["next_argv"]).compute_action == "checkpoint"


def test_concurrent_live_proof_prefers_a_refusal_over_an_outage(lease, monkeypatch):  # noqa: F811
    from dot_bridge import compute_lifecycle, compute_portal

    row = admitted_row(lease, portal_host_key="pin")
    admission.stamp(row["compute"], HANDLE, {"boot_id": "boot-1"})
    lease.m._store(HANDLE, row)
    monkeypatch.setattr(admission, "proof", Mock(side_effect=httpx.ConnectError("down")))
    monkeypatch.setattr("dot_bridge.cloud_worker_env.guest_manifest", Mock())
    monkeypatch.setattr(compute_portal, "host_key_pin", Mock(return_value="pin"))
    monkeypatch.setattr(session, "identity", lambda *a, **k: {"boot_id": "boot-1"})
    monkeypatch.setattr(session, "origin", lambda *a: ORIGIN)
    monkeypatch.setattr(
        compute_lifecycle, "grant_deadline", Mock(side_effect=BridgeError("gone", code="environment_unverified"))
    )
    with pytest.raises(BridgeError):
        admission.live_proof(lease.m, HANDLE, lease.m.record(HANDLE))
    run = Mock()
    monkeypatch.setattr(session, "ssh", run)
    assert admission.connect(lease.m, args_for())[1] == 1
    run.assert_not_called()
    # With every check passing, the proof is the identity and live grant.
    monkeypatch.setattr(admission, "proof", Mock())
    monkeypatch.setattr(compute_lifecycle, "grant_deadline", Mock(return_value=123.0))
    assert admission.live_proof(lease.m, HANDLE, lease.m.record(HANDLE)) == ({"boot_id": "boot-1"}, 123.0)


def test_unavailable_classification(monkeypatch):
    from dot_bridge.errors import AsbRpcError

    def rpc(code, status=200):
        exc = AsbRpcError.__new__(AsbRpcError)
        exc.rpc_code, exc.status_code, exc.code = code, status, "asb_rpc_error"
        return exc

    assert admission.unavailable(httpx.ConnectError("x"))
    with monkeypatch.context() as patch:  # While another thread imports it for the first time.
        patch.setitem(sys.modules, "httpx", types.ModuleType("httpx"))
        assert admission.unavailable(ConnectionError("x")) and not admission.unavailable(ValueError("x"))
    assert admission.unavailable(rpc("UNAVAILABLE")) and admission.unavailable(rpc(14))
    assert admission.unavailable(rpc("INTERNAL", 503))
    # Throttling and internal service errors are the authority not answering, not a refusal (C8, live).
    assert admission.unavailable(rpc("INTERNAL")) and admission.unavailable(rpc("RESOURCE_EXHAUSTED", 429))
    for definitive in (rpc("PERMISSION_DENIED", 403), rpc("NOT_FOUND", 404), BridgeError("x")):
        assert not admission.unavailable(definitive)


def test_connect_refusal_names_the_handle(lease, monkeypatch):  # noqa: F811
    admitted_row(lease)
    monkeypatch.setattr(admission, "live_proof", Mock(side_effect=BridgeError("x", code="asb_rpc_error")))
    out, code = admission.connect(lease.m, args_for())
    assert code == 1 and out["handle"] == HANDLE and out["reason"] == "asb_rpc_error"


# --- C8: outages never mask contrary evidence; replacement, recovery, resume, timer and key cleanup ---------


def test_outage_cannot_mask_a_changed_pin_or_extend_the_grant(lease, monkeypatch):  # noqa: F811
    from dot_bridge import compute_lifecycle, compute_portal

    row = admitted_row(lease, portal_host_key="pin")
    admission.stamp(row["compute"], HANDLE, {"boot_id": "boot-1"})
    lease.m._store(HANDLE, row)
    monkeypatch.setattr(admission, "proof", Mock(side_effect=httpx.ConnectError("down")))
    monkeypatch.setattr("dot_bridge.cloud_worker_env.guest_manifest", Mock())
    monkeypatch.setattr(session, "identity", lambda *a, **k: {"boot_id": "boot-1"})
    monkeypatch.setattr(session, "origin", lambda *a: ORIGIN)
    monkeypatch.setattr(compute_portal, "host_key_pin", Mock(return_value="another pin"))
    monkeypatch.setattr(compute_lifecycle, "grant_deadline", Mock(return_value=time.time() + 9000))
    with pytest.raises(BridgeError) as caught:
        admission.live_proof(lease.m, HANDLE, lease.m.record(HANDLE))
    assert not isinstance(caught.value, httpx.HTTPError)
    # Same outage, matching pin, but a shorter grant was read: the cache never extends it.
    monkeypatch.setattr(compute_portal, "host_key_pin", Mock(return_value="pin"))
    short = time.time() + 100
    monkeypatch.setattr(compute_lifecycle, "grant_deadline", Mock(return_value=short))
    assert admission.prove(lease.m, HANDLE, lease.m.record(HANDLE)) == short


def test_guest_identity_reports_a_replacement_without_its_listener(tmp_path, monkeypatch, capsys):
    import sys
    from pathlib import Path

    (tmp_path / "proc/sys/kernel/random").mkdir(parents=True)
    (tmp_path / "proc/sys/kernel/random/boot_id").write_text("boot-2\n")
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(sys, "argv", ["x", HANDLE, str(tmp_path / "proc")])
    exec(session.GUEST_IDENTITY, {})
    seen = json.loads(capsys.readouterr().out)
    assert seen["boot_id"] == "boot-2" and seen["daemon"] is False and seen["host_fingerprint"] is None
    monkeypatch.setattr(session, "shell", lambda *a: json.dumps(seen))
    row = {"compute": {"generation": HANDLE, "ssh": {"port": 20480, "boot_id": "boot-1"}}}
    with pytest.raises(session.Replaced):
        session.identity(None, row)


@pytest.mark.parametrize("exempt", [None, [], ["127.0.0.1/32"], ["127.0.0.1/32,::1/128", "x"], ["10.0.0.0/8"]])
def test_penalty_exemption_must_be_exact(monkeypatch, exempt):
    good = dict(
        port=20480,
        daemon=True,
        complete_tables=True,
        lease_listening=True,
        lease_loopback_only=True,
        lease_socket_owned=True,
        penalty_exempt=exempt,
    )
    monkeypatch.setattr(session, "shell", lambda *a: json.dumps(good))
    with pytest.raises(BridgeError):
        session.identity(None, {"compute": {"generation": HANDLE, "ssh": {"port": 20480}}})


def test_identity_pins_the_certified_daemon_process(monkeypatch):
    good = dict(
        port=20480,
        daemon=True,
        complete_tables=True,
        lease_listening=True,
        lease_loopback_only=True,
        lease_socket_owned=True,
        penalty_exempt=["127.0.0.1/32,::1/128"],
        pid=8,
        birth="99",
    )
    monkeypatch.setattr(session, "shell", lambda *a: json.dumps(good))
    with pytest.raises(BridgeError):
        session.identity(None, {"compute": {"generation": HANDLE, "ssh": {"port": 20480, "pid": 7, "birth": "99"}}})
    assert session.identity(None, {"compute": {"generation": HANDLE, "ssh": {"port": 20480, "pid": 8, "birth": "99"}}})


def test_replacement_reason_repeats_without_authority_reads(lease, monkeypatch):  # noqa: F811
    from dot_bridge import compute_lifecycle

    admitted_row(lease, replaced={"changed": ["boot_id"]})
    out, code = admission.connect(lease.m, args_for())
    assert code == 1 and out["reason"] == "environment_replaced" and parse(out["next_argv"]).compute_action == "down"
    out, code = admission.connect(lease.m, args_for())
    assert out["reason"] == "environment_replaced"
    lease.m.asb.unary.reset_mock()
    monkeypatch.setattr(compute_lifecycle, "proof", Mock(side_effect=AssertionError("no authority read")))
    out, code = compute_lifecycle.command(lease.m, "status", HANDLE)
    assert out["state"] == "replaced" and parse(out["next_argv"]).compute_action == "down"
    lease.m.asb.unary.assert_not_called()


def test_full_grant_in_checkpoint_margin_recovers_by_checkpoint(lease, monkeypatch):  # noqa: F811
    start = time.time() - 7150
    admitted_row(lease, clock=start)
    row = lease.m.record(HANDLE)
    row["compute"]["grant"] = start + 7200  # the full requested lifetime was granted; it has nearly elapsed
    lease.m._store(HANDLE, row)
    monkeypatch.setattr(admission, "live_proof", Mock(return_value=({"boot_id": "boot-1"}, start + 7200)))
    run = Mock()
    monkeypatch.setattr(session, "ssh", run)
    out, code = admission.connect(lease.m, args_for())
    assert code == 1 and out["reason"] == "insufficient_lifetime" and out["ssh_argv"] is None
    assert parse(out["next_argv"]).compute_action == "checkpoint"
    run.assert_not_called()


def test_resume_refuses_a_lease_on_the_shared_configuration(lease, monkeypatch):  # noqa: F811
    from dot_bridge import cloud_worker_env as cwe

    row = admitted_row(lease)
    row["compute"]["publication"]["name"] = cwe.CONFIG_NAME
    lease.m._store(HANDLE, row)
    admit = Mock()
    monkeypatch.setattr(admission, "admit", admit)
    monkeypatch.setattr("dot_bridge.compute_maintenance.spawn", Mock())
    args = SimpleNamespace(resume=HANDLE, ttl="2h", route="auto", output=None, config_name=None)
    out, code = admission.launch(lease.m, args)
    assert code == 1 and out["ssh_argv"] is None
    admit.assert_not_called()


def test_timer_drops_the_proof_on_a_definitive_refusal_only(lease):  # noqa: F811
    from dot_bridge.errors import AsbRpcError

    row = admitted_row(lease)
    admission.stamp(row["compute"], HANDLE, {"boot_id": "boot-1"})
    lease.m._store(HANDLE, row)
    outage = AsbRpcError.__new__(AsbRpcError)
    outage.rpc_code, outage.status_code, outage.code = "UNAVAILABLE", 200, "asb_rpc_error"
    admission.invalidate(lease.m, HANDLE, outage)
    assert "proof" in lease.m.record(HANDLE)["compute"]
    admission.invalidate(lease.m, HANDLE, BridgeError("ownership refused", code="environment_unverified"))
    assert "proof" not in lease.m.record(HANDLE)["compute"]


def test_erase_removes_both_key_layouts_and_spares_siblings(tmp_path):
    sibling = HANDLE[:-1] + "b"
    keys.identity(tmp_path, HANDLE)
    keys.identity(tmp_path, sibling)
    legacy = tmp_path / ".dot_bridge/compute-ssh" / HANDLE
    legacy.mkdir()
    for name in ("client", "client.pub", "portal-token"):
        (legacy / name).write_text("legacy")
    keys.erase(tmp_path, HANDLE)
    assert not legacy.exists()
    assert not (tmp_path / ".dot_bridge/compute-ssh" / (HANDLE + ".dbr")).exists()
    assert (tmp_path / ".dot_bridge/compute-ssh" / (sibling + ".dbr") / "client").is_file()


def test_commit_proves_against_the_stored_row_then_withdraws_certification(lease, monkeypatch):  # noqa: F811
    from dot_bridge.compute_draft import check_row

    row = admitted_row(lease, admission="certifying", timer={"last_tick": time.time()})
    admission.issue(row["compute"], "certify")
    lease.m._store(HANDLE, row)

    def live(manager, worker, current):
        check_row(manager, worker, current)  # the real proof fences the stored row first
        return {"boot_id": "boot-1"}, time.time() + 9000

    monkeypatch.setattr(admission, "live_proof", live)
    committed = admission.commit(lease.m, HANDLE, lease.m.record(HANDLE))
    assert committed["compute"]["admission"] == "admitted"
    assert not any(v["kind"] == "certify" for v in committed["compute"]["tickets"].values())


# --- Major 3 (rev-c8): R6 bounds the true skew below 5 s, whatever the connection setup costs -------------------


def samples(*values):
    it = iter(values)
    return lambda: next(it)


def test_reviewer_case_guest_40_s_behind_after_a_50_s_connection_fails():
    # Setup (50 s) is outside the bracket; the request/response itself is 0.4 s.
    with pytest.raises(BridgeError, match="differs from this PC by -40"):
        admission.clock_check(samples((1050.0, 1010.2, 1050.4)))


@pytest.mark.parametrize(
    "t1,stamp,t2,ok",
    [
        (1000.0, 1004.0, 1000.6, True),  # |3.7| + 0.3 < 5
        (1000.0, 1005.1, 1000.6, False),  # |4.8| + 0.3 >= 5
        (1000.0, 996.0, 1000.2, True),
        (1000.0, 995.0, 1000.2, False),
    ],
)
def test_offset_plus_half_rtt_must_stay_below_5_s(t1, stamp, t2, ok):
    if ok:
        offset, rtt = admission.clock_check(samples((t1, stamp, t2)))
        assert abs(offset) + rtt / 2 < 5
    else:
        with pytest.raises(BridgeError):
            admission.clock_check(samples(*[(t1, stamp, t2)] * 3))


def test_slow_samples_are_retried_then_fail_closed():
    assert admission.clock_check(samples((1000, 1008, 1008), (1010, 1010, 1010))) == (0, 0)
    slow = (1000.0, 1006.0, 1012.0)  # offset 0, but RTT/2 = 6 s cannot bound the skew
    assert admission.clock_check(samples(slow, (1013.0, 1013.1, 1013.2)))[0] == pytest.approx(0.0)
    with pytest.raises(BridgeError, match="every one of 3 samples took too long"):
        admission.clock_check(samples(slow, slow, slow))


def test_r6_reports_the_clock_failure(monkeypatch):
    tools = {n: {"attested": True, "ran": True, "version": True} for n in admission.R4_TOOLS + admission.R5_TOOLS}
    monkeypatch.setattr(
        admission, "remote", guest_remote({"inventory": json.dumps({"manifest": True, "tools": tools})}, {})
    )
    monkeypatch.setattr(session, "ssh", lambda *a, **k: subprocess.CompletedProcess([], 0, b"[detached]", b""))
    monkeypatch.setattr(admission, "clock_sample", lambda *a, **k: (1050.0, 1010.2, 1050.4))
    row = {"compute": {"publication": {"manifest": "1" * 64}, "ssh": {"port": 20480}}}
    checks = admission.guest_checks(None, HANDLE, row, "portal")
    assert not checks["R6"]["ok"] and "-40" in checks["R6"]["detail"]


def test_clock_sample_brackets_only_the_request_and_response(monkeypatch):
    import io

    class Proc:
        def __init__(self, argv, **kw):
            assert argv[-1] == session.shlex.join(["sh", "-c", admission.CLOCK_PROGRAM])
            self.stdout = io.BytesIO(b"ready\n1000.5\n")
            self.stdin = io.BytesIO()

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

        def kill(self):
            pass

    monkeypatch.setattr(session, "ssh_invocation", lambda *a, **k: (["ssh", session.shlex.join(a[4])], None))
    monkeypatch.setattr(admission.ssh_family, "open_ssh", lambda *a, **kw: nullcontext(Proc(*a, **kw)))
    t1, stamp, t2 = REAL_CLOCK_SAMPLE(None, HANDLE, {}, "portal")
    assert stamp == 1000.5 and 0 <= t2 - t1 < 1


def test_erase_keeps_a_directory_that_still_holds_other_data(tmp_path):
    keys.identity(tmp_path, HANDLE)
    keep = tmp_path / ".dot_bridge/compute-ssh" / (HANDLE + ".dbr") / "operator-note"
    keep.write_text("not ours")
    keys.erase(tmp_path, HANDLE)
    assert keep.read_text() == "not ours"


def test_minors_resume_exemption_guard_and_stanza(lease, monkeypatch, tmp_path):  # noqa: F811
    from dot_bridge import cloud_worker_env as cwe

    # Minor 5: a refused resume of an admitted lease on another configuration offers inspection.
    row = admitted_row(lease)
    row["compute"]["publication"]["name"] = cwe.CONFIG_NAME
    lease.m._store(HANDLE, row)
    monkeypatch.setattr("dot_bridge.compute_maintenance.spawn", Mock())
    out, _ = admission.launch(
        lease.m, SimpleNamespace(resume=HANDLE, ttl="2h", route="auto", output=None, config_name=None)
    )
    assert parse(out["next_argv"]).compute_action == "status"
    # Minor 7: a superset of the loopback exemption is refused.
    assert not session.exempt_exactly(["127.0.0.1/32,::1/128,0.0.0.0/0"])
    assert session.exempt_exactly(["::1/128,127.0.0.1/32"])
    # Minor 8: relative platform paths from the SSH home or the exec /tmp directory are refused.
    for text in ("cd; rm -rf .config/x", "rm -rf ./.codex", "rm -rf codex-1", "x=.docker/config.json"):
        with pytest.raises(BridgeError):
            session.require_no_platform_state(text)
    session.require_no_platform_state("/run/codex-ssh/host.pub", "codex --version", ".local/state/x")
    # Minor 12: the stanza disables connection sharing so each connection is proven.
    assert "    ControlPath none" in session.ssh_config(tmp_path)


def test_outage_classification_needs_an_explicit_transient_status():
    from dot_bridge.errors import AsbRpcError

    codeless = AsbRpcError.__new__(AsbRpcError)
    codeless.rpc_code, codeless.status_code, codeless.code = None, 200, "asb_rpc_error"
    assert not admission.unavailable(codeless)  # Minor 11: no longer treated as an outage


def test_stock_proof_runs_outside_the_handle_lock(lease, monkeypatch):  # noqa: F811
    from dot_bridge.compute_draft import operation

    row = admitted_row(lease)
    admission.stamp(row["compute"], HANDLE, {"boot_id": "boot-1"})
    lease.m._store(HANDLE, row)
    stub_portal(monkeypatch)
    monkeypatch.delenv(session.TICKET_ENV, raising=False)

    def live(manager, worker, current):
        with operation(manager, worker, wait=0):  # Minor 10: a parallel connection is not blocked by this proof
            pass
        return {"boot_id": "boot-1"}, time.time() + 9000

    monkeypatch.setattr(admission, "live_proof", live)
    session.proxy(lease.m, HANDLE + ".dbr")
    assert lease.m.record(HANDLE)["compute"]["proof"]["live"]


@pytest.mark.parametrize("has_proof", [True, False])
def test_revocation_fences_inflight_stock_observation(lease, monkeypatch, has_proof):  # noqa: F811
    row = admitted_row(lease)
    if has_proof:
        admission.stamp(row["compute"], HANDLE, {"boot_id": "boot-1"})
        lease.m._store(HANDLE, row)

    def observed(manager, worker, snapshot):
        admission.invalidate(manager, worker, BridgeError("refused"))
        return {"boot_id": "boot-1"}, snapshot["compute"]["grant"]

    monkeypatch.setattr(admission, "live_proof", observed)
    with pytest.raises(BridgeError):
        admission.authorize(lease.m, HANDLE, purpose="proxy")
    assert "proof" not in lease.m.record(HANDLE)["compute"]


def test_timer_bookkeeping_during_stock_read_is_merged(lease, monkeypatch):  # noqa: F811
    from dot_bridge.compute_draft import local

    row = admitted_row(lease)
    admission.stamp(row["compute"], HANDLE, {"boot_id": "boot-1"})
    lease.m._store(HANDLE, row)
    reads = []

    def observed(manager, worker, snapshot):
        reads.append(1)
        if len(reads) == 1:
            current = manager.record(worker)
            current["compute"]["timer"]["last_tick"] += 1
            manager._store(worker, current)
        local(manager, worker, snapshot)
        return {"boot_id": "boot-1"}, snapshot["compute"]["grant"]

    monkeypatch.setattr(admission, "live_proof", observed)
    ticked = row["compute"]["timer"]["last_tick"] + 1
    saved = admission.authorize(lease.m, HANDLE, purpose="proxy")[1]["compute"]
    assert saved["proof"]["live"] and saved["timer"]["last_tick"] == ticked
    assert len(reads) == 1  # a timer tick beside a login costs the login nothing


def test_shortened_grant_fences_stock_read(lease, monkeypatch):  # noqa: F811
    admitted_row(lease)
    shorter = time.time() + 1

    def observed(manager, worker, snapshot):
        current = manager.record(worker)
        current["compute"]["grant"] = shorter
        manager._store(worker, current)
        return {"boot_id": "boot-1"}, snapshot["compute"]["grant"]

    monkeypatch.setattr(admission, "live_proof", observed)
    with pytest.raises(BridgeError):
        admission.authorize(lease.m, HANDLE, purpose="proxy")
    assert lease.m.record(HANDLE)["compute"]["grant"] == shorter


@pytest.mark.parametrize("status", [408, 409, 425, 429, 500, 502, 503, 504, *range(520, 527), 530])
def test_stock_explicit_outage_uses_recent_bound_proof(lease, monkeypatch, status):  # noqa: F811
    from dot_bridge.errors import AsbRpcError

    row = admitted_row(lease)
    admission.stamp(row["compute"], HANDLE, {"boot_id": "boot-1"})
    lease.m._store(HANDLE, row)
    monkeypatch.setattr(admission, "live_proof", Mock(side_effect=AsbRpcError("busy", status_code=status)))
    assert admission.authorize(lease.m, HANDLE, purpose="proxy")[1]["compute"]["proof"] == row["compute"]["proof"]


@pytest.mark.parametrize(
    "burst,denied,calls,ok",
    [
        (1, False, 2, True),
        (2, False, 3, True),
        (3, False, 4, True),
        (4, False, 4, False),
        (0, True, 1, False),
        (3, True, 4, False),
        (3, "revoked_during_pause", 4, False),
        (3, "outage", 4, False),
    ],
)
def test_stock_confirms_only_ambiguous_read(lease, monkeypatch, burst, denied, calls, ok):  # noqa: F811
    from dot_bridge import compute_portal
    from dot_bridge.errors import AsbRpcError

    row = admitted_row(lease)
    pin = row["compute"]["portal_host_key"]
    admission.stamp(row["compute"], HANDLE, {"boot_id": "boot-1"})
    lease.m._store(HANDLE, row)
    tail = AsbRpcError("denied", rpc_code="PERMISSION_DENIED", status_code=200) if denied is True else pin
    if denied == "outage":
        tail = AsbRpcError("unavailable", status_code=524)
    read = Mock(side_effect=[AsbRpcError("ambiguous", status_code=200) for _ in range(burst)] + [tail])
    grant = Mock(return_value=row["compute"]["grant"])
    revoke = denied == "revoked_during_pause"

    def backoff(attempt, retry_after=None):
        if revoke and attempt == 2:
            admission.invalidate(lease.m, HANDLE, BridgeError("refused"))
        return 0.001

    monkeypatch.setattr("dot_bridge.asb.backoff", backoff)
    monkeypatch.setattr(admission, "proof", Mock())
    monkeypatch.setattr("dot_bridge.cloud_worker_env.guest_manifest", Mock())
    monkeypatch.setattr(compute_portal, "host_key_pin", read)
    monkeypatch.setattr(session, "origin", lambda *a: ORIGIN)
    monkeypatch.setattr(session, "identity", lambda *a: {"boot_id": "boot-1"})
    monkeypatch.setattr(admission.compute_lifecycle, "grant_deadline", grant)
    if ok:
        admission.authorize(lease.m, HANDLE, purpose="proxy")
    else:
        with pytest.raises(BridgeError if revoke else AsbRpcError):
            admission.authorize(lease.m, HANDLE, purpose="proxy")
    assert read.call_count == calls
    grant.assert_called_once()
    assert ("proof" in lease.m.record(HANDLE)["compute"]) == ok


def test_cleanup_leaves_replacement_empty_directory(tmp_path, monkeypatch):
    from contextlib import contextmanager

    keys.identity(tmp_path, HANDLE)
    original = keys.directory
    directory_replaced = []

    @contextmanager
    def replaced(*args, **kwargs):
        with original(*args, **kwargs) as pinned:
            path = pinned.path
            yield pinned
        try:
            path.parent.rename(path.parent.with_name("moved"))
        except PermissionError:
            # Windows denies renaming the open parent until its handle is released.
            directory_replaced.append(False)
        else:
            path.mkdir(parents=True)
            directory_replaced.append(True)

    monkeypatch.setattr(keys, "directory", replaced)
    keys.erase(tmp_path, HANDLE)
    assert len(directory_replaced) == 1
    assert (tmp_path / ".dot_bridge/compute-ssh" / (HANDLE + ".dbr")).is_dir() == directory_replaced[0]


@pytest.mark.parametrize(
    "stage", ["prepare", "identity", "login", "nonce", "wrong_key", "positive_control", "upload", "download", "cleanup"]
)
def test_route_failure_identifies_each_certification_phase(monkeypatch, stage):
    import hashlib

    # Advance beyond the login budget on a timeout without sleeping.
    now = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    data = []
    sequence = iter(["login", "nonce", "wrong_key", "positive_control", "upload", "download"])

    def inject(phase):
        if phase == stage or (phase == "cleanup" and stage == "download"):
            now[0] += 31
            raise subprocess.TimeoutExpired(["sensitive-argv"], 30, stderr=b"sensitive-stderr")

    def ssh(*args, **kwargs):
        phase = next(sequence)
        inject(phase)
        if phase == "wrong_key":
            return subprocess.CompletedProcess([], 255, b"", b"Permission denied (publickey).")
        if phase == "upload":
            data.append(kwargs["input"])
            output = hashlib.sha256(data[0]).hexdigest().encode()
        elif phase == "download":
            output = data[0]
        else:
            output = b"agent" if phase == "login" else args[4][-1].encode()
        return subprocess.CompletedProcess([], 0, output, b"")

    monkeypatch.setattr(session, "identity", lambda *args: inject("identity"))
    monkeypatch.setattr(session, "shell", lambda *args: inject("cleanup"))
    monkeypatch.setattr(session, "ssh", ssh)
    result = admission.observe(
        lambda: admission.certify(None, HANDLE, {}, "portal", "wrong", lambda: inject("prepare"))
    )
    assert not result["ok"] and result["route"] == "portal" and result["phase"] == stage
    assert result["attempt"] == 1 and result["returncode"] is None and result["elapsed"] == 31
    assert result["cause"] == "TimeoutExpired" and "sensitive" not in json.dumps(result)
    assert f"phase={stage}" in result["detail"]  # detail is also the field copied into the drill log
    if stage == "download":
        assert result["cleanup"]["phase"] == "cleanup"


def test_retry_preserves_unresolved_authority(monkeypatch):
    from dot_bridge import asb
    from dot_bridge.errors import AsbRpcError

    ambiguous = AsbRpcError("authority", status_code=200)
    read = Mock(side_effect=[ambiguous, asb.Throttled("busy", status_code=429)])
    monkeypatch.setattr(asb, "backoff", lambda *a: 0)
    with pytest.raises(AsbRpcError) as caught:
        asb.retry_rpc(read, confirm_ambiguous_read=True)
    assert caught.value is ambiguous and read.call_count == 2


@pytest.mark.parametrize("partial", [False, True])
def test_timer_schedules_against_renewal_grant(lease, monkeypatch, partial):  # noqa: F811
    from dot_bridge import compute_checkpoint
    from dot_bridge import compute_lifecycle as lifecycle

    now = time.time()
    row = admitted_row(lease, clock=now, checkpoint={"verified_at": now - 100})
    grant = now + 25
    outage = TimeoutError()
    outage.partial = {"grant": grant}
    monkeypatch.setattr(lifecycle, "grant_deadline", lambda *a: now + 7000)
    renewal = Mock(side_effect=outage) if partial else Mock(return_value=({"boot_id": "boot-1"}, grant))
    monkeypatch.setattr(admission, "live_proof", renewal)
    copy = Mock(return_value={"verified_at": now})
    monkeypatch.setattr(compute_checkpoint, "copy_outputs", copy)
    lifecycle.maintain(lease.m, HANDLE, row, now=now)
    member = lease.m.record(HANDLE)["compute"]
    assert member["grant"] == grant and member["timer"]["next_due"] <= grant
    copy.assert_called_once()


def test_first_manifest_keeps_caller_deadline(monkeypatch):
    from dot_bridge import compute_lifecycle, compute_portal
    from dot_bridge.upstream import current_deadline, request_deadline

    budgets = []
    monkeypatch.setattr(
        "dot_bridge.cloud_worker_env.guest_manifest", lambda *a, **kw: budgets.append(current_deadline())
    )
    monkeypatch.setattr(admission, "proof", Mock())
    monkeypatch.setattr(compute_portal, "host_key_pin", Mock(return_value="pin"))
    monkeypatch.setattr(session, "identity", Mock(return_value={"boot_id": "b"}))
    monkeypatch.setattr(compute_lifecycle, "grant_deadline", Mock(return_value=123))
    row = {"environment_id": "e", "compute": {"publication": {"manifest": "m"}, "portal_host_key": "pin"}}
    deadline = time.monotonic() + 210
    with request_deadline(deadline):
        admission.live_proof(SimpleNamespace(service=Mock()), HANDLE, row)
    assert budgets == [deadline]


def test_replacement_is_persisted_across_proof_refresh(lease, monkeypatch):  # noqa: F811
    admitted_row(lease)
    replaced = session.Replaced("machine changed", code="environment_replaced")

    def observe(manager, worker, snapshot):
        current = manager.record(worker)
        admission.stamp(current["compute"], worker, {"boot_id": "boot-1"})
        manager._store(worker, current)
        raise replaced

    observations = iter([observe, Mock(side_effect=TimeoutError())])
    monkeypatch.setattr(admission, "live_proof", lambda *a: next(observations)(*a))
    with pytest.raises(session.Replaced):
        admission.authorize(lease.m, HANDLE, purpose="proxy")
    assert lease.m.record(HANDLE)["compute"]["replaced"]


def test_delayed_timer_delivery_keeps_later_success(lease, monkeypatch):  # noqa: F811
    row = admitted_row(lease)
    refusal = BridgeError("grant refused")
    monkeypatch.setattr(admission.compute_lifecycle, "grant_deadline", Mock(side_effect=refusal))
    with pytest.raises(BridgeError):
        admission.compute_lifecycle.maintain(lease.m, HANDLE, row)
    monkeypatch.setattr(admission, "live_proof", Mock(return_value=({"boot_id": "boot-1"}, row["compute"]["grant"])))
    refreshed = admission.authorize(lease.m, HANDLE, purpose="proxy")[1]["compute"]
    admission.invalidate(lease.m, HANDLE, refusal)
    assert lease.m.record(HANDLE)["compute"] == refreshed


def test_stock_conflict_only_bounds_retry(monkeypatch):
    from dot_bridge.compute_draft import LeaseRowChanged
    from dot_bridge.upstream import current_deadline, request_deadline

    budgets = []

    def observe(*args):
        budgets.append(current_deadline())
        if len(budgets) == 1:
            raise LeaseRowChanged("concurrent tick")
        return "ok"

    monkeypatch.setattr(admission, "_authorize", observe)
    started = time.monotonic()
    with request_deadline(started + 210):
        assert admission.authorize(None, HANDLE, purpose="proxy") == "ok"
    assert budgets[0] == started + 210
    assert started + 60 <= budgets[1] <= time.monotonic() + 60


def test_only_extra_confirmation_has_short_budget(monkeypatch):
    from dot_bridge import asb
    from dot_bridge.upstream import current_deadline, request_deadline

    budgets = []

    def read():
        budgets.append(current_deadline())
        if len(budgets) <= 3:
            raise asb.AsbRpcError("ambiguous", status_code=200)
        return "verified"

    monkeypatch.setattr(asb, "backoff", lambda *a: 0)
    started = time.monotonic()
    with request_deadline(started + 210):
        assert asb.retry_rpc(read, confirm_ambiguous_read=True) == "verified"
    assert budgets[:3] == [started + 210] * 3
    assert started + 60 <= budgets[3] <= time.monotonic() + 60


def test_restarted_observer_reads_persisted_admission_revision(lease):  # noqa: F811
    import sys

    row = admitted_row(lease)
    admission.record_failure(lease.m, HANDLE, row, BridgeError("owner refused"))
    # A separate interpreter opens the production ledger, with no service or profile credentials.
    program = """
import json, sys
from pathlib import Path
from dot_bridge import compute_admission as admission
from dot_bridge.env_access import Environments
store = Environments(Path(sys.argv[1]), None, None)
member = store.record(sys.argv[2])["compute"]
print(json.dumps([member["admission_revision"], "proof" in member, "tickets" in member]))
"""
    result = subprocess.run(
        [sys.executable, "-c", program, str(lease.m.home), HANDLE],
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    assert json.loads(result.stdout) == [1, False, False]


def test_timer_retains_shorter_grant_before_checkpoint_setup(lease, monkeypatch):  # noqa: F811
    now = time.time()
    row = admitted_row(lease, clock=now, admission="allocating", checkpoint_required=False)
    monkeypatch.setattr(admission.compute_lifecycle, "grant_deadline", lambda *a: now + 25)
    assert not lease.m._check_lease(HANDLE, row)
    member = lease.m.record(HANDLE)["compute"]
    assert member["grant"] == now + 25 and "proof" not in member


@pytest.mark.parametrize("source", ["guest_tailnet", "routes"])
def test_guest_recertification_outage_preserves_admission_evidence(lease, source):  # noqa: F811
    row = admitted_row(lease, guest_options={}, guest_node={"node_sha": "existing"})
    member = row["compute"]
    admission.stamp(member, HANDLE, member["ssh"])
    token = admission.issue(member, "session")
    outage = {"ok": False, "error_class": "transient"}
    if source == "routes":
        member["routes"] = {"portal": outage, "tailnet": outage}
        member["checks"]["R2"] = {"ok": False}
    else:
        member["checks"].update(guest_tls={"ok": True}, guest_tailnet={"ok": True})
        member["checks"][source] = outage
    lease.m._store(HANDLE, row)
    after = admission.commit(lease.m, HANDLE, row)["compute"]
    assert after.get("admission_revision", 0) == 0 and after["proof"] == member["proof"]
    assert admission.valid_ticket(after, token)


def test_failed_guest_recertification_withdraws_authority(lease):  # noqa: F811
    row = admitted_row(lease, guest_options={}, guest_node={"node_sha": "existing-device"})
    member = row["compute"]
    for name in ("guest_tls", "guest_tailnet"):
        member["checks"][name] = {"ok": name != "guest_tailnet"}
    admission.issue(member, "session")
    lease.m._store(HANDLE, row)
    assert admission.derive(lease.m, HANDLE, row)["ssh_argv"] is None
    with pytest.raises(BridgeError, match="admission incomplete"):
        admission.authorize(lease.m, HANDLE, purpose="known-host")
    saved = admission.commit(lease.m, HANDLE, row)["compute"]
    assert saved["admission"] == "incomplete" and not saved.get("tickets")
    assert saved["admission_revision"] == 1


@pytest.mark.parametrize("purpose", ["status", "proxy"])
def test_replacement_survives_same_generation_check_refresh(lease, monkeypatch, purpose):  # noqa: F811
    from dot_bridge import compute_lifecycle as lifecycle

    row = admitted_row(lease)

    def replacement(*_):
        current = lease.m.record(HANDLE)
        current["compute"]["timer"]["last_tick"] += 1
        current["compute"]["checks_completed_at"] += 1
        lease.m._store(HANDLE, current)
        raise session.Replaced("fixture replacement")

    if purpose == "status":
        monkeypatch.setattr(lifecycle, "grant_deadline", lambda *a: row["compute"]["grant"])
        monkeypatch.setattr(session, "identity", replacement)
        assert lifecycle.command(lease.m, "status", HANDLE)[1] == 1
    else:
        monkeypatch.setattr(admission, "live_proof", replacement)
        with pytest.raises(session.Replaced):
            admission.authorize(lease.m, HANDLE, purpose="proxy")
    assert lease.m.record(HANDLE)["compute"]["replaced"]


def test_status_shortens_grant_without_issuing_proof(lease, monkeypatch):  # noqa: F811
    from dot_bridge import compute_lifecycle as lifecycle

    admitted_row(lease)
    short = time.time() + 25
    monkeypatch.setattr(lifecycle, "grant_deadline", lambda *a: short)
    monkeypatch.setattr(session, "identity", lambda *a: {"boot_id": "boot-1"})
    assert lifecycle.command(lease.m, "status", HANDLE)[0]["reason"] == "insufficient_lifetime"
    member = lease.m.record(HANDLE)["compute"]
    assert member["grant"] == short and "proof" not in member


def test_timer_keeps_checkpoint_after_replacement(lease, monkeypatch):  # noqa: F811
    from dot_bridge import compute_checkpoint
    from dot_bridge import compute_lifecycle as lifecycle

    now = time.time()
    checkpoint = {"verified_at": now - 400, "sha256": "original"}
    admitted_row(lease, clock=now, checkpoint=checkpoint)
    monkeypatch.setattr(lifecycle, "grant_deadline", lambda *a: now + 7000)
    monkeypatch.setattr(admission, "live_proof", Mock(side_effect=session.Replaced("fixture replacement")))
    copy = Mock(return_value={"verified_at": now})
    monkeypatch.setattr(compute_checkpoint, "copy_outputs", copy)
    for i in range(2):
        lifecycle.maintain(lease.m, HANDLE, lease.m.record(HANDLE), now=now + i)
    assert lease.m.record(HANDLE)["compute"]["checkpoint"] == checkpoint
    copy.assert_not_called()


def test_phase_retains_guest_exit_status():
    manager = Mock()
    manager.service.execute.return_value = {"exit_code": 23}
    with pytest.raises(BridgeError) as caught, transport.route_phase("portal", "cleanup"):
        session.shell(manager, {"environment_id": "fixture"}, ["false"])
    assert caught.value.route_failure["returncode"] == 23


def test_status_refusal_fences_inflight_success(lease, monkeypatch):  # noqa: F811
    from dot_bridge import compute_lifecycle as lifecycle

    row = admitted_row(lease)
    monkeypatch.setattr(lifecycle, "grant_deadline", lambda *a: row["compute"]["grant"])

    def observe(*_):
        current = lease.m.record(HANDLE)
        admission.record_failure(lease.m, HANDLE, current, BridgeError("revoked"))
        return {"boot_id": "boot-1"}

    monkeypatch.setattr(session, "identity", observe)
    out, code = lifecycle.command(lease.m, "status", HANDLE)
    assert code == 1 and out["ssh_argv"] is None
    assert "proof" not in lease.m.record(HANDLE)["compute"]


def test_status_discards_evidence_from_different_machine(lease, monkeypatch):  # noqa: F811
    from dot_bridge import compute_lifecycle as lifecycle

    row = admitted_row(lease)
    monkeypatch.setattr(lifecycle, "grant_deadline", lambda *a: time.time() + 20)

    def observe(*_):
        current = lease.m.record(HANDLE)
        current["environment_id"] = "different"
        lease.m._store(HANDLE, current)
        raise session.Replaced("old machine")

    monkeypatch.setattr(session, "identity", observe)
    assert lifecycle.command(lease.m, "status", HANDLE)[1] == 1
    current = lease.m.record(HANDLE)["compute"]
    assert not current.get("replaced") and current["grant"] == row["compute"]["grant"]


def test_status_refused_ownership_keeps_guest_untouched(lease, monkeypatch):  # noqa: F811
    from dot_bridge import compute_lifecycle as lifecycle

    admitted_row(lease)
    monkeypatch.setattr(lifecycle, "proof", Mock(side_effect=BridgeError("ownership changed")))
    read = Mock(side_effect=AssertionError("guest access after ownership refusal"))
    monkeypatch.setattr(session, "identity", read)
    assert lifecycle.command(lease.m, "status", HANDLE)[1] == 1
    read.assert_not_called()
    assert lease.m.record(HANDLE)["compute"]["admission_revision"] == 1


def test_owner_refusal_survives_status_check_refresh(lease, monkeypatch):  # noqa: F811
    from dot_bridge import compute_lifecycle as lifecycle

    row = admitted_row(lease)
    admission.stamp(row["compute"], HANDLE, row["compute"]["ssh"])
    lease.m._store(HANDLE, row)

    def refuse(name, request):
        assert name == "READ_ONBOARDING"
        current = lease.m.record(HANDLE)
        current["compute"]["checks_completed_at"] += 1
        lease.m._store(HANDLE, current)
        reply = copy.deepcopy(lease.reply)
        reply["config"]["is_owner"] = False
        return reply

    monkeypatch.setattr(lease.service, "_call", refuse)
    assert lifecycle.command(lease.m, "status", HANDLE)[1] == 1
    member = lease.m.record(HANDLE)["compute"]
    assert member["admission_revision"] == 1 and "proof" not in member


def test_status_replacement_waits_for_due_checkpoint(lease, monkeypatch):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from dot_bridge import compute_checkpoint, compute_draft, compute_lifecycle

    started, observed = Event(), Event()
    now = time.time()
    row = admitted_row(lease, clock=now, checkpoint_required=True, checkpoint={"verified_at": now - 400})
    admission.stamp(row["compute"], HANDLE, row["compute"]["ssh"])
    lease.m._store(HANDLE, row)

    def checkpoint(*_):
        started.set()
        assert observed.wait(5)
        # Longer than the ordinary lock wait, scaled down for this test.
        time.sleep(0.15)
        return {"verified_at": now}

    def identity(*_):
        assert started.wait(5)
        observed.set()
        raise session.Replaced("Changed boot identity.")

    def operation(manager, worker, wait=30):
        return compute_draft.operation(manager, worker, -1 if wait < 0 else 0.02)

    monkeypatch.setattr(compute_lifecycle, "operation", operation)
    monkeypatch.setattr(admission, "operation", operation)
    monkeypatch.setattr(compute_lifecycle, "grant_deadline", lambda *a: now + 7000)
    monkeypatch.setattr(compute_checkpoint, "copy_outputs", checkpoint)
    monkeypatch.setattr(session, "identity", identity)
    with ThreadPoolExecutor(1) as pool:
        tick = pool.submit(lease.m._check_lease, HANDLE, row)
        assert started.wait(5)
        assert compute_lifecycle.command(lease.m, "status", HANDLE)[1] == 1
        assert not tick.result(timeout=5)
    member = lease.m.record(HANDLE)["compute"]
    assert member["replaced"] and "proof" not in member


def test_status_retains_short_grant_when_success_is_fenced(lease, monkeypatch):  # noqa: F811
    lifecycle = admission.compute_lifecycle
    row = admitted_row(lease)
    short = time.time() + 25

    def refresh_checks(*_):
        updated = lease.m.record(HANDLE)
        updated["compute"]["checks_completed_at"] += 1
        lease.m._store(HANDLE, updated)
        return {"boot_id": row["compute"]["ssh"]["boot_id"]}

    monkeypatch.setattr(lifecycle, "grant_deadline", lambda *a: short)
    monkeypatch.setattr(session, "identity", refresh_checks)
    result, code = lifecycle.command(lease.m, "status", HANDLE)
    assert code == 1 and result["ssh_argv"] is None
    member = lease.m.record(HANDLE)["compute"]
    assert member["grant"] == short and "proof" not in member


@pytest.mark.parametrize("denied", [True, False])
def test_resume_first_guest_command_records_evidence(lease, monkeypatch, denied):  # noqa: F811
    from dot_bridge.errors import AsbRpcError

    row = admitted_row(lease, admission="incomplete")
    member = row["compute"]
    member["publication"]["name"] = "dot-bridge compute"
    admission.stamp(member, HANDLE, member["ssh"])
    admission.issue(member, "session")
    lease.m._store(HANDLE, row)
    monkeypatch.setattr("dot_bridge.compute_maintenance.spawn", lambda *_: None)
    monkeypatch.setattr(admission.compute_lifecycle, "grant_deadline", lambda *_: member["grant"])
    refusal = AsbRpcError("fixture refusal", method="ExecuteCommand", rpc_code="PERMISSION_DENIED", status_code=403)
    lease.m.service.execute.side_effect = refusal if denied else TimeoutError()
    _, code = admission.launch(lease.m, SimpleNamespace(resume=HANDLE, config_name=None))
    assert code == 1
    assert lease.m.service.execute.call_args.args[1] == ["mkdir", "-p", "/workspace/outputs"]
    saved = lease.m.record(HANDLE)["compute"]
    assert saved.get("admission_revision", 0) == int(denied)
    assert ("proof" in saved, bool(saved.get("tickets"))) == (not denied, not denied)


@pytest.mark.parametrize("action", ["checkpoint", "down", "reap", "reap-dry"])
def test_lifecycle_refusal_invalidates_session(lease, monkeypatch, action):  # noqa: F811
    from dot_bridge import compute_checkpoint, compute_lifecycle
    from dot_bridge.errors import AsbRpcError

    row = admitted_row(lease, checkpoint_required=True)
    member = row["compute"]
    admission.stamp(member, HANDLE, member["ssh"])
    admission.issue(member, "session")
    lease.m._store(HANDLE, row)
    denied = AsbRpcError("fixture", method="ExecuteCommand", rpc_code="PERMISSION_DENIED", status_code=403)
    if action in ("checkpoint", "down"):
        monkeypatch.setattr(compute_checkpoint, "check_machine", lambda *a: None)
        monkeypatch.setattr(session, "guest_home", lambda *a: "/home/user")
        lease.m.service.execute.side_effect = denied
    else:
        monkeypatch.setattr(compute_lifecycle, "grant_deadline", Mock(side_effect=denied))
    out, code = compute_lifecycle.command(lease.m, action.split("-")[0], HANDLE, dry_run=action == "reap-dry")
    assert code == 1 and out["reason"] == denied.code
    saved = lease.m.record(HANDLE)["compute"]
    assert saved["admission_revision"] == 1 and "proof" not in saved and "tickets" not in saved


@pytest.mark.parametrize("expires_during_open", [False, True])
def test_certification_child_refusal_fences_parent_store(lease, monkeypatch, expires_during_open):  # noqa: F811
    from dot_bridge.compute_draft import LeaseRowChanged
    from dot_bridge.errors import ValidationError

    parent = admitted_row(lease)
    member = parent["compute"]
    admission.stamp(member, HANDLE, member["ssh"])
    monkeypatch.setenv(session.TICKET_ENV, admission.issue(member, "certify"))
    lease.m._store(HANDLE, parent)
    refusal = ValidationError("owner portal refused")
    refusal.status_code = 403
    opened = stub_portal(monkeypatch)

    def refuse(*args, **kwargs):
        if expires_during_open:
            clock = time.time() + admission.TICKET_TTL_S["certify"] + 1
            monkeypatch.setattr(admission.time, "time", lambda: clock)
        raise refusal

    opened.side_effect = refuse
    with lease.m._operation(HANDLE):
        with pytest.raises(ValidationError, match="owner portal refused"):
            session.proxy(lease.m, HANDLE)
        with pytest.raises(LeaseRowChanged):
            lease.m._store(HANDLE, parent)
    saved = lease.m.record(HANDLE)["compute"]
    assert saved["admission_revision"] == 1 and "proof" not in saved and "tickets" not in saved


def test_private_ssh_config_include(lease, tmp_path, capsys, monkeypatch):  # noqa: F811
    import os
    import shutil
    import stat

    f = lease
    f.row["compute"]["guest_options"] = {"alias": "dev"}
    f.m._store(HANDLE, f.row)
    config = tmp_path / "generated.conf"
    args = ["--codex-home", str(f.m.home), "compute", "ssh-config"]
    assert cli.main(args) == 0
    expected = capsys.readouterr().out
    config.write_text("old")
    assert cli.main([*args, "--output", str(config)]) == 0
    assert config.read_text(encoding="utf-8") == expected
    line = capsys.readouterr().err.splitlines()[-1]
    assert line.startswith("Include ")
    if os.name != "nt":
        assert stat.S_IMODE(config.stat().st_mode) == 0o600
    # On Windows both programs: the one of the system, and that of Git, which stands first in many a PATH.
    for ssh in {shutil.which("ssh"), session.compute_keys.binary("ssh")} - {None}:
        include = tmp_path / "include.conf"
        include.write_text(line + "\n", encoding="utf-8")
        argv = [ssh, "-G", "-F", str(include), "dev.dbr"]
        pipes = dict(stdin=subprocess.DEVNULL, text=True, timeout=30, env=session.compute_keys.own_pipes())
        text = subprocess.check_output(argv, **pipes)
        assert "user agent" in text.splitlines() and HANDLE + ".dbr/client" in text, ssh
        assert "compute proxy" in text and "compute known-host" in text

    from dot_bridge import fileio

    config.write_text("previous config", encoding="utf-8")
    monkeypatch.setattr(fileio, "restrict_to_owner", lambda path: False)
    assert cli.main([*args, "--output", str(config)]) != 0
    assert config.read_text(encoding="utf-8") == "previous config"


@pytest.mark.parametrize("action, streams", [("proxy", True), ("known-host", True), ("status", False)])
def test_json_output_never_holds_back_an_ssh_stream(lease, monkeypatch, capsys, action, streams):  # noqa: F811
    """Commands with one report print it after the clients closed. An OpenSSH helper needs the real stdout."""
    import sys

    from dot_bridge import compute_lifecycle

    real, seen = sys.stdout, []

    def body(*args, **kwargs):
        seen.append(sys.stdout is real)
        return {"proxy": 0, "known-host": "key"}.get(action, ({"state": "ready"}, 0))

    monkeypatch.setattr(session, "proxy", body)
    monkeypatch.setattr(session, "known_host", body)
    monkeypatch.setattr(compute_lifecycle, "command", body)
    assert cli.main(["--json", "--codex-home", str(lease.m.home), "compute", action, HANDLE]) == 0
    assert seen == [streams]
    assert ('"state": "ready"' in capsys.readouterr().out) is (action == "status")


def test_transient_check_keeps_working_ssh_as_the_next_action(lease):  # noqa: F811
    row = admitted_row(lease)
    row["compute"]["checks"]["R1"] = {"ok": False, "reason": "service_unreachable", "error_class": "transient"}
    out = admission.derive(lease.m, HANDLE, row)
    assert out["state"] == "degraded" and out["ssh_argv"]
    assert out["next_argv"] == out["ssh_argv"]


def test_successful_session_skips_status_projection_but_refusal_keeps_it(lease, monkeypatch):  # noqa: F811
    admitted_row(lease)
    monkeypatch.setattr(admission, "live_proof", Mock(return_value=({"boot_id": "boot-1"}, time.time() + 9000)))
    ssh = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(session, "ssh", ssh)
    projection = Mock(wraps=admission.compute_lifecycle.projection)
    monkeypatch.setattr(admission.compute_lifecycle, "projection", projection)
    assert admission.connect(lease.m, args_for()) == (None, 0)
    projection.assert_not_called()

    ssh.side_effect = BridgeError("Session ended")
    result, code = admission.connect(lease.m, args_for())
    assert code and result["handle"] == HANDLE and "autostart" in result
    projection.assert_called_once()


def test_wrong_key_transport_loss_never_counts_as_rejection(monkeypatch):
    """A refusal that needs 49 s still counts, and an end without one has the code of 0.2.5."""
    monkeypatch.setattr(session, "identity", lambda *a: {})
    limits = []

    def ssh(*args, **options):
        if options.get("identity"):
            limits.append(options["timeout"])
            return subprocess.CompletedProcess([], 255, b"", b"Connection closed")
        return subprocess.CompletedProcess([], 0, b"agent" if args[4][0] == "id" else args[4][-1].encode(), b"")

    monkeypatch.setattr(session, "ssh", ssh)
    result = admission.observe(lambda: admission.certify(None, HANDLE, {}, "portal", "wrong", lambda: None))
    assert not result["ok"] and result["reason"] == "environment_unverified" and limits == [50]
