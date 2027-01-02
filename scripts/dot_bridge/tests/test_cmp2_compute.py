"""Regressions for the second compute dogfood fix round (CMP-17 to CMP-25)."""

import subprocess
from contextlib import contextmanager
from unittest.mock import Mock

import pytest
from filelock import Timeout
from test_compute_draft import HANDLE, lease  # noqa: F401

from dot_bridge import compute_checkpoint as checkpoint
from dot_bridge import compute_draft as draft
from dot_bridge import compute_lifecycle as life
from dot_bridge.errors import BridgeError
from dot_bridge.guest_kit import guest_up

REFUSED = "Guest kit operation failed. ConnectionRefusedError: [Errno 111] Connection refused"


def _never_admitted(f):
    row = f.m.record(HANDLE)
    row["compute"].update(guest_options={}, admission="certifying", checkpoint_required=True)
    f.m._store(HANDLE, row)
    return row


def _deleted_after_discard(f, monkeypatch):
    proofs = iter([(1, {"phase": "running"}), (1, {"phase": "running"}), (None, {"phase": "deleted"})])
    monkeypatch.setattr(draft, "proof", lambda *a, **kw: next(proofs))
    monkeypatch.setattr(f.service, "_call", lambda *a, **kw: {})
    monkeypatch.setattr(f.m, "_wait", lambda *a, **kw: {"phase": "deleted"})


def test_cmp24_never_admitted_lease_retires_when_the_supervisor_is_gone(lease, monkeypatch):  # noqa: F811
    f = lease
    row = _never_admitted(f)
    _deleted_after_discard(f, monkeypatch)
    monkeypatch.setattr(
        checkpoint, "copy_outputs", Mock(side_effect=BridgeError(REFUSED, code="environment_unverified"))
    )
    result = draft.stop(f.m, HANDLE, row)
    assert result["incomplete_copy"]["reason"] == "never_admitted_guest_unreachable"
    assert "Connection refused" in result["incomplete_copy"]["detail"]
    assert result["lifecycle"]["state"] == "released"
    assert f.m.record(HANDLE) is None
    receipt = f.m.home / ".dot_bridge/compute-output" / HANDLE / HANDLE / "retirement.json"
    assert receipt.is_file()


def test_cmp24_a_refusal_that_is_not_a_transport_loss_still_blocks(lease, monkeypatch):  # noqa: F811
    f = lease
    row = _never_admitted(f)
    _deleted_after_discard(f, monkeypatch)
    monkeypatch.setattr(checkpoint, "copy_outputs", Mock(side_effect=BridgeError("Compute lease changed.")))
    with pytest.raises(BridgeError, match="lease changed"):
        draft.stop(f.m, HANDLE, row)
    assert f.m.record(HANDLE)["state"] == "cleanup_pending"


def test_cmp24_admitted_lease_gets_bounded_attempts_before_giving_up(lease):  # noqa: F811
    f = lease
    row = f.m.record(HANDLE)
    row["compute"].update(guest_options={}, admission="admitted")
    f.m._store(HANDLE, row)
    lost = BridgeError(REFUSED, code="environment_unverified")
    assert draft.abandon_final_copy(f.m, HANDLE, row, lost, now=1000) is None
    assert draft.abandon_final_copy(f.m, HANDLE, row, lost, now=1010) is None
    assert draft.abandon_final_copy(f.m, HANDLE, row, lost, now=1050) is None  # three tries but under patience
    assert draft.abandon_final_copy(f.m, HANDLE, row, lost, now=1200) == "guest_unreachable"
    assert draft.abandon_final_copy(f.m, HANDLE, row, BridgeError("Invalid checkpoint archive member.")) is None


def test_cmp19_timer_lock_contention_is_transient_and_retried(lease, monkeypatch):  # noqa: F811
    f = lease

    @contextmanager
    def busy(*_a, **_kw):
        raise Timeout("lease.lock")
        yield

    monkeypatch.setattr(life.compute_record, "before_the_timer", busy)
    report, code = life.command(f.m, "down", HANDLE)
    assert code == 1
    assert report["state"] == "pending" and report["reason"] == "lease_busy"
    assert report["error_class"] == "transient" and report["retry_after_s"] == life.LEASE_BUSY_RETRY_S
    assert report["cleanup_wait"] is True
    assert ".lock" not in report["detail"]


