# SPDX-License-Identifier: 0BSD
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dot_bridge import (
    compute_admission,
    compute_calls,
    compute_fleet_look as look,
    compute_machine,
    compute_session,
    owned_compute,
    mcp_compute,
)
from dot_bridge.errors import AsbRpcError
from dot_bridge.compute_draft import SCHEMA

A, B, C = ["env-" + k * 32 for k in "abc"]


@pytest.fixture
def manager(tmp_path, monkeypatch):
    monkeypatch.setattr(look.time, "time", lambda: 1000)
    records = {
        k: dict(
            create_at=100,
            state="running",
            mode="draft",
            compute=dict(
                schema=SCHEMA,
                generation=k,
                grant=2000,
                ttl_seconds=2000,
                **{"class": "dot_draft"},
                proof=dict(wall=800),
                timer=dict(last_tick=850, failed=dict(reason="TimeoutError", contact_lost=True, at=950)),
            ),
        )
        for k in (A, B, C)
    }
    records[C]["compute"]["timer"] = {}
    from dot_bridge.env_access import Environments

    m = Environments(tmp_path, None, None)
    m.records = lambda **kw: records
    m.record = records.get
    m._store = Mock()
    return m


def test_check_once_and_refusal(manager, monkeypatch):
    monkeypatch.setattr(look, "running", lambda m, k: (k, m.record(k)))

    def run(m, k, *args, **kw):
        if k == C:
            raise AsbRpcError("key refused", rpc_code=7)
        raise TimeoutError()

    monkeypatch.setattr(compute_calls, "run", run)
    args = SimpleNamespace(leases=[A, B, C], tools=None, as_json=False)
    text, code = look.check_command(manager, args)
    assert code and text.count("Several leases lost contact") == 1 and "key refused" in text
    assert f"Not good: {C}." in text and "Could not check 2 leases." in text
    args.as_json = True
    report, _ = look.check_command(manager, args)
    assert report["disturbance"]["last_good"] == "1970-01-01T00:13:20Z"
    assert [r["name"] for r in report["machines"] if r.get("service_unreachable")] == [A, B]
    assert report["machines"][2]["faults"]


def test_offline_and_mcp(manager, monkeypatch):
    monkeypatch.setattr(owned_compute, "Environments", lambda *a: manager)
    report = owned_compute.inventory(manager.home, None, None, offline=True)
    text = compute_machine.table(report)
    assert text.count("Several leases lost contact") == 1
    assert "since 1970-01-01T00:15:50Z" in text and "try again at 1970-01-01T00:17:40Z" in text
    assert (
        mcp_compute._listing(report, 1, verbose=False, http=True, owned={A, B})["disturbance"] == report["disturbance"]
    )


@pytest.mark.parametrize("second", ["same", "old", "different", "ended", "recovered", "refused"])
def test_ssh(manager, monkeypatch, second, capsys):
    m = manager.record(B)["compute"]
    failed = m["timer"]["failed"]
    if second == "old":
        failed.update(at=600)
    if second == "different":
        failed.update(reason="ConnectionError")
    if second == "ended":
        m["grant"] = 900
    if second == "recovered":
        m["proof"]["wall"] = 990
    exc = AsbRpcError("key refused", rpc_code=7) if second == "refused" else TimeoutError()

    def stop(*args, **kwargs):
        raise exc

    result = compute_session.helper("proxy", manager, A, stop)
    line = capsys.readouterr().err
    assert ("Several leases lost contact" in line) == (second == "same")
    if second == "refused":
        assert "key refused" in line and result == 77
    if second == "same":
        monkeypatch.setattr(compute_admission, "local", stop)
        report, code = compute_admission.connect(manager, SimpleNamespace(handle=A))
        assert code and report["reason"] == "service_unreachable" and report["next_argv"] is None


def test_two_new_failures_and_recovery(manager, monkeypatch):
    for row in manager.records().values():
        row["compute"]["timer"] = {}
    monkeypatch.setattr(compute_admission, "local", Mock(side_effect=AsbRpcError("private", rpc_code=14)))

    def connect(handle):
        return compute_admission.connect(manager, SimpleNamespace(handle=handle))[0]

    assert "disturbance" not in connect(A)
    assert "disturbance" not in connect(A)
    assert "private" not in str(manager.record(A))
    assert connect(B)["disturbance"]["kind"] == "rpc_UNAVAILABLE"
    monkeypatch.setattr(look.time, "time", lambda: 1005)
    manager.record(A)["compute"]["proof"]["wall"] = 1004
    assert "disturbance" not in connect(B)


def test_service_observation_does_not_change_authority():
    assert compute_admission._authority({"compute": {"service_failure": {"at": 1, "kind": "TimeoutError"}}}) == {
        "compute": {}
    }


