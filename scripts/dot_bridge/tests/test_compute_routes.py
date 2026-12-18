import json
import subprocess
import time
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

ORIGIN = "https://lease.chatgpt.site"
HOST_KEY = None


def parse(argv):
    """A next_argv must be a command this CLI accepts (after the program name)."""
    assert argv[0] == "dot_bridge"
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
    args = parser.parse_args(["--config", "profiles.toml", "compute", "up", "--config", "dot-bridge compute"])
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
    with keys.directory(tmp_path, HANDLE) as directory:
        assert not list(directory.path.iterdir())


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
        lambda *args, **kw: subprocess.CompletedProcess([], 0, b"agent" if args[4][0] == "id" else b"nonce", b""),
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
    assert out["next_argv"][-1] == "ls"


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
    monkeypatch.setattr(session.subprocess, "run", run)
    session.ssh(
        SimpleNamespace(home=tmp_path), HANDLE, {"compute": {"ssh": {"host_key": host}}}, "portal", ["id", "-un"]
    )
    argv = run.call_args.args[0]
    assert argv[-2:] == ["agent@" + HANDLE + ".dbr", "id -un"]  # no '. proxy.sh' prefix
    options = [argv[i + 1] for i, a in enumerate(argv) if a == "-o"]
    assert any(o.startswith("ProxyCommand=") and o.endswith("compute proxy " + HANDLE + ".dbr") for o in options)
    assert any(
        o.startswith("KnownHostsCommand=") and o.endswith("compute known-host " + HANDLE + ".dbr") for o in options
    )
    assert "UserKnownHostsFile=none" in options and "StrictHostKeyChecking=yes" in options
    assert "PreferredAuthentications=publickey" in options and "BatchMode=yes" in options
    session.ssh(SimpleNamespace(home=tmp_path), HANDLE, {"compute": {"ssh": {"host_key": host}}}, "portal", [])
    assert run.call_args.args[0][-1] == "agent@" + HANDLE + ".dbr"  # a plain login shell, nothing sourced


# --- FOSS 5: KnownHostsCommand stanza with the per-lease pin as the source of truth -----------------------


def test_known_host_prints_the_pin_and_nothing_for_a_replaced_lease(lease, tmp_path, monkeypatch):  # noqa: F811
    host = keys.identity(lease.m.home, HANDLE[:-1] + "c")
    keys.identity(lease.m.home, HANDLE)
    keys.pin(lease.m.home, HANDLE, HANDLE, host)
    row = admitted_row(lease)
    row["compute"]["ssh"]["host_key"] = host
    lease.m._store(HANDLE, row)
    assert session.known_host(lease.m, HANDLE + ".dbr") == f"{HANDLE}.dbr {host}"
    row["compute"]["replaced"] = {"changed": ["boot_id"]}
    lease.m._store(HANDLE, row)
    with pytest.raises(BridgeError):
        session.known_host(lease.m, HANDLE + ".dbr")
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
    assert "compute known-host %n" in text and "compute proxy %n" in text and "/compute-ssh/%n/client" in text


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


def test_tool_verdicts_follow_the_attested_manifest(monkeypatch):
    tools = {n: {"attested": True, "ran": True, "version": True} for n in admission.R4_TOOLS + admission.R5_TOOLS}
    tools["rsync"]["attested"] = False  # resolves to a different binary than the snapshot recorded
    tools["codex"]["version"] = False  # runs, but not the release manifest's version
    replies = {"inventory": json.dumps({"manifest": True, "tools": tools})}

    def remote(manager, worker, row, route, argv, **kw):
        if argv[:2] == ["/usr/bin/python3", "-IB"]:
            return replies["inventory"]
        if argv[0] == "date":
            return str(time.time())
        if argv[0] == "sh" and "curl" in argv[2]:
            return "200 200"
        if argv[:2] == ["tmux", "show-environment"]:
            return "C4_NONCE=" + nonce["value"]
        if argv[:2] == ["tmux", "set-environment"]:
            nonce["value"] = argv[-1]
        return ""

    nonce = {}
    monkeypatch.setattr(admission, "remote", remote)
    monkeypatch.setattr(session, "ssh", lambda *a, **k: subprocess.CompletedProcess([], 0, b"[detached]", b""))
    row = {"compute": {"publication": {"manifest": "1" * 64}}}
    checks = admission.guest_checks(None, HANDLE, row, "portal")
    assert checks["R3"]["ok"] and checks["R6"]["ok"] and checks["R7"]["ok"]
    assert not checks["R4"]["ok"] and "rsync" in checks["R4"]["detail"]
    assert not checks["R5"]["ok"] and "codex" in checks["R5"]["detail"]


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
    assert parse(out["next_argv"]).compute_action == "ls"


