# ruff: noqa: F811
"""Offline upgrade, repair and independent-route regressions for a private compute lease."""

import base64
import hashlib
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_guest import NAME
from test_compute_lifecycle import collection, zip_bytes

from dot_bridge import cloud_worker_env as cloud
from dot_bridge import compute_checkpoint as checkpoint
from dot_bridge import compute_draft as draft
from dot_bridge import compute_guest as guest
from dot_bridge import compute_guest_bake as bake
from dot_bridge import compute_guest_tailnet as node
from dot_bridge import compute_lifecycle as life
from dot_bridge import compute_session as session
from dot_bridge.cli import _build_parser
from dot_bridge.errors import AsbRpcError, BridgeError
from dot_bridge.guest_kit import guest_up, trust


def test_natural_deletion_preserves_copy_and_deletes_known_device(lease, monkeypatch):
    f = lease
    body = zip_bytes()
    collection(f, body)
    out, code = life.command(f.m, "checkpoint", HANDLE)
    assert code == 0
    archive = Path(out["checkpoint"]["path"])
    row = f.m.record(HANDLE)
    row["compute"].update(
        guest_options={}, guest_node={"device_ref": "original", "node_sha": node.tw.sha("original"), "tag": "tag:test"}
    )
    f.m._store(HANDLE, row)
    f.cfg.pop("draft", None)
    f.m.service.status.return_value = {"phase": "deleted"}
    f.service._call.side_effect = AsbRpcError("absent", rpc_code="NOT_FOUND", status_code=404)
    workers = Mock()
    workers._delete_node.return_value = {"verified_gone": True}
    workers.api.device_status.return_value = 404
    monkeypatch.setattr(node, "workers", lambda _, member: workers)
    out, code = life.command(f.m, "down", HANDLE)
    assert code == 0 and out["state"] == "released"
    workers.api.device_status.assert_called_once_with("original")
    assert archive.read_bytes() == body
    assert json.loads(archive.with_name("retirement.json").read_bytes())["last_verified"] == out["checkpoint"]
    assert f.m.record(HANDLE) is None
    assert all(call.args[0] == "READ_ONBOARDING" for call in f.service._call.call_args_list)


@pytest.mark.parametrize("lost", ["container", "tailnet"])
def test_checkpoint_survives_one_route_loss(lease, monkeypatch, lost):
    f = lease
    body = zip_bytes()
    digest = hashlib.sha256(body).hexdigest()
    info = {"bytes": len(body), "files": 1, "sha256": digest}
    f.row["compute"].update(guest_options={}, routes={"tailnet": {"ok": True}})
    f.m._store(HANDLE, f.row)

    def answer(argv):
        if argv[0] == "sh":
            return "/home/user"
        if argv[0] == "rm":
            return ""
        if argv[-1] == HANDLE:
            return json.dumps(info)
        return base64.b64encode(body).decode()

    def direct(manager, row, argv, **kw):
        if lost == "container":
            raise ConnectionError("fixture outage")
        return {"exit_code": 0, "stdout": answer(argv)}

    def ssh(manager, worker, row, route, argv, **kw):
        assert route == "tailnet" and lost == "container"
        return SimpleNamespace(returncode=0, stdout=answer(argv).encode())

    monkeypatch.setattr(guest, "direct", direct)
    monkeypatch.setattr(session, "ssh", ssh)
    receipt = checkpoint.copy_outputs(f.m, HANDLE, f.row)
    assert receipt["sha256"] == digest and Path(receipt["path"]).read_bytes() == body


@pytest.mark.parametrize("remaining", [1700, 250])
def test_warning_and_renewal_before_failed_copy(lease, monkeypatch, remaining):
    f = lease
    f.row["create_at"] = 100
    f.row["compute"].update(ttl_seconds=9000, guest_options={}, uml_identity={"name": NAME})
    f.m._store(HANDLE, f.row)
    events = []
    monkeypatch.setattr(life, "grant_deadline", lambda *a: 2000)

    def renew(*args):
        events.append("renew")
        return 2000

    def warn(*args, **kw):
        events.append("warn")
        return {"exit_code": 0}

    def copy(*args):
        events.append("copy")
        raise ConnectionError("fixture outage")

    monkeypatch.setattr(life, "renew_if_due", renew)
    monkeypatch.setattr(guest, "direct", warn)
    monkeypatch.setattr(checkpoint, "copy_outputs", copy)
    with pytest.raises(ConnectionError):
        life.maintain(f.m, HANDLE, f.row, now=2000 - remaining)
    assert events == ["renew", "warn", "copy"]


