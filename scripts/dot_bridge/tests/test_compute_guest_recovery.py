# ruff: noqa: F811
"""Offline regressions for deadline, export and guest/host lifecycle independence."""

import base64
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_lifecycle import zip_bytes
from test_compute_routes import admitted_row

from dot_bridge import compute_admission as admission
from dot_bridge import compute_checkpoint as checkpoint
from dot_bridge import compute_guest as guest
from dot_bridge import compute_guest_tailnet as node
from dot_bridge import compute_lifecycle as life
from dot_bridge import compute_session as session
from dot_bridge.cli import _build_parser
from dot_bridge.errors import BridgeError


@pytest.mark.parametrize("lost_at", ["discover", "collect", "read", "cleanup"])
@pytest.mark.parametrize(
    "guest_mode,state", [(True, "running"), (True, "cleanup_pending"), (False, "running"), (False, "cleanup_pending")]
)
def test_unenrolled_export(lease, monkeypatch, lost_at, guest_mode, state):
    row, manager = lease.row, lease.m
    row["state"] = state
    row["compute"]["routes"] = {"portal": {"ok": True}}
    if guest_mode:
        row["compute"]["guest_options"] = {}
    manager._store(HANDLE, row)
    payload = zip_bytes()
    stages = []
    offline = False

    def stage(argv):
        if argv[0] == "rm":
            return "cleanup"
        if argv == checkpoint.HOME_PROBE:
            return "discover"
        return "collect" if argv[-1] == HANDLE else "read"

    def answer(name):
        return {
            "discover": "/home/user",
            "collect": json.dumps({"bytes": len(payload), "files": 1, "sha256": hashlib.sha256(payload).hexdigest()}),
            "read": base64.b64encode(payload).decode(),
            "cleanup": "",
        }[name]

    def direct(manager, row, argv, **kwargs):
        nonlocal offline
        name = stage(argv)
        offline |= name == lost_at
        if offline:
            raise ConnectionError("exec outage")
        return {"exit_code": 0, "stdout": answer(name)}

    def ssh(manager, worker, row, route, argv, **kwargs):
        assert route == "portal"
        # Exercise the same authority decision as the separate OpenSSH helpers, including final-copy retirement.
        with monkeypatch.context() as child:
            child.setenv(session.TICKET_ENV, session._TICKET.get())
            for purpose in ("proxy", "known-host"):
                assert admission.authorize(manager, HANDLE, purpose=purpose)[0] == HANDLE
        name = stage(argv)
        stages.append(name)
        if name == lost_at == "cleanup":
            raise ConnectionError("portal outage")
        return SimpleNamespace(returncode=0, stdout=answer(name).encode())

    if guest_mode:
        monkeypatch.setattr(guest, "direct", direct)
    else:
        manager.service.execute.side_effect = lambda env, argv, **kwargs: direct(manager, row, argv, **kwargs)
        manager.service.read_file.side_effect = ConnectionError("file route outage")
    monkeypatch.setattr(session, "ssh", ssh)
    receipt = checkpoint.copy_outputs(manager, HANDLE, row)
    assert stages[0] == lost_at and Path(receipt["path"]).read_bytes() == payload
    if lost_at == "cleanup":
        assert receipt["staging_cleanup"] == "unconfirmed"


def test_renewal_precedes_slow_warning_after_ownership_read_failure(lease, monkeypatch):
    row, manager = lease.row, lease.m
    row.update(create_at=100)
    row["compute"].update(ttl_seconds=8000, guest_options={})
    manager._store(HANDLE, row)
    now = [960]
    monkeypatch.setattr(life, "proof", Mock(side_effect=[ConnectionError("proof outage"), None]))
    monkeypatch.setattr(life, "grant_deadline", lambda *_: 2000 if manager.asb.unary.called else 1000)
    monkeypatch.setattr(life, "warn_guest", lambda *_: now.__setitem__(0, now[0] + 8))
    with pytest.raises(ConnectionError):
        life.renew_if_due(manager, HANDLE, row, 1000, now[0])
    now[0] = 995
    assert life.guest_deadline(manager, HANDLE, row, 1000, lambda: now[0]) == 2000
    assert any(c.args[0].endswith("/ResumeManagedEnvironment") for c in manager.asb.unary.call_args_list)