def test_cmp19_down_repeats_down_through_contention_then_reaps(monkeypatch):
    calls = []
    replies = iter(
        [
            ({"reason": "lease_busy", "cleanup_wait": True, "retry_after_s": 0, "handle": HANDLE, "detail": "busy"}, 1),
            ({"reason": "environment_unverified", "cleanup_wait": True, "handle": HANDLE, "detail": "wait"}, 1),
            ({"state": "released", "handle": HANDLE}, 0),
        ]
    )

    def command(manager, action, worker, **kw):
        calls.append(action)
        return next(replies)

    monkeypatch.setattr(life, "command", command)
    monkeypatch.setattr(life.time, "sleep", lambda s: None)
    report, code = life.down(Mock(), HANDLE, lambda message: None)
    assert code == 0 and calls == ["down", "down", "reap"]


def test_cmp17_supervisor_reply_names_step_program_and_scrubbed_stderr():
    error = subprocess.CalledProcessError(
        60,
        ["/usr/bin/ssh", "-p", "2022", "root@127.0.0.1", "curl -fsSL https://pypi.org/simple/pip/"],
        stderr=b"curl: (60) SSL certificate problem via http://user:pw@10.1.2.3:3128\n",
    )
    detail = guest_up.describe(error)
    assert detail.startswith("ssh curl exited 60: curl: (60) SSL certificate problem")
    assert "10.1.2.3" not in detail and "pw@" not in detail and "http://" not in detail
    wrapped = guest_up.PodnetUnavailable("podnet egress unavailable")
    wrapped.__cause__ = error
    assert "cause: CalledProcessError: ssh curl exited 60" in guest_up.describe(wrapped)
    with pytest.raises(RuntimeError, match=r"ValueError at proxy forward \(passt\): passt requires"):
        guest_up.raise_for(
            {"error": "ValueError", "step": "proxy forward (passt)", "detail": "passt requires an HTTP forward proxy"}
        )
    with pytest.raises(guest_up.PodnetUnavailable, match="at guest HTTPS egress"):
        guest_up.raise_for({"error": "PodnetUnavailable", "step": "guest HTTPS egress (podnet)", "detail": "x"})


def test_cmp17_kit_detail_survives_the_client_boundary(monkeypatch):
    from dot_bridge import compute_guest

    tail = "RuntimeError: guest operation failed: CalledProcessError at guest trust: " + "x" * 450 + " END"
    manager = Mock()
    manager.service.execute.return_value = {"exit_code": 1, "stderr": "Traceback\n" + tail}
    with pytest.raises(BridgeError) as refusal:
        compute_guest.execute(manager, {"environment_id": "e"}, ["true"], 5)
    assert "at guest trust" in str(refusal.value) and "END" in str(refusal.value)


def test_cmp23_extend_renews_the_service_grant_when_the_guest_is_unreachable(lease, monkeypatch):  # noqa: F811
    from test_compute_lifecycle import spec

    from dot_bridge import compute_admission as admission

    m, row = lease.m, lease.row
    row.update(create_at=1000)
    row["compute"].update(
        ttl_seconds=500, grant=1600, admission="incomplete", guest_options={"alias": "dev"}, ssh={"port": 2022}
    )
    row["compute"]["publication"]["name"] = lease.cfg["name"] = "dot-bridge compute"
    m._store(HANDLE, row)
    monkeypatch.setattr(life.time, "time", lambda: 1100)

    def supervisor_gone(*args):
        raise BridgeError(REFUSED, code="environment_unverified")

    monkeypatch.setattr(admission, "live_proof", supervisor_gone)
    m.asb.unary.side_effect = [spec(row, 1600), {}, spec(row, 9000)]
    out, code = life.compute_extend(m, HANDLE, "30m")
    assert code == 0, out
    assert out["reason"] == "lease_extended" and out["service_expires_at"] == life.utc(9000)
    assert "Renewed at the service only" in out["guest"]
    assert m.record(HANDLE)["compute"]["ttl_seconds"] == 1900


def test_cmp23_status_of_a_live_lease_is_degraded_not_refused(lease, monkeypatch):  # noqa: F811
    m = lease.m

    def changed(*args, **kwargs):
        raise BridgeError("Compute admission changed.", code="environment_unverified")

    monkeypatch.setattr(life, "check_row", changed)
    out, code = life.command(m, "status", HANDLE)
    assert code == 1 and out["state"] == "degraded" and "admission changed" in out["detail"]


