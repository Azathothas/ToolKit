import subprocess
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401

from dot_bridge import cli
from dot_bridge import compute_admission as admission
from dot_bridge import compute_keys as keys
from dot_bridge import compute_session as session
from dot_bridge import compute_transport as transport
from dot_bridge.errors import BridgeError


def test_parser():
    parser = cli._build_parser()
    args = parser.parse_args(["--config", "profiles.toml", "compute", "up", "--config", "my private draft"])
    assert args.cg_config == "profiles.toml" and args.config_name == "my private draft"
    args = parser.parse_args(["compute", "ssh", HANDLE, "--route", "portal", "--", "echo", "", "--json", "a '$b'"])
    assert args.remote_command == ["echo", "", "--json", "a '$b'"]
    assert args.route == "portal" and not args.as_json
    with pytest.raises(SystemExit):
        parser.parse_args(["compute", "ssh", HANDLE, "--route", "tunnel"])
    assert parser.parse_args(["compute", "proxy", HANDLE]).handle == HANDLE


@pytest.mark.parametrize("port", [22, 0, 1023, 65536, "2022", True])
def test_exec_target_rejects_untrusted_port(port):
    with pytest.raises(BridgeError):
        transport.port_number({"compute": {"ssh": {"port": port}}})


def test_local_keys_removed_only_for_original_lease(tmp_path):
    other = HANDLE[:-1] + "b"
    client, host = keys.identity(tmp_path, HANDLE), keys.identity(tmp_path, other)
    assert client != host and client == keys.identity(tmp_path, HANDLE)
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
                    "url": "https://test.chatgpt.site",
                    "access": {"scope": scope},
                }
            ]
            * count
        }
    }
    with pytest.raises(BridgeError):
        session.origin(manager, {"environment_id": "original"})


def test_wrong_key_accepted_withholds_route_before_transfer(monkeypatch):
    monkeypatch.setattr(session, "isolation", lambda *args: None)
    monkeypatch.setattr(admission, "remote", lambda *args: "agent" if args[-1][0] == "id" else args[-1][-1])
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


def test_fresh_proof_expires_on_clock_jump_or_reboot():
    member = {"verified_wall": 10000, "verified_mono": 600}
    assert admission.recent(member, 10025, 625)
    assert not admission.recent(member, 10400, 625)
    assert not admission.recent(member, 10025, 4)
    assert not admission.recent(member, 10301, 901)


def test_wrong_pin_or_uncertain_execution_never_retried(lease, monkeypatch):  # noqa: F811
    row = lease.row
    clock = time.time()
    row.update(create_at=clock)
    row["compute"].update(
        admission="observed",
        grant=clock + 9000,
        ttl_seconds=7200,
        route_requested="auto",
        ssh={},
        routes={r: {"ok": True} for r in admission.ORDER},
        verified_wall=clock,
        verified_mono=time.monotonic(),
    )
    lease.m._store(HANDLE, row)
    monkeypatch.setattr(session, "access", lambda *args: None)
    monkeypatch.setattr(session, "isolation", lambda *args: None)
    monkeypatch.setattr(admission.compute_lifecycle, "grant_deadline", lambda *args: clock + 9000)
    args = SimpleNamespace(handle=HANDLE, route="auto", as_json=False, compute_action="ssh", remote_command=["work"])
    calls = []

    def ssh(manager, worker, row, route, argv, **kw):
        calls.append((route, argv[0]))
        if argv[0] == "printf":
            return subprocess.CompletedProcess([], 0, argv[-1].encode(), b"")
        return subprocess.CompletedProcess([], 255, None, None)

    monkeypatch.setattr(session, "ssh", ssh)
    # One enabled route: the command runs once, in one SSH process, with no preflight.
    assert admission.connect(lease.m, args) == (None, 255)
    assert calls == [("portal", "work")]
    monkeypatch.setattr(
        session, "ssh", Mock(return_value=subprocess.CompletedProcess([], 255, b"", b"Host key verification failed."))
    )
    assert admission.connect(lease.m, args)[1] == 255
    assert session.ssh.call_count == 1