@pytest.mark.parametrize("same", [True, False])
def test_terminal_join_uses_registration_evidence(lease, monkeypatch, same):
    service = Mock()
    api = service.api
    marker = "2" * 32
    api.tagged_devices.return_value = [{"hostname": "lease", "nodeId": "n1"}]
    api.enrollment_id.return_value = marker if same else "3" * 32
    api.device_status.return_value = 404
    service._delete_node.return_value = {"verified_gone": True}
    monkeypatch.setattr(node, "workers", lambda manager, member: service)
    monkeypatch.setattr(guest, "direct", lambda *_: pytest.fail("terminal guest read"))
    record = {"host_sha": node.tw.sha("lease"), "tag": "tag:test", "enrollment_id": marker}
    lease.row["compute"]["guest_node"] = record
    lease.m._store(HANDLE, lease.row)
    if same:
        node.retire(lease.m, HANDLE, lease.row)
        assert record["verified_gone"] and record["device_ref"] == "n1"
    else:
        with pytest.raises(BridgeError):
            node.retire(lease.m, HANDLE, lease.row)
        service._delete_node.assert_not_called()


def test_host_setup_failure_preserves_guest(lease, monkeypatch):
    lease.row["compute"]["guest_options"] = {}
    lease.m._store(HANDLE, lease.row)
    monkeypatch.setattr(session, "access", Mock(return_value="platform"))
    setup = Mock()
    monkeypatch.setattr(guest, "setup", setup)
    monkeypatch.setattr(session, "setup_container", Mock(side_effect=ConnectionError("host down")))
    session.setup(lease.m, HANDLE, lease.row)
    setup.assert_called_once()
    assert lease.m.record(HANDLE)["compute"]["host_setup"]["ok"] is False


@pytest.mark.parametrize("host_ok,guest_ok", [(False, True), (True, False), (True, True)])
def test_host_plan_observes_its_own_route(lease, monkeypatch, host_ok, guest_ok):
    from dot_bridge import compute_draft as draft

    row = admitted_row(lease)
    m = row["compute"]
    m.update(host_ssh={"port": 1234}, guest_options={}, guest_node={"node_sha": "fixture"})
    monkeypatch.setattr(admission.time, "time", lambda: row["create_at"])
    m["routes"].update(portal={"ok": guest_ok}, tailnet={"ok": True})
    m["checks"].update(guest_tls={"ok": True}, guest_tailnet={"ok": True})
    lease.m._store(HANDLE, row)
    monkeypatch.setattr(admission, "prove", lambda *_: m["grant"])
    monkeypatch.setattr(draft, "access", Mock())
    monkeypatch.setattr(session, "identity", Mock())
    monkeypatch.setattr(session, "origin", lambda *_: m["ssh"]["origin"])
    monkeypatch.setattr(life, "grant_deadline", lambda *_: m["grant"])
    ssh = Mock(return_value=SimpleNamespace(returncode=0 if host_ok else 255, stdout=b"agent"))
    monkeypatch.setattr(session, "ssh", ssh)
    args = SimpleNamespace(handle=HANDLE, route="auto", ssh_target="container", as_json=True)
    out, code = admission.connect(lease.m, args)
    assert (code == 0) == host_ok and bool(out["ssh_argv"]) == host_ok
    assert ssh.call_args.kwargs["host_plane"]
    if host_ok:
        base_plan = admission.derive(lease.m, HANDLE, row)
        argv = [*admission.prefix(lease.m), "ssh", HANDLE, "--ssh-target", "container", "--route", "portal"]
        base_plan.update(ssh_target="container", ssh_argv=argv, next_argv=argv, attach_argv=None, route_chosen="portal")
        for key, value in base_plan.items():
            assert out[key] == value, key
        assert out["host_route"]["ok"]