def test_alias_and_host_plane_entry_points(tmp_path):
    parser = _build_parser()
    assert parser.parse_args(["compute", "up", "--name", "dev"]).name == "dev"
    assert parser.parse_args(["compute", "ssh", "dev.dbr", "--ssh-target", "container"]).ssh_target == "container"
    member = {"guest_options": {"alias": "dev"}, "uml_identity": {"name": NAME}}
    records = json.loads(json.dumps({HANDLE: {"compute": member}}))
    manager = Mock()
    manager.records.return_value = records
    for name in ("dev.dbr", NAME + ".dbr", HANDLE):
        assert session.resolve_handle(manager, name) == HANDLE
    assert "Host dev.dbr" in session.ssh_names(tmp_path, records)
    with pytest.raises(BridgeError):
        session.guest_aliases({**records, HANDLE[:-1] + "b": {"compute": member}})


def test_actual_network_survives_manual_guest_up(lease, monkeypatch):
    f = lease
    f.row["compute"].update(guest_options={"net": "podnet"})
    f.row["compute"]["publication"]["name"] = "dot-bridge compute"
    f.m._store(HANDLE, f.row)
    monkeypatch.setattr(draft, "access", Mock())
    monkeypatch.setattr(guest, "prepare", Mock(return_value="f" * 64))
    monkeypatch.setattr(guest, "reserve_allocation", Mock())
    monkeypatch.setattr(guest.compute_keys, "fingerprint", lambda _: "verified")
    monkeypatch.setattr(
        guest,
        "control",
        Mock(return_value=dict(host_key="fixture", name=NAME, machine_id="a" * 32, network="passt", engine="one")),
    )
    cmd = SimpleNamespace(handle=HANDLE, net="podnet", size=None, ram_percent=80, guest_action="up")
    out, _ = guest.command(f.m, cmd)
    row = f.m.record(HANDLE)
    assert life.projection(f.m.home, HANDLE, row)["guest_network"] == out["network"] == "passt"
    assert row["compute"]["guest_options"]["net"] == "podnet"


def test_inbox_rotation_changes_publication_decision(lease, monkeypatch):
    f = lease
    spec = cloud.build_spec()
    assert cloud.published_manifest(f.m.asb, f.m.home, f.cfg, spec)
    args = SimpleNamespace(
        guest_inbox=f.m.home, configuration_action="update", config_name="dot-bridge compute", no_wait=False
    )
    data = {"proxy-ca.pem": b"fixture-one"}
    monkeypatch.setattr(bake, "inputs", lambda _: data)
    receipt = f.m.home / ".dot_bridge/cloud-readiness.json"
    with bake.requested(args):
        assert cloud.published_manifest(f.m.asb, f.m.home, f.cfg, spec) is None
        history = json.loads(receipt.read_text())
        history["publications"][f.cfg["id"]]["guest_inbox"] = bake.desired_digest()
        receipt.write_text(json.dumps(history))
        assert cloud.published_manifest(f.m.asb, f.m.home, f.cfg, spec)
    data["proxy-ca.pem"] = b"fixture-two"
    with bake.requested(args):
        assert cloud.published_manifest(f.m.asb, f.m.home, f.cfg, spec) is None


def test_active_guest_remeasures_capacity(monkeypatch):
    import sys

    from dot_bridge.guest_kit import sizing

    monkeypatch.setitem(sys.modules, "sizing", sizing)
    allocation = {"cpus": 4, "mem_mib": 1024}
    monkeypatch.setattr(sizing, "measure", lambda _: ((4, 2**31), {1, 2, 3, 4}))
    assert guest_up.measured_cpus(allocation) == [1, 2, 3, 4]
    monkeypatch.setattr(sizing, "measure", lambda _: ((2, 2**31), {1, 2}))
    with pytest.raises(ValueError, match="limits fell"):
        guest_up.measured_cpus(allocation)


