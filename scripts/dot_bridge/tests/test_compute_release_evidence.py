# ruff: noqa: F811
"""Offline release and lease evidence regressions."""

import json
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_routes import admitted_row

from dot_bridge import compute_admission as admission
from dot_bridge import compute_draft as draft
from dot_bridge import compute_guest as guest
from dot_bridge import compute_guest_tailnet as node
from dot_bridge import compute_session as session
from dot_bridge.cli import _build_parser
from dot_bridge.compute_errors import stderr_detail
from dot_bridge.errors import BridgeError


def test_default_launch_requires_enrollment(lease, monkeypatch):
    monkeypatch.setattr(admission, "selection", lambda *_: "fixture")
    monkeypatch.delenv("DOT_BRIDGE_TS_CREDENTIAL_FILE", raising=False)
    monkeypatch.delenv("DOT_BRIDGE_TS_OAUTH_FILE", raising=False)
    start = Mock(side_effect=ConnectionError("capture allocation"))
    monkeypatch.setattr(lease.m, "start", start)
    # Persistent enrollment is the default: without a credential the launch refuses before allocation (CMP-32).
    out, code = admission.launch(lease.m, _build_parser().parse_args(["compute", "up"]))
    assert code and out["reason"] == "invalid_input" and "--ephemeral-tailnet" in out["detail"]
    start.assert_not_called()
    # A lease whose credential disappears after allocation still degrades with the same guidance.
    options = dict(net="podnet", ram_percent=80, size=None, persistent=True, enrollment_optional=False)
    monkeypatch.setattr(node.tw.TailnetConfig, "from_env", lambda path=None: node.tw.TailnetConfig(path))
    row = admitted_row(lease, guest_options=options, admission="certifying")
    check = admission.observe(lambda: node.enroll(lease.m, HANDLE, row, "portal"))
    row["compute"]["checks"].update(guest_tls={"ok": True}, guest_tailnet=check)
    lease.m._store(HANDLE, row)
    monkeypatch.setattr(admission, "live_proof", lambda *_: ({"boot_id": "boot-1"}, row["compute"]["grant"]))
    committed = admission.commit(lease.m, HANDLE, lease.m.record(HANDLE))
    result = admission.derive(lease.m, HANDLE, committed)
    assert result["state"] == "degraded" and result["ssh_argv"] is None
    assert "DOT_BRIDGE_TS_CREDENTIAL_FILE" in result["detail"]
    assert result["next_argv"][-3:] == ["up", "--resume", HANDLE]


@pytest.mark.parametrize(
    "node_id,backend,exit_code", [("original", "Stopped", 0), ("different", "Stopped", 0), (None, None, 1)]
)
def test_portal_identity_is_independent_of_tailnet_daemon(lease, monkeypatch, node_id, backend, exit_code):
    identity = dict(machine_id="a" * 32, host_key="fixture", name="guest")
    row = admitted_row(
        lease,
        guest_options={},
        uml_identity=identity,
        guest_node=dict(node_sha=node.tw.sha("original"), tag="tag:test"),
    )
    monkeypatch.setattr(guest, "control", lambda *_: dict(**identity, pid=20, birth="5", port=2022))
    monkeypatch.setattr(guest.compute_keys, "fingerprint", lambda _: "fixture")
    status = dict(BackendState=backend, Self=dict(ID=node_id, Tags=["tag:test"]))
    monkeypatch.setattr(guest, "direct", lambda *_: dict(exit_code=exit_code, stdout=json.dumps(status)))
    if node_id == "different":
        with pytest.raises(session.Replaced), admission.authority_check(lease.m, HANDLE, row):
            guest.seen(lease.m, HANDLE, row)
        assert lease.m.record(HANDLE)["compute"]["admission_revision"] == 1
    else:
        with admission.authority_check(lease.m, HANDLE, row):
            assert guest.seen(lease.m, HANDLE, row)["host_key"] == identity["host_key"]
        assert lease.m.record(HANDLE)["compute"].get("admission_revision", 0) == 0


@pytest.mark.parametrize("error,expected", [(255, "transient"), ("timeout", "transient"), (7, "definitive_refusal")])
def test_tls_probe_subprocess_failure(lease, monkeypatch, error, expected):
    row = admitted_row(lease)
    monkeypatch.setattr(session, "ssh_invocation", lambda *a, **kw: (["ssh", "fixture"], None))

    def run(argv, **kwargs):
        if error == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"], stderr=b"connect to 10.12.34.56 timed out")
        return subprocess.CompletedProcess(argv, error, b"", b"connection to 10.12.34.56 failed")

    monkeypatch.setattr(session.ssh_family, "run", run)
    verdict = admission.observe(
        lambda: admission.remote(lease.m, HANDLE, row, "portal", ["sh", "-s"]),
        on_failure=lambda exc: admission.record_failure(lease.m, HANDLE, row, exc),
    )
    assert verdict["error_class"] == expected
    if error == "timeout":
        assert "timed out" in verdict["detail"]
    assert "10.12.34.56" not in verdict["detail"]
    assert lease.m.record(HANDLE)["compute"].get("admission_revision", 0) == int(error == 7)


@pytest.mark.parametrize("address", ["10.12.34.56", "100.90.87.76", "fd7a:115c:a1e0::73", "fe80::2%eth0"])
def test_private_endpoint_diagnostics(address):
    cause = f"connect to [{address}]:2222 timed out"
    failure = Mock(side_effect=BridgeError(cause, code="environment_unverified"))
    for detail in (stderr_detail(cause), admission.observe(failure)["detail"]):
        assert address not in detail and "timed out" in detail


def test_observed_guest_stop_retires_proof_and_tickets(lease, monkeypatch):
    row = admitted_row(lease, guest_options={}, proof={"fixture": True}, tickets={"fixture": {}})
    row["compute"]["publication"]["name"] = "dot-bridge compute"
    lease.m._store(HANDLE, row)
    monkeypatch.setattr(draft, "access", Mock())
    monkeypatch.setattr(guest, "control", lambda *_: {"state": "stopped"})
    cmd = SimpleNamespace(handle=HANDLE, guest_action="status", net=None, size=None, ram_percent=None)
    assert guest.command(lease.m, cmd)[0]["state"] == "stopped"
    member = lease.m.record(HANDLE)["compute"]
    assert member.get("admission_revision") == 1
    assert "proof" not in member and "tickets" not in member and member["admission"] == "incomplete"


def test_recertification_keeps_previously_confirmed_portal_during_tailnet_outage():
    member = {
        "guest_options": {"persistent": True},
        "guest_node": {"node_sha": "original"},
        "admission": "admitted",
        "checks": {"guest_tls": {"ok": True}, "guest_tailnet": {"ok": False, "error_class": "transient"}},
    }
    assert admission.session_admitted(member)
    assert not admission.guest_checks_pass(member, member["checks"])
    member["checks"]["guest_tailnet"]["error_class"] = "definitive_refusal"
    assert not admission.session_admitted(member)


@pytest.mark.parametrize(
    "diagnostic,endpoint",
    [
        ("dial tcp:10.1.2.3:443 timed out", "10.1.2.3"),
        ("connect to host fd00::1: timed out", "fd00::1"),
        ("peer [::ffff:192.168.2.1]:443 timed out", "192.168.2.1"),
    ],
)
def test_endpoint_redaction_handles_diagnostic_delimiters(diagnostic, endpoint):
    detail = stderr_detail(diagnostic)
    assert endpoint not in detail and "timed out" in detail