@pytest.mark.parametrize(
    "flag,network,persistent",
    [([], "podnet", True), (["--net", "passt"], "passt", True), (["--ephemeral-tailnet"], "podnet", False)],
)
def test_allocation_defaults_keep_sizing_and_fallback(lease, monkeypatch, flag, network, persistent):
    manager = lease.m
    monkeypatch.setattr(admission, "selection", lambda *_: "fixture")
    # Required enrollment checks a credential before allocation (CMP-32); give it a synthetic one.
    credential = manager.home / "synthetic-tailnet-credential"
    credential.write_text("tskey-api-synthetic", encoding="utf8")
    monkeypatch.setenv("DOT_BRIDGE_TS_CREDENTIAL_FILE", str(credential))
    args = _build_parser().parse_args(["compute", "up", *flag])
    start = Mock(side_effect=ConnectionError("fixture stops at allocation"))
    monkeypatch.setattr(manager, "start", start)
    admission.launch(manager, args)
    options = start.call_args.kwargs["compute_request"]["guest_options"]
    assert (options["net"], options["persistent"], options["ram_percent"], options["size"]) == (
        network,
        persistent,
        80,
        None,
    )
    from dot_bridge.guest_kit import sizing

    plan = sizing.plan((2, 10 * 2**30, 20 * 10**9), {1, 3}, ram_percent=options["ram_percent"], size=options["size"])
    assert (plan["cpu_list"], plan["mem_mib"], plan["disk_bytes"]) == ([1, 3], 8192, 18 * 10**9)


@pytest.mark.parametrize("existing", [True, False])
def test_start_old_portal_uses_private_handoff_only_on_first_use(lease, monkeypatch, existing):
    from contextlib import nullcontext

    from dot_bridge import compute_draft as draft

    manager, row = lease.m, lease.row
    row["compute"].update(guest_options={}, ssh={"port": 2022, "pid": 123, "birth": "5"})
    row["compute"]["publication"]["recipe"] = next(
        k for k, v in draft.PRIOR_LEASE_RECIPES.items() if v[1] and k.startswith("ff1cd0")
    )
    manager._store(HANDLE, row)
    monkeypatch.setattr(session, "origin", lambda *_: "https://fixture.chatgpt.site")
    monkeypatch.setattr(session, "identity", Mock())
    monkeypatch.setattr(session.compute_keys, "directory", lambda *_: nullcontext(None))
    fixture = "ab" * 32
    monkeypatch.setattr(session, "portal_token", lambda _: fixture)
    responses = [""] if existing else ["legacy-first-use", ""]
    execute = Mock(side_effect=responses)
    monkeypatch.setattr(guest, "execute", execute)
    session.start_portal(manager, HANDLE, row)
    assert execute.call_count == (1 if existing else 2)
    assert not execute.call_args_list[0].kwargs
    for call in execute.call_args_list:
        assert fixture not in call.args[2]
    if not existing:
        assert execute.call_args.kwargs["environment"]["DBRELAY_FIRST_USE"] == fixture