@pytest.mark.skipif(os.name == "nt", reason="POSIX descriptor and file modes")
def test_managed_files_repaired_and_linked_logs_refused(tmp_path):
    from dot_bridge.guest_kit import managed, portal

    path = tmp_path / "anchor"
    path.write_bytes(b"fixture")
    path.chmod(0o666)
    assert trust.install(path, b"fixture") and path.stat().st_mode & 0o777 == 0o644
    (tmp_path / ".dtn").mkdir(mode=0o700)
    env = tmp_path / ".dtn/environment.sh"
    from unittest.mock import patch

    env.write_bytes(b"export SSL_CERT_FILE='/cert'\n")
    with patch.dict(os.environ, {"SSL_CERT_FILE": "/cert"}, clear=True):
        saved = managed.reconcile(tmp_path, {}, b"fixture", False, True)
    helper = env.parent / "ssh-user-bin/id"
    helper.write_bytes(b"")
    env.write_bytes(b"broken")
    assert managed.reconcile(tmp_path, saved, b"fixture", False, True) == saved
    assert hashlib.sha256(helper.read_bytes()).hexdigest() == saved["ssh-user-bin/id"]
    assert helper.stat().st_mode & 0o777 == 0o700 and b"SSL_CERT_FILE=" in env.read_bytes()
    os.link(path, tmp_path / "namespace.log")
    with pytest.raises(ValueError):
        portal.open_log(tmp_path, "namespace.log")
    assert path.read_bytes() == b"fixture"


def test_missing_passt_forward_is_recreated_before_trust(tmp_path, monkeypatch):
    monkeypatch.setattr(guest_up, "INBOX", tmp_path)
    monkeypatch.setattr(guest_up, "identity", lambda: {"name": NAME})
    monkeypatch.setattr(guest_up, "record_router", lambda: None)
    monkeypatch.setattr(guest_up, "ssh", Mock(return_value=SimpleNamespace(stdout="")))
    started = Mock()
    monkeypatch.setattr(guest_up, "start_forward", started)
    # Checking the CA remains mandatory after repairing the forward.
    with pytest.raises(FileNotFoundError):
        guest_up.check_guest("passt", {})
    started.assert_called_once()


def test_timer_repairs_missing_supervisor_and_recertifies(lease, monkeypatch):
    import time

    from dot_bridge import compute_admission as admission

    f = lease
    now = time.time()
    f.row["create_at"] = now
    f.row["compute"].update(
        ttl_seconds=7200,
        grant=now + 7200,
        guest_options={},
        admission="admitted",
        uml_identity={"name": NAME},
        ssh={"port": 2022, "pid": 1, "birth": "old"},
        checkpoint={"verified_at": now},
        proof={"wall": now - 300},
    )
    f.m._store(HANDLE, f.row)
    monkeypatch.setattr(life, "grant_deadline", lambda *a: now + 7200)
    up = Mock(return_value={"pid": 2, "port": 2022, "birth": "new"})
    monkeypatch.setattr(guest, "seen", up)

    def admit(manager, worker, row):
        row["compute"]["checks_completed_at"] = time.time()
        return True

    verify = Mock(side_effect=admit)
    monkeypatch.setattr(admission, "admit", verify)

    def commit(manager, worker, row):
        assert row["compute"].pop("recovery_certifying") is True  # The real one stores the end of the pass.
        manager._store(worker, row)

    monkeypatch.setattr(admission, "commit", Mock(side_effect=commit))
    evidence = Mock()
    evidence.apply.return_value = now + 7200
    monkeypatch.setattr(admission.AdmissionEvidence, "read", Mock(return_value=evidence))
    life.maintain(f.m, HANDLE, f.row, now=now)
    assert up.call_args.args[-1] == "up"
    verify.assert_called_once()
    admission.commit.assert_called_once()