@pytest.mark.parametrize("route", ["portal", "auto"])
def test_short_grant_and_requested_route(lease, route):  # noqa: F811
    row = lease.row
    start = time.time() - 80
    row["create_at"] = start
    row["compute"].update(
        admission="observed",
        ttl_seconds=7200,
        grant=start + 5400,
        route_requested=route,
        routes={r: {"ok": True} for r in admission.ORDER},
        checks={f"R{i}": {"ok": True} for i in range(1, 9)},
    )
    short = admission.derive(lease.m, HANDLE, row)
    assert 5318 <= short["remaining_seconds"] <= 5320 and short["short_grant"]
    assert short["state"] == "degraded" and short["next_argv"][-2:] == ["checkpoint", HANDLE]
    assert short["ssh_argv"] is None
    row["compute"]["grant"] = start + 7201
    assert admission.derive(lease.m, HANDLE, row)["route_chosen"] == "portal"


def test_route_loss_only_retries_nonce(lease, monkeypatch):  # noqa: F811
    row = lease.row
    clock = time.time()
    row.update(create_at=clock)
    row["compute"].update(
        admission="observed",
        grant=clock + 9000,
        ttl_seconds=7200,
        route_requested="auto",
        ssh={},
        routes={r: {"ok": True} for r in admission.ORDER},
        verified_wall=clock,
        verified_mono=time.monotonic(),
    )
    lease.m._store(HANDLE, row)
    monkeypatch.setattr(session, "access", lambda *args: None)
    monkeypatch.setattr(session, "isolation", lambda *args: None)
    monkeypatch.setattr(admission.compute_lifecycle, "grant_deadline", lambda *args: clock + 9000)
    calls = []

    def ssh(manager, worker, row, route, argv, **kw):
        calls.append((route, argv[0]))
        if route == "portal":
            raise ConnectionRefusedError()
        return subprocess.CompletedProcess([], 0, argv[-1].encode(), b"")

    monkeypatch.setattr(session, "ssh", ssh)
    args = SimpleNamespace(handle=HANDLE, route="auto", as_json=False, compute_action="attach", remote_command=[])
    result, code = admission.connect(lease.m, args)
    # Only the portal is enabled: a lost portal is reported and never retried.
    assert code == 1 and result["state"] == "refused"
    assert calls == [("portal", "tmux")]


def test_unadmitted_allocation_can_retire_without_output_obligation(lease):  # noqa: F811
    row = lease.row
    row["compute"]["admission"] = "allocating"
    lease.m._store(HANDLE, row)
    lease.m._wait = Mock(return_value={"phase": "deleted"})
    result, code = admission.compute_lifecycle.command(lease.m, "down", HANDLE)
    assert code == 0 and result["retirement"]["lease_absent"]
    lease.m.service.read_file.assert_not_called()