def test_interruption_after_join_before_status_read(lease, monkeypatch):
    from test_compute_guest import NAME

    row, manager = lease.row, lease.m
    row["compute"].update(uml_identity={"name": NAME}, guest_options={"persistent": True})
    manager._store(HANDLE, row)
    service = Mock()
    service.config = SimpleNamespace(
        tag="tag:test",
        tailbridge_url="https://fixture.invalid",
        tailbridge_sha256="d" * 64,
        fallback=None,
        control_relay=None,
        derp_ws_stock=False,
        key_expiry_s=300,
    )
    api = service.api
    service.require_api.return_value = api
    api.tagged_devices.return_value = []
    api.mint_key.return_value = ("key-id", "synthetic")
    monkeypatch.setattr(node, "workers", lambda _, member: service)

    def ssh(manager, worker, row, route, argv, **kwargs):
        if "NATIVE=stock:" in str(argv):
            body = b"NATIVE=stock:1,ids:1"
        elif node.HANDOFF in argv and argv[4] == "arm":
            body = (argv[5] + " arm").encode()
        elif argv[0] == "python3" and node.HANDOFF not in argv:
            body = json.dumps({"environment.sh": "e" * 64}).encode()
        elif kwargs.get("input"):
            assert node.HANDOFF in argv and argv[4] == "join"
            marker = api.mint_key.call_args.kwargs["enrollment_id"]
            assert marker == manager.record(worker)["compute"]["guest_node"]["enrollment_id"]
            api.tagged_devices.return_value = [{"hostname": NAME, "nodeId": "node", "tags": ["tag:test"]}]
            api.enrollment_id.return_value = marker
            body = b""
        elif "status --json" in str(argv):
            raise ConnectionError("lost guest after registration")
        else:
            body = b""
        return SimpleNamespace(returncode=0, stdout=body)

    monkeypatch.setattr(session, "ssh", ssh)
    with pytest.raises(ConnectionError):
        node.enroll(manager, HANDLE, row, "portal")
    saved = manager.record(HANDLE)
    assert not saved["compute"]["guest_node"].get("node_sha")
    service._delete_node.return_value = {"verified_gone": True}
    api.device_status.return_value = 404
    node.retire(manager, HANDLE, saved, terminal=True)
    assert manager.record(HANDLE)["compute"]["guest_node"]["verified_gone"]
    api.device_status.assert_called_once_with("node")


def test_pending_join_cannot_certify_absence_from_an_empty_name_search(lease, monkeypatch):
    service = Mock()
    monkeypatch.setattr(node, "workers", lambda _, member: service)
    record = {
        "tag": "tag:test",
        "host_sha": node.tw.sha("original"),
        "enrollment_id": "1" * 32,
        "key_expires": 1,
        "delivery": "pending",
    }
    lease.row["compute"]["guest_node"] = record
    lease.m._store(HANDLE, lease.row)
    service.api.tagged_devices.return_value = []
    with pytest.raises(BridgeError):
        node.retire(lease.m, HANDLE, lease.row)
    assert not record.get("verified_gone")
    service.api.tagged_devices.return_value = [{"hostname": "renamed", "nodeId": "n1"}]
    service.api.enrollment_id.return_value = record["enrollment_id"]
    service._delete_node.return_value = {"verified_gone": True}
    service.api.device_status.return_value = 200
    with pytest.raises(BridgeError):
        node.retire(lease.m, HANDLE, lease.row)
    assert record["device_ref"] == "n1" and not record.get("verified_gone")


@pytest.mark.parametrize(
    "state",
    [
        "none",
        "pending",
        "enrolled",
        "renamed",
        "legacy",
        "ephemeral",
        "persistent",
        "undispatched",
        "pending-ephemeral",
    ],
)
@pytest.mark.parametrize("terminal", [False, True], ids=["teardown", "terminal-recovery"])
@pytest.mark.parametrize("listing", ["present", "renamed", "absent", "offline"])
def test_retirement_interleavings(lease, monkeypatch, state, terminal, listing):
    tag, marker, device = "tag:test", "3" * 32, "original-id"
    api = Mock()
    config = SimpleNamespace(tag=tag, credentials=lambda: ("client", "fixture"))
    service = node.tw.TailnetWorkers(lease.m.home, lease.m.asb, config, api_factory=lambda _: api, pc=Mock())
    monkeypatch.setattr(node, "workers", lambda _, member: service)
    inventory = [{"nodeId": "another-id", "hostname": "unrelated" if state == "legacy" else "original"}]
    if listing != "absent":
        renamed = listing == "renamed" or state == "renamed"
        inventory.append(
            {"nodeId": device, "hostname": "new" if renamed else "original", "online": listing != "offline"}
        )
    api.tagged_devices.side_effect = lambda _: list(inventory)
    api.enrollment_id.side_effect = lambda nid: marker if nid == device else None
    api.device_status.side_effect = lambda nid: 200 if any(d["nodeId"] == nid for d in inventory) else 404

    def delete(nid):
        assert nid == device
        inventory[:] = [d for d in inventory if d["nodeId"] != nid]
        return 204

    api.delete_device.side_effect = delete
    row = lease.row
    record = dict(tag=tag, host_sha=node.tw.sha("original"), key_expires=0)
    if state != "none":
        row["compute"]["guest_node"] = record
    if state in ("pending", "undispatched"):
        record.update(enrollment_id=marker, delivery="pending" if state == "pending" else "not_dispatched")
    elif state == "pending-ephemeral":
        record.update(persistent=False, delivery="pending")
    elif state in ("enrolled", "renamed", "ephemeral", "persistent"):
        record.update(device_ref=device, node_sha=node.tw.sha(device), persistent=state == "persistent")
    lease.m._store(HANDLE, row)
    if state == "pending-ephemeral" and not terminal:
        status = {"Self": {"ID": device, "Tags": [tag]}}
        monkeypatch.setattr(guest, "direct", Mock(return_value=dict(exit_code=0, stdout=json.dumps(status))))
    else:
        monkeypatch.setattr(guest, "direct", Mock(side_effect=AssertionError("unattributed guest read")))
    pending = (
        state == "legacy"
        or (state == "pending" and listing == "absent")
        or (state == "pending-ephemeral" and (terminal or listing == "absent"))
    )
    if pending:
        with pytest.raises(BridgeError):
            node.retire(lease.m, HANDLE, row, terminal=terminal)
    else:
        node.retire(lease.m, HANDLE, row, terminal=terminal)
    verified = not pending and state not in ("none", "undispatched")
    assert bool(record.get("verified_gone")) == verified
    if verified:
        api.device_status.assert_called_with(device)
    assert api.delete_device.call_count == int(verified and listing != "absent")
    assert inventory[0]["nodeId"] == "another-id"