def test_unenrolled_export_resumes_verified_blocks(lease, monkeypatch):
    f = lease
    payload = zip_bytes(data=b"fixture" * 64)
    part = 64
    monkeypatch.setattr(checkpoint.compute_checkpoint_guest, "PART", part)
    manifest = dict(bytes=len(payload), files=1, sha256=hashlib.sha256(payload).hexdigest())
    f.row["compute"].update(guest_options={}, routes={})
    f.m._store(HANDLE, f.row)

    def direct(manager, row, argv, **kw):
        return {"exit_code": 0, "stdout": "/home/user" if argv[0] == "sh" else json.dumps(manifest)}

    monkeypatch.setattr(guest, "direct", direct)
    reads = []

    def read(manager, worker, row, path, size):
        index = int(path.rsplit("/", 1)[1])
        reads.append(index)
        if reads == [0, 1]:
            raise ConnectionError("interrupted")
        return payload[index * part : index * part + size]

    monkeypatch.setattr(checkpoint, "read_part", read)
    with pytest.raises(ConnectionError):
        checkpoint.copy_outputs(f.m, HANDLE, f.row)
    saved = f.m.record(HANDLE)
    assert len(saved["compute"]["copy_progress"]["hashes"]) == 1
    result = checkpoint.copy_outputs(f.m, HANDLE, saved)
    assert reads.count(0) == 1 and reads.count(1) == 2
    assert Path(result["path"]).read_bytes() == payload
    assert not (f.m.record(HANDLE)["compute"]).get("copy_progress")


@pytest.mark.parametrize("remaining", [1700, 250])
def test_warning_delivered_despite_transient_ownership_read(lease, monkeypatch, remaining):
    import time

    f = lease
    now = time.time()
    f.row.update(create_at=now - 60)
    f.row["compute"].update(
        guest_options={}, admission="admitted", grant=now + remaining, ttl_seconds=7200, uml_identity={"name": NAME}
    )
    f.m._store(HANDLE, f.row)
    monkeypatch.setattr(life, "grant_deadline", lambda *_: f.row["compute"]["grant"])
    monkeypatch.setattr(draft, "proof", Mock(side_effect=ConnectionError("probe")))
    wall = Mock(return_value={"exit_code": 0})
    monkeypatch.setattr(guest, "direct", wall)
    with pytest.raises(ConnectionError):
        f.m._check_lease(HANDLE, f.row)
    assert any(call.args[0].endswith("/ResumeManagedEnvironment") for call in f.m.asb.unary.call_args_list)
    receipt = f.m.record(HANDLE)["compute"]["deadline_warnings"]
    assert all(v["delivered"] for v in receipt.values())
    assert set(receipt) == ({"30", "5"} if remaining < 300 else {"30"})


def test_host_session_uses_only_verified_container_pin(lease, monkeypatch):
    from contextlib import nullcontext

    manager = lease.m
    row = lease.row
    row["compute"].update(
        guest_options={}, ssh={"host_key": "guest"}, host_ssh={"host_key": "container"}, guest_node={}
    )
    pins = {HANDLE: "guest", HANDLE + "-host": "container"}
    monkeypatch.setattr(session.compute_keys, "directory", lambda *_: nullcontext(SimpleNamespace(path=manager.home)))
    monkeypatch.setattr(session.compute_keys, "read_pins", lambda *_: dict(pins))
    argv, _ = session.ssh_invocation(manager, HANDLE, row, "portal", [], tty=True, host_plane=True)
    assert "-tt" in argv and "HostKeyAlias=" + HANDLE + "-host" in argv
    assert any(s.startswith("ProxyCommand=") and "--ssh-target container" in s for s in argv)
    pins[HANDLE + "-host"] = "guest"
    with pytest.raises(BridgeError, match="pin differs"):
        session.ssh_invocation(manager, HANDLE, row, "portal", [], host_plane=True)


def test_terminal_device_retirement_precedes_archive_io_error(lease, monkeypatch):
    f = lease
    f.row["compute"].update(guest_options={}, guest_node={"device_ref": "fixture"}, checkpoint_required=True)
    f.m._store(HANDLE, f.row)
    f.cfg.pop("draft", None)
    f.m.service.status.return_value = {"phase": "deleted"}
    f.service._call.side_effect = AsbRpcError("absent", rpc_code="NOT_FOUND", status_code=404)
    retire = Mock()
    monkeypatch.setattr(node, "retire", retire)
    monkeypatch.setattr(checkpoint, "incomplete_final_copy", Mock(side_effect=OSError("fixture disk error")))
    with pytest.raises(OSError):
        draft.stop(f.m, HANDLE, f.row)
    retire.assert_called_once()
    assert f.m.record(HANDLE)["state"] == "cleanup_pending"