def lease_listener(tmp_path, monkeypatch, capsys, *, port=20480, comm="sshd", argv=None, tables=None):
    import json
    import sys
    from pathlib import Path

    state = tmp_path / ".local/state/dot-bridge-cloud-worker/leases" / HANDLE
    state.mkdir(parents=True)
    (state / "listener.json").write_text(f'{{"lease":"{HANDLE}","port":{port},"pid":7,"birth":"99"}}')
    proc = tmp_path / "proc"
    (proc / "7").mkdir(parents=True)
    (proc / "net").mkdir()
    argv = argv or [b"sshd: /usr/sbin/sshd -f " + str(state / "sshd_config").encode() + b" [listener] 0 of 10"]
    (proc / "7/cmdline").write_bytes(b"\0".join(argv) + b"\0")
    (proc / "7/exe").write_text("/usr/sbin/sshd")
    (proc / "7/comm").write_text(comm + "\n")
    (proc / "7/stat").write_text("7 (sshd) S " + " ".join(["0"] * 18) + " 99 0\n")
    for name, rows in (tables or {}).items():
        (proc / "net" / name).write_text("header\n" + "\n".join(rows))
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(sys, "argv", ["x", HANDLE, str(proc)])
    exec(session.LEASE_LISTENER, {})
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    "tables,loopback,wildcard",
    [
        ({"tcp": [" 0: 0100007F:5000 0:0 0A", " 1: 00000000:0016 0:0 0A"]}, True, True),
        ({"tcp": [" 0: 00000000:5000 0:0 0A"]}, False, False),
        (
            {"tcp": [" 0: 0100007F:5000 0:0 0A"], "tcp6": [" 0: 00000000000000000000000000000000:5000 0:0 0A"]},
            False,
            False,
        ),
        ({"tcp": []}, False, False),
    ],
)
def test_lease_listener_gate(tmp_path, monkeypatch, capsys, tables, loopback, wildcard):
    seen = lease_listener(tmp_path, monkeypatch, capsys, tables=tables)
    assert seen["daemon"] is True and seen["port"] == 20480
    assert seen["lease_loopback_only"] is loopback and seen["platform_port22_wildcard"] is wildcard


def test_lease_listener_gate_rejects_other_process(tmp_path, monkeypatch, capsys):
    tables = {"tcp": [" 0: 0100007F:5000 0:0 0A"]}
    seen = lease_listener(tmp_path, monkeypatch, capsys, tables=tables, argv=[b"/usr/sbin/sshd", b"-f", b"/etc/ssh/x"])
    assert seen["daemon"] is False


def test_isolation_refuses_port_22_and_shared_listeners(monkeypatch):
    row = {"compute": {"generation": HANDLE, "ssh": {"port": 22}}}
    for seen in (
        {"port": 22, "daemon": True, "lease_loopback_only": True},
        {"port": 20480, "daemon": True, "lease_loopback_only": False},
        {"port": 20480, "daemon": False, "lease_loopback_only": True},
    ):
        row["compute"]["ssh"]["port"] = seen["port"]
        monkeypatch.setattr(session, "shell", lambda *a, s=seen: __import__("json").dumps(s))
        with pytest.raises(BridgeError):
            session.isolation(None, row)
    good = {"port": 20480, "daemon": True, "lease_loopback_only": True, "platform_port22_wildcard": True}
    monkeypatch.setattr(session, "shell", lambda *a: __import__("json").dumps(good))
    row["compute"]["ssh"]["port"] = 20480
    assert session.isolation(None, row)["platform_port22_wildcard"] is True


def test_reserved_routes_refused_before_any_process(monkeypatch):
    run = Mock()
    monkeypatch.setattr(session.subprocess, "run", run)
    for route in ("tailnet", "tunnel"):
        with pytest.raises(BridgeError) as caught:
            session.ssh(None, HANDLE, {"compute": {"ssh": {}}}, route, ["true"])
        assert caught.value.code == "route_not_enabled"
    run.assert_not_called()


def test_portal_ssh_uses_pinned_proxycommand(tmp_path, monkeypatch):
    host = keys.identity(tmp_path, HANDLE[:-1] + "c")
    keys.identity(tmp_path, HANDLE)
    keys.pin(tmp_path, HANDLE, HANDLE, host)
    run = Mock(return_value=subprocess.CompletedProcess([], 0, b"", b""))
    monkeypatch.setattr(session.subprocess, "run", run)
    manager = SimpleNamespace(home=tmp_path)
    session.ssh(manager, HANDLE, {"compute": {"ssh": {"host_key": host}}}, "portal", ["id", "-un"])
    argv = run.call_args.args[0]
    options = [argv[i + 1] for i, a in enumerate(argv) if a == "-o"]
    proxy = next(o for o in options if o.startswith("ProxyCommand="))
    assert "compute proxy " + HANDLE in proxy and "-I -m dot_bridge" in proxy
    assert "StrictHostKeyChecking=yes" in options and "HostKeyAlias=" + HANDLE in options
    assert "PreferredAuthentications=publickey" in options and "BatchMode=yes" in options
    assert argv[-2] == "agent@" + HANDLE
    assert argv[-1].endswith("|| :; id -un") and f"/leases/{HANDLE}/proxy.sh" in argv[-1]
    assert session.remote_command(HANDLE, []).endswith('exec "${SHELL:-/bin/bash}" -l')