def test_old_false_removal_receipt_reopens(lease, monkeypatch):
    record = dict(tag="tag:test", host_sha=node.tw.sha("old"), key_expires=0, verified_gone=True)
    lease.row["compute"]["guest_node"] = record
    lease.m._store(HANDLE, lease.row)
    monkeypatch.setattr(node, "workers", Mock())
    with pytest.raises(BridgeError):
        node.retire(lease.m, HANDLE, lease.row)
    assert not lease.m.record(HANDLE)["compute"]["guest_node"].get("verified_gone")


@pytest.mark.parametrize("reverse", [False, True])
def test_conflicting_enrollment_options(reverse):
    flags = ["--ephemeral-tailnet", "--persistent-tailnet"]
    with pytest.raises(SystemExit):
        _build_parser().parse_args(["compute", "up", *(reversed(flags) if reverse else flags)])


def test_bake_documents_default_router_and_recovery_scopes():
    project = Path(__file__).resolve().parents[1]
    for path in (project / "README.md", project / "src/dot_bridge/reference.py"):
        doc = path.read_text(encoding="utf8")
        assert "opt-in L2 router" not in doc and "posture attribute read" in doc


@pytest.mark.parametrize("reason", ["environment_replaced", "insufficient_lifetime"])
def test_host_specific_refusals(lease, monkeypatch, reason):
    from dot_bridge import compute_draft as draft

    row = admitted_row(lease, host_ssh={"port": 2022})
    member = row["compute"]
    if reason == "environment_replaced":
        member["replaced"] = {"changed": ["boot_id"]}
    lease.m._store(HANDLE, row)
    monkeypatch.setattr(draft, "access", Mock())
    monkeypatch.setattr(session, "identity", Mock())
    monkeypatch.setattr(session, "origin", lambda *_: member["ssh"]["origin"])
    monkeypatch.setattr(life, "grant_deadline", lambda *_: row["create_at"] + 10)
    args = SimpleNamespace(handle=HANDLE, route="portal", ssh_target="container", as_json=True)
    out, code = admission.connect(lease.m, args)
    assert code and out["reason"] == reason and out["ssh_argv"] is None