def test_update_rebakes_only_changed_guest_inbox(lease, monkeypatch):
    from dataclasses import replace

    f = lease
    spec = replace(cloud.build_spec(), name=cloud.COMPUTE_CONFIG_NAME)
    f.cfg.update(name=spec.name)
    f.cfg.pop("draft", None)
    history_path = f.m.home / ".dot_bridge/cloud-readiness.json"
    history = json.loads(history_path.read_bytes())
    receipt = history["publications"][f.cfg["id"]]
    receipt["name"] = spec.name
    history_path.write_text(json.dumps(history))
    service = Mock()
    service.find_named.return_value = [f.cfg]
    service.wait_ready.return_value = f.cfg
    builds = []

    def publish(service, config, spec, pending, timeout):
        builds.append(bake.desired_digest())
        receipt.update(guest_inbox=builds[-1])
        history_path.write_text(json.dumps(history))
        return f.cfg, {"published": True}

    monkeypatch.setattr(cloud, "_publish", publish)
    monkeypatch.setattr(cloud, "_slot_busy", lambda *a: False)
    source = {"proxy-ca.pem": b"first"}
    monkeypatch.setattr(bake, "inputs", lambda _: source)
    args = SimpleNamespace(guest_inbox=f.m.home, configuration_action="update", config_name=spec.name, no_wait=False)
    for contents in (b"first", b"first", b"rotated"):
        source["proxy-ca.pem"] = contents
        with bake.requested(args):
            cloud._create_compute(f.m.asb, service, f.m.home, spec, True, 90, False, verb="update")
    assert len(set(builds)) == len(builds) == 2
    service.update.assert_not_called()  # the installed recipe stayed identical


def test_capacity_loss_reaches_operator_as_a_typed_failure(lease, monkeypatch):
    monkeypatch.setattr(guest, "execute", Mock(return_value='{"error":"guest_capacity_changed"}'))
    with pytest.raises(BridgeError) as refusal:
        guest.control(lease.m, HANDLE, lease.row, "up")
    assert refusal.value.details["reason"] == "guest_capacity_changed"


def test_guest_failure_keeps_cause_and_scrubs_credentials():
    from dot_bridge import compute_guest

    manager = Mock()
    manager.service.execute.return_value = {"exit_code": 1, "stderr": "router stopped token=private-fixture-value"}
    with pytest.raises(BridgeError, match="router stopped") as failure:
        compute_guest.execute(manager, {"environment_id": "fixture"}, ["true"], 1)
    assert "private-fixture-value" not in str(failure.value)


def test_passt_forward_retires_only_lease_control_master(monkeypatch, tmp_path):
    monkeypatch.setattr(guest_up, "LEASE", tmp_path)
    monkeypatch.setattr(type(tmp_path), "is_socket", lambda p: p == tmp_path / "proxy-ssh.sock")
    monkeypatch.setenv("HTTPS_PROXY", "http://example.test:9876")
    close = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(guest_up.subprocess, "run", close)
    monkeypatch.setattr(guest_up, "ssh", Mock(return_value=SimpleNamespace(stdout="")))
    open_forward = Mock()
    monkeypatch.setattr(guest_up, "run", open_forward)
    guest_up.start_forward()
    assert close.call_args.args[0][-3:] == ["-O", "exit", "root@127.0.0.1"]
    assert str(tmp_path / "proxy-ssh.sock") in open_forward.call_args.args