def test_cmp22_lease_row_change_is_retryable(lease, monkeypatch):  # noqa: F811
    from dot_bridge import compute_admission as admission
    from dot_bridge.compute_draft import LeaseRowChanged

    m = lease.m
    sampled = m.record(HANDLE)
    current = dict(sampled, state="cleanup_pending")
    m._store(HANDLE, current)
    with pytest.raises(LeaseRowChanged):
        admission.current_observation(m, HANDLE, sampled)
    assert admission.classify_failure(LeaseRowChanged("Compute lease changed.")).value != "definitive_refusal"


def test_cmp18_resume_ends_leftover_namespaces_of_this_lease_only(tmp_path, monkeypatch):
    import signal

    root = tmp_path / "workspace" / HANDLE
    proc = tmp_path / "proc"

    def task(pid, ppid, argv):
        (proc / str(pid)).mkdir(parents=True)
        (proc / str(pid) / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
        (proc / str(pid) / "stat").write_text(f"{pid} (x y) S {ppid} 1 1 0")

    task(100, 1, ["/workspace/compute-guest-in/bwrap", "--bind", str(root / "tmp"), "/tmp"])
    task(101, 100, ["bash", "dot-bridge-guest", "_decoys"])
    task(300, 1, ["/workspace/compute-guest-in/bwrap", "--bind", str(root / "tmp"), "/tmp"])
    task(301, 300, ["python3", "-IB", "/kit/guest_up.py", "_serve"])
    task(200, 1, ["/usr/bin/bwrap", "--bind", "/workspace/env-other/tmp", "/tmp"])
    task(201, 200, ["bash"])
    monkeypatch.setattr(guest_up.os, "getuid", lambda: (proc / "100").stat().st_uid, raising=False)
    killed = []
    assert guest_up.stale_namespaces(root, proc) == [100, 300]
    assert guest_up.reap_namespaces(root, proc, kill=lambda pid, sig: killed.append((pid, sig))) == [100, 300]
    assert sorted(killed) == [(p, getattr(signal, "SIGKILL", 9)) for p in (100, 101, 300, 301)]


def _environment_ca():
    import hashlib
    import re
    import ssl

    import certifi

    with open(certifi.where(), encoding="ascii") as bundle:
        text = bundle.read()
    for pem in re.findall(r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", text, re.S):
        digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
        from dot_bridge.compute_guest_bake import PACKAGED_CA_PIN

        if digest != PACKAGED_CA_PIN:
            return ssl.DER_cert_to_PEM_cert(ssl.PEM_cert_to_DER_cert(pem)), digest
    raise AssertionError("no certificate")


def test_cmp20_bake_pins_the_environment_proxy_ca_when_the_packaged_root_fails():
    import json

    from dot_bridge import compute_guest_bake as bake

    pem, digest = _environment_ca()
    writes = {}
    replies = {
        "environment": {"source": "environment", "file": "environment-proxy-ca.crt", "pem": pem, "sha256": digest},
        "packaged": {"source": "packaged"},
        "none": {"source": "none", "detail": "curl: (60) SSL certificate problem"},
    }
    contents = {"proxy-ca.pem": b"packaged", "proxy-ca.sha256": (bake.PACKAGED_CA_PIN + "\n").encode()}
    for case, reply in replies.items():
        run = Mock(return_value=json.dumps(reply))
        if case == "none":
            receipt, staged = bake.detect_proxy_ca(run, writes.__setitem__, contents, "t")
            assert receipt == {"source": "packaged", "sha256": bake.PACKAGED_CA_PIN, "verified": False}
            assert staged is None
            continue
        receipt, staged = bake.detect_proxy_ca(run, writes.__setitem__, contents, "t")
        assert run.call_args.args[0][:3] == ["python3", "-IB", "-c"]
        if case == "environment":
            assert receipt == {"source": "environment", "sha256": digest, "file": "environment-proxy-ca.crt"}
            assert staged == pem.encode()
        else:
            assert receipt == {"source": "packaged", "sha256": bake.PACKAGED_CA_PIN} and staged is None
    assert list(writes) == ["/workspace/.compute-guest-ca-probe-t.pem"]


def test_cmp20_inject_stages_the_detected_ca_and_keeps_an_operator_override(monkeypatch):
    import hashlib
    import json

    from dot_bridge import compute_guest_bake as bake

    pem, digest = _environment_ca()
    draft = {"config_name": "dot-bridge compute", "environment_config_id": "c", "snapshot": True, "environment_id": "e"}
    monkeypatch.setattr(bake, "helper_receipt", lambda output: {"source": "image"})
    monkeypatch.setattr(bake, "compute_config_name", lambda name: True)

    def run(service, contents):
        token = bake._active.set(contents)
        try:
            bake.inject(service, draft, "c")
            return bake.proxy_ca_receipt()
        finally:
            bake._active.reset(token)

    def service_for(detect):
        service = Mock()

        def execute(env, argv, **kw):
            if argv[:3] == ["python3", "-IB", "-c"] and "probe" in argv[3]:
                return {"exit_code": 0, "stdout": json.dumps(detect)}
            return {"exit_code": 0, "stdout": "{}"}

        service.execute.side_effect = execute
        return service

    packaged = {"proxy-ca.pem": b"packaged", "proxy-ca.sha256": (bake.PACKAGED_CA_PIN + "\n").encode()}
    service = service_for({"source": "environment", "file": "x.crt", "pem": pem, "sha256": digest})
    assert run(service, dict(packaged))["source"] == "environment"
    staged = {c.args[1].rsplit("/", 1)[1]: c.args[2] for c in service.write_file.call_args_list}
    assert staged["proxy-ca.pem.0"] == pem.encode() and staged["proxy-ca.sha256.0"] == (digest + "\n").encode()
    operator = {"proxy-ca.pem": b"operator", "proxy-ca.sha256": (hashlib.sha256(b"x").hexdigest() + "\n").encode()}
    service = service_for({"source": "none"})
    assert run(service, operator)["source"] == "operator"
    assert not any("probe" in str(c) for c in service.write_file.call_args_list)


def test_cmp25_plain_verify_accepts_a_pinned_ca_but_an_operator_ca_must_match(monkeypatch):
    from dot_bridge import cloud_worker_env as cloud
    from dot_bridge import compute_guest_bake as bake

    base = {"setup.sh": b"s", "kit.pin": b"k"}
    packaged = {**base, "proxy-ca.pem": b"p", "proxy-ca.sha256": (bake.PACKAGED_CA_PIN + "\n").encode()}
    operator = {**base, "proxy-ca.pem": b"o", "proxy-ca.sha256": b"0" * 64 + b"\n"}
    token = bake._active.set(operator)
    published = {"guest_inbox": bake.desired_digest(), "guest_inbox_core": bake.desired_core_digest()}
    bake._active.reset(token)
    token = bake._active.set(packaged)
    try:
        assert cloud._inbox_matches(published)  # plain verify: the CA pinned at bake time is accepted
        assert not cloud._inbox_matches({"guest_inbox": published["guest_inbox"]})  # older receipt: full match
    finally:
        bake._active.reset(token)
    token = bake._active.set({**operator, "proxy-ca.pem": b"other", "proxy-ca.sha256": b"1" * 64 + b"\n"})
    try:
        assert not cloud._inbox_matches(published)  # a different operator CA must rebake
    finally:
        bake._active.reset(token)


def test_cmp21_identity_waits_for_the_guest_to_write_its_host_key(monkeypatch):
    reads = iter([ValueError("guest SSH key is not available on the guest disk")] * 3 + [b"ssh-ed25519 AAAA"])

    def host_key(*args):
        item = next(reads)
        if isinstance(item, Exception):
            raise item
        return item

    now = [0.0]
    monkeypatch.setattr(guest_up.ssh_client, "host_key", host_key)
    tick = lambda s: now.__setitem__(0, now[0] + s)  # noqa: E731
    assert guest_up.disk_host_key(clock=lambda: now[0], sleep=tick, progress=lambda: ("busy",)) == b"ssh-ed25519 AAAA"


def test_cmp20_lease_admission_selects_the_lease_containers_proxy_ca(monkeypatch):
    import json

    from dot_bridge import compute_guest

    _, digest = _environment_ca()
    published = "a" * 64
    row = {"environment_id": "e", "compute": {}}
    calls = []

    def execute(manager, row_, argv, timeout):
        calls.append(argv)
        return json.dumps(reply)

    monkeypatch.setattr(compute_guest, "execute", execute)
    reply = {"source": "environment", "file": "environment-proxy-ca.crt", "sha256": digest}
    assert compute_guest.lease_proxy_ca(Mock(), HANDLE, row, published) == digest
    assert compute_guest.LAST_CA.get() == {
        "source": "environment",
        "sha256": digest,
        "file": "environment-proxy-ca.crt",
    }
    assert row["compute"] == {}  # never mutated: check_row must still match the stored lease
    assert calls[-1][4:] == [HANDLE, compute_guest.CA_PROBE_URL]
    reply = {"source": "publication"}
    assert compute_guest.lease_proxy_ca(Mock(), HANDLE, row, published) == published
    assert compute_guest.LAST_CA.get()["source"] == "publication"
    reply = {"source": "environment", "file": "../x", "sha256": digest}
    with pytest.raises(BridgeError, match="Invalid lease proxy CA"):
        compute_guest.lease_proxy_ca(Mock(), HANDLE, row, published)


def test_cmp20_ca_probes_do_not_fall_back_to_the_system_store():
    # MEASURED in a lease: curl --cacert <public root> also loaded the default CApath (which holds the proxy
    # CA) and passed, so the probe must pass an empty --capath.
    from dot_bridge import compute_guest
    from dot_bridge import compute_guest_bake as bake

    for program in (compute_guest.LEASE_CA, bake.DETECT_CA):
        assert '"--capath",empty' in program and "TemporaryDirectory" in program
        compile(program, "probe", "exec")


def test_cmp32_default_guest_enrollment_checks_the_credential_before_allocation(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from dot_bridge.compute_calls import up

    monkeypatch.delenv("DOT_BRIDGE_TS_CREDENTIAL_FILE", raising=False)
    monkeypatch.delenv("DOT_BRIDGE_TS_OAUTH_FILE", raising=False)
    manager = SimpleNamespace(
        home=tmp_path, backend=None, asb=None, start=Mock(side_effect=BridgeError("Synthetic allocation refused."))
    )
    for options in ({"persistent_tailnet": True}, {"route": "tailnet"}):
        report, code = up(manager, **options)
        assert code and "--tailscale-credential-file" in report["detail"]
        manager.start.assert_not_called()
    up(manager)
    opts = manager.start.call_args.kwargs["compute_request"]["guest_options"]
    assert not opts["persistent"] and opts["enrollment_optional"]
    manager.start.reset_mock()
    monkeypatch.setenv("DOT_BRIDGE_TS_CREDENTIAL_FILE", str(tmp_path / "absent"))
    report, code = up(manager)
    assert code and "credential" in report["detail"].lower()
    manager.start.assert_not_called()


def test_cmp19_mcp_transfers_retry_through_timer_contention(monkeypatch):
    from dot_bridge import compute_admission, compute_calls

    busy = {"reason": "Timeout", "detail": "The file lock 'x.lock' could not be acquired."}
    replies = iter([(dict(busy), 1), (dict(busy), 1), ({"state": "ready"}, 0)])

    def connect(manager, args):
        report, code = next(replies)
        if code == 0:
            args.completed = Mock(returncode=0, stdout=b"", stderr=b"")
        return report, code

    monkeypatch.setattr(compute_admission, "connect", connect)
    monkeypatch.setattr(compute_calls.time, "sleep", lambda s: None)
    monkeypatch.setattr("dot_bridge.compute_session.resolve_handle", lambda m, name: HANDLE)
    report, code, proc, handle = compute_calls._connect(Mock(), HANDLE, ["true"], "auto", Mock(timeout_s=5))
    assert code == 0 and proc is not None and handle == HANDLE
    replies = iter([(dict(busy), 1)] * compute_calls.LEASE_BUSY_ATTEMPTS)
    report, code, proc, _ = compute_calls._connect(Mock(), HANDLE, ["true"], "auto", Mock(timeout_s=5))
    assert proc is None and report["reason"] == "lease_busy" and report["error_class"] == "transient"
    assert ".lock" not in report["detail"]


def test_cmp26_key_mint_falls_back_when_custom_attributes_are_not_on_the_plan():
    import io
    import json
    import urllib.error

    from dot_bridge import tailnet_worker as tw

    bodies = []

    class Reply(io.BytesIO):
        status = 200
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def opener(req, timeout):
        body = json.loads(req.data)
        bodies.append(body)
        if "nodeAttributes" in body["capabilities"]["devices"]["create"]:
            # MEASURED 2026-12-20: 403 "feature not available on current billing plan".
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b"{}"))
        return Reply(json.dumps({"id": "kid-1", "key": "tskey-auth-synthetic"}).encode())

    api = tw.TailscaleApi(None, "synthetic-token", opener=opener)
    kid, key = api.mint_key(
        "tag:dot-cloud-workers", expiry_s=300, description="t", persistent=True, enrollment_id="a" * 32
    )
    assert (kid, key) == ("kid-1", "tskey-auth-synthetic") and api.last_mint_attributed is False
    assert [("nodeAttributes" in b["capabilities"]["devices"]["create"]) for b in bodies] == [True, False]
    assert bodies[1]["capabilities"]["devices"]["create"] == {
        "reusable": False,
        "ephemeral": False,
        "preauthorized": True,
        "tags": ["tag:dot-cloud-workers"],
    }


def test_cmp26_unattributed_enrollment_is_found_by_its_fresh_hostname():
    from dot_bridge import compute_guest_tailnet as node
    from dot_bridge import tailnet_worker as tw

    devices = [
        {"nodeId": "n1", "hostname": "guest-a"},
        {"nodeId": "n2", "hostname": "guest-b"},
    ]
    api = Mock()
    api.tagged_devices.return_value = devices
    api.enrollment_id.side_effect = AssertionError("no attribute lookups without attributes")
    record = {"tag": "tag:dot-cloud-workers", "enrollment_id": "e" * 32, "host_sha": tw.sha("guest-b")}
    assert node.owned_devices(api, dict(record, attribute_bound=False)) == [tw._device_id(devices[1])]
    api.enrollment_id.side_effect = lambda node_id: "e" * 32 if node_id == tw._device_id(devices[0]) else None
    assert node.owned_devices(api, record) == [tw._device_id(devices[0])]


def test_cmp37_host_key_wait_follows_guest_progress(monkeypatch):
    missing = ValueError("guest SSH key is not available on the guest disk")
    now = [0.0]

    def tick(seconds):
        now[0] += seconds

    # A guest that keeps writing for 247 s (the failure in pass 3c) gets its key read, past the old 90 s.
    monkeypatch.setattr(
        guest_up.ssh_client,
        "host_key",
        lambda *a: b"ssh-ed25519 AAAA" if now[0] >= 247 else (_ for _ in ()).throw(missing),
    )
    assert guest_up.disk_host_key(clock=lambda: now[0], sleep=tick, progress=lambda: (now[0],)) == b"ssh-ed25519 AAAA"
    # A quiet guest is given up after HOST_KEY_QUIET_S, with the stage in the message.
    now[0] = 0.0
    monkeypatch.setattr(guest_up.ssh_client, "host_key", Mock(side_effect=missing))
    with pytest.raises(ValueError, match="no progress for 9[0-9] s"):
        guest_up.disk_host_key(clock=lambda: now[0], sleep=tick, progress=lambda: ("same",))
    # A stopped kernel ends the wait at once; a busy guest still stops at the hard limit.
    now[0] = 0.0
    with pytest.raises(ValueError, match="kernel stopped"):
        guest_up.disk_host_key(clock=lambda: now[0], sleep=tick, progress=lambda: None)
    now[0] = 0.0
    with pytest.raises(ValueError, match=f"within {guest_up.HOST_KEY_LIMIT_S} s"):
        guest_up.disk_host_key(clock=lambda: now[0], sleep=tick, progress=lambda: (now[0],))


def test_cmp36_lock_timeout_in_connect_is_reported_without_the_lock_path(lease, monkeypatch):  # noqa: F811
    from contextlib import contextmanager
    from types import SimpleNamespace

    from test_compute_routes import admitted_row

    from dot_bridge import compute_admission as admission

    admitted_row(lease)
    monkeypatch.setattr(admission, "live_proof", lambda *a: ({"boot_id": "boot-1"}, admission.time.time() + 9000))
    attempts = []

    @contextmanager
    def busy(*_a, **_kw):
        attempts.append(1)
        raise Timeout("C:/profile/.dot_bridge/env/x.lock")
        yield

    monkeypatch.setattr(admission, "state", busy)
    monkeypatch.setattr(admission.time, "sleep", lambda s: None)
    out, code = admission.connect(lease.m, SimpleNamespace(handle=HANDLE, ssh_target="guest", route="auto"))
    assert len(attempts) == admission.LEASE_BUSY_ATTEMPTS  # retried before reporting
    assert code == 1 and out["reason"] == "lease_busy" and out["error_class"] == "transient"
    assert ".lock" not in (out.get("detail") or "") and out["retry_after_s"] == 15


def test_early_login_gets_another_final_copy_attempt(lease):  # noqa: F811
    row = _never_admitted(lease)
    row["compute"]["usable_at"] = 900
    lease.m._store(HANDLE, row)
    lost = BridgeError(REFUSED, code="environment_unverified")
    assert draft.abandon_final_copy(lease.m, HANDLE, row, lost, now=1000) is None
    assert lease.m.record(HANDLE)["compute"]["final_copy_failures"] == 1