@pytest.mark.parametrize("preferred", [False, True])
def test_export_survives_offline_enrolled_peer(lease, monkeypatch, preferred):
    row = lease.row
    member = row["compute"]
    member.update(
        guest_options={},
        uml_identity={"name": "guest"},
        guest_node={
            "device_ref": "n1",
            "node_sha": node.tw.sha("n1"),
            "host_sha": node.tw.sha("guest"),
            "tag": "tag:test",
        },
        routes={"tailnet": {"ok": True}, "portal": {"ok": True}},
    )
    lease.m._store(HANDLE, row)
    service = Mock()
    peer = {"ID": "n1", "HostName": "guest", "Tags": ["tag:test"], "Online": False}
    service.pc.peer.return_value = peer
    monkeypatch.setattr(node, "workers", lambda _, member: service)
    payload = zip_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    used = []

    def answer(argv):
        if argv == checkpoint.HOME_PROBE:
            return "/home/user"
        if argv[0] == "rm":
            return ""
        if argv[-1] == HANDLE:
            return json.dumps(dict(bytes=len(payload), files=1, sha256=digest))
        return base64.b64encode(payload).decode()

    def direct(manager, row, argv, **kwargs):
        used.append("exec")
        if not preferred or argv == checkpoint.HOME_PROBE:
            raise ConnectionError("exec unavailable")
        return dict(exit_code=0, stdout=answer(argv))

    def ssh(manager, worker, row, route, argv, **kwargs):
        used.append(route)
        if route == "tailnet" and not (preferred and argv == checkpoint.HOME_PROBE):
            node.ssh_target(manager, member)
        return SimpleNamespace(returncode=0, stdout=answer(argv).encode())

    monkeypatch.setattr(guest, "direct", direct)
    monkeypatch.setattr(session, "ssh", ssh)
    receipt = checkpoint.copy_outputs(lease.m, HANDLE, row)
    assert Path(receipt["path"]).read_bytes() == payload
    assert used[:3] == ["exec", "tailnet", "tailnet" if preferred else "portal"]
    if preferred:
        assert used[3] == "exec"
    peer["ID"] = "other"
    with pytest.raises(BridgeError):
        node.ssh_target(lease.m, member)


@pytest.mark.parametrize("first_wake", [975.0, 999.96])
def test_timer_retries_ownership_and_rereads_ambiguous_renewal(lease, monkeypatch, first_wake):
    from dot_bridge import env_access

    row = lease.row
    row.update(create_at=100)
    row["compute"].update(ttl_seconds=8000, grant=1000, guest_options={})
    lease.m._store(HANDLE, row)
    now = [first_wake]
    # The renewal rechecks time after ownership proof. Only a simulated wake advances lease time.
    clock = SimpleNamespace(time=lambda: now[0], monotonic=life.time.monotonic)
    monkeypatch.setattr(env_access, "time", clock)
    monkeypatch.setattr(life, "time", clock)
    proof = Mock(side_effect=[ConnectionError("transient"), None])
    monkeypatch.setattr(life, "proof", proof)
    monkeypatch.setattr(life, "warn_guest", Mock())
    grants = []

    def read_grant(*_):
        """The service extends the grant with the first request, although its reply is lost."""
        grants.append(2000 if lease.m.asb.unary.called else 1000)
        return grants[-1]

    monkeypatch.setattr(life, "grant_deadline", read_grant)
    lease.m.asb.unary.side_effect = ConnectionError("reply lost")
    from dot_bridge import compute_draft as draft

    monkeypatch.setattr(draft, "proof", Mock(return_value=(None, {"phase": "running"})))

    def recheck(scope, worker, snapshot):
        if scope == "lease":
            lease.m._check_lease(worker, snapshot)

    monkeypatch.setattr(lease.m, "_recheck", recheck)
    stop = Mock()
    stop.is_set.return_value = False
    timer = env_access.ManagedRecovery(lease.m, stop)
    tick = timer.tick

    def complete_tick():
        for task in tick():
            task.join()

    monkeypatch.setattr(timer, "tick", complete_tick)

    def wait(delay):
        assert delay > 0
        now[0] += delay
        return 2000 in grants or now[0] >= 1000

    stop.wait.side_effect = wait
    timer.run()
    assert proof.call_count == 2
    lease.m.asb.unary.assert_called_once()
    assert grants.count(2000) == 1
    assert lease.m.record(HANDLE)["compute"]["grant"] == 2000