@pytest.mark.parametrize("damaged", [None, "git", "node", "absent", "full", "folder"])
def test_stock_guest_readiness_and_ssh_use_measured_release_tools(lease, monkeypatch, capsys, tmp_path, damaged):
    from test_compute_routes import admitted_row, args_for

    from dot_bridge import compute_admission as admission

    row = admitted_row(
        lease,
        guest_options={"persistent": True},
        guest_node={"device_ref": "owned", "node_sha": node.tw.sha("owned"), "tag": "tag:test"},
        guest_engine="smp",
        guest_net="podnet",
    )
    folder = tmp_path / "work"
    folder.mkdir(mode=0o555 if damaged == "folder" else 0o755)
    declared = json.loads(bake.inputs()["guest-tools.json"])
    if damaged == "full":
        declared.update({n: {"sha256": "1" * 64, "version": "fixture"} for n in ("rg", "codex", "claude", "uv", "gh")})
    actual = {n: dict(item, ran=True) for n, item in declared.items()}
    if damaged == "absent":
        del actual["node"]
    elif damaged in ("git", "node"):
        actual[damaged]["sha256"] = "0" * 64
    monkeypatch.setattr(guest, "execute", lambda *a: json.dumps(declared))
    monkeypatch.setattr(admission.secrets, "token_hex", lambda _: "nonce")
    monkeypatch.setattr(admission, "clock_check", lambda sample: None)
    monkeypatch.setattr(session, "ssh", lambda *a, **kw: SimpleNamespace(returncode=0, stdout=b"detached", stderr=b""))

    def remote(manager, worker, row, route, argv, **kwargs):
        if argv[2] == guest.REACH:
            return "asked"
        if argv[:2] == ["/usr/bin/python3", "-IB"]:
            return json.dumps(actual)
        if argv[:2] == ["sh", "-s"]:
            clients = ["certificate", *admission.BASE_TLS_CLIENTS]
            if damaged == "full":
                clients += ["node", "uv"]
            said = ""
            if os.name == "posix":  # The user of the guest makes a file, or cannot: sudo asked for a password.
                lines = kwargs["input"].split(guest.CONTAINER_DRILL)[0].replace(b"/workspace", bytes(folder))
                said = subprocess.run(["sh", "-s"], input=lines, capture_output=True).stdout.decode()
                assert not list(folder.iterdir())
            return said + "\n".join("compute-tls-ok " + client for client in clients)
        return "nonce"

    monkeypatch.setattr(admission, "remote", remote)
    monkeypatch.setattr(admission, "proof", Mock())
    monkeypatch.setattr(admission, "certify", Mock())
    monkeypatch.setattr(node, "enroll", Mock())
    monkeypatch.setattr(admission, "subprocess", SimpleNamespace(**{**vars(subprocess), "run": Mock()}))
    admission.certification(lease.m, HANDLE, row)
    row["compute"]["timer"]["last_tick"] = admission.time.time()
    monkeypatch.setattr(admission, "live_proof", Mock(return_value=({"boot_id": "boot-1"}, row["compute"]["grant"])))
    row["compute"]["admission"] = "certifying"
    lease.m._store(HANDLE, row)
    committed = admission.commit(lease.m, HANDLE, lease.m.record(HANDLE))
    report = admission.derive(lease.m, HANDLE, committed)
    # The guest's programs are its user's: another git, or no node, says nothing about the lease (#156).
    assert report["state"] == "ready", report.get("causes")
    ssh = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(session, "ssh", ssh)
    connected, status = admission.connect(lease.m, args_for(command=["hostname"]))
    assert (connected, status) == (None, 0) and ssh.call_args.args[-1] == ["hostname"]
    tools = report["tool_checks"]
    assert committed["compute"]["tool_checks"] == tools
    if damaged == "folder" and os.name == "posix":
        (line,) = report["advice"]
        assert line.startswith("workspace: The user agent cannot make a file in /workspace") and "sudo install" in line
    else:
        assert report["advice"] == []
    assert all(v["ok"] for v in report["core_checks"].values())
    assert tools["git"]["ok"] and tools["git"]["attested"] == (damaged != "git")
    assert tools["node"]["ok"] == (damaged != "absent") and tools["codex"]["ok"] == (damaged == "full")
    # A program that was not there at the admission may be there now: the guest says so itself.
    absent = 127 if damaged == "absent" else 0
    ssh.side_effect = lambda *a, **kw: SimpleNamespace(returncode=absent if a[-1] == ["codex"] else 0)
    connected, status = admission.connect(lease.m, args_for(command=["codex"]))
    assert connected is None and status == absent
    assert ssh.call_args.args[-1] == ["codex"]
    assert ("codex is not in the guest" in capsys.readouterr().err) == (damaged == "absent")
    if damaged == "absent":
        workers = Mock()
        devices = {"owned"}
        workers._delete_node.side_effect = lambda record: {
            "verified_gone": devices.remove(record["device_ref"]) is None
        }
        workers.api.device_status.side_effect = lambda device: 200 if device in devices else 404
        monkeypatch.setattr(node, "workers", lambda _, member: workers)

        def draft_rpc(method, request):
            if method == "DISCARD_ONBOARDING":
                lease.m.service.status.return_value = {"phase": "deleted"}
                lease.cfg.pop("draft", None)
                return {}
            assert method == "READ_ONBOARDING"
            if lease.m.service.status.return_value["phase"] == "deleted":
                raise AsbRpcError("absent", rpc_code="NOT_FOUND", status_code=404)
            return lease.reply

        lease.service._call.side_effect = draft_rpc
        lease.m._wait = Mock(return_value={"phase": "deleted"})
        released, code = life.command(lease.m, "down", HANDLE)
        assert code == 0 and released["state"] == "released", released.get("detail")
        assert not devices and lease.m.record(HANDLE) is None
    assert report["engine_fallback"] == {"preferred": "inproc", "selected": "smp"}