def test_previous_timer_service_error(manager):
    from dot_bridge.compute_disturbance import detect

    for handle in [A, B]:
        manager.record(handle)["compute"]["timer"]["failed"]["reason"] = "asb_rpc_error"
    assert detect(manager.records(), {}, offline=True)[1] == {A, B}
    manager.record(A)["compute"]["timer"]["failed"].pop("contact_lost")
    assert not detect(manager.records(), {}, offline=True)[0]


def test_list_fresh_status_beats_cached_failure(manager, monkeypatch):
    monkeypatch.setattr(owned_compute, "Environments", lambda *a: manager)
    root = manager.home / "slot"
    monkeypatch.setattr(owned_compute, "compute_root", lambda *a: root)
    monkeypatch.setattr(owned_compute.ConfigService, "list", lambda *a, **kw: [])
    for k, row in manager.records().items():
        row.update(account=root.name, environment_id=k)

    def status(_, handle, row):
        if handle == C:
            raise AsbRpcError("key refused", rpc_code=7)
        if handle == B and row.get("back"):
            return {"phase": "running"}
        raise AsbRpcError("service", rpc_code=14)

    monkeypatch.setattr(owned_compute, "_lease_status", status)
    report = owned_compute.inventory(manager.home, None, None)
    text = compute_machine.table(report)
    assert text.count("service has a disturbance") == 1
    assert "Could not read lease " + C in text and "Could not read lease " + B not in text
    manager.record(B)["back"] = True
    assert "disturbance" not in owned_compute.inventory(manager.home, None, None)


def test_portal_transport(manager, capsys):
    from dot_bridge.compute_socket import Unreachable

    def stop():
        raise Unreachable("portal")

    for worker in (A, B):
        compute_session.helper("proxy", manager, worker, stop)
    assert capsys.readouterr().err.count("Several leases lost contact") == 1


@pytest.mark.parametrize("http", [True, False])
def test_scoped_listing_hides_a_disturbance_on_other_leases(manager, monkeypatch, http):
    monkeypatch.setattr(owned_compute, "Environments", lambda *a: manager)
    report = owned_compute.inventory(manager.home, None, None, offline=True)
    shown = mcp_compute._listing(report, 1, verbose=True, http=http, scope_stdio=True, owned={C})
    assert "disturbance" not in shown


def test_check_recognizes_a_failure_stored_by_its_proxy(manager, monkeypatch):
    from dot_bridge.compute_disturbance import login

    monkeypatch.setattr(look, "running", lambda m, k: (k, m.record(k)))
    for row in manager.records().values():
        row["compute"]["timer"] = {}
    manager.record(C)["compute"]["service_failure"] = dict(kind="TimeoutError", at=999)

    def run(m, k, *args, **kwargs):
        if k != C:
            login(m, k, TimeoutError())
        return {"exit_code": 255, "transport_failure": True, "stderr": "key refused" if k == C else "no answer"}, 0

    monkeypatch.setattr(compute_calls, "run", run)
    args = SimpleNamespace(leases=[A, B, C], tools=None, as_json=False)
    text, code = look.check_command(manager, args)
    assert code and text.count("Several leases lost contact") == 1 and "key refused" in text


def test_login_retry_preserves_the_start_of_a_disturbance(manager, monkeypatch):
    from dot_bridge.compute_disturbance import login

    for row in manager.records().values():
        row["compute"]["timer"] = {}
    for when, handle in [(1000, A), (1010, A), (1020, B)]:
        monkeypatch.setattr(look.time, "time", lambda: when)
        report = login(manager, handle, TimeoutError())
    assert report["since"] == "1970-01-01T00:16:40Z"


def test_shared_transport_loss_leaves_cause_and_machine_state_unknown(manager):
    from dot_bridge.compute_disturbance import detect

    report, affected = detect(manager.records(), {A: "TimeoutError", B: "TimeoutError"})
    assert affected == {A, B}
    message = report["disturbance"]["detail"]
    assert "network" in message and "unknown" in message
    assert "service has a disturbance" not in message and "keep running" not in message


def test_expiry_of_two_leases_is_not_a_disturbance(manager):
    from dot_bridge.compute_disturbance import detect

    for handle in (A, B):
        manager.record(handle)["compute"]["grant"] = 1000
    assert detect(manager.records(), {A: "TimeoutError", B: "TimeoutError"}) == ({}, set())


@pytest.mark.parametrize("http", [True, False])
def test_compact_list_marks_only_the_affected_leases(manager, monkeypatch, http):
    monkeypatch.setattr(owned_compute, "Environments", lambda *a: manager)
    report = owned_compute.inventory(manager.home, None, None, offline=True)
    shown = mcp_compute._listing(report, 1, verbose=False, http=http, owned={A, B, C}, scope_stdio=True)
    assert shown["disturbance"] == report["disturbance"]
    assert {r["name"] for r in shown["resources"] if r.get("service_unreachable")} == {A, B}