@pytest.mark.parametrize("consumed", [False, True])
def test_reap_never_delivered_persistent_key(lease, monkeypatch, tmp_path, consumed):
    marker = "7" * 32
    row = lease.row
    record = dict(
        enrollment_id=marker,
        guarded_handoff=True,
        persistent=True,
        delivery="pending",
        key_id="test-key-id",
        tag="tag:test",
        host_sha=node.tw.sha("guest"),
    )
    row["compute"]["guest_node"] = record
    lease.m._store(HANDLE, row)
    service = Mock()
    service.api.tagged_devices.return_value = []
    service.api.revoke_key.return_value = 200
    monkeypatch.setattr(node, "workers", lambda _, member: service)
    import os
    import sys
    from contextlib import redirect_stdout
    from io import StringIO

    def execute(action):
        # Run the guest journal in a temporary home. Emulate directory fsync
        # on Windows, where opening a directory descriptor is unsupported.
        args = ["handoff", action, marker, "guest", "tag:test"]
        output = StringIO()
        with monkeypatch.context() as m, redirect_stdout(output):
            m.setattr(sys, "argv", args)
            m.setattr(Path, "home", lambda: tmp_path)
            if os.name == "nt":
                m.setattr(os, "O_DIRECTORY", 0, raising=False)
                real_open = os.open
                m.setattr(
                    os,
                    "open",
                    lambda path, flags, *rest: (
                        real_open(os.devnull, os.O_RDONLY) if Path(path).is_dir() else real_open(path, flags, *rest)
                    ),
                )
                m.setattr(os, "fsync", lambda _: None)
            m.setattr(os, "execv", Mock())
            exec(node.HANDOFF, {})
        return output.getvalue()

    execute("arm")
    if consumed:
        execute("join")

    def cancel(manager, row, argv):
        assert argv == ["python3", "-IB", "-c", node.HANDOFF, "cancel", marker]
        try:
            return dict(exit_code=0, stdout=execute("cancel"))
        except FileNotFoundError:
            return dict(exit_code=1, stdout="")

    monkeypatch.setattr(guest, "direct", cancel)
    if consumed:
        with pytest.raises(BridgeError):
            node.retire(lease.m, HANDLE, row)
        assert record["delivery"] == "pending"
    else:
        for _ in range(2):
            node.retire(lease.m, HANDLE, row)
        assert record["delivery"] == "not_dispatched"
        with pytest.raises(FileNotFoundError):
            execute("join")
        service.api.revoke_key.assert_called_once_with("test-key-id")
    service._delete_node.assert_not_called()


def test_unenrolled_guest_can_follow_the_reported_resume_command(lease, monkeypatch):
    from dot_bridge import cloud_worker_env, compute_maintenance

    row = admitted_row(lease, guest_options=dict(persistent=False, enrollment_optional=True))
    row["compute"]["publication"]["name"] = cloud_worker_env.COMPUTE_CONFIG_NAME
    row["compute"]["checks"]["guest_tailnet"] = dict(ok=False, reason="skipped_unconfigured")
    lease.m._store(HANDLE, row)
    report = admission.derive(lease.m, HANDLE, row)
    repair = f"dot_bridge compute up --resume {HANDLE} --tailscale-credential-file FILE"
    assert sum(repair in line for line in report["advice"]) == 1
    path = lease.m.home / "synthetic"
    path.write_text("tskey-api-synthetic", encoding="utf-8")
    lease.m.tailscale_credential_file = str(path)
    seen = []

    def readmit(manager, worker, row):
        seen.append((worker, row["compute"]["tailscale_credential_file"], dict(row["compute"]["guest_options"])))
        return False

    monkeypatch.setattr(compute_maintenance, "spawn", lambda home: None)
    monkeypatch.setattr(admission, "admit_steadily", readmit)
    args = _build_parser().parse_args(["compute", "up", "--resume", HANDLE, "--tailscale-credential-file", str(path)])
    admission.launch(lease.m, args)
    assert seen == [(HANDLE, str(path.resolve()), dict(persistent=True, enrollment_optional=False))]