def test_staged_guest_ca_must_match_published_pin(lease, monkeypatch):
    monkeypatch.setattr(guest, "execute", Mock(side_effect=["1" * 64, "2" * 64]))
    monkeypatch.setattr(guest.compute_keys, "identity", lambda *a: "fixture-public")
    with pytest.raises(BridgeError, match="CA pin differs"):
        guest.prepare(lease.m, HANDLE, lease.row, "podnet")


@pytest.mark.parametrize("owned", [False, True])
def test_resume_handles_legacy_proxy_without_killing_an_unknown_listener(monkeypatch, tmp_path, owned):
    monkeypatch.setattr(guest_up, "LEASE", tmp_path)
    monkeypatch.setenv("HTTPS_PROXY", "http://example.test:9876")
    monkeypatch.setattr(
        guest_up, "ssh", Mock(side_effect=[SimpleNamespace(stdout="listener"), SimpleNamespace(stdout="")])
    )
    retire = Mock(return_value=owned)
    monkeypatch.setattr(guest_up, "retire_legacy_forward", retire)
    opened = Mock()
    monkeypatch.setattr(guest_up, "run", opened)
    if owned:
        guest_up.start_forward()
        opened.assert_called_once()
    else:
        with pytest.raises(RuntimeError, match="unverified listener"):
            guest_up.start_forward()
        opened.assert_not_called()
    retire.assert_called_once()


def test_guest_stderr_omits_ssh_identity_and_child_arguments():
    from dot_bridge.compute_errors import stderr_detail

    assert stderr_detail("unrecognized ssh-ed25519 syntheticFixtureValue") == "unrecognized ssh-ed25519 [redacted]"
    assert stderr_detail("CalledProcessError: Command '[payload]' returned non-zero exit status 9.") == (
        "Child process exited with status 9."
    )


@pytest.mark.parametrize("changed", [False, True])
def test_staged_inputs_are_bound_to_the_proven_container(lease, monkeypatch, changed):
    from dot_bridge import compute_guest

    row = lease.row
    row["compute"]["guest_options"] = {"net": "podnet", "ram_percent": 80}
    staged = compute_guest.input_binding(lease.m, HANDLE, row, "podnet", "first"), "pin"
    live_ca = Mock(return_value="pin")
    normal = Mock(return_value="pin")
    monkeypatch.setattr(compute_guest, "lease_proxy_ca", live_ca)
    monkeypatch.setattr(compute_guest, "prepare", normal)

    class InputsReady(Exception):
        pass

    monkeypatch.setattr(compute_guest, "reserve_allocation", Mock(side_effect=InputsReady))
    with compute_guest.staged_inputs(staged), pytest.raises(InputsReady):
        compute_guest.setup(lease.m, HANDLE, row, "second" if changed else "first")
    assert normal.called == changed and live_ca.called != changed


@pytest.mark.parametrize("operation", ["checkpoint", "retirement", "identity"])
def test_private_directory_failure_names_folder_and_recovery(lease, monkeypatch, operation):  # noqa: F811
    from dot_bridge import compute_keys

    row = lease.m.record(HANDLE)
    owner = compute_keys if operation == "identity" else checkpoint
    attempted = []

    def refuse(path):
        attempted.append(path)
        return False

    monkeypatch.setattr(owner, "restrict_to_owner", refuse)
    collection(lease, zip_bytes())
    with pytest.raises(BridgeError) as failure:
        if operation == "identity":
            with compute_keys.directory(lease.m.home, HANDLE, create=True):
                pytest.fail("identity directory accepted")
        elif operation == "retirement":
            checkpoint.incomplete_final_copy(lease.m, HANDLE, row)
        else:
            checkpoint.copy_outputs(lease.m, HANDLE, row)
    assert len(attempted) == 1
    assert str(attempted[0].relative_to(lease.m.home)) in str(failure.value)
    assert str(lease.m.home) not in str(failure.value)
    assert "selected profile" in str(failure.value)
    assert "owner-only permissions" in str(failure.value)