def test_refused_allocation_offers_the_exact_configuration_action(tmp_path, monkeypatch):
    from dot_bridge import cloud_worker_env as cwe

    manager = SimpleNamespace(home=tmp_path, asb=Mock(), start=Mock(side_effect=cwe.CloudEnvConfigError("stale")))
    monkeypatch.setattr(cwe, "cloudenv_command", Mock(side_effect=cwe.CloudEnvConfigError("not found")))
    args = SimpleNamespace(resume=None, ttl="2h", route="auto", output=None, config_name=None)
    out, code = admission.launch(manager, args)
    assert code == 1 and out["next_argv"][-4:] == ["create", "--config-name", cwe.COMPUTE_CONFIG_NAME, "--json"]
    parse(out["next_argv"])
    offered = [
        "dot_bridge",
        "--codex-home",
        str(tmp_path),
        "cloudenv",
        "update",
        "--config-name",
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
        "class": "dot_draft",
        "route_chosen": "portal",
        "expires_at": "2026-12-18T10:00:00Z",
        "ssh_argv": ["dot_bridge", "--codex-home", "C:/p", "compute", "ssh", HANDLE, "--route", "portal"],
    }
    line = admission.ready_line(out)
    assert line.startswith(f"READY {HANDLE} dot_draft portal | ")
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


def test_proxy_serves_certifying_and_admitted_leases_only(lease, monkeypatch):  # noqa: F811
    row = admitted_row(lease, admission="allocating")
    with pytest.raises(BridgeError):
        session.proxy(lease.m, HANDLE + ".dbr")
    monkeypatch.setattr(session, "portal_token", lambda directory: "a" * 64)
    monkeypatch.setattr(session.compute_keys, "directory", lambda *a, **k: nullcontext())
    opened = Mock()
    monkeypatch.setattr(session.compute_transport, "portal_socket", opened)
    monkeypatch.setattr(session.compute_transport, "pump", Mock())
    monkeypatch.setattr(session.compute_transport, "stdio", lambda: (None, None))
    for state in ("certifying", "admitted"):
        row["compute"]["admission"] = state
        lease.m._store(HANDLE, row)
        session.proxy(lease.m, HANDLE + ".dbr")
    assert opened.call_args.args[1:] == (ORIGIN, "a" * 64)
    row["compute"]["replaced"] = {"changed": ["host_key"]}
    lease.m._store(HANDLE, row)
    with pytest.raises(BridgeError):
        session.proxy(lease.m, HANDLE)


def test_reserved_routes_refused_before_any_process(monkeypatch):
    run = Mock()
    monkeypatch.setattr(session.subprocess, "run", run)
    for route in ("tailnet", "tunnel"):
        with pytest.raises(BridgeError) as caught:
            session.ssh(None, HANDLE, {"compute": {"ssh": {}}}, route, ["true"])
        assert caught.value.code == "route_not_enabled"
    run.assert_not_called()


def test_short_grant_degrades_to_checkpoint(lease):  # noqa: F811
    row = admitted_row(lease)
    start = time.time() - 80
    row["create_at"] = start
    row["compute"]["grant"] = start + 5400
    out = admission.derive(lease.m, HANDLE, row)
    assert out["short_grant"] and out["state"] == "degraded" and out["ssh_argv"] is None
    assert parse(out["next_argv"]).compute_action == "checkpoint"


def test_concurrent_live_proof_prefers_a_refusal_over_an_outage(lease, monkeypatch):  # noqa: F811
    from dot_bridge import compute_draft, compute_lifecycle, compute_portal

    row = admitted_row(lease, portal_host_key="pin")
    admission.stamp(row["compute"], HANDLE, {"boot_id": "boot-1"})
    lease.m._store(HANDLE, row)
    monkeypatch.setattr(admission, "proof", Mock(side_effect=httpx.ConnectError("down")))
    monkeypatch.setattr(compute_draft, "guest_manifest", Mock())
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


def test_unavailable_classification():
    from dot_bridge.errors import AsbRpcError

    def rpc(code, status=200):
        exc = AsbRpcError.__new__(AsbRpcError)
        exc.rpc_code, exc.status_code = code, status
        return exc

    assert admission.unavailable(httpx.ConnectError("x"))
    assert admission.unavailable(rpc("UNAVAILABLE")) and admission.unavailable(rpc(14))
    assert admission.unavailable(rpc("INTERNAL", 503))
    for definitive in (rpc("PERMISSION_DENIED"), rpc("NOT_FOUND", 404), BridgeError("x")):
        assert not admission.unavailable(definitive)


def test_connect_refusal_names_the_handle(lease, monkeypatch):  # noqa: F811
    admitted_row(lease)
    monkeypatch.setattr(admission, "live_proof", Mock(side_effect=BridgeError("x", code="asb_rpc_error")))
    out, code = admission.connect(lease.m, args_for())
    assert code == 1 and out["handle"] == HANDLE and out["reason"] == "asb_rpc_error"