def test_ready_needs_only_enabled_routes(lease):  # noqa: F811
    row = lease.row
    start = time.time() - 30
    row["create_at"] = start
    row["compute"].update(
        admission="observed",
        ttl_seconds=7200,
        grant=start + 9000,
        route_requested="auto",
        routes={
            "portal": {"ok": True},
            "tailnet": {"ok": False, "reason": "route_not_enabled"},
            "tunnel": {"ok": False, "reason": "route_not_enabled"},
        },
        checks={f"R{i}": {"ok": True} for i in range(1, 9)},
    )
    out = admission.derive(lease.m, HANDLE, row)
    assert out["state"] == "ready" and out["route_chosen"] == "portal"
    assert out["next_argv"][-3:] == ["ssh", HANDLE, "--route"] or out["next_argv"][-4:-1] == ["ssh", HANDLE, "--route"]
    row["compute"]["routes"]["portal"] = {"ok": False}
    assert admission.derive(lease.m, HANDLE, row)["state"] == "degraded"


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


def test_proxy_admits_a_lease_under_certification(lease, monkeypatch):  # noqa: F811
    row = lease.row
    row["compute"].update(admission="allocating", ssh={"origin": "https://lease.chatgpt.site"})
    lease.m._store(HANDLE, row)
    with pytest.raises(BridgeError):
        session.proxy(lease.m, HANDLE)
    row["compute"]["admission"] = "certifying"
    lease.m._store(HANDLE, row)
    monkeypatch.setattr(session, "portal_token", lambda directory: "a" * 64)
    monkeypatch.setattr(session.compute_keys, "directory", lambda *a, **k: __import__("contextlib").nullcontext())
    opened = Mock()
    monkeypatch.setattr(session.compute_transport, "portal_socket", opened)
    monkeypatch.setattr(session.compute_transport, "pump", Mock())
    monkeypatch.setattr(session.compute_transport, "stdio", lambda: (None, None))
    session.proxy(lease.m, HANDLE)
    assert opened.call_args.args[1:] == ("https://lease.chatgpt.site", "a" * 64)


def test_connect_reuses_a_recent_timer_proof(lease, monkeypatch):  # noqa: F811
    row = lease.row
    clock = time.time()
    row.update(create_at=clock)
    row["compute"].update(
        admission="observed",
        grant=clock + 9000,
        ttl_seconds=7200,
        route_requested="auto",
        ssh={},
        routes={"portal": {"ok": True}},
        verified_wall=clock,
        verified_mono=time.monotonic(),
    )
    lease.m._store(HANDLE, row)
    access = Mock(side_effect=AssertionError("full proof repeated"))
    monkeypatch.setattr(session, "access", access)
    monkeypatch.setattr(session, "ssh", lambda *a, **k: subprocess.CompletedProcess([], 0, b"", b""))
    args = SimpleNamespace(handle=HANDLE, route="auto", as_json=False, compute_action="ssh", remote_command=["true"])
    assert admission.connect(lease.m, args) == (None, 0)
    # Without a recent proof, the full ownership and isolation checks run before any SSH.
    access.assert_not_called()
    row["compute"]["verified_wall"] = clock - 1000
    lease.m._store(HANDLE, row)
    access.side_effect = BridgeError("Lease host changed.", code="environment_unverified")
    assert admission.connect(lease.m, args)[1] == 1
    access.assert_called_once()
